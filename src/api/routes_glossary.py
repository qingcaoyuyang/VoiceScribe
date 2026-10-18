"""全局术语表（热词）读写（v0.16.0）。

术语表从「每工程一份」升级成「全系统一套」（见 src/storage/repo_glossary.py 的头部说明）：
  · 设置页 → 一次性维护全系统的词表；
  · 工程页 → 看着某一场会想到什么词，就地补进去（写的是同一张表）。

清洗规则只此一处：复用 src/voice/hotwords 的 _clean/_valid（与下发时同一套尺子，
单字词 / 超 10 字一律不入库），因此这里不会出现「界面存进去、转写时又被滤掉」的错位。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from src.api.schemas import GlossaryBody, ok
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest
from src.storage import repo_audit, repo_glossary
from src.voice import hotwords

log = get_logger(__name__)

router = APIRouter(tags=["glossary"])

MAX_TERMS = repo_glossary.MAX_TERMS


def clean_terms(raw: Any) -> list[str]:
    """写入前清洗：去重（同名归一）→ 滤掉单字/超长 → 保序。非法**整体拒收**。"""

    if not isinstance(raw, list) or any(not isinstance(x, str) for x in raw):
        raise InvalidRequest("terms 必须是字符串数组")
    if len(raw) > MAX_TERMS:
        raise InvalidRequest(f"术语表最多 {MAX_TERMS} 条，请先精简到 {MAX_TERMS} 条以内")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        term = hotwords._clean(item)
        if not hotwords._valid(term):
            continue  # 单字/超长：与下发时同一套规则，界面存不进去也不该存进去
        key = repo_glossary.term_key(term)
        if key in seen:
            continue
        seen.add(key)
        out.append(term)
    return out


def glossary_payload() -> dict[str, Any]:
    terms = repo_glossary.list_terms()
    return {"items": terms, "count": len(terms), "max": MAX_TERMS}


@router.get("/api/glossary")
async def get_glossary(request: Request) -> dict[str, Any]:
    """全系统术语表（按下发顺序）。工程页与设置页读的是同一份。"""

    return ok(glossary_payload())


@router.put("/api/glossary")
async def put_glossary(request: Request, body: GlossaryBody) -> dict[str, Any]:
    """整组覆盖（提交的是最终集合）。落库后返回全表，调用方直接重绘。"""

    before = repo_glossary.list_terms()
    terms = clean_terms(body.terms)
    after = repo_glossary.replace_all(terms)
    added = [t for t in after if t not in set(before)]
    removed = [t for t in before if t not in set(after)]
    repo_audit.record(
        "glossary_update", target="术语表",
        detail=f"{len(before)} 条 → {len(after)} 条（新增 {len(added)}、删除 {len(removed)}）",
    )
    log.info("术语表更新 %d → %d 条（新增 %d 删除 %d）", len(before), len(after), len(added), len(removed))
    out = glossary_payload()
    out["added"] = added
    out["removed"] = removed
    return ok(out)
