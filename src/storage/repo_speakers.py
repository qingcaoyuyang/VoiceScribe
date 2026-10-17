"""speakers / speaker_samples 数据访问（F6 全局声纹库）。

⚠️ H4：实时比对只读 center_embedding，绝不遍历 speaker_samples 取 max。
samples 仅用于审计、重算中心、试听对比。
embedding 存储：192 × float32 → bytes（768 字节），读出用 np.frombuffer 还原。
"""

from __future__ import annotations

import sqlite3
import unicodedata
from dataclasses import dataclass
from typing import Any

import numpy as np

from src.constants import EMBED_DIM
from src.util.crypto import CryptoError
from src.util.ids import new_id, now_sec


def emb_to_blob(vec: np.ndarray) -> bytes:
    """(192,) float32 → bytes。强制连续 + float32，保证往返一致。"""

    arr = np.ascontiguousarray(np.asarray(vec, dtype=np.float32).reshape(-1))
    return arr.tobytes()


def blob_to_emb(blob: bytes | None) -> np.ndarray | None:
    if not blob:
        return None
    arr = np.frombuffer(blob, dtype=np.float32).copy()
    return arr


# ---------------- S6：声纹向量加密落库（T-161）----------------
# 只作用于 speakers.center_embedding 与 speaker_samples.embedding；
# utterances.embedding（工程内中间产物）保持明文，比对全部在内存里做。
# 4 字节魔数头区分「已加密」与「历史明文」—— 老库不用批量重写也能读，读时自动识别。
_ENC_MAGIC = b"VSE1"
_BOX: Any = None


def set_secret_box(box: Any) -> None:
    """由启动流程注入密钥盒（与 API Key 用同一个）。None → 生成为明文（测试/无密钥环境）。"""

    global _BOX
    _BOX = box


def _spk_blob(vec: np.ndarray) -> tuple[bytes, int]:
    raw = emb_to_blob(vec)
    if _BOX is None:
        return raw, 0
    return _ENC_MAGIC + _BOX.encrypt_bytes(raw), 1


def _spk_vec(blob: bytes | None) -> np.ndarray | None:
    if not blob:
        return None
    if bytes(blob[:4]) == _ENC_MAGIC:
        if _BOX is None:
            raise CryptoError("声纹库已加密，但主密钥不可用：请检查钥匙串或 data/.keyfile")
        return np.frombuffer(_BOX.decrypt_bytes(bytes(blob[4:])), dtype=np.float32).copy()
    return blob_to_emb(blob)


def encrypt_legacy() -> int:
    """存量明文向量一次性补加密（T-161 老库迁移）。返回改写的行数，无密钥则原样返回 0。

    启动时调一次：老库靠「有没有魔数头」识别，不重写也能读，但只有重写之后
    scripts/verify_no_plaintext_embedding.py 才能验到「0 命中」。幂等 —— 已加密的行跳过。
    """

    if _BOX is None:
        return 0
    from src.storage import db

    n = 0
    with db.transaction() as c:
        for r in c.execute(
            "SELECT id,center_embedding FROM speakers "
            "WHERE enc_version=0 AND center_embedding IS NOT NULL"
        ).fetchall():
            raw = bytes(r["center_embedding"])
            if raw[:4] != _ENC_MAGIC:
                c.execute(
                    "UPDATE speakers SET center_embedding=? WHERE id=?",
                    (_ENC_MAGIC + _BOX.encrypt_bytes(raw), r["id"]),
                )
                n += 1
            c.execute("UPDATE speakers SET enc_version=1 WHERE id=?", (r["id"],))
        for r in c.execute(
            "SELECT id,embedding FROM speaker_samples WHERE embedding IS NOT NULL"
        ).fetchall():
            raw = bytes(r["embedding"])
            if raw[:4] == _ENC_MAGIC:
                continue
            c.execute(
                "UPDATE speaker_samples SET embedding=? WHERE id=?",
                (_ENC_MAGIC + _BOX.encrypt_bytes(raw), r["id"]),
            )
            n += 1
    return n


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
            center=_spk_vec(r["center_embedding"]),  # type: ignore[arg-type]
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
            embedding=_spk_vec(r["embedding"]),  # type: ignore[arg-type]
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
    center_blob, enc_ver = _spk_blob(vec)
    db.execute(
        f"""INSERT INTO speakers({_SPK_COLS})
            VALUES({','.join('?' * len(_SPK_COLS.split(',')))})""",
        (
            sid,
            name,
            note,
            color,
            center_blob,
            1,
            int(total_dur_ms),
            int(sample_count),
            model_version,
            first_seen_project,
            last_seen_project,
            "local",
            role,
            org,
            enc_ver,    # 0=明文（无密钥环境）1=AES-GCM（S6）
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


# ---------------- T-215 同名判定的唯一尺子 ----------------


def name_key(name: str) -> str:
    """姓名归一化：NFKC（全角转半角）→ 去首尾空白 → 转小写，内部空白一并折叠。

    与前端 annotate.js 的 speakerNameKey 是同一把尺子 —— 两边口径必须一致，
    否则会出现「前端放行、后端拒绝」的错位（用户看到的最坏组合）。

    为什么不能只比字面：「张总」与「张总 」（尾随空格）、「Tom」与「tom」在用户眼里
    都是同一个人。字面比较会放它们进库，于是声纹库里出现两张看着一样的卡，之后再想
    指定「这是谁」就分不清了 —— 用户明确要求杜绝这件事。
    """

    s = unicodedata.normalize("NFKC", str(name or ""))
    return "".join(s.split()).lower()


def get_speaker_by_name(name: str, *, include_archived: bool = False) -> SpeakerRow | None:
    from src.storage import db

    # 精确匹配优先（保留既有调用方语义：.vsproj 同步导入时命中同一个人直接复用 id）。
    sql = f"SELECT {_SPK_COLS} FROM speakers WHERE name=?"
    if not include_archived:
        sql += " AND archived=0"
    r = db.query_one(sql, (name,))
    if r:
        return SpeakerRow.from_row(r)

    # T-215 兜底：字面不等但归一化后同名（全角/半角、空格、大小写）也算重名。
    # 只能全表扫：SQLite 的 LOWER/TRIM 不做 NFKC，UNIQUE 索引也拦不住这类差异，
    # 所以真正的闸门在调用方的显式校验加上这里。声纹库是几十到几百人的量级，
    # 这点开销可忽略；真上万人时再加一列 name_key 走索引。
    key = name_key(name)
    if not key:
        return None
    scan_sql = f"SELECT {_SPK_COLS} FROM speakers"
    if not include_archived:
        scan_sql += " WHERE archived=0"
    for row in db.query(scan_sql):
        sp = SpeakerRow.from_row(row)
        if name_key(sp.name) == key:
            return sp
    return None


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
        blob, enc_ver = _spk_blob(np.asarray(fields.pop("center"), dtype=np.float32).reshape(-1))
        fields["center_embedding"] = blob
        fields["enc_version"] = enc_ver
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
) -> bool:
    """入库一条声纹样本（并同步 sample_count / total_dur_ms 统计）。

    ⚠️ 幂等键 = (speaker_id, utterance_id)：同一个人同一句只入一次。
       少了这道闸，阶段⑦重跑（重试 / 重新认名后再跑流水线）会把同一批向量
       重复入库，并让该说话人的中心被同一批样本反复推偏（越跑越偏）。
       用户手动确认/建档不走这个键（utterance_id 为空 → 每次都入）。
    """

    from src.storage import db

    if utterance_id and db.scalar(
        "SELECT COUNT(*) FROM speaker_samples WHERE speaker_id=? AND utterance_id=?",
        (speaker_id, utterance_id),
        0,
    ):
        return False        # 已有这条：不重复入库，也不动 sample_count

    emb_blob, _ = _spk_blob(np.asarray(embedding, dtype=np.float32).reshape(-1))
    db.execute(
        """INSERT INTO speaker_samples(id,speaker_id,project_id,utterance_id,embedding,
               duration_ms,quality,snr,source,scene,revoked,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,0,?)""",
        (
            sample_id,
            speaker_id,
            project_id,
            utterance_id,
            emb_blob,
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

    return True         # 真入了库：调用方据此报「新增几条样本」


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


# ---------------- 知情同意（T-162，S6）----------------
# 录的是别人的声音，「有没有征得本人同意」必须留痕、可查，并随档案一起抹除。
# kind：enroll（建档）/ sample（后续补样本）；method：ui（界面勾选）/ api（程序调用）。


def add_consent(*, speaker_id: str | None, kind: str, method: str = "ui", note: str = "") -> str:
    """记一条同意，返回 consent id。speaker_id 允许为空（留痕但不指向具体档案）。"""

    from src.storage import db

    cid = new_id()
    db.execute(
        "INSERT INTO consents(id,speaker_id,kind,method,note,created_at) VALUES(?,?,?,?,?,?)",
        (cid, speaker_id, kind, method, note, now_sec()),
    )
    return cid


def list_consents(speaker_id: str | None = None) -> list[dict[str, Any]]:
    from src.storage import db

    sql = "SELECT * FROM consents"
    params: tuple[Any, ...] = ()
    if speaker_id:
        sql += " WHERE speaker_id=?"
        params = (speaker_id,)
    sql += " ORDER BY created_at DESC LIMIT 200"
    return [
        {
            "id": str(r["id"]),
            "speaker_id": r["speaker_id"],
            "kind": str(r["kind"]),
            "method": str(r["method"]),
            "note": str(r["note"] or ""),
            "created_at": int(r["created_at"]),
        }
        for r in db.query(sql, params)
    ]


def delete_consents(speaker_id: str) -> int:
    """抹除档案时一并清掉。「确实取得过同意」这件事留在 audit_log 里。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute("DELETE FROM consents WHERE speaker_id=?", (speaker_id,))
        return cur.rowcount or 0
