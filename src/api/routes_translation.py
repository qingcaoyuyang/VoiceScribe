"""双语逐字稿 API（A2）：只读估价、确认后入队、关闭开关。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from src.api.schemas import TranslationBody, ok, vs
from src.constants import TaskKind
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest, ProjectNotFound
from src.state import AppState
from src.storage import repo_projects, repo_translations
from src.translation import engine, runner, volc_mt
from src.translation.fillers import is_filler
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
    *,
    regenerate: bool = False,
) -> tuple[dict[str, Any], list[Any], list[Any], engine.TranslationPlan]:
    proj = _project(pid)
    plan = engine.build_plan(st.settings, provider_id)
    all_rows, pending, fillers = runner.translation_candidates(pid, lang)
    if regenerate:
        # 只读预检不能改库：按「所有非语气词都会重新翻译」在内存里重建集合。
        pending = [row for row in all_rows if not is_filler(row.text)]
        fillers = [row for row in all_rows if is_filler(row.text)]
    cost = _cost_estimate(plan, pending)
    summary = repo_translations.summary(pid, lang)
    provider_view = None
    if plan.provider is not None:
        provider_view = {
            "id": plan.provider.id,
            "name": plan.provider.name,
            "model": plan.provider.model,
            "price_in": plan.provider.price_in,
            "price_out": plan.provider.price_out,
        }
    data = {
        "project_id": pid,
        "project": proj.name,
        "lang": lang,
        "language_name": LANGUAGES[lang],
        "total": len(all_rows),
        "items": len(pending),
        "filler_items": len(fillers),
        "skipped": 0 if regenerate else len(all_rows) - len(pending) - len(fillers),
        "chars": sum(len(r.text) for r in pending),
        "regenerate": regenerate,
        "summary": summary,
        "engine": engine.view(plan),
        "provider": provider_view,
        "cost_estimate": cost,
    }
    return data, pending, fillers, plan


def _cost_estimate(
    plan: engine.TranslationPlan, pending: list[Any]
) -> dict[str, Any]:
    """按实际主引擎估算；auto 把“最坏全部回退 LLM”计入上限。"""

    if plan.primary == engine.ENGINE_LLM:
        assert plan.provider is not None
        return runner.estimate_cost(
            pending,
            price_in=plan.provider.price_in,
            price_out=plan.provider.price_out,
        )

    mt_cost = volc_mt.estimate_cost([row.text for row in pending])
    fallback = plan.fallback_provider
    if fallback is None:
        return mt_cost
    llm_cost = runner.estimate_cost(
        pending,
        price_in=fallback.price_in,
        price_out=fallback.price_out,
    )
    priced = bool(mt_cost["priced"] and llm_cost["priced"])
    return {
        **mt_cost,
        "min_yuan": mt_cost["min_yuan"],
        "max_yuan": round(float(mt_cost["max_yuan"]) + float(llm_cost["max_yuan"]), 6),
        "priced": priced,
        "fallback_call_count": llm_cost["call_count"],
        "fallback_min_yuan": llm_cost["min_yuan"],
        "fallback_max_yuan": llm_cost["max_yuan"],
        "basis": (
            mt_cost["basis"]
            + f"。自动回退最多再加 {llm_cost['call_count']} 批大模型调用；"
            "只有专用引擎失败的句子会回退，已成功句不会重复计费"
            + ("" if priced else "（回退 Provider 未填单价，上限未计入金额）")
        ),
    }


@router.get("/api/projects/{pid}/translation/estimate")
async def estimate_translation(
    request: Request,
    pid: str,
    lang: str = "en",
    provider_id: str | None = None,
    regenerate: bool = False,
) -> dict[str, Any]:
    """免费、只读：展示将补多少句、大约几次调用与金额区间。"""

    code = _lang_or_400(lang)
    data, _pending, _fillers, _plan = _estimate(
        vs(request), pid, code, provider_id, regenerate=regenerate
    )
    return ok(data)


@router.post("/api/projects/{pid}/translation")
async def start_translation(
    request: Request, pid: str, body: TranslationBody
) -> dict[str, Any]:
    """开启并（如有缺口）入队。confirm=false 时只回结构化预检，不落开关、不入队。"""

    st = vs(request)
    lang = _lang_or_400(body.lang)
    current = repo_projects.latest_task_of_kind(pid, TaskKind.TRANSLATION.value)
    if current is not None and current.status == "running":
        raise InvalidRequest("这个工程的翻译作业正在进行，请稍后再看结果")
    data, pending, fillers, plan = _estimate(
        st, pid, lang, body.provider_id, regenerate=body.regenerate
    )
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
            "engine": engine.view(plan),
            "status": data["summary"],
            "cost_estimate": data["cost_estimate"],
        })
    if not body.confirm:
        raise InvalidRequest(
            "开启双语会产生翻译费用，请先查看预估并确认后再开始",
            detail={"estimate": data},
        )

    if body.regenerate:
        repo_translations.mark_all_stale(pid, lang)
        data["summary"] = repo_translations.summary(pid, lang)
    repo_projects.update_project(
        pid, translation_enabled=True, translation_lang=lang
    )
    tid = await st.orchestrator.enqueue(
        pid, kind=TaskKind.TRANSLATION.value, ref_id=plan.ref_id
    )
    log.info(
        "翻译入队 project=%s lang=%s items=%d engine=%s ref=%s task=%s regenerate=%s",
        pid, lang, len(pending), plan.primary, plan.ref_id, tid, body.regenerate,
    )
    return ok({
        "task_id": tid,
        "lang": lang,
        "enabled": True,
        "already_complete": False,
        "regenerate": body.regenerate,
        "engine": engine.view(plan),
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
