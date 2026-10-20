"""工程标签的数据访问（S11 T-232，H10：SQL 只在这里）。

与声纹标签（repo_speakers 的 tags/speaker_tags）**刻意分成两张表**，原因写在
schema.sql 的注释里：语义域不同（人 vs 事），计数口径不同（人数 vs 工程数）。
但「什么叫同一个标签名」仍是同一把尺子 —— name_key 直接复用 repo_speakers.name_key
（NFKC + 去空白 + 小写），否则会出现「客户」「客户 」两个看着一样的标签并排。

命名约定：本模块里的 tag_id 一律指 project_tags.id。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.storage.repo_speakers import name_key
from src.util.color import suggest_color
from src.util.ids import new_id, now_sec

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    pass


@dataclass
class ProjectTagRow:
    id: str
    name: str
    name_key: str
    color: str
    created_at: int
    updated_at: int
    count: int = 0

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> ProjectTagRow:
        keys = set(r.keys())
        return cls(
            id=str(r["id"]),
            name=str(r["name"]),
            name_key=str(r["name_key"]),
            color=str(r["color"] or ""),
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
            count=int(r["count"]) if "count" in keys else 0,
        )


def list_tags(*, with_counts: bool = True) -> list[ProjectTagRow]:
    """全部工程标签（按名称排序）。count = 仍然存在的工程数。"""

    from src.storage import db

    if not with_counts:
        return [ProjectTagRow.from_row(r) for r in db.query("SELECT * FROM project_tags ORDER BY name")]
    rows = db.query(
        """SELECT t.*, (
               SELECT COUNT(*) FROM project_tag_links l
               JOIN projects p ON p.id=l.project_id
               WHERE l.tag_id=t.id) AS count
           FROM project_tags t ORDER BY t.name"""
    )
    return [ProjectTagRow.from_row(r) for r in rows]


def get_tag(tag_id: str) -> ProjectTagRow | None:
    from src.storage import db

    r = db.query_one("SELECT * FROM project_tags WHERE id=?", (tag_id,))
    return ProjectTagRow.from_row(r) if r else None


def colors_in_use() -> list[str]:
    """工程标签里已经用掉的颜色（供 suggest_color 算「离谁最远」）。

    与 repo_speakers.colors_in_use 同形：只算真实有色的那些，空串（历史上的
    无颜色标签）不参与竞争 —— 否则每个空色标签都算一个假的「已占用」位置，
    会把新标签的颜色往旁边挤。
    """

    from src.storage import db

    rows = db.query(
        "SELECT color FROM project_tags WHERE color IS NOT NULL AND color<>'' ORDER BY created_at, id"
    )
    return [str(r["color"]) for r in rows]


def backfill_colors() -> int:
    """给历史上「没颜色」的标签补色，返回补了几条。**幂等**：已经有色的绝不动。

    为什么要有这一步：自动配色是这次才加的能力，在此之前建的标签 color 全是空串
    （用户库里就是「AIOS」「SMA」两条灰的）。只让**新**标签有颜色，老标签会永远灰着，
    界面上就会同时出现「有色」和「无色」两种标签，看起来像是有的坏了。

    为什么不做成 SQL 迁移：选色要跑 CIE76 色差（Python 函数），SQLite 里写不出来；
    而且按「已有序」逐条补色与用户此刻看到的结果一致，用 SQL 只能硬编一批色值。
    放在 init_db 之后调用，一次几十微秒（标签是十几个的数量级）。
    """

    from src.storage import db

    blanks = [
        str(r["id"])
        for r in db.query(
            "SELECT id FROM project_tags WHERE color IS NULL OR color='' ORDER BY created_at, id"
        )
    ]
    if not blanks:
        return 0
    used = colors_in_use()
    with db.transaction() as c:
        for tid in blanks:
            pick = suggest_color(used)
            used.append(pick)
            c.execute(
                "UPDATE project_tags SET color=?, updated_at=? WHERE id=?",
                (pick, now_sec(), tid),
            )
    return len(blanks)


def get_tag_by_name(name: str) -> ProjectTagRow | None:
    from src.storage import db

    key = name_key(name)
    if not key:
        return None
    r = db.query_one("SELECT * FROM project_tags WHERE name_key=?", (key,))
    return ProjectTagRow.from_row(r) if r else None


def create_tag(name: str, color: str = "") -> ProjectTagRow:
    """新建标签。同名（归一后）直接复用已有标签 —— 与声纹标签同一口径。

    color 留空时**自动配色**（与建声纹同一个引擎：挑「离库里已有色最远」的那个）。

    为什么自动配色放在这一层而不是路由层：标签有三个入口（标签管理弹窗新建、
    贴标签时现场新建、导入 .vsproj 时补建），把选色塞进某个路由，另外两条路就会
    落下空色标签 —— 而空色标签在列表上是一颗灰扑扑的小 pill，用户实际看到的
    是「这个标签没有颜色」。收在这一个入口，三条路都自动有颜色。
    """

    from src.storage import db

    nm = str(name or "").strip()
    if not nm:
        raise ValueError("标签名不能为空")
    existing = get_tag_by_name(nm)
    if existing is not None:
        return existing
    tid = new_id()
    ts = now_sec()
    db.execute(
        "INSERT INTO project_tags(id,name,name_key,color,created_at,updated_at) VALUES(?,?,?,?,?,?)",
        (tid, nm, name_key(nm), str(color or "") or suggest_color(colors_in_use()), ts, ts),
    )
    row = get_tag(tid)
    assert row is not None
    return row


def update_tag(
    tag_id: str, *, name: str | None = None, color: str | None = None
) -> ProjectTagRow | None:
    """改名 / 改色。改名撞到别的标签（归一后同名）→ ValueError（路由转人话）。"""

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
        db.execute(f"UPDATE project_tags SET {cols} WHERE id=?", (*fields.values(), tag_id))
    return get_tag(tag_id)


def delete_tag(tag_id: str) -> int:
    """删标签 + 全部关联，返回被解除关联的工程数。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute("DELETE FROM project_tag_links WHERE tag_id=?", (tag_id,))
        n = cur.rowcount or 0
        c.execute("DELETE FROM project_tags WHERE id=?", (tag_id,))
    return n


def tags_of_project(pid: str) -> list[ProjectTagRow]:
    from src.storage import db

    rows = db.query(
        """SELECT t.* FROM project_tags t JOIN project_tag_links l ON l.tag_id=t.id
           WHERE l.project_id=? ORDER BY t.name""",
        (pid,),
    )
    return [ProjectTagRow.from_row(r) for r in rows]


def tags_map(project_ids: list[str]) -> dict[str, list[ProjectTagRow]]:
    """批量取标签（列表页用）。一次查询代替 N+1。"""

    from src.storage import db

    out: dict[str, list[ProjectTagRow]] = {pid: [] for pid in project_ids}
    if not project_ids:
        return out
    marks = ",".join("?" * len(project_ids))
    rows = db.query(
        f"""SELECT l.project_id AS pid, t.* FROM project_tag_links l
            JOIN project_tags t ON t.id=l.tag_id
            WHERE l.project_id IN ({marks}) ORDER BY t.name""",
        tuple(project_ids),
    )
    for r in rows:
        out.setdefault(str(r["pid"]), []).append(ProjectTagRow.from_row(r))
    return out


def set_project_tags(pid: str, tag_ids: list[str]) -> None:
    """整组覆盖某工程的标签（前端提交「最终选中集合」，不是差量）。幂等。"""

    from src.storage import db

    wanted = [str(t) for t in tag_ids]
    with db.transaction() as c:
        c.execute("DELETE FROM project_tag_links WHERE project_id=?", (pid,))
        # 只挂库里面真有的标签：关联表两侧都是 ON DELETE CASCADE 的外键，
        # 传一个已不存在的 tag_id（别处刚把它删了、旧页面拿着过期清单提交）会
        # 撞 FOREIGN KEY constraint failed → 冒成 500「服务内部错误」。
        # 这里按「最终选中集合」的本意做收敛：不存在的项直接忽略，不阻断其余标签落库。
        wanted = _existing_tag_ids(c, wanted)
        ts = now_sec()
        for tid in wanted:
            c.execute(
                "INSERT OR IGNORE INTO project_tag_links(project_id,tag_id,created_at) VALUES(?,?,?)",
                (pid, tid, ts),
            )


def _existing_tag_ids(c: Any, wanted: list[str]) -> list[str]:
    """过滤掉库里面已不存在的 tag_id（顺带去重，保持用户给的顺序）。

    为什么不在路由层拦成 400：用户提交的是「最终选中集合」，其中混进一个
    *已经被删掉* 的标签（多标签页都开着、在别处删了它）是最正常的操作路径，
    把它变成一次报错让整组标签都存不进去，比忽略它更糟。真正非法的输入
    （不是字符串数组）在路由层已经拦下了。
    """

    if not wanted:
        return []
    uniq: list[str] = []
    seen: set[str] = set()
    for tid in wanted:
        if tid not in seen:
            seen.add(tid)
            uniq.append(tid)
    # 占位符个数由参数个数决定（全是 "?"），没有用户输入拼进 SQL 的机会
    sql = "SELECT id FROM project_tags WHERE id IN (" + ",".join("?" * len(uniq)) + ")"
    rows = c.execute(sql, uniq)
    alive = {str(r["id"]) for r in rows}
    return [tid for tid in uniq if tid in alive]


def project_ids_with_tag(tag_id: str) -> list[str]:
    from src.storage import db

    return [
        str(r["pid"])
        for r in db.query(
            "SELECT project_id AS pid FROM project_tag_links WHERE tag_id=?", (tag_id,)
        )
    ]

