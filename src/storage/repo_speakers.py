"""speakers / speaker_samples 数据访问（F6 全局声纹库）。

⚠️ H4：实时比对只读 center_embedding，绝不遍历 speaker_samples 取 max。
samples 仅用于审计、重算中心、试听对比。
embedding 存储：192 × float32 → bytes（768 字节），读出用 np.frombuffer 还原。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

import numpy as np

from src.constants import EMBED_DIM
from src.util.ids import now_sec


def emb_to_blob(vec: np.ndarray) -> bytes:
    """(192,) float32 → bytes。强制连续 + float32，保证往返一致。"""

    arr = np.ascontiguousarray(np.asarray(vec, dtype=np.float32).reshape(-1))
    return arr.tobytes()


def blob_to_emb(blob: bytes | None) -> np.ndarray | None:
    if not blob:
        return None
    arr = np.frombuffer(blob, dtype=np.float32).copy()
    return arr


@dataclass
class SpeakerRow:
    id: str
    name: str
    note: str
    color: str
    center: np.ndarray
    center_version: int
    total_dur_ms: int
    sample_count: int
    model_version: str
    first_seen_project: str | None
    last_seen_project: str | None
    owner_id: str
    role: str
    org: str
    enc_version: int
    archived: bool
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> SpeakerRow:
        return cls(
            id=r["id"],
            name=r["name"],
            note=r["note"] or "",
            color=r["color"],
            center=blob_to_emb(r["center_embedding"]),  # type: ignore[arg-type]
            center_version=int(r["center_version"]),
            total_dur_ms=int(r["total_dur_ms"] or 0),
            sample_count=int(r["sample_count"] or 0),
            model_version=r["model_version"],
            first_seen_project=r["first_seen_project"],
            last_seen_project=r["last_seen_project"],
            owner_id=r["owner_id"] or "local",
            role=r["role"] or "",
            org=r["org"] or "",
            enc_version=int(r["enc_version"] or 0),
            archived=bool(r["archived"]),
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )


@dataclass
class SampleRow:
    id: str
    speaker_id: str
    project_id: str | None
    utterance_id: str | None
    embedding: np.ndarray
    duration_ms: int
    quality: float | None
    snr: float | None
    source: str
    scene: str
    revoked: bool
    created_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> SampleRow:
        return cls(
            id=r["id"],
            speaker_id=r["speaker_id"],
            project_id=r["project_id"],
            utterance_id=r["utterance_id"],
            embedding=blob_to_emb(r["embedding"]),  # type: ignore[arg-type]
            duration_ms=int(r["duration_ms"]),
            quality=r["quality"],
            snr=r["snr"],
            source=r["source"],
            scene=r["scene"] or "",
            revoked=bool(r["revoked"]),
            created_at=r["created_at"],
        )


_SPK_COLS = (
    "id,name,note,color,center_embedding,center_version,total_dur_ms,sample_count,model_version,"
    "first_seen_project,last_seen_project,owner_id,role,org,enc_version,archived,created_at,"
    "updated_at"
)


def create_speaker(
    *,
    sid: str,
    name: str,
    center: np.ndarray,
    color: str,
    model_version: str,
    note: str = "",
    total_dur_ms: int = 0,
    sample_count: int = 0,
    first_seen_project: str | None = None,
    last_seen_project: str | None = None,
    role: str = "",
    org: str = "",
) -> SpeakerRow:
    from src.storage import db

    vec = np.asarray(center, dtype=np.float32).reshape(-1)
    if vec.shape[0] != EMBED_DIM:
        raise ValueError(f"center 维度应为 {EMBED_DIM}，实为 {vec.shape[0]}")
    ts = now_sec()
    db.execute(
        f"""INSERT INTO speakers({_SPK_COLS})
            VALUES({','.join('?' * len(_SPK_COLS.split(',')))})""",
        (
            sid,
            name,
            note,
            color,
            emb_to_blob(vec),
            1,
            int(total_dur_ms),
            int(sample_count),
            model_version,
            first_seen_project,
            last_seen_project,
            "local",
            role,
            org,
            0,          # enc_version：0=明文（S6 加密落库后置 1）
            0,
            ts,
            ts,
        ),
    )
    row = get_speaker(sid)
    assert row is not None
    return row


def get_speaker(sid: str) -> SpeakerRow | None:
    from src.storage import db

    r = db.query_one(f"SELECT {_SPK_COLS} FROM speakers WHERE id=?", (sid,))
    return SpeakerRow.from_row(r) if r else None


def get_speaker_by_name(name: str, *, include_archived: bool = False) -> SpeakerRow | None:
    from src.storage import db

    sql = f"SELECT {_SPK_COLS} FROM speakers WHERE name=?"
    if not include_archived:
        sql += " AND archived=0"
    r = db.query_one(sql, (name,))
    return SpeakerRow.from_row(r) if r else None


def list_speakers(*, include_archived: bool = False) -> list[SpeakerRow]:
    from src.storage import db

    sql = f"SELECT {_SPK_COLS} FROM speakers"
    if not include_archived:
        sql += " WHERE archived=0"
    sql += " ORDER BY updated_at DESC"
    return [SpeakerRow.from_row(r) for r in db.query(sql)]


def active_centers() -> tuple[list[SpeakerRow], np.ndarray]:
    """比对用：全部活跃人员的 (rows, center_matrix)。

    center_matrix shape (N,192)，已 L2 归一化（建档时保证），可直接矩阵乘算余弦。
    archived=1 不参与（H4 / matcher 约定）。
    """

    rows = list_speakers(include_archived=False)
    if not rows:
        return rows, np.zeros((0, EMBED_DIM), dtype=np.float32)
    mat = np.stack([r.center for r in rows]).astype(np.float32)
    return rows, mat


def count_speakers(*, include_archived: bool = False) -> int:
    from src.storage import db

    sql = "SELECT COUNT(*) FROM speakers"
    if not include_archived:
        sql += " WHERE archived=0"
    return int(db.scalar(sql, (), 0))


def update_speaker(sid: str, **fields: Any) -> None:
    from src.storage import db

    if not fields:
        return
    fields = dict(fields)
    if "center" in fields:
        fields["center_embedding"] = emb_to_blob(fields.pop("center"))
    if "archived" in fields:
        fields["archived"] = int(bool(fields["archived"]))
    fields["updated_at"] = now_sec()
    cols = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE speakers SET {cols} WHERE id=?", (*fields.values(), sid))


def bump_center(
    sid: str, *, center: np.ndarray, version: int, add_dur_ms: int = 0
) -> None:
    """增量平均写回：center_version+1（TC-049）。"""

    sp = get_speaker(sid)
    base = sp.total_dur_ms if sp is not None else 0
    update_speaker(
        sid,
        center=center,
        center_version=version,
        total_dur_ms=base + int(add_dur_ms),
    )


def archive_speaker(sid: str) -> None:
    """软删除：保留历史关联（F6）。"""

    update_speaker(sid, archived=True)


def delete_samples(sid: str) -> int:
    """物理删除全部样本（含 revoked，purge 专用）。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute("DELETE FROM speaker_samples WHERE speaker_id=?", (sid,))
        return cur.rowcount or 0


def delete_speaker(sid: str) -> None:
    """物理删除档案行（purge 专用）。

    ⚠️ 调用前必须先 repo_utterances.reset_speaker_global(sid)：
       utterances.speaker_id 的外键没写 ON DELETE（即 NO ACTION），
       还留着引用就删父行会直接被 SQLite 挡下。
       speaker_samples 是 ON DELETE CASCADE，其实会跟着走；仍先显式删，
       是为了拿到「删了几条样本」这个数字回报给用户。
    """

    from src.storage import db

    db.execute("DELETE FROM speakers WHERE id=?", (sid,))


def touch_seen(sid: str, project_id: str) -> None:

    sp = get_speaker(sid)
    first = sp.first_seen_project if sp and sp.first_seen_project else project_id
    update_speaker(sid, first_seen_project=first, last_seen_project=project_id)


# ---------------- speaker_samples ----------------


def add_sample(
    *,
    sample_id: str,
    speaker_id: str,
    embedding: np.ndarray,
    duration_ms: int,
    project_id: str | None = None,
    utterance_id: str | None = None,
    quality: float | None = None,
    snr: float | None = None,
    source: str = "auto_enroll",
    scene: str = "",
) -> None:
    from src.storage import db

    db.execute(
        """INSERT INTO speaker_samples(id,speaker_id,project_id,utterance_id,embedding,
               duration_ms,quality,snr,source,scene,revoked,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,0,?)""",
        (
            sample_id,
            speaker_id,
            project_id,
            utterance_id,
            emb_to_blob(np.asarray(embedding, dtype=np.float32).reshape(-1)),
            int(duration_ms),
            quality,
            snr,
            source,
            scene or "",
            now_sec(),
        ),
    )
    # sample_count / total_dur_ms 统计口径同步（不参与实时比对）
    sp = get_speaker(speaker_id)
    if sp:
        update_speaker(
            speaker_id,
            sample_count=sp.sample_count + 1,
            total_dur_ms=sp.total_dur_ms + int(duration_ms),
        )


def list_samples(
    speaker_id: str, *, include_revoked: bool = False, scene: str | None = None
) -> list[SampleRow]:
    """scene 非空 → 只取该场景的样本（T-116 分层重算中心）。"""

    from src.storage import db

    sql = "SELECT * FROM speaker_samples WHERE speaker_id=?"
    if not include_revoked:
        sql += " AND revoked=0"
    if scene:
        sql += " AND scene=?"
    sql += " ORDER BY created_at ASC"
    params: tuple[Any, ...] = (speaker_id, scene) if scene else (speaker_id,)
    return [SampleRow.from_row(r) for r in db.query(sql, params)]


def get_sample(sample_id: str) -> SampleRow | None:
    from src.storage import db

    r = db.query_one("SELECT * FROM speaker_samples WHERE id=?", (sample_id,))
    return SampleRow.from_row(r) if r else None


def sample_count(speaker_id: str, *, include_revoked: bool = False) -> int:
    from src.storage import db

    sql = "SELECT COUNT(*) FROM speaker_samples WHERE speaker_id=?"
    if not include_revoked:
        sql += " AND revoked=0"
    return int(db.scalar(sql, (speaker_id,), 0))


def revoke_sample(sample_id: str) -> None:
    """误判保护：被纠正的样本标记 revoked，不参与重算（TC-050）。"""

    from src.storage import db

    db.execute("UPDATE speaker_samples SET revoked=1 WHERE id=?", (sample_id,))


def revoke_by_utterance(utterance_id: str) -> int:
    from src.storage import db

    with db.transaction() as c:
        cur = c.execute(
            "UPDATE speaker_samples SET revoked=1 WHERE utterance_id=? AND revoked=0",
            (utterance_id,),
        )
        return cur.rowcount or 0


def move_samples(src_speaker_id: str, dst_speaker_id: str) -> int:
    """人员合并：把被并方样本迁到目标方（T-048）。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute(
            "UPDATE speaker_samples SET speaker_id=? WHERE speaker_id=?",
            (dst_speaker_id, src_speaker_id),
        )
        return cur.rowcount or 0


def recount_speaker(sid: str) -> None:
    """合并/撤销后重算 sample_count 与 total_dur_ms（只统计 revoked=0）。"""

    from src.storage import db

    r = db.query_one(
        """SELECT COUNT(*) AS n, COALESCE(SUM(duration_ms),0) AS d
           FROM speaker_samples WHERE speaker_id=? AND revoked=0""",
        (sid,),
    )
    update_speaker(sid, sample_count=int(r["n"]) if r else 0, total_dur_ms=int(r["d"] or 0) if r else 0)
