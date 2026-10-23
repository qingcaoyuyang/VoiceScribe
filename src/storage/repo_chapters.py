"""章节数据访问。

章节是逐字稿之上的可重建派生层，不改变原句、说话人与时间轴。生成由
`src.chapters.runner` 在后台任务中完成：先理解分段，再归纳全局结构；这里只负责
把校验后的连续章节序列原子替换进库，以及保存用户对标题、概述和明细的修订。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from src.util.ids import new_id, now_sec


@dataclass
class ChapterRow:
    id: str
    project_id: str
    idx: int
    title: str
    summary: str
    points: list[str]
    start_seq: int
    end_seq: int
    start_ms: int
    end_ms: int
    start_utterance_id: str | None
    method: str
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> ChapterRow:
        try:
            raw_points = json.loads(str(r["points_json"] or "[]"))
        except json.JSONDecodeError:
            raw_points = []
        points = [
            str(item).strip()
            for item in raw_points
            if isinstance(item, str) and str(item).strip()
        ] if isinstance(raw_points, list) else []
        return cls(
            id=str(r["id"]),
            project_id=str(r["project_id"]),
            idx=int(r["idx"]),
            title=str(r["title"]),
            summary=str(r["summary"] or ""),
            points=points,
            start_seq=int(r["start_seq"]),
            end_seq=int(r["end_seq"]),
            start_ms=int(r["start_ms"]),
            end_ms=int(r["end_ms"]),
            start_utterance_id=(str(r["start_utterance_id"]) if r["start_utterance_id"] else None),
            method=str(r["method"] or "llm"),
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
        )


def list_chapters(project_id: str) -> list[ChapterRow]:
    from src.storage import db

    rows = db.query(
        "SELECT * FROM project_chapters WHERE project_id=? ORDER BY idx",
        (project_id,),
    )
    return [ChapterRow.from_row(r) for r in rows]


def replace_chapters(
    project_id: str,
    items: list[dict[str, Any]],
    *,
    method: str,
) -> list[ChapterRow]:
    """原子覆盖一个工程的全部章节；调用方保证句号、时间与顺序已经校验。"""

    if not items:
        return []
    ts = now_sec()
    values: list[tuple[Any, ...]] = []
    for idx, item in enumerate(items):
        values.append((
            new_id(),
            project_id,
            idx,
            str(item["title"]).strip()[:120] or f"第 {idx + 1} 章",
            str(item.get("summary") or "").strip()[:2000],
            json.dumps(item.get("points") or [], ensure_ascii=False),
            int(item["start_seq"]),
            int(item["end_seq"]),
            int(item["start_ms"]),
            int(item["end_ms"]),
            str(item.get("start_utterance_id") or "") or None,
            method,
            ts,
            ts,
        ))
    from src.storage import db

    with db.transaction() as c:
        c.execute("DELETE FROM project_chapters WHERE project_id=?", (project_id,))
        c.executemany(
            """INSERT INTO project_chapters(
                   id,project_id,idx,title,summary,points_json,start_seq,end_seq,
                   start_ms,end_ms,start_utterance_id,method,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            values,
        )
    return list_chapters(project_id)


def update_chapter(
    chapter_id: str,
    *,
    title: str | None,
    summary: str | None,
    points: list[str] | None,
) -> ChapterRow | None:
    from src.storage import db

    fields: dict[str, Any] = {}
    if title is not None:
        fields["title"] = title.strip()[:120] or "未命名章节"
    if summary is not None:
        fields["summary"] = summary.strip()[:2000]
    if points is not None:
        cleaned = [str(item).strip()[:240] for item in points if str(item).strip()]
        fields["points_json"] = json.dumps(cleaned[:8], ensure_ascii=False)
    if fields:
        fields["updated_at"] = now_sec()
        cols = ", ".join(f"{k}=?" for k in fields)
        db.execute(f"UPDATE project_chapters SET {cols} WHERE id=?", (*fields.values(), chapter_id))
    row = db.query_one("SELECT * FROM project_chapters WHERE id=?", (chapter_id,))
    return ChapterRow.from_row(row) if row else None


def get_chapter(chapter_id: str) -> ChapterRow | None:
    from src.storage import db

    row = db.query_one("SELECT * FROM project_chapters WHERE id=?", (chapter_id,))
    return ChapterRow.from_row(row) if row else None
