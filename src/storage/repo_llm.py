"""大模型 Provider / 调用记录 / 纪要 的 DB 访问（T-121/T-125/T-127，H10：SQL 只在这里）。

三张表的职责：
  llm_providers —— 用户自备的模型接入配置（api_key 只存密文）
  llm_calls     —— **每一次** 调用都落一条（H12：不许绕过，见 src/llm/client.py 的门禁）
  notes         —— 纪要产物（可多版本，llm_call_id 指回生成它的那次调用）
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, fields
from typing import Any

from src.logging_setup import get_logger
from src.util.ids import new_id, now_sec

log = get_logger(__name__)


# ---------------- Provider ----------------


@dataclass
class ProviderRow:
    id: str
    name: str
    protocol: str
    base_url: str
    model: str
    api_key_enc: bytes | None
    temperature: float
    timeout_sec: int
    max_tokens: int
    reasoning_effort: str
    extra_headers: str
    price_in: float
    price_out: float
    enabled: int
    is_default: int
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> ProviderRow:
        return cls(**{f.name: r[f.name] for f in fields(cls)})


_PROVIDER_UPDATABLE = {
    "name", "protocol", "base_url", "model", "api_key_enc", "temperature",
    "timeout_sec", "max_tokens", "reasoning_effort", "extra_headers", "price_in", "price_out",
    "enabled", "is_default",
}

# S9：Provider 只让用户填 5 项，其余参数一律用这些默认值（不再暴露在界面上）。
# max_tokens 必须给足：思考型模型（DeepSeek V4 / 方舟 thinking 档）会先花掉几千到几万
# 思考 token，4096 会让正式回复被截成空串 —— 这正是此前纪要「总是生成失败」的根因。
DEFAULT_MAX_TOKENS = 32768
DEFAULT_TIMEOUT_SEC = 180
DEFAULT_REASONING_EFFORT = "high"


def create_provider(
    *,
    name: str,
    protocol: str,
    base_url: str,
    model: str,
    api_key_enc: bytes | None = None,
    temperature: float = 0.3,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    extra_headers: str = "{}",
    price_in: float = 0.0,
    price_out: float = 0.0,
    enabled: int = 1,
    is_default: int = 0,
) -> ProviderRow:
    from src.storage import db

    pid = new_id()
    ts = now_sec()
    # 第一个 Provider 自动成为默认（用户不必理解「默认」这个概念就能直接生成纪要）
    if not is_default and count_providers() == 0:
        is_default = 1
    db.execute(
        """INSERT INTO llm_providers(id,name,protocol,base_url,model,api_key_enc,temperature,
               timeout_sec,max_tokens,reasoning_effort,extra_headers,price_in,price_out,enabled,is_default,
               created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (pid, name, protocol, base_url, model, api_key_enc, temperature, timeout_sec,
         max_tokens, reasoning_effort or DEFAULT_REASONING_EFFORT, extra_headers,
         price_in, price_out, enabled, is_default, ts, ts),
    )
    if is_default:
        _clear_other_defaults(pid)
    row = get_provider(pid)
    assert row is not None
    return row


def get_provider(pid: str) -> ProviderRow | None:
    from src.storage import db

    r = db.query_one("SELECT * FROM llm_providers WHERE id=?", (pid,))
    return ProviderRow.from_row(r) if r else None


def list_providers() -> list[ProviderRow]:
    from src.storage import db

    rows = db.query(
        "SELECT * FROM llm_providers ORDER BY is_default DESC, enabled DESC, created_at"
    )
    return [ProviderRow.from_row(r) for r in rows]


def get_default_provider() -> ProviderRow | None:
    from src.storage import db

    r = db.query_one(
        "SELECT * FROM llm_providers WHERE enabled=1 ORDER BY is_default DESC, created_at LIMIT 1"
    )
    return ProviderRow.from_row(r) if r else None


def count_providers() -> int:
    from src.storage import db

    return int(db.scalar("SELECT COUNT(*) FROM llm_providers", default=0) or 0)


def _clear_other_defaults(keep_id: str) -> None:
    from src.storage import db

    db.execute("UPDATE llm_providers SET is_default=0 WHERE id<>?", (keep_id,))


def update_provider(pid: str, **fields_in: Any) -> None:
    from src.storage import db

    pairs = {k: v for k, v in fields_in.items() if k in _PROVIDER_UPDATABLE}
    if not pairs:
        return
    if pairs.get("is_default"):
        _clear_other_defaults(pid)
    sets = ", ".join(f"{k}=?" for k in pairs)
    db.execute(
        f"UPDATE llm_providers SET {sets}, updated_at=? WHERE id=?",
        (*pairs.values(), now_sec(), pid),
    )


def delete_provider(pid: str) -> bool:
    from src.storage import db

    row = get_provider(pid)
    if row is None:
        return False
    db.execute("DELETE FROM llm_providers WHERE id=?", (pid,))
    # 还有别的 Provider 且删的是默认 → 把默认位交给最早创建的那个，避免出现「没有默认」
    if row.is_default:
        rest = list_providers()
        if rest:
            db.execute("UPDATE llm_providers SET is_default=1 WHERE id=?", (rest[0].id,))
    return True


def provider_references(pid: str) -> dict[str, int]:
    """删除 Provider 前的影响范围：有多少纪要与画像作业明确选过它。

    历史调用记录不算「仍会被这个 Provider 影响的作业」—— llm_calls 冗余保存了
    provider_name/model，删配置不会破坏审计。这里只统计将来重跑或补跑会解析
    provider_id 的资产，供接口决定是否要求二次确认。
    """

    from src.storage import db

    notes = int(db.scalar(
        "SELECT COUNT(*) FROM notes WHERE provider_id=?", (pid,), default=0
    ) or 0)
    profiles = 0
    for r in db.query(
        "SELECT evidence_json FROM speaker_profiles WHERE evidence_json<>''"
    ):
        try:
            evidence = json.loads(str(r["evidence_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(evidence, dict):
            continue
        if str(evidence.get("requested_provider_id") or "") == pid:
            profiles += 1
    return {"notes": notes, "profiles": profiles, "total": notes + profiles}


# ---------------- llm_calls（H12 审计）----------------


@dataclass
class CallRow:
    id: str
    project_id: str | None
    provider_id: str
    provider_name: str
    model: str
    purpose: str
    request_json: str
    response_text: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    latency_ms: int | None
    cost_yuan: float | None
    status: str
    error: str | None
    created_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> CallRow:
        return cls(**{f.name: r[f.name] for f in fields(cls)})


def record_call(
    *,
    provider_id: str,
    provider_name: str,
    model: str,
    purpose: str,
    request_json: str,
    status: str,
    project_id: str | None = None,
    response_text: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    total_tokens: int | None = None,
    latency_ms: int | None = None,
    cost_yuan: float | None = None,
    error: str | None = None,
) -> str:
    from src.storage import db

    cid = new_id()
    db.execute(
        """INSERT INTO llm_calls(id,project_id,provider_id,provider_name,model,purpose,
               request_json,response_text,prompt_tokens,completion_tokens,total_tokens,
               latency_ms,cost_yuan,status,error,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (cid, project_id, provider_id, provider_name, model, purpose, request_json,
         response_text, prompt_tokens, completion_tokens, total_tokens, latency_ms,
         cost_yuan, status, error, now_sec()),
    )
    return cid


def get_call(cid: str) -> CallRow | None:
    from src.storage import db

    r = db.query_one("SELECT * FROM llm_calls WHERE id=?", (cid,))
    return CallRow.from_row(r) if r else None


def list_calls(
    *,
    project_id: str | None = None,
    provider_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    with_request: bool = False,
) -> list[CallRow]:
    from src.storage import db

    where, params = _call_filters(project_id, provider_id, status)
    cols = "*" if with_request else _CALL_LIST_COLS
    rows = db.query(
        f"SELECT {cols} FROM llm_calls {where} ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    return [CallRow.from_row(r) for r in rows]


def count_calls(
    *, project_id: str | None = None, provider_id: str | None = None, status: str | None = None
) -> int:
    from src.storage import db

    where, params = _call_filters(project_id, provider_id, status)
    return int(db.scalar(f"SELECT COUNT(*) FROM llm_calls {where}", params, default=0) or 0)


_CALL_LIST_COLS = (
    "id,project_id,provider_id,provider_name,model,purpose,'' AS request_json,"
    "NULL AS response_text,prompt_tokens,completion_tokens,total_tokens,latency_ms,"
    "cost_yuan,status,error,created_at"
)


def _call_filters(
    project_id: str | None, provider_id: str | None, status: str | None
) -> tuple[str, tuple[Any, ...]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project_id:
        clauses.append("project_id=?")
        params.append(project_id)
    if provider_id:
        clauses.append("provider_id=?")
        params.append(provider_id)
    if status:
        clauses.append("status=?")
        params.append(status)
    return ("WHERE " + " AND ".join(clauses) if clauses else ""), tuple(params)


def delete_calls(*, project_id: str | None = None) -> int:
    """清除交互记录。project_id 为空 → 全局清除。"""

    from src.storage import db

    if project_id:
        with db.transaction() as c:
            return c.execute("DELETE FROM llm_calls WHERE project_id=?", (project_id,)).rowcount
    with db.transaction() as c:
        return c.execute("DELETE FROM llm_calls").rowcount


def trim_calls(project_id: str | None, keep: int) -> int:
    """每个工程只保留最近 keep 条（《05》§4.5：不把磁盘撑大）。keep<=0 → 不清理。"""

    from src.storage import db

    if keep <= 0:
        return 0
    with db.transaction() as c:
        cur = c.execute(
            "DELETE FROM llm_calls WHERE project_id IS ? AND id NOT IN ("
            "  SELECT id FROM llm_calls WHERE project_id IS ? "
            "  ORDER BY created_at DESC, rowid DESC LIMIT ?)",
            (project_id, project_id, keep),
        )
    return cur.rowcount


def spend_summary(project_id: str | None = None, *, since_sec: int | None = None) -> dict[str, Any]:
    """花费汇总：调用次数、token、金额、失败数（since_sec 用于月度口径）。"""

    from src.storage import db

    clauses: list[str] = []
    params: list[Any] = []
    if project_id:
        clauses.append("project_id=?")
        params.append(project_id)
    if since_sec is not None:
        clauses.append("created_at>=?")
        params.append(since_sec)
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    r = db.query_one(
        f"""SELECT COUNT(*) AS calls,
                   COALESCE(SUM(total_tokens),0) AS tokens,
                   COALESCE(SUM(cost_yuan),0) AS cost_yuan,
                   COALESCE(SUM(status<>'ok'),0) AS failed
            FROM llm_calls {where}""",
        tuple(params),
    )
    if r is None:
        return {"calls": 0, "tokens": 0, "cost_yuan": 0.0, "failed": 0}
    return {
        "calls": int(r["calls"]),
        "tokens": int(r["tokens"]),
        "cost_yuan": round(float(r["cost_yuan"]), 4),
        "failed": int(r["failed"]),
    }


def month_start_sec(now: int | None = None) -> int:
    """本自然月起点（本地时区），月度预算口径用。"""

    import time

    lt = time.localtime(now if now is not None else int(time.time()))
    return int(time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1)))


# ---------------- 纪要 ----------------


@dataclass
class NoteRow:
    id: str
    project_id: str
    provider_id: str | None
    provider_name: str | None
    model: str | None
    template: str
    content_json: str
    markdown: str | None
    markdown_brief: str | None        # T-202 简洁纪要（与 markdown 同属一个版本）
    brief_error: str                  # 简洁版失败原因；'' = 正常
    llm_call_id: str | None
    version: int
    call_ids_json: str
    status: str
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> NoteRow:
        return cls(**{f.name: r[f.name] for f in fields(cls)})


def create_note(
    *,
    project_id: str,
    template: str = "minutes",
    status: str = "pending",
    version: int = 1,
    provider_id: str | None = None,
    provider_name: str | None = None,
    model: str | None = None,
) -> NoteRow:
    from src.storage import db

    nid = new_id()
    ts = now_sec()
    db.execute(
        """INSERT INTO notes(id,project_id,provider_id,provider_name,model,template,
               content_json,markdown,llm_call_id,version,call_ids_json,status,created_at,updated_at)
           VALUES(?,?,?,?,?,?,'{}',NULL,NULL,?,'[]',?,?,?)""",
        (nid, project_id, provider_id, provider_name, model, template, version, status, ts, ts),
    )
    row = get_note(nid)
    assert row is not None
    return row


def next_note_version(project_id: str) -> int:
    """下一版版本号 = 本工程已有纪要数 + 1（同一个工程内单调递增，删了不回收）。"""

    from src.storage import db

    n = db.scalar("SELECT COUNT(*) FROM notes WHERE project_id=?", (project_id,), default=0)
    return int(n or 0) + 1


def get_note(nid: str) -> NoteRow | None:
    from src.storage import db

    r = db.query_one("SELECT * FROM notes WHERE id=?", (nid,))
    return NoteRow.from_row(r) if r else None


def list_notes(project_id: str, *, limit: int = 20) -> list[NoteRow]:
    from src.storage import db

    rows = db.query(
        # 与 list_calls 同口径：同一秒内按 rowid 倒序，保证「最新一版」稳定可预期
        "SELECT * FROM notes WHERE project_id=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (project_id, limit),
    )
    return [NoteRow.from_row(r) for r in rows]


def mark_call_failed(cid: str, error: str) -> None:
    """调用本身连通（HTTP 200）但调用方后置校验没过时，把记录改判为失败。

    典型场景：连通性测试的 json 模式 —— 能聊天但吐不出合法 JSON。
    记录必须诚实，否则用户在「AI 交互记录」里看到的是一次「成功」。
    """

    from src.storage import db

    db.execute("UPDATE llm_calls SET status='error', error=? WHERE id=?", (error[:600], cid))


def update_note(nid: str, **fields_in: Any) -> None:
    from src.storage import db

    allowed = {"content_json", "markdown", "markdown_brief", "brief_error", "llm_call_id",
               "status", "provider_id", "provider_name", "model", "template", "version",
               "call_ids_json"}
    pairs = {k: v for k, v in fields_in.items() if k in allowed}
    if not pairs:
        return
    sets = ", ".join(f"{k}=?" for k in pairs)
    db.execute(f"UPDATE notes SET {sets}, updated_at=? WHERE id=?", (*pairs.values(), now_sec(), nid))


def delete_note(nid: str) -> bool:
    from src.storage import db

    if get_note(nid) is None:
        return False
    db.execute("DELETE FROM notes WHERE id=?", (nid,))
    return True
