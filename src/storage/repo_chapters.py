"""章节数据访问与本地确定性分段（B2）。

章节是可重建派生层：不改变逐字稿、说话人或时间轴。本地算法优先保证可解释与零费用，
用户仍可编辑标题与摘要。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from src.storage import repo_utterances
from src.util.ids import new_id, now_sec

GAP_NEW_CHAPTER_MS = 45_000
MAX_CHAPTER_MS = 6 * 60_000
MIN_CHAPTER_MS = 60_000


@dataclass
class ChapterRow:
    id: str
    project_id: str
    idx: int
    title: str
    summary: str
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
        return cls(
            id=str(r["id"]),
            project_id=str(r["project_id"]),
            idx=int(r["idx"]),
            title=str(r["title"]),
            summary=str(r["summary"] or ""),
            start_seq=int(r["start_seq"]),
            end_seq=int(r["end_seq"]),
            start_ms=int(r["start_ms"]),
            end_ms=int(r["end_ms"]),
            start_utterance_id=(str(r["start_utterance_id"]) if r["start_utterance_id"] else None),
            method=str(r["method"] or "local"),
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


def _clean_text(text: str) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip(" ，。,.!?！？；;：:")
    return value


def _title_of(rows: list[repo_utterances.UttRow]) -> str:
    for row in rows:
        text = _clean_text(row.text)
        if len(text) >= 4 and not re.fullmatch(r"[嗯啊呃哦噢诶唉呀吧呢吗哈]+", text):
            return text[:28] + ("…" if len(text) > 28 else "")
    return "未命名章节"


def _summary_of(rows: list[repo_utterances.UttRow]) -> str:
    cues = ("因此", "所以", "结论", "决定", "需要", "计划", "目标", "问题", "风险", "下一步")
    scored: list[tuple[float, int, str]] = []
    for idx, row in enumerate(rows):
        text = _clean_text(row.text)
        if len(text) < 8:
            continue
        score = min(len(text), 80) / 80
        score += sum(0.9 for cue in cues if cue in text)
        score += 0.45 if re.search(r"\d", text) else 0
        score += 0.25 if 18 <= len(text) <= 90 else 0
        scored.append((score, idx, text))
    picked = sorted(sorted(scored, key=lambda item: item[0], reverse=True)[:2],
                    key=lambda item: item[1])
    if picked:
        return "；".join(item[2][:100] for item in picked)
    if rows:
        return _clean_text(rows[0].text)[:160]
    return ""


def _segments(rows: list[repo_utterances.UttRow]) -> list[list[repo_utterances.UttRow]]:
    segments: list[list[repo_utterances.UttRow]] = []
    current: list[repo_utterances.UttRow] = []
    for row in rows:
        if current:
            gap = int(row.start_ms) - int(current[-1].end_ms)
            elapsed = int(current[-1].end_ms) - int(current[0].start_ms)
            speaker_changed = int(row.speaker_raw) != int(current[-1].speaker_raw)
            should_break = (
                gap >= GAP_NEW_CHAPTER_MS
                or elapsed >= MAX_CHAPTER_MS
                or (speaker_changed and elapsed >= MIN_CHAPTER_MS)
            )
            if should_break:
                segments.append(current)
                current = []
        current.append(row)
    if current:
        segments.append(current)
    return segments


def regenerate(project_id: str) -> list[ChapterRow]:
    """按时间间隔、说话人变化与最大时长确定性切章，覆盖旧章节。"""

    rows = repo_utterances.all_by_project(project_id)
    if not rows:
        return []
    parts = _segments(rows)
    ts = now_sec()
    values: list[tuple[Any, ...]] = []
    for idx, part in enumerate(parts):
        values.append((
            new_id(), project_id, idx, _title_of(part), _summary_of(part),
            int(part[0].seq), int(part[-1].seq), int(part[0].start_ms), int(part[-1].end_ms),
            str(part[0].id), "local-v1", ts, ts,
        ))
    from src.storage import db

    with db.transaction() as c:
        c.execute("DELETE FROM project_chapters WHERE project_id=?", (project_id,))
        c.executemany(
            """INSERT INTO project_chapters(
                   id,project_id,idx,title,summary,start_seq,end_seq,start_ms,end_ms,
                   start_utterance_id,method,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            values,
        )
    return list_chapters(project_id)


def update_chapter(chapter_id: str, *, title: str | None, summary: str | None) -> ChapterRow | None:
    from src.storage import db

    fields: dict[str, Any] = {}
    if title is not None:
        fields["title"] = title.strip()[:120] or "未命名章节"
    if summary is not None:
        fields["summary"] = summary.strip()[:2000]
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
