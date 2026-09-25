"""speaker_profiles 数据访问（S7-new T-182：人物画像）。

一人一行（speaker_id 主键，ON DELETE CASCADE 跟着抹除走）。四种 JSON 列的分工：
  content_json   —— 本地统计 + LLM 归纳的完整画像（stats/mbti/style/values/quotes/…）
  overrides_json —— 用户对 MBTI 等的主观纠正，**重跑不覆盖**（合并视图时优先级更高）
  evidence_json  —— 生成元信息：语料覆盖、provider/model、告警、口径说明
  call_ids_json  —— 本次生成调用了哪几次大模型（前端据此逐条拉「交互记录」）
  history_json   —— 版本轨迹（每版只存维度分与语料量）：雷达图的「上一版」与分数变化

⚠️ 本模块只做存取与合并；语料取样、统计与提示词都在 src/profile/ 里。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, fields
from typing import Any

from src.logging_setup import get_logger
from src.util.ids import now_sec

log = get_logger(__name__)

# 允许 upsert/update 写的列（防拼错列名 / 防注入；H10 只在本模块出现 SQL）
_UPDATABLE: frozenset[str] = frozenset(
    {"content_json", "overrides_json", "evidence_json", "corpus_ms",
     "llm_call_id", "call_ids_json", "generation", "cost_yuan", "status",
     "history_json"}
)

# 这几个列存的是 JSON 数组（默认值不同，不能和对象列共用 "{}"）
_JSON_LIST_COLS: frozenset[str] = frozenset({"call_ids_json", "history_json"})


def _dump(v: Any, default: str) -> str:
    """容忍 dict 与已序列化的字符串两种入参（调用方不必各自 json.dumps）。"""

    if v is None:
        return default
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False)


def _load(raw: str | None, default: Any) -> Any:
    try:
        data = json.loads(raw or "")
    except (json.JSONDecodeError, TypeError):
        return default
    return data if isinstance(data, type(default)) else default


@dataclass
class ProfileRow:
    speaker_id: str
    content_json: str
    overrides_json: str
    evidence_json: str
    corpus_ms: int
    llm_call_id: str | None
    call_ids_json: str
    history_json: str
    generation: int
    cost_yuan: float
    status: str
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> ProfileRow:
        return cls(**{f.name: r[f.name] for f in fields(cls)})

    def content(self) -> dict[str, Any]:
        return dict(_load(self.content_json, {}))

    def overrides(self) -> dict[str, Any]:
        return dict(_load(self.overrides_json, {}))

    def evidence(self) -> dict[str, Any]:
        return dict(_load(self.evidence_json, {}))

    def call_ids(self) -> list[str]:
        return [str(x) for x in _load(self.call_ids_json, [])]

    def history(self) -> list[dict[str, Any]]:
        """版本轨迹（新的在前）。列缺失/脏数据 → 空表，调用方不必各自兜底。"""

        raw = getattr(self, "history_json", "") or "[]"
        rows = _load(raw, [])
        return [r for r in rows if isinstance(r, dict)]


def get_profile(sid: str) -> ProfileRow | None:
    from src.storage import db

    r = db.query_one("SELECT * FROM speaker_profiles WHERE speaker_id=?", (sid,))
    return ProfileRow.from_row(r) if r else None


def list_profiles() -> list[ProfileRow]:
    from src.storage import db

    rows = db.query("SELECT * FROM speaker_profiles ORDER BY updated_at DESC")
    return [ProfileRow.from_row(r) for r in rows]


def upsert_profile(sid: str, **fields_in: Any) -> ProfileRow:
    """建或更新一行的画像。只写白名单列；不传的列保持不变（部分更新语义）。"""

    from src.storage import db

    pairs = {k: v for k, v in fields_in.items() if k in _UPDATABLE}
    for k in ("content_json", "overrides_json", "evidence_json"):
        if k in pairs:
            pairs[k] = _dump(pairs[k], "{}")
    for k in _JSON_LIST_COLS & pairs.keys():
        pairs[k] = _dump(pairs[k], "[]")
    ts = now_sec()
    if get_profile(sid) is None:
        cols = ["speaker_id", "created_at", "updated_at", *pairs.keys()]
        vals: list[Any] = [sid, ts, ts, *pairs.values()]
        names = ",".join(cols)
        marks = ",".join("?" * len(cols))
        db.execute(f"INSERT INTO speaker_profiles({names}) VALUES({marks})", tuple(vals))
    elif pairs:
        sets = ", ".join(k + "=?" for k in pairs)
        db.execute(
            f"UPDATE speaker_profiles SET {sets}, updated_at=? WHERE speaker_id=?",
            (*pairs.values(), ts, sid),
        )
    else:
        db.execute("UPDATE speaker_profiles SET updated_at=? WHERE speaker_id=?", (ts, sid))
    row = get_profile(sid)
    assert row is not None
    return row


def delete_profile(sid: str) -> bool:
    from src.storage import db

    if get_profile(sid) is None:
        return False
    db.execute("DELETE FROM speaker_profiles WHERE speaker_id=?", (sid,))
    return True


def apply_overrides(content: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """把用户的纠正叠到 AI 产出上，生成对外视图（不改 DB 里的原始 content）。

    目前只有两处可改：MBTI 四轴百分比（mbti）与「性格概述」文本（style.summary）。
    其余字段一律以 AI 产出为准 —— 用户能纠正的边界刻意收窄，避免把画像改成「自述」。
    """

    if not overrides:
        return content
    out: dict[str, Any] = json.loads(json.dumps(content, ensure_ascii=False))  # 深拷贝，别改到调用方
    om = overrides.get("mbti")
    if isinstance(om, dict):
        mbti = out.get("mbti")
        if isinstance(mbti, dict):
            for axis in ("EI", "SN", "TF", "JP"):
                val = om.get(axis)
                if isinstance(val, dict):
                    cur = mbti.get(axis)
                    if not isinstance(cur, dict):
                        cur = {}
                        mbti[axis] = cur
                    for pole in ("E", "I", "S", "N", "T", "F", "J", "P"):
                        if pole in val and isinstance(val[pole], (int, float)):
                            cur[pole] = val[pole]
            if isinstance(om.get("type"), str) and om["type"].strip():
                mbti["type"] = om["type"].strip()
            mbti["overridden"] = True
    if isinstance(overrides.get("summary"), str) and overrides["summary"].strip():
        style = out.get("style")
        if not isinstance(style, dict):
            style = {}
            out["style"] = style
        style["summary"] = overrides["summary"].strip()
        style["summary_overridden"] = True
    return out
