"""逐句译文数据访问（A2）。

译文与原文分离：时间轴、词级高亮、说话人归属永远只认 `utterances`。
这里只维护「某句在某种语言下的一份派生文本」，并用 `source_hash` +
`status` 判断它是否还能安全展示。
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from typing import Any

from src.util.ids import now_sec

# skipped 表示“无需翻译的纯语气词”。它仍保留逐句行，使时间轴与补齐统计稳定，
# 但不伪装成成功译文，也不会在每次补译时反复产生模型调用。
VALID_STATUSES = frozenset({"pending", "running", "ok", "failed", "stale", "skipped"})


def source_hash(text: str) -> str:
    """原文指纹。只认文本：说话人/时间变化不会让译文失效。"""

    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


@dataclass
class TranslationRow:
    utterance_id: str
    project_id: str
    lang: str
    text: str
    source_hash: str
    status: str
    provider_id: str | None
    model: str | None
    error: str
    updated_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> TranslationRow:
        return cls(
            utterance_id=str(r["utterance_id"]),
            project_id=str(r["project_id"]),
            lang=str(r["lang"]),
            text=str(r["text"] or ""),
            source_hash=str(r["source_hash"]),
            status=str(r["status"]),
            provider_id=r["provider_id"],
            model=r["model"],
            error=str(r["error"] or ""),
            updated_at=int(r["updated_at"]),
        )

    def usable(self) -> bool:
        return self.status == "ok" and bool(self.text.strip())

    def view(self) -> dict[str, Any]:
        return {
            "lang": self.lang,
            "text": self.text if self.usable() else "",
            "status": self.status,
            "error": self.error,
            "source_hash": self.source_hash,
            "provider_id": self.provider_id,
            "model": self.model,
            "updated_at": self.updated_at,
        }


def _validate_status(status: str) -> str:
    value = str(status or "").strip().lower()
    if value not in VALID_STATUSES:
        raise ValueError(f"不支持的译文状态：{status}")
    return value


def get(utterance_id: str, lang: str) -> TranslationRow | None:
    from src.storage import db

    row = db.query_one(
        "SELECT * FROM utterance_translations WHERE utterance_id=? AND lang=?",
        (utterance_id, lang),
    )
    return TranslationRow.from_row(row) if row else None


def count_for_utterance(utterance_id: str) -> int:
    from src.storage import db

    return int(db.scalar(
        "SELECT COUNT(*) FROM utterance_translations WHERE utterance_id=?",
        (utterance_id,),
        0,
    ))


def project_map(project_id: str, lang: str) -> dict[str, dict[str, Any]]:
    """一次返回整工程的译文视图，避免逐句查询（逐字稿可能 6000 句）。"""

    from src.storage import db

    rows = db.query(
        "SELECT * FROM utterance_translations WHERE project_id=? AND lang=?",
        (project_id, lang),
    )
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = TranslationRow.from_row(row)
        out[item.utterance_id] = item.view()
    return out


def project_rows(project_id: str, lang: str) -> dict[str, TranslationRow]:
    from src.storage import db

    rows = db.query(
        "SELECT * FROM utterance_translations WHERE project_id=? AND lang=?",
        (project_id, lang),
    )
    return {str(r["utterance_id"]): TranslationRow.from_row(r) for r in rows}


def upsert_result(
    *,
    utterance_id: str,
    project_id: str,
    lang: str,
    text: str,
    source_text: str,
    status: str = "ok",
    provider_id: str | None = None,
    model: str | None = None,
    error: str = "",
) -> TranslationRow:
    """写入一次翻译结果。主键幂等：同一句同一语言只留最新一份。"""

    from src.storage import db

    state = _validate_status(status)
    db.execute(
        """INSERT INTO utterance_translations(
               utterance_id,project_id,lang,text,source_hash,status,
               provider_id,model,error,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(utterance_id,lang) DO UPDATE SET
               project_id=excluded.project_id,
               text=excluded.text,
               source_hash=excluded.source_hash,
               status=excluded.status,
               provider_id=excluded.provider_id,
               model=excluded.model,
               error=excluded.error,
               updated_at=excluded.updated_at""",
        (
            utterance_id,
            project_id,
            lang,
            str(text or ""),
            source_hash(source_text),
            state,
            provider_id,
            model,
            str(error or "")[:500],
            now_sec(),
        ),
    )
    row = get(utterance_id, lang)
    assert row is not None
    return row


def mark_status(
    utterance_id: str,
    project_id: str,
    lang: str,
    *,
    source_text: str,
    status: str,
    error: str = "",
) -> None:
    """只更新状态，不清掉已有译文（失败后界面仍可追踪，但不展示坏译文）。"""

    from src.storage import db

    state = _validate_status(status)
    db.execute(
        """INSERT INTO utterance_translations(
               utterance_id,project_id,lang,text,source_hash,status,error,updated_at)
           VALUES(?,?,?,'',?,?,?,?)
           ON CONFLICT(utterance_id,lang) DO UPDATE SET
               project_id=excluded.project_id,
               source_hash=excluded.source_hash,
               status=excluded.status,
               error=excluded.error,
               updated_at=excluded.updated_at""",
        (
            utterance_id,
            project_id,
            lang,
            source_hash(source_text),
            state,
            str(error or "")[:500],
            now_sec(),
        ),
    )


def mark_stale(utterance_id: str, source_text: str) -> int:
    """原文变化后让该句全部语言译文失效；返回受影响行数。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute(
            """UPDATE utterance_translations
                  SET source_hash=?, status='stale', error='', updated_at=?
                WHERE utterance_id=? AND status<>'stale'""",
            (source_hash(source_text), now_sec(), utterance_id),
        )
        return int(cur.rowcount or 0)


def mark_all_stale(project_id: str, lang: str) -> int:
    """重新生成前把当前工程当前语言全部标记为待覆盖。

    只改状态、不删正文：新译文逐句成功后覆盖旧正文；即使任务中断，旧文本仍在
    数据库里可追溯，但不会再被当成当前可用译文展示。
    """

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute(
            """UPDATE utterance_translations
                  SET status='stale',
                      error='重新生成：等待新译文覆盖',
                      updated_at=?
                WHERE project_id=? AND lang=? AND status<>'stale'""",
            (now_sec(), project_id, lang),
        )
        return int(cur.rowcount or 0)


def summary(project_id: str, lang: str) -> dict[str, int]:
    """按当前工程句子全集统计；没有译文行 = missing，而不是假装 pending。"""

    from src.storage import db

    total = int(db.scalar(
        "SELECT COUNT(*) FROM utterances WHERE project_id=?", (project_id,), 0
    ))
    counts = {s: 0 for s in VALID_STATUSES}
    rows = db.query(
        """SELECT t.status, COUNT(*) AS n
             FROM utterance_translations t
             JOIN utterances u ON u.id=t.utterance_id
            WHERE u.project_id=? AND t.lang=?
            GROUP BY t.status""",
        (project_id, lang),
    )
    for row in rows:
        state = str(row["status"])
        if state in counts:
            counts[state] = int(row["n"] or 0)
    translated = sum(counts.values())
    missing = max(0, total - translated)
    needs_work = counts["stale"] + counts["failed"] + counts["pending"] + missing
    return {
        "total": total,
        "ok": counts["ok"],
        "skipped": counts["skipped"],
        "stale": counts["stale"],
        "failed": counts["failed"],
        "pending": counts["pending"],
        "missing": missing,
        "needs_work": needs_work,
    }
