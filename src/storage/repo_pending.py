"""用户对“待生成”候选的显式取消记录。

这里只保存候选键与当时的指纹，不删除纪要、画像、任务或调用记录。候选内容发生变化
（新工程、新增确认语料、状态变化）后指纹会变化，待生成接口便会重新显示该任务。
"""

from __future__ import annotations

from src.storage import db
from src.util.ids import now_sec


def dismissed_fingerprints() -> dict[str, str]:
    """候选键 → 用户取消时的指纹。"""

    rows = db.query(
        "SELECT candidate_key, fingerprint FROM pending_generation_dismissals"
    )
    return {str(row["candidate_key"]): str(row["fingerprint"]) for row in rows}


def dismiss(items: list[tuple[str, str]]) -> int:
    """保存一批取消记录；同一候选再次取消时覆盖为新指纹。"""

    if not items:
        return 0
    ts = now_sec()
    with db.transaction() as con:
        con.executemany(
            """INSERT INTO pending_generation_dismissals(
                   candidate_key, fingerprint, created_at, updated_at
               ) VALUES(?,?,?,?)
               ON CONFLICT(candidate_key) DO UPDATE SET
                   fingerprint=excluded.fingerprint,
                   updated_at=excluded.updated_at""",
            [(key, fingerprint, ts, ts) for key, fingerprint in items],
        )
    return len(items)
