"""轻量实体索引与带证据的检索（B3/B4）。

只做确定性抽取与 SQLite 关系聚合，不引入图数据库或额外服务。知识图谱是
「实体 ↔ 出现句子」的可解释二部关系，LLM 在 B3 只负责归纳，不负责发现证据。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from src.storage import repo_chapters, repo_project_tags, repo_speakers, repo_utterances
from src.storage.repo_speakers import name_key
from src.util.ids import new_id, now_sec

ENTITY_KINDS = ("person", "organization", "date", "number", "topic")


@dataclass
class EntityRow:
    id: str
    kind: str
    name: str
    mention_count: int
    project_count: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> EntityRow:
        return cls(
            id=str(r["id"]),
            kind=str(r["kind"]),
            name=str(r["name"]),
            mention_count=int(r["mention_count"] or 0),
            project_count=int(r["project_count"] or 0),
        )


_ORG_RE = re.compile(
    r"[\u4e00-\u9fffA-Za-z0-9]{2,24}(?:公司|集团|部门|中心|委员会|大学|医院|银行|研究院|事业部|工作室)"
)
_DATE_RE = re.compile(
    r"\d{4}[-/年]\d{1,2}(?:[-/月]\d{1,2}日?)?|"
    r"\d{1,2}[-/月]\d{1,2}日?|"
    r"(?:今天|明天|后天|本周|下周|本月|下月|今年|明年|一季度|二季度|三季度|四季度)"
)
_NUMBER_RE = re.compile(
    r"\d+(?:\.\d+)?%|"
    r"\d+(?:\.\d+)?(?:万|亿|元|万元|亿元|小时|分钟|天|人|个|台|套|项)|"
    r"[零一二两三四五六七八九十百千万亿]+(?:万元|亿元|元|万|亿|人|个|台|套|项|天)"
)


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip(" ，。,.!?！？；;：:")


def _upsert_entity(c: sqlite3.Connection, kind: str, name: str, ts: int) -> str:
    clean = _clean(name)
    key = name_key(clean)
    c.execute(
        "INSERT OR IGNORE INTO entities(id,kind,name,name_key,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?)",
        (new_id(), kind, clean, key, ts, ts),
    )
    row = c.execute(
        "SELECT id FROM entities WHERE kind=? AND name_key=?", (kind, key)
    ).fetchone()
    assert row is not None
    return str(row[0])


def _extract_for_text(
    text: str,
    *,
    speaker_name: str | None,
    glossary: list[str],
    topics: list[str],
) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    if speaker_name:
        out.add(("person", speaker_name))
    for match in _ORG_RE.findall(text):
        out.add(("organization", match))
    for match in _DATE_RE.findall(text):
        out.add(("date", match))
    for match in _NUMBER_RE.findall(text):
        # 日期里的数字不重复算「指标数字」
        if not _DATE_RE.fullmatch(match):
            out.add(("number", match))
    for term in [*glossary, *topics]:
        clean = _clean(term)
        if clean and clean in text:
            out.add(("topic", clean))
    return out


def rebuild_project(project_id: str) -> dict[str, Any]:
    """确定性重建一个工程的实体与逐句关联，覆盖该工程旧索引。"""

    from src.storage import db, repo_glossary

    rows = repo_utterances.all_by_project(project_id)
    if not rows:
        return {"entities": 0, "mentions": 0}
    speakers = {s.id: s.name for s in repo_speakers.list_speakers(include_archived=True)}
    glossary = repo_glossary.list_terms()
    topics = [t.name for t in repo_project_tags.tags_of_project(project_id)]
    topics += [ch.title for ch in repo_chapters.list_chapters(project_id)]
    ts = now_sec()
    mention_count = 0
    entity_ids: set[str] = set()
    with db.transaction() as c:
        c.execute("DELETE FROM utterance_entities WHERE project_id=?", (project_id,))
        for row in rows:
            found = _extract_for_text(
                row.text,
                speaker_name=speakers.get(row.speaker_id or ""),
                glossary=glossary,
                topics=topics,
            )
            for kind, name in found:
                eid = _upsert_entity(c, kind, name, ts)
                entity_ids.add(eid)
                cur = c.execute(
                    """INSERT OR IGNORE INTO utterance_entities(
                           utterance_id,entity_id,project_id,start_ms,created_at)
                       VALUES(?,?,?,?,?)""",
                    (row.id, eid, project_id, row.start_ms, ts),
                )
                mention_count += 1 if cur.rowcount else 0
        # 只清理已经没有证据的词条；其他工程仍在用的实体保留。
        c.execute(
            "DELETE FROM entities WHERE id NOT IN "
            "(SELECT DISTINCT entity_id FROM utterance_entities)"
        )
    return {"entities": len(entity_ids), "mentions": mention_count}


def list_entities(
    *, project_id: str | None = None, q: str = "", limit: int = 100
) -> list[EntityRow]:
    from src.storage import db

    where: list[str] = []
    params: list[Any] = []
    # 「全部工程」也必须连上 mention 表：COUNT 用的是 ue.utterance_id。
    # 旧实现只在指定 project_id 时才 JOIN，导致知识库首次打开必然报
    # `no such column: ue.utterance_id`。
    join = " LEFT JOIN utterance_entities ue ON ue.entity_id=e.id"
    if project_id:
        join += " AND ue.project_id=?"
        params.append(project_id)
    if q.strip():
        where.append("e.name LIKE ?")
        params.append(f"%{q.strip()}%")
    sql = (
        "SELECT e.id,e.kind,e.name,COUNT(DISTINCT ue.utterance_id) AS mention_count,"
        "COUNT(DISTINCT ue.project_id) AS project_count "
        "FROM entities e" + join
    )
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += (
        " GROUP BY e.id HAVING COUNT(DISTINCT ue.utterance_id)>0"
        " ORDER BY mention_count DESC, e.name LIMIT ?"
    )
    params.append(max(1, min(limit, 300)))
    return [EntityRow.from_row(r) for r in db.query(sql, tuple(params))]


def mentions(entity_id: str, *, project_id: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
    from src.storage import db

    sql = """SELECT ue.utterance_id, ue.project_id, p.name AS project_name,
                    u.seq, u.text, u.start_ms, u.end_ms
               FROM utterance_entities ue
               JOIN utterances u ON u.id=ue.utterance_id
               JOIN projects p ON p.id=ue.project_id
              WHERE ue.entity_id=?"""
    params: list[Any] = [entity_id]
    if project_id:
        sql += " AND ue.project_id=?"
        params.append(project_id)
    sql += " ORDER BY p.created_at DESC, u.seq LIMIT ?"
    params.append(max(1, min(limit, 50)))
    return [dict(r) for r in db.query(sql, tuple(params))]


def cooccurrences(
    *, project_id: str | None = None, entity_id: str | None = None, limit: int = 12
) -> list[dict[str, Any]]:
    from src.storage import db

    where: list[str] = ["a.entity_id<b.entity_id"]
    params: list[Any] = []
    if project_id:
        where.append("a.project_id=?")
        params.append(project_id)
    if entity_id:
        where.append("(a.entity_id=? OR b.entity_id=?)")
        params.extend([entity_id, entity_id])
    sql = f"""SELECT ea.name AS a_name, ea.kind AS a_kind,
                     eb.name AS b_name, eb.kind AS b_kind,
                     COUNT(*) AS count
                FROM utterance_entities a
                JOIN utterance_entities b
                  ON a.utterance_id=b.utterance_id AND a.entity_id<b.entity_id
                JOIN entities ea ON ea.id=a.entity_id
                JOIN entities eb ON eb.id=b.entity_id
               WHERE {' AND '.join(where)}
               GROUP BY a.entity_id,b.entity_id
               ORDER BY count DESC, ea.name, eb.name
               LIMIT ?"""
    params.append(max(1, min(limit, 50)))
    return [dict(r) for r in db.query(sql, tuple(params))]


_QUESTION_STOP = {
    "请问", "请", "总结", "概括", "说说", "一下", "什么", "为什么", "怎么", "如何",
    "哪些", "哪个", "哪里", "是否", "有没有", "多少", "谁", "关于", "相关", "我们",
}


def question_terms(question: str) -> list[str]:
    """把自然语言问题变成证据检索词；保留 2–4 字中文片段和英文词。"""

    text = re.sub(r"\s+", " ", question.strip())
    for word in sorted(_QUESTION_STOP, key=len, reverse=True):
        text = text.replace(word, " ")
    out: list[str] = []
    seen: set[str] = set()
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9][A-Za-z0-9_.-]{1,}", text):
        candidates: list[str] = []
        if re.fullmatch(r"[\u4e00-\u9fff]+", chunk):
            candidates.extend(chunk[i:i + 4] for i in range(max(0, len(chunk) - 3)))
            if len(chunk) <= 4:
                candidates.insert(0, chunk)
        else:
            candidates.append(chunk)
        for term in candidates:
            if len(term) < 2 or term in seen:
                continue
            seen.add(term)
            out.append(term)
            if len(out) >= 12:
                return out
    return out


def evidence_for_question(
    question: str, *, project_ids: list[str] | None = None, limit: int = 12
) -> list[dict[str, Any]]:
    """先检索再回答：返回带工程、句子与时间戳的候选证据。"""

    from src.storage import db

    terms = question_terms(question)
    if not terms:
        return []
    if project_ids:
        pids = project_ids
    else:
        pids = [
            str(r["id"])
            for r in db.query(
                "SELECT id FROM projects WHERE status<>'archived' ORDER BY created_at DESC LIMIT 50"
            )
        ]
    scored: dict[str, dict[str, Any]] = {}
    for pid in pids:
        for term in terms:
            for r in repo_utterances.search_text(term, limit=30, project_id=pid):
                uid = str(r["id"])
                row = scored.setdefault(uid, {
                    "utterance_id": uid,
                    "project_id": str(r["project_id"]),
                    "project_name": str(r["project_name"]),
                    "seq": int(r["seq"]),
                    "text": str(r["text"]),
                    "start_ms": int(r["start_ms"]),
                    "end_ms": int(r["end_ms"]),
                    "speaker_id": r["speaker_id"],
                    "speaker_raw": int(r["speaker_raw"] or 0),
                    "score": 0.0,
                })
                row["score"] += 1.0 + min(len(term), 6) / 6
    speaker_names = {s.id: s.name for s in repo_speakers.list_speakers(include_archived=True)}
    out = sorted(scored.values(), key=lambda x: (x["score"], x["start_ms"]), reverse=True)[:limit]
    for idx, item in enumerate(out, 1):
        item["evidence_id"] = f"E{idx}"
        item["speaker"] = (
            speaker_names.get(str(item["speaker_id"] or ""))
            or f"说话人{item['speaker_raw']}"
        )
        item["score"] = round(float(item["score"]), 2)
    return out
