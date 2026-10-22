"""双语逐字稿 API（A2）：只读估价、确认后入队、关闭开关。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from src.api.schemas import TranslationBody, ok, vs
from src.constants import TaskKind
from src.llm import registry as llm_registry
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest, ProjectNotFound
from src.state import AppState
from src.storage import repo_projects, repo_translations
from src.translation import runner
from src.translation.prompts import LANGUAGES

log = get_logger(__name__)

router = APIRouter(tags=["translation"])


def _project(pid: str) -> repo_projects.ProjectRow:
    proj = repo_projects.get_project(pid)
    if proj is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    return proj


def _lang_or_400(lang: str) -> str:
    value = str(lang or "").strip().lower()
    if value not in LANGUAGES:
        raise InvalidRequest(
            f"不支持的翻译语言：{lang}（当前支持：{', '.join(LANGUAGES)}）"
        )
    return value


def _estimate(
    st: AppState,
    pid: str,
    lang: str,
    provider_id: str | None,
) -> tuple[dict[str, Any], list[Any], list[Any]]:
    proj = _project(pid)
    provider = llm_registry.resolve(st.settings, provider_id)
    all_rows, pending, fillers = runner.translation_candidates(pid, lang)
    cost = runner.estimate_cost(
        pending, price_in=provider.price_in, price_out=provider.price_out
    )
    summary = repo_translations.summary(pid, lang)
    return {
        "project_id": pid,
        "project": proj.name,
        "lang": lang,
        "language_name": LANGUAGES[lang],
        "total": len(all_rows),
        "items": len(pending),
        "filler_items": len(fillers),
        "skipped": len(all_rows) - len(pending) - len(fillers),
        "chars": sum(len(r.text) for r in pending),
        "summary": summary,
        "provider": {
            "id": provider.id,
            "name": provider.name,
            "model": provider.model,
            "price_in": provider.price_in,
            "price_out": provider.price_out,
        },
        "cost_estimate": cost,
    }, pending, fillers


@router.get("/api/projects/{pid}/translation/estimate")
async def estimate_translation(
    request: Request,
    pid: str,
    lang: str = "en",
    provider_id: str | None = None,
) -> dict[str, Any]:
    """免费、只读：展示将补多少句、大约几次调用与金额区间。"""

    code = _lang_or_400(lang)
    data, _pending, _fillers = _estimate(vs(request), pid, code, provider_id)
    return ok(data)


@router.post("/api/projects/{pid}/translation")
async def start_translation(
    request: Request, pid: str, body: TranslationBody
) -> dict[str, Any]:
    """开启并（如有缺口）入队。confirm=false 时只回结构化预检，不落开关、不入队。"""

    st = vs(request)
    lang = _lang_or_400(body.lang)
    data, pending, fillers = _estimate(st, pid, lang, body.provider_id)
    if not pending:
        runner.mark_fillers_skipped(pid, lang, fillers)
        repo_projects.update_project(
            pid, translation_enabled=True, translation_lang=lang
        )
        data["summary"] = repo_translations.summary(pid, lang)
        return ok({
            "task_id": None,
            "lang": lang,
            "enabled": True,
            "already_complete": True,
            "status": data["summary"],
            "cost_estimate": data["cost_estimate"],
        })
    if not body.confirm:
        raise InvalidRequest(
            "开启双语会产生大模型费用，请先查看预估并确认后再开始",
            detail={"estimate": data},
        )

    latest = repo_projects.latest_task(pid)
    if (
        latest is not None
        and latest.kind == TaskKind.TRANSLATION.value
        and latest.status == "running"
    ):
        raise InvalidRequest("这个工程的翻译作业正在进行，请稍后再看结果")

    provider = llm_registry.resolve(st.settings, body.provider_id)
    repo_projects.update_project(
        pid, translation_enabled=True, translation_lang=lang
    )
    tid = await st.orchestrator.enqueue(
        pid, kind=TaskKind.TRANSLATION.value, ref_id=provider.id
    )
    log.info(
        "翻译入队 project=%s lang=%s items=%d provider=%s task=%s",
        pid, lang, len(pending), provider.name, tid,
    )
    return ok({
        "task_id": tid,
        "lang": lang,
        "enabled": True,
        "already_complete": False,
        "status": data["summary"],
        "cost_estimate": data["cost_estimate"],
    })


@router.delete("/api/projects/{pid}/translation")
async def disable_translation(request: Request, pid: str) -> dict[str, Any]:
    """关闭当前工程的双语展示；保留已有译文，重新开启时只补缺口。"""

    proj = _project(pid)
    repo_projects.update_project(pid, translation_enabled=False)
    return ok({
        "enabled": False,
        "lang": proj.translation_lang or "en",
        "status": repo_translations.summary(pid, proj.translation_lang or "en"),
    })
