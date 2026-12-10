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
_ENCRYPTION_REQUIRED = False


def set_secret_box(box: Any, *, required: bool | None = None) -> None:
    """由启动流程注入密钥盒（与 API Key 用同一个）。

    ``required=True`` 表示生产启动已进入「必须加密」模式：密钥不可用时拒绝新增声纹，
    绝不再静默写明文。测试里直接操作仓储、不启动 AppState 时仍保留明文替身能力。
    """

    global _BOX, _ENCRYPTION_REQUIRED
    _BOX = box
    if required is not None:
        _ENCRYPTION_REQUIRED = bool(required)


def _spk_blob(vec: np.ndarray) -> tuple[bytes, int]:
    raw = emb_to_blob(vec)
    if _BOX is None:
        if _ENCRYPTION_REQUIRED:
            raise CryptoError("主密钥不可用，已拒绝写入未加密声纹；请恢复钥匙串或 data/.keyfile")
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
    gender: str
    birthday: str
    hobbies: str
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
            gender=r["gender"] or "",
            birthday=r["birthday"] or "",
            hobbies=r["hobbies"] or "",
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
    confirmed_at: int | None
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
            confirmed_at=(int(r["confirmed_at"]) if r["confirmed_at"] is not None else None),
            created_at=r["created_at"],
        )


_SPK_COLS = (
    "id,name,note,color,center_embedding,center_version,total_dur_ms,sample_count,model_version,"
    "first_seen_project,last_seen_project,owner_id,role,org,gender,birthday,hobbies,"
    "enc_version,archived,created_at,updated_at"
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
    gender: str = "",
    birthday: str = "",
    hobbies: str = "",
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
            gender,
            birthday,
            hobbies,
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

    emb_blob, _ = _spk_blob(np.asarray(embedding, dtype=np.float32).reshape(-1))
    # 幂等由数据库唯一索引兜底（并发安全）。不能「先查后写」：两个请求同时通过
    # COUNT 检查时仍会各插一行，把同一句声音重复算进中心。
    with db.transaction() as c:
        cur = c.execute(
            """INSERT OR IGNORE INTO speaker_samples(
                   id,speaker_id,project_id,utterance_id,embedding,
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
        inserted = bool(cur.rowcount)
    if not inserted:
        return False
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


def set_sample_revoked(sample_id: str, revoked: bool) -> bool:
    """样本治理：撤销/恢复参与重算，返回是否真的改了状态。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute(
            "UPDATE speaker_samples SET revoked=? WHERE id=? AND revoked<>?",
            (1 if revoked else 0, sample_id, 1 if revoked else 0),
        )
        return bool(cur.rowcount)


def revoke_by_utterance(utterance_id: str) -> int:
    from src.storage import db

    with db.transaction() as c:
        cur = c.execute(
            "UPDATE speaker_samples SET revoked=1 WHERE utterance_id=? AND revoked=0",
            (utterance_id,),
        )
        return cur.rowcount or 0


def set_sample_confirmed(sample_ids: list[str], confirmed: bool) -> int:
    """清洗确认状态：确认「这就是本人」→ 写 confirmed_at；撤销确认 → 清空。

    返回真正改变状态的条数（已经是目标状态的不重复计数）。
    """

    from src.storage import db

    if not sample_ids:
        return 0
    marks = ",".join("?" for _ in sample_ids)
    with db.transaction() as c:
        if confirmed:
            cur = c.execute(
                f"UPDATE speaker_samples SET confirmed_at=? "
                f"WHERE id IN ({marks}) AND confirmed_at IS NULL",
                (now_sec(), *sample_ids),
            )
        else:
            cur = c.execute(
                f"UPDATE speaker_samples SET confirmed_at=NULL "
                f"WHERE id IN ({marks}) AND confirmed_at IS NOT NULL",
                tuple(sample_ids),
            )
        return cur.rowcount or 0


def confirmed_count(speaker_id: str, *, include_revoked: bool = False) -> int:
    """已确认的样本数（只数 revoked=0 的，除非显式要含已排除的）。"""

    from src.storage import db

    sql = "SELECT COUNT(*) FROM speaker_samples WHERE speaker_id=? AND confirmed_at IS NOT NULL"
    if not include_revoked:
        sql += " AND revoked=0"
    return int(db.scalar(sql, (speaker_id,), 0))


def move_samples(src_speaker_id: str, dst_speaker_id: str) -> int:
    """人员合并：把被并方样本迁到目标方（T-048）。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute(
            "UPDATE speaker_samples SET speaker_id=? WHERE speaker_id=?",
            (dst_speaker_id, src_speaker_id),
        )
        return cur.rowcount or 0


def reassign_samples(sample_ids: list[str], from_speaker_id: str, to_speaker_id: str) -> int:
    """声纹库清洗：把**指定的几条**样本从 A 的档案迁到 B 的档案。

    与 move_samples 的区别：那是整份档案合并（人员并档），这里只动用户逐条勾选的样本
    —— 清洗时典型场景是「B 档案里混进了 12 条 A 的声音」，把 A 的挪回去，而不是把 B
    整个并给 A。

    只迁仍属于 from_speaker_id 的行：样本可能在两次请求之间已被挪走或删除，
    迁移不该把已经不属于 A 的行再改一次归属。
    """

    from src.storage import db

    if not sample_ids:
        return 0
    marks = ",".join("?" for _ in sample_ids)
    with db.transaction() as c:
        cur = c.execute(
            f"UPDATE speaker_samples SET speaker_id=? "
            f"WHERE speaker_id=? AND id IN ({marks})",
            (to_speaker_id, from_speaker_id, *sample_ids),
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


# ---------------- S10 标签（T-223）----------------
# 标签是声纹库的**全局**属性（不绑工程）：库涨到几十上百人之后，选人时「找到他」
# 比「认出他」更费时间。名称唯一性用 name_key 判（与姓名同一把尺子），
# 所以「客户」「客户 」不会变成两个标签。


@dataclass
class TagRow:
    id: str
    name: str
    color: str
    created_at: int
    updated_at: int
    count: int = 0      # 关联的（未归档）人数，列表页直接显示

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> TagRow:
        keys = set(r.keys())
        return cls(
            id=str(r["id"]),
            name=str(r["name"]),
            color=str(r["color"] or ""),
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
            count=int(r["count"]) if "count" in keys else 0,
        )


def list_tags(*, with_counts: bool = True) -> list[TagRow]:
    """全部标签（按名称排序）。count = 未归档关联人数（归档的人不计入，避免「标签下有 5 人」却只数得出 3 个）。"""

    from src.storage import db

    if not with_counts:
        return [TagRow.from_row(r) for r in db.query("SELECT * FROM tags ORDER BY name")]
    rows = db.query(
        """SELECT t.*, (
               SELECT COUNT(*) FROM speaker_tags st
               JOIN speakers s ON s.id=st.speaker_id
               WHERE st.tag_id=t.id AND s.archived=0) AS count
           FROM tags t ORDER BY t.name"""
    )
    return [TagRow.from_row(r) for r in rows]


def get_tag(tag_id: str) -> TagRow | None:
    from src.storage import db

    r = db.query_one("SELECT * FROM tags WHERE id=?", (tag_id,))
    return TagRow.from_row(r) if r else None


def get_tag_by_name(name: str) -> TagRow | None:
    from src.storage import db

    key = name_key(name)
    if not key:
        return None
    r = db.query_one("SELECT * FROM tags WHERE name_key=?", (key,))
    return TagRow.from_row(r) if r else None


def create_tag(name: str, color: str = "") -> TagRow:
    """新建标签。**同名（归一后）直接复用已有标签** —— 界面上「新建」敲了一个已存在的名字，
    用户的意图是「用这个标签」，不是「再造一个重名的」。返回的就是那个已有标签。
    """

    from src.storage import db

    nm = str(name or "").strip()
    if not nm:
        raise ValueError("标签名不能为空")
    key = name_key(nm)
    existing = get_tag_by_name(nm)
    if existing is not None:
        return existing
    tid = new_id()
    ts = now_sec()
    db.execute(
        "INSERT INTO tags(id,name,name_key,color,created_at,updated_at) VALUES(?,?,?,?,?,?)",
        (tid, nm, key, str(color or ""), ts, ts),
    )
    row = get_tag(tid)
    assert row is not None
    return row


def update_tag(tag_id: str, *, name: str | None = None, color: str | None = None) -> TagRow | None:
    """改名 / 改色。改名撞到别的标签（归一后同名）→ ValueError（由路由转成人话）。"""

    from src.storage import db

    fields: dict[str, Any] = {}
    if name is not None:
        nm = str(name).strip()
        if not nm:
            raise ValueError("标签名不能为空")
        dup = get_tag_by_name(nm)
        if dup is not None and dup.id != tag_id:
            raise ValueError(f"已经有「{dup.name}」这个标签了")
        fields["name"] = nm
        fields["name_key"] = name_key(nm)
    if color is not None:
        fields["color"] = str(color)
    if fields:
        fields["updated_at"] = now_sec()
        cols = ", ".join(f"{k}=?" for k in fields)
        db.execute(f"UPDATE tags SET {cols} WHERE id=?", (*fields.values(), tag_id))
    return get_tag(tag_id)


def delete_tag(tag_id: str) -> int:
    """删标签 + 全部关联（speaker_tags 有 CASCADE，这里显式删一次是为了拿到条数回报）。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute("DELETE FROM speaker_tags WHERE tag_id=?", (tag_id,))
        n = cur.rowcount or 0
        c.execute("DELETE FROM tags WHERE id=?", (tag_id,))
    return n


def tags_of_speaker(sid: str) -> list[TagRow]:
    from src.storage import db

    rows = db.query(
        """SELECT t.* FROM tags t JOIN speaker_tags st ON st.tag_id=t.id
           WHERE st.speaker_id=? ORDER BY t.name""",
        (sid,),
    )
    return [TagRow.from_row(r) for r in rows]


def tags_map(speaker_ids: list[str]) -> dict[str, list[TagRow]]:
    """批量取标签（列表页用）。一次查询代替 N+1 —— 库大时列表接口是热点。"""

    from src.storage import db

    out: dict[str, list[TagRow]] = {sid: [] for sid in speaker_ids}
    if not speaker_ids:
        return out
    marks = ",".join("?" * len(speaker_ids))
    rows = db.query(
        f"""SELECT st.speaker_id AS sid, t.* FROM speaker_tags st
            JOIN tags t ON t.id=st.tag_id
            WHERE st.speaker_id IN ({marks}) ORDER BY t.name""",
        tuple(speaker_ids),
    )
    for r in rows:
        sid = str(r["sid"])
        out.setdefault(sid, []).append(TagRow.from_row(r))
    return out


def set_speaker_tags(sid: str, tag_ids: list[str]) -> None:
    """整组覆盖某人标签（前端提交的是「最终选中集合」，不是差量）。幂等。"""

    from src.storage import db

    wanted = [str(t) for t in tag_ids]
    with db.transaction() as c:
        c.execute("DELETE FROM speaker_tags WHERE speaker_id=?", (sid,))
        # 与工程标签同口径：只挂库里真有的 tag_id。传一个已被删掉的标签会
        # 撞 ON DELETE CASCADE 外键 → 500「服务内部错误」，而「多标签页中
        # 有一个过期清单」是正常操作路径，不该整组失败。非字符串数组已在路由层拦下。
        wanted = _existing_tag_ids(c, wanted)
        ts = now_sec()
        for tid in wanted:
            c.execute(
                "INSERT OR IGNORE INTO speaker_tags(speaker_id,tag_id,created_at) VALUES(?,?,?)",
                (sid, tid, ts),
            )


def _existing_tag_ids(c: Any, wanted: list[str]) -> list[str]:
    """过滤掉库里面已不存在的 tag_id（顺带去重，保持用户给的顺序）。"""

    if not wanted:
        return []
    uniq: list[str] = []
    seen: set[str] = set()
    for tid in wanted:
        if tid not in seen:
            seen.add(tid)
            uniq.append(tid)
    # 占位符个数由参数个数决定（全是 "?"），没有用户输入拼进 SQL 的机会
    sql = "SELECT id FROM tags WHERE id IN (" + ",".join("?" * len(uniq)) + ")"
    rows = c.execute(sql, uniq)
    alive = {str(r["id"]) for r in rows}
    return [tid for tid in uniq if tid in alive]


def speaker_ids_with_tag(tag_id: str, *, include_archived: bool = False) -> list[str]:
    from src.storage import db

    sql = """SELECT st.speaker_id AS sid FROM speaker_tags st
             JOIN speakers s ON s.id=st.speaker_id WHERE st.tag_id=?"""
    if not include_archived:
        sql += " AND s.archived=0"
    return [str(r["sid"]) for r in db.query(sql, (tag_id,))]


# ---------------- S10 自动配色（T-221）----------------
# 取色算法本身在 src/util/color.py（纯函数、可单测），这里只做数据层面的两件事：
# 「从库里取出已经用掉的色」与「把整库重排一次」。


def colors_in_use(*, include_archived: bool = False) -> list[str]:
    """库里已经用掉的颜色（供 suggest_color 算「离谁最远」）。

    默认只算活跃档案：归档的人不会再出现在工程页的说话人卡片上，
    把他们的颜色也算成「已占用」只会白白压缩新人的选色空间。
    """

    from src.storage import db

    sql = "SELECT color FROM speakers WHERE color IS NOT NULL AND color<>''"
    if not include_archived:
        sql += " AND archived=0"
    return [str(r["color"]) for r in db.query(sql)]


def recolor_speakers(*, include_archived: bool = False) -> dict[str, int]:
    """整库重排配色：按建档顺序重新分配一组尽量互不相撞的颜色。

    按 created_at 而不是 updated_at 排序：用户对「张总是蓝色」是有记忆的，
    重排要尽量少变。按建档顺序时，每个人的新色只与「库里有几个人、他排第几」有关，
    结果稳定可预期；按 updated_at 排会让重排结果随着改名、加样本天天在跳。

    返回 {"changed": 改了几个人, "total": 参与重排的人数}。
    """

    from src.storage import db
    from src.util.color import distinct_colors

    sql = "SELECT id,color FROM speakers"
    if not include_archived:
        sql += " WHERE archived=0"
    sql += " ORDER BY created_at, id"
    rows = db.query(sql)
    palette = distinct_colors(len(rows))
    changed = 0
    with db.transaction() as c:
        ts = now_sec()
        for row, color in zip(rows, palette, strict=True):
            if str(row["color"] or "") == color:
                continue
            c.execute(
                "UPDATE speakers SET color=?, updated_at=? WHERE id=?",
                (color, ts, str(row["id"])),
            )
            changed += 1
    return {"changed": changed, "total": len(rows)}
