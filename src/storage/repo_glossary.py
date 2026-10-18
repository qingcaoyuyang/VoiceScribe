"""全局术语表数据访问（v0.16.0，H10：SQL 只在这里）。

术语表 = 火山 ASR 的热词。用户在《01》§11.5 的原始设想里它是「本工程术语」
（projects.hotwords_json），但实际用法是**跨工程同一批词**：人名、公司内部黑话、
产品代号在每个工程里都一模一样。按工程各存一份的代价有两个：
  1) 每开一个工程要重填一遍（用户明确提过「术语表应该是共用的」）；
  2) 「为什么这个工程认得『颖总』、那个认不出」变成无法解释的玄学 —— 因为
     同一个词存在两处，转写时只读其中一处（stage_transcribe._build_hotwords）。

所以本模块维护**全系统唯一一份**术语表；工程页与设置页读写的是同一张表。
表结构见 schema.sql；本模块只此一处写 SQL。
"""

from __future__ import annotations

import unicodedata

from src.util.ids import new_id, now_sec

MAX_TERMS = 200


def term_key(term: str) -> str:
    """术语同名归一：NFKC（全角→半角）→ 去全部空白 → 小写。

    与 repo_speakers.name_key 同一把尺子（唯一差别是这里内部空白也全部删掉：
    「四定 表」与「四定表」是一个词，用户眼里没有区别，存两条只会在筛选和导出里
    变成噪音）。
    """

    s = unicodedata.normalize("NFKC", str(term or ""))
    return "".join(s.split()).lower()


def list_terms() -> list[str]:
    """全部术语，按「用户排的下发顺序」返回（seq 升序 → 越靠前越优先喂给 ASR）。"""

    from src.storage import db

    rows = db.query("SELECT term FROM glossary ORDER BY seq ASC, updated_at ASC")
    return [str(r["term"]) for r in rows]


def count() -> int:
    from src.storage import db

    return int(db.scalar("SELECT COUNT(*) FROM glossary", (), 0))


def replace_all(terms: list[str]) -> list[str]:
    """整组覆盖（与工程标签同一语义：提交的是最终集合，不是差量）。

    ★ 刻意**不删旧行、不重排 id**，而是「更新已有 + 插入新增 + 删除未提交」：
    这样词条的创建时间、id 都稳定，界面排序不会在每次保存后来回跳。
    返回落库后的术语表（与 list_terms() 同序）。
    """

    from src.storage import db

    wanted: list[str] = []
    seen: set[str] = set()
    for raw in terms or []:
        key = term_key(raw)
        if not key or key in seen:
            continue
        seen.add(key)
        wanted.append(str(raw).strip())

    now = now_sec()
    existing = {
        str(r["name_key"]): str(r["id"]) for r in db.query("SELECT id,name_key FROM glossary")
    }
    with db.transaction() as con:
        for seq, term in enumerate(wanted):
            key = term_key(term)
            sid = existing.pop(key, None)
            if sid is None:
                con.execute(
                    "INSERT INTO glossary(id,term,name_key,seq,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (new_id(), term, key, seq, now, now),
                )
            else:
                con.execute(
                    "UPDATE glossary SET term=?,seq=?,updated_at=? WHERE id=?",
                    (term, seq, now, sid),
                )
        for orphan_id in existing.values():  # 用户从文本框里删掉的词，这里才真正离开
            con.execute("DELETE FROM glossary WHERE id=?", (orphan_id,))
    return list_terms()


def add_terms(terms: list[str]) -> list[str]:
    """追加若干词（新增的排到末尾，已有的原地不动）。用于 .vsproj 导入时的顺带补充。"""

    current = list_terms()
    keys = {term_key(t) for t in current}
    merged = list(current)
    for raw in terms or []:
        key = term_key(raw)
        if not key or key in keys:
            continue
        keys.add(key)
        merged.append(str(raw).strip())
    if merged == current:
        return current
    return replace_all(merged)
