"""轻量实体索引与带证据的检索（B3/B4）。

只做确定性抽取与 SQLite 关系聚合，不引入图数据库或额外服务。知识图谱是
「实体 ↔ 出现句子」的可解释二部关系，LLM 在 B3 只负责归纳，不负责发现证据。
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import combinations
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
    attached_topics: list[str] | None = None,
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
    for term in attached_topics or []:
        clean = _clean(term)
        if clean:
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
    chapters = repo_chapters.list_chapters(project_id)
    topic_by_utterance: dict[str, set[str]] = {row.id: set() for row in rows}
    # 章节标题概括的是一段语义，而不是某一句的原文。把标题挂到该章节内的所有句子，
    # 图谱才能形成「人 ↔ 议题 ↔ 证据」关系，而不是只等标题恰好被说出口。
    for chapter in chapters:
        for row in rows:
            if chapter.start_seq <= row.seq <= chapter.end_seq:
                topic_by_utterance[row.id].add(chapter.title)
    ts = now_sec()
    mention_count = 0
    entity_ids: set[str] = set()
    with db.transaction() as c:
        c.execute("DELETE FROM utterance_entities WHERE project_id=?", (project_id,))
        for row in rows:
            speaker_name = speakers.get(row.speaker_id or "")
            if not speaker_name:
                speaker_name = f"说话人{row.speaker_raw or 1}"
            found = _extract_for_text(
                row.text,
                speaker_name=speaker_name,
                glossary=glossary,
                topics=topics,
                attached_topics=sorted(topic_by_utterance[row.id]),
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


_RELATION_RULES: dict[tuple[str, str], tuple[str, str, str]] = {
    ("person", "organization"): ("person_org", "参与组织", "person"),
    ("person", "topic"): ("person_topic", "参与议题", "person"),
    ("organization", "topic"): ("org_topic", "关联议题", "organization"),
    ("date", "topic"): ("topic_date", "发生于", "topic"),
    ("number", "topic"): ("number_topic", "支撑议题", "number"),
    ("date", "person"): ("person_date", "出现于", "person"),
    ("number", "person"): ("person_number", "提及指标", "person"),
    ("organization", "date"): ("org_date", "出现于", "organization"),
    ("organization", "number"): ("org_number", "提及指标", "organization"),
    ("person", "person"): ("person_person", "共同参与", ""),
    ("organization", "organization"): ("org_org", "共同提及", ""),
    ("topic", "topic"): ("topic_topic", "关联议题", ""),
    ("date", "number"): ("date_number", "同日指标", ""),
}


def _relation_spec(
    a: EntityRow, b: EntityRow, *, scope: str
) -> tuple[str, str, str, str, bool]:
    """返回 (source, target, relation_type, label, directed)。"""

    if scope == "same_chapter":
        source, target = sorted((a.id, b.id))
        return source, target, "same_chapter", "同章关联", False
    kinds = (a.kind, b.kind) if a.kind <= b.kind else (b.kind, a.kind)
    rule = _RELATION_RULES.get(kinds)
    if rule is None:
        source, target = sorted((a.id, b.id))
        return source, target, "co_mention", "同句提及", False
    relation_type, label, preferred_kind = rule
    if preferred_kind == a.kind:
        source, target = a.id, b.id
    elif preferred_kind == b.kind:
        source, target = b.id, a.id
    else:
        source, target = sorted((a.id, b.id))
    directed = source != target and preferred_kind != ""
    return source, target, relation_type, label, directed


def relation_graph(
    *,
    project_id: str | None = None,
    q: str = "",
    node_limit: int = 60,
    edge_limit: int = 160,
) -> dict[str, Any]:
    """构造可解释的实体关系图。

    图不是另存一份“看似智能”的邻接表，而是从 `utterance_entities` 的证据事实实时
    推导两类边：

    1. `same_sentence`：两个实体在同一句原话里出现，证据最强；
    2. `same_chapter`：两个实体落在同一章节，表示议题层面的弱关联。

    这样 UI 上每一条连线都能回到原句或章节，用户不会看到一个无法解释的黑盒图谱。
    """

    from src.storage import db

    entity_limit = max(8, min(node_limit, 120))
    entities = list_entities(project_id=project_id, q=q, limit=entity_limit)
    if not entities:
        return {
            "nodes": [], "edges": [], "stats": {
                "entities": 0, "relations": 0, "projects": 0, "sentences": 0,
            },
        }
    selected = {row.id: row for row in entities}
    placeholders = ",".join("?" for _ in selected)
    params: list[Any] = list(selected)
    scope = ""
    if project_id:
        scope = " AND ue.project_id=?"
        params.append(project_id)
    mention_rows = db.query(
        f"""SELECT ue.entity_id, ue.utterance_id, ue.project_id, ue.start_ms,
                   u.seq, u.text, u.speaker_id, u.speaker_raw,
                   p.name AS project_name
              FROM utterance_entities ue
              JOIN utterances u ON u.id=ue.utterance_id
              JOIN projects p ON p.id=ue.project_id
             WHERE ue.entity_id IN ({placeholders}){scope}
             ORDER BY p.created_at DESC, u.seq""",
        tuple(params),
    )
    if not mention_rows:
        return {
            "nodes": [], "edges": [], "stats": {
                "entities": 0, "relations": 0, "projects": 0, "sentences": 0,
            },
        }

    project_ids = sorted({str(row["project_id"]) for row in mention_rows})
    chapter_rows = db.query(
        f"""SELECT id, project_id, idx, title, start_seq, end_seq, start_ms, end_ms
              FROM project_chapters
             WHERE project_id IN ({",".join("?" for _ in project_ids)})
             ORDER BY project_id, idx""",
        tuple(project_ids),
    )
    chapters_by_project: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in chapter_rows:
        chapters_by_project[str(row["project_id"])].append(row)

    def chapter_at(pid: str, seq: int) -> sqlite3.Row | None:
        for chapter in chapters_by_project.get(pid, []):
            if int(chapter["start_seq"]) <= seq <= int(chapter["end_seq"]):
                return chapter
        return None

    speaker_names = {
        speaker.id: speaker.name
        for speaker in repo_speakers.list_speakers(include_archived=True)
    }
    utterance_entities: dict[str, set[str]] = defaultdict(set)
    utterance_meta: dict[str, sqlite3.Row] = {}
    node_projects: dict[str, set[str]] = defaultdict(set)
    node_chapters: dict[str, set[str]] = defaultdict(set)
    for row in mention_rows:
        uid = str(row["utterance_id"])
        eid = str(row["entity_id"])
        utterance_entities[uid].add(eid)
        utterance_meta[uid] = row
        node_projects[eid].add(str(row["project_id"]))
        chapter = chapter_at(str(row["project_id"]), int(row["seq"]))
        if chapter is not None:
            node_chapters[eid].add(str(chapter["id"]))

    sentence_count: Counter[tuple[str, str]] = Counter()
    sentence_projects: dict[tuple[str, str], set[str]] = defaultdict(set)
    sentence_evidence: dict[tuple[str, str], dict[str, Any]] = {}
    chapter_pairs: dict[tuple[str, str], set[str]] = defaultdict(set)
    chapter_evidence: dict[tuple[str, str], dict[str, Any]] = {}
    chapter_entities: dict[str, set[str]] = defaultdict(set)

    for uid, eids in utterance_entities.items():
        if len(eids) < 2:
            continue
        meta = utterance_meta[uid]
        pid = str(meta["project_id"])
        speaker_id = str(meta["speaker_id"] or "")
        speaker = speaker_names.get(speaker_id) or f"说话人{int(meta['speaker_raw'] or 1)}"
        for pair in combinations(sorted(eids), 2):
            sentence_count[pair] += 1
            sentence_projects[pair].add(pid)
            current = sentence_evidence.get(pair)
            if current is None or len(str(meta["text"])) < len(str(current["text"])):
                sentence_evidence[pair] = {
                    "utterance_id": uid,
                    "project_id": pid,
                    "project_name": str(meta["project_name"]),
                    "seq": int(meta["seq"]),
                    "text": str(meta["text"])[:600],
                    "start_ms": int(meta["start_ms"]),
                    "speaker": speaker,
                }
        chapter = chapter_at(pid, int(meta["seq"]))
        if chapter is not None:
            chapter_id = str(chapter["id"])
            chapter_entities[chapter_id].update(eids)
            for pair in combinations(sorted(eids), 2):
                chapter_pairs[pair].add(chapter_id)

    for chapter_id, eids in chapter_entities.items():
        chapter = next(
            row for row in chapter_rows if str(row["id"]) == chapter_id
        )
        for pair in combinations(sorted(eids), 2):
            chapter_pairs[pair].add(chapter_id)
            chapter_evidence.setdefault(pair, {
                "chapter_id": chapter_id,
                "chapter_idx": int(chapter["idx"]),
                "chapter_title": str(chapter["title"]),
                "project_id": str(chapter["project_id"]),
                "start_ms": int(chapter["start_ms"]),
                "end_ms": int(chapter["end_ms"]),
            })

    project_names = {
        str(row["id"]): str(row["name"])
        for row in db.query(
            f"SELECT id,name FROM projects WHERE id IN "
            f"({','.join('?' for _ in project_ids)})",
            tuple(project_ids),
        )
    }
    edges: list[dict[str, Any]] = []
    relation_breakdown: Counter[str] = Counter()
    for pair in sorted(set(sentence_count) | set(chapter_pairs)):
        a_id, b_id = pair
        a_entity = selected.get(a_id)
        b_entity = selected.get(b_id)
        if a_entity is None or b_entity is None:
            continue
        sc = int(sentence_count.get(pair, 0))
        cc = len(chapter_pairs.get(pair, set()))
        strength = sc * 3 + cc
        project_set = set(sentence_projects.get(pair, set()))
        evidence = sentence_evidence.get(pair)
        scope_kind = "same_sentence" if sc else "same_chapter"
        if evidence is None:
            evidence = chapter_evidence.get(pair, {})
            if evidence:
                project_set.add(str(evidence.get("project_id", "")))
        else:
            chapter = chapter_at(
                str(evidence["project_id"]), int(evidence["seq"])
            )
            if chapter is not None:
                evidence = {
                    **evidence,
                    "chapter_id": str(chapter["id"]),
                    "chapter_idx": int(chapter["idx"]),
                    "chapter_title": str(chapter["title"]),
                }
        source, target, relation_type, relation_label, directed = _relation_spec(
            a_entity, b_entity, scope=scope_kind
        )
        confidence = 0.42 if sc == 0 else min(0.95, 0.72 + 0.08 * max(0, sc - 1))
        relation_breakdown[relation_label] += 1
        edges.append({
            "id": f"{a_id}::{b_id}",
            "source": source,
            "target": target,
            "scope": scope_kind,
            "scope_label": "原句证据" if sc else "章节线索",
            "relation_type": relation_type,
            "label": relation_label,
            "directed": directed,
            "confidence": round(confidence, 2),
            "strength": strength,
            "sentence_count": sc,
            "chapter_count": cc,
            "project_ids": sorted(pid for pid in project_set if pid),
            "projects": sorted(project_names.get(pid, pid) for pid in project_set if pid),
            "evidence": evidence,
        })
    edges.sort(
        key=lambda edge: (
            -int(edge["strength"]),
            -int(edge["sentence_count"]),
            edge["id"],
        )
    )
    edges = edges[:max(1, min(edge_limit, 400))]

    degrees: Counter[str] = Counter()
    relation_weights: Counter[str] = Counter()
    for edge in edges:
        degrees[str(edge["source"])] += 1
        degrees[str(edge["target"])] += 1
        relation_weights[str(edge["source"])] += int(edge["strength"])
        relation_weights[str(edge["target"])] += int(edge["strength"])
    max_degree = max(degrees.values(), default=1)
    nodes: list[dict[str, Any]] = []
    for entity in entities:
        nodes.append({
            "id": entity.id,
            "kind": entity.kind,
            "name": entity.name,
            "mention_count": entity.mention_count,
            "project_count": entity.project_count,
            "chapter_count": len(node_chapters.get(entity.id, set())),
            "project_names": sorted(
                project_names.get(pid, pid)
                for pid in node_projects.get(entity.id, set())
            ),
            "degree": int(degrees.get(entity.id, 0)),
            "relation_weight": int(relation_weights.get(entity.id, 0)),
            "centrality": round(
                int(degrees.get(entity.id, 0)) / max_degree, 3
            ),
        })
    nodes.sort(
        key=lambda node: (
            -int(node["degree"]),
            -int(node["mention_count"]),
            str(node["name"]),
        )
    )
    return {
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "entities": len(nodes),
            "relations": len(edges),
            "projects": len(project_ids),
            "sentences": len(utterance_entities),
            "relation_types": relation_breakdown.most_common(8),
        },
    }
