"""会议逐字稿的云端知识索引元数据。

一会议一文档，一代版本一个 `doc_id`。新版本在 Viking 处理成功前不会替换活动文档；
失败版本留在 `knowledge_index_docs` 里供排查，旧活动文档继续提供语义召回。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from src.util.ids import now_sec


@dataclass
class IndexStateRow:
    project_id: str
    collection_name: str
    active_doc_id: str
    generation: int
    content_hash: str
    status: str
    progress: float
    error: str
    last_synced_at: int | None
    updated_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> IndexStateRow:
        return cls(
            project_id=str(r["project_id"]),
            collection_name=str(r["collection_name"] or ""),
            active_doc_id=str(r["active_doc_id"] or ""),
            generation=int(r["generation"] or 0),
            content_hash=str(r["content_hash"] or ""),
            status=str(r["status"] or "not_indexed"),
            progress=float(r["progress"] or 0.0),
            error=str(r["error"] or ""),
            last_synced_at=(int(r["last_synced_at"]) if r["last_synced_at"] is not None else None),
            updated_at=int(r["updated_at"]),
        )


@dataclass
class IndexDocRow:
    doc_id: str
    project_id: str
    collection_name: str
    generation: int
    content_hash: str
    status: str
    cloud_status: int | None
    progress: float
    tos_key: str
    cleanup_status: str
    error: str
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> IndexDocRow:
        return cls(
            doc_id=str(r["doc_id"]),
            project_id=str(r["project_id"]),
            collection_name=str(r["collection_name"]),
            generation=int(r["generation"]),
            content_hash=str(r["content_hash"]),
            status=str(r["status"]),
            cloud_status=(
                int(r["cloud_status"]) if r["cloud_status"] is not None else None
            ),
            progress=float(r["progress"] or 0.0),
            tos_key=str(r["tos_key"] or ""),
            cleanup_status=str(r["cleanup_status"] or ""),
            error=str(r["error"] or ""),
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
        )


def get_state(project_id: str) -> IndexStateRow | None:
    from src.storage import db

    row = db.query_one(
        "SELECT * FROM knowledge_index_state WHERE project_id=?", (project_id,)
    )
    return IndexStateRow.from_row(row) if row else None


def get_doc(doc_id: str) -> IndexDocRow | None:
    from src.storage import db

    row = db.query_one("SELECT * FROM knowledge_index_docs WHERE doc_id=?", (doc_id,))
    return IndexDocRow.from_row(row) if row else None


def list_docs(project_id: str, *, limit: int = 20) -> list[IndexDocRow]:
    from src.storage import db

    rows = db.query(
        """SELECT * FROM knowledge_index_docs
            WHERE project_id=? ORDER BY created_at DESC, rowid DESC LIMIT ?""",
        (project_id, max(1, min(100, int(limit)))),
    )
    return [IndexDocRow.from_row(r) for r in rows]


def next_generation(project_id: str, collection_name: str) -> int:
    from src.storage import db

    value = db.scalar(
        """SELECT COALESCE(MAX(generation),0)
             FROM knowledge_index_docs
            WHERE project_id=? AND collection_name=?""",
        (project_id, collection_name),
        0,
    )
    return int(value or 0) + 1


def begin_attempt(
    *,
    project_id: str,
    collection_name: str,
    content_hash: str,
    doc_id: str,
    generation: int,
) -> IndexDocRow:
    """登记一次新索引版本，并立刻把工程状态置为 queued。"""

    from src.storage import db

    ts = now_sec()
    with db.transaction() as c:
        c.execute(
            """INSERT INTO knowledge_index_docs(
                   doc_id,project_id,collection_name,generation,content_hash,status,
                   progress,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                doc_id, project_id, collection_name, generation, content_hash,
                "queued", 0.0, ts, ts,
            ),
        )
        c.execute(
            """INSERT INTO knowledge_index_state(
                   project_id,collection_name,generation,content_hash,status,progress,updated_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(project_id) DO UPDATE SET
                   collection_name=excluded.collection_name,
                   generation=excluded.generation,
                   content_hash=excluded.content_hash,
                   status=excluded.status,
                   progress=excluded.progress,
                   error='',
                   updated_at=excluded.updated_at""",
            (project_id, collection_name, generation, content_hash, "queued", 0.0, ts),
        )
    row = get_doc(doc_id)
    assert row is not None
    return row


def update_doc(doc_id: str, **fields: Any) -> None:
    from src.storage import db

    if not fields:
        return
    fields["updated_at"] = now_sec()
    cols = ", ".join(f"{key}=?" for key in fields)
    db.execute(
        f"UPDATE knowledge_index_docs SET {cols} WHERE doc_id=?",
        (*fields.values(), doc_id),
    )


def update_state(project_id: str, **fields: Any) -> None:
    from src.storage import db

    if not fields:
        return
    fields["updated_at"] = now_sec()
    cols = ", ".join(f"{key}=?" for key in fields)
    db.execute(
        f"UPDATE knowledge_index_state SET {cols} WHERE project_id=?",
        (*fields.values(), project_id),
    )


def activate(
    *,
    project_id: str,
    collection_name: str,
    doc_id: str,
    generation: int,
    content_hash: str,
) -> None:
    """云端处理成功后才切换活动版本；旧版由调用方随后清理。"""

    from src.storage import db

    ts = now_sec()
    with db.transaction() as c:
        c.execute(
            """UPDATE knowledge_index_docs
                  SET status='active', progress=1.0, error='', updated_at=?
                WHERE doc_id=?""",
            (ts, doc_id),
        )
        c.execute(
            """INSERT INTO knowledge_index_state(
                   project_id,collection_name,active_doc_id,generation,content_hash,
                   status,progress,error,last_synced_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(project_id) DO UPDATE SET
                   collection_name=excluded.collection_name,
                   active_doc_id=excluded.active_doc_id,
                   generation=excluded.generation,
                   content_hash=excluded.content_hash,
                   status=excluded.status,
                   progress=excluded.progress,
                   error='',
                   last_synced_at=excluded.last_synced_at,
                   updated_at=excluded.updated_at""",
            (
                project_id, collection_name, doc_id, generation, content_hash,
                "indexed", 1.0, "", ts, ts,
            ),
        )
        c.execute(
            """UPDATE knowledge_index_docs
                  SET status='superseded', updated_at=?
                WHERE project_id=? AND collection_name=? AND doc_id<>?
                  AND status='active'""",
            (ts, project_id, collection_name, doc_id),
        )


def mark_failed(project_id: str, doc_id: str, message: str) -> None:
    update_doc(doc_id, status="failed", error=message[:1000])
    update_state(project_id, status="failed", error=message[:1000])


def mark_superseded(doc_id: str) -> None:
    update_doc(doc_id, status="superseded")


def clear_project(project_id: str) -> None:
    from src.storage import db

    with db.transaction() as c:
        c.execute("DELETE FROM knowledge_index_docs WHERE project_id=?", (project_id,))
        c.execute("DELETE FROM knowledge_index_state WHERE project_id=?", (project_id,))


def active_docs(project_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """活动文档 → 工程的映射，供语义召回回链本地原句。"""

    from src.storage import db

    sql = """SELECT s.project_id, s.collection_name, s.active_doc_id,
                    d.content_hash, d.generation, d.tos_key
               FROM knowledge_index_state s
               JOIN knowledge_index_docs d
                 ON d.doc_id=s.active_doc_id
                AND d.project_id=s.project_id
                AND d.collection_name=s.collection_name
              WHERE s.active_doc_id<>'' AND d.status='active'"""
    params: list[Any] = []
    if project_ids:
        sql += " AND s.project_id IN (" + ",".join("?" for _ in project_ids) + ")"
        params.extend(project_ids)
    return [dict(r) for r in db.query(sql, tuple(params))]
