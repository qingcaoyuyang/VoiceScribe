"""双语逐字稿翻译作业（A2）。

只翻译 missing / stale / failed / pending / running 的句子；状态仍为 ok 且
source_hash 匹配当前原文的句子永不重复调用模型。一次调用处理一批句子，
任何漏译都落 failed，下一次重试只带失败项。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from src.constants import STAGE_TRANSLATION
from src.llm import prompts as llm_prompts
from src.llm.client import ChatResult, chat
from src.llm.cost import compute_cost_yuan
from src.logging_setup import get_logger
from src.pipeline.errors import LlmBadJson, TranslationFailed
from src.pipeline.orchestrator import TaskContext
from src.storage import repo_glossary, repo_projects, repo_translations, repo_utterances
from src.translation import engine, prompts, volc_mt
from src.translation.fillers import is_filler

log = get_logger(__name__)

BATCH_MAX_ITEMS = 20
BATCH_MAX_CHARS = 5000
PROMPT_OVERHEAD_TOKENS = 280
OUTPUT_CHARS_RATIO = 1.25


def translation_candidates(
    project_id: str, lang: str
) -> tuple[
    list[repo_utterances.UttRow],
    list[repo_utterances.UttRow],
    list[repo_utterances.UttRow],
]:
    """返回 (全部句子, 需要模型翻译的句子, 需要标记为无需翻译的语气词)。

    成功译文按 source_hash 排除；纯语气词由本地规则直接标记为 skipped，
    不进入模型批次，也不会因 missing 状态在每次补译时重复出现。
    """

    rows = repo_utterances.all_by_project(project_id)
    current = repo_translations.project_rows(project_id, lang)
    pending: list[repo_utterances.UttRow] = []
    fillers: list[repo_utterances.UttRow] = []
    for row in rows:
        tr = current.get(row.id)
        current_hash = repo_translations.source_hash(row.text)
        if is_filler(row.text):
            if tr is None or tr.status != "skipped" or tr.source_hash != current_hash:
                fillers.append(row)
            continue
        usable = (
            tr is not None
            and tr.status == "ok"
            and bool(tr.text.strip())
            and tr.source_hash == current_hash
        )
        if not usable:
            pending.append(row)
    return rows, pending, fillers


def build_batches(rows: list[repo_utterances.UttRow]) -> list[list[repo_utterances.UttRow]]:
    """按条数与字符数切批；一句始终完整落在同一批。"""

    batches: list[list[repo_utterances.UttRow]] = []
    cur: list[repo_utterances.UttRow] = []
    chars = 0
    for row in rows:
        size = len(row.text)
        if cur and (len(cur) >= BATCH_MAX_ITEMS or chars + size > BATCH_MAX_CHARS):
            batches.append(cur)
            cur, chars = [], 0
        cur.append(row)
        chars += size
    if cur:
        batches.append(cur)
    return batches


def estimate_cost(
    rows: list[repo_utterances.UttRow], *, price_in: float, price_out: float
) -> dict[str, Any]:
    """翻译费用的保守区间；只在内存中计算，不写库也不发请求。"""

    batches = build_batches(rows)
    chars = sum(len(r.text) for r in rows)
    # 中文约 1.6 字/token；译文按与原文同量级再加 25% 预估。
    prompt_tokens = int(chars / 1.6) + len(batches) * PROMPT_OVERHEAD_TOKENS
    output_tokens = int(chars * OUTPUT_CHARS_RATIO / 1.6)
    lo = compute_cost_yuan(
        prompt_tokens=prompt_tokens,
        completion_tokens=output_tokens,
        price_in=price_in,
        price_out=price_out,
    )
    hi = compute_cost_yuan(
        prompt_tokens=int(prompt_tokens * 1.15) + 100,
        completion_tokens=int(output_tokens * 1.35) + 200,
        price_in=price_in,
        price_out=price_out,
    )
    return {
        "items": len(rows),
        "chars": chars,
        "call_count": len(batches),
        "min_yuan": lo,
        "max_yuan": max(lo, hi),
        "priced": bool(price_in or price_out),
        "basis": (
            f"按 {len(rows)} 句 / {chars} 字、每批最多 {BATCH_MAX_ITEMS} 句与 Provider "
            "单价估算；成功句不会重复调用，实际以 AI 交互记录为准"
        ),
    }


def mark_fillers_skipped(
    project_id: str, lang: str, rows: list[repo_utterances.UttRow]
) -> int:
    """把纯语气词标记为 skipped；不调用模型，也不改变原句时间轴。"""

    for row in rows:
        repo_translations.mark_status(
            row.id,
            project_id,
            lang,
            source_text=row.text,
            status="skipped",
            error="纯语气词，无需翻译",
        )
    return len(rows)


def parse_response(text: str, expected_count: int) -> dict[int, str]:
    """解析严格 JSON，把批内数字编号映射到非空译文。

    重复或越界编号说明模型没有遵守契约，整批拒绝；个别漏项由调用方只标记
    对应句子失败，成功项仍会保存并可在下一轮只补漏项。
    """

    body = llm_prompts.strip_fences(text)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise LlmBadJson(f"翻译结果不是 JSON：{exc.msg}（位置 {exc.pos}）") from None
    items = data.get("translations") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise LlmBadJson("翻译结果的 translations 不是数组")
    out: dict[int, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_index = item.get("i")
        if isinstance(raw_index, bool) or not isinstance(raw_index, (int, str)):
            continue
        try:
            index = int(raw_index)
        except ValueError:
            continue
        if index < 1 or index > expected_count:
            raise LlmBadJson(f"翻译结果出现越界编号：{index}")
        if index in out:
            raise LlmBadJson(f"翻译结果出现重复编号：{index}")
        translated = item.get("text")
        if isinstance(translated, str) and translated.strip():
            out[index] = translated.strip()
    if not out:
        raise LlmBadJson("翻译结果里没有任何可用的编号 + 译文")
    return out


async def run(ctx: TaskContext) -> dict[str, Any]:
    project = repo_projects.get_project(ctx.project_id)
    if project is None:
        raise TranslationFailed(f"工程不存在：{ctx.project_id}")
    lang = project.translation_lang or "en"
    rows, pending, fillers = translation_candidates(ctx.project_id, lang)
    total = len(rows)
    completed = len(rows) - len(pending) - len(fillers)
    skipped = completed
    # 关闭双语是关闭展示，不是取消已创建的翻译作业。即使任务排队期间用户关了
    # 双语，这里也必须继续把已有任务跑完；否则「不能取消」只是一句空话。
    filler_skipped = mark_fillers_skipped(ctx.project_id, lang, fillers)
    skipped += filler_skipped
    completed += filler_skipped
    if not pending:
        return {
            "lang": lang, "translated": 0, "failed": 0, "skipped": skipped,
            "filler_skipped": filler_skipped,
        }

    task = repo_projects.get_task(ctx.task_id)
    plan = engine.plan_from_ref(
        ctx.settings, str(task.ref_id) if task and task.ref_id else None
    )
    if plan.primary == engine.ENGINE_LLM and plan.provider is None:
        raise TranslationFailed("大模型翻译方案缺少可用 Provider")
    batches = (
        _volc_batches(pending)
        if plan.primary == engine.ENGINE_VOLC_MT
        else build_batches(pending)
    )
    glossary_terms = repo_glossary.list_terms()
    translated = failed = 0
    fallback_attempted = 0
    fallback_succeeded = 0

    def advance() -> None:
        nonlocal completed, translated
        completed += 1
        translated += 1
        emit("translate")

    def emit(stage: str, detail: dict[str, Any] | None = None) -> None:
        payload = {
            "stage": stage,
            "lang": lang,
            "sentences_done": completed,
            "sentences_total": total,
            "translated": translated,
            "failed": failed,
            "skipped": skipped,
            "engine": plan.primary,
            **(detail or {}),
        }
        ctx.report(STAGE_TRANSLATION, completed / max(1, total), payload)

    emit("prepare", {
        "stage": "prepare", "lang": lang, "sentences": len(pending),
        "skipped": skipped,
        "engine": plan.primary,
        "provider": plan.provider.name if plan.provider is not None else "火山机器翻译",
        "fallback": (
            plan.fallback_provider.name
            if plan.fallback_provider is not None
            else ""
        ),
        "batches": len(batches),
    })

    for no, batch in enumerate(batches, 1):
        for row in batch:
            repo_translations.mark_status(
                row.id, ctx.project_id, lang,
                source_text=row.text, status="running",
            )
        emit("translate", {
            "stage": "translate", "batch": no, "total": len(batches),
            "sentences": len(batch), "engine": plan.primary,
        })
        if plan.primary == engine.ENGINE_VOLC_MT:
            mt_result = await volc_mt.translate(
                [row.text for row in batch],
                target_lang=lang,
                settings=ctx.settings,
                project_id=ctx.project_id,
            )
            retry_rows: list[repo_utterances.UttRow] = []
            retry_errors: list[str] = []
            for index, row in enumerate(batch):
                item = mt_result.items.get(index)
                if item is not None and item.ok:
                    _save_success(
                        ctx, lang, row, item.text,
                        provider_id=volc_mt.PROVIDER_ID,
                        model=volc_mt.MODEL_NAME,
                    )
                    translated += 1
                    completed += 1
                    emit("translate")
                else:
                    retry_rows.append(row)
                    retry_errors.append(
                        item.error if item is not None else "专用引擎未返回这句话的译文"
                    )

            if retry_rows and plan.fallback_provider is not None:
                fallback_attempted += len(retry_rows)
                ok_count, bad_count = await _translate_with_llm(
                    ctx,
                    lang,
                    retry_rows,
                    provider=plan.fallback_provider,
                    glossary_terms=glossary_terms,
                    on_success=advance,
                )
                failed += bad_count
                fallback_succeeded += ok_count
            else:
                for row, error in zip(retry_rows, retry_errors, strict=True):
                    _mark_failed(ctx, lang, row, error)
                failed += len(retry_rows)
        else:
            assert plan.provider is not None
            ok_count, bad_count = await _translate_with_llm(
                ctx,
                lang,
                batch,
                provider=plan.provider,
                glossary_terms=glossary_terms,
                on_success=advance,
            )
            failed += bad_count

    emit("partial" if failed else "done", {
        "translated": translated, "failed": failed,
        "skipped": skipped, "filler_skipped": filler_skipped,
        "lang": lang,
        "engine": plan.primary, "fallback_attempted": fallback_attempted,
        "fallback_succeeded": fallback_succeeded,
        "ratio": round(completed / max(1, total), 4),
    })
    if failed:
        raise TranslationFailed(
            f"双语逐字稿已翻译 {translated} 句，失败 {failed} 句；"
            "成功译文已保留，可在工程页只重试失败项",
            detail={
                "translated": translated,
                "failed": failed,
                "skipped": skipped,
                "sentences_done": completed,
                "sentences_total": total,
            },
        )
    log.info(
        "翻译完成 project=%s lang=%s engine=%s translated=%d skipped=%d batches=%d "
        "fallback=%d/%d",
        ctx.project_id, lang, plan.primary, translated, skipped, len(batches),
        fallback_succeeded, fallback_attempted,
    )
    return {
        "lang": lang,
        "translated": translated,
        "failed": 0,
        "skipped": skipped,
        "filler_skipped": len(fillers),
        "batches": len(batches),
        "engine": plan.primary,
        "fallback_attempted": fallback_attempted,
        "fallback_succeeded": fallback_succeeded,
    }


def _volc_batches(
    rows: list[repo_utterances.UttRow],
) -> list[list[repo_utterances.UttRow]]:
    """专用引擎按官方上限切批；不按字符估算，超限时由模块继续拆半。"""

    return [
        rows[start:start + volc_mt.BATCH_MAX_ITEMS]
        for start in range(0, len(rows), volc_mt.BATCH_MAX_ITEMS)
    ]


def _save_success(
    ctx: TaskContext,
    lang: str,
    row: repo_utterances.UttRow,
    text: str,
    *,
    provider_id: str,
    model: str,
) -> None:
    repo_translations.upsert_result(
        utterance_id=row.id,
        project_id=ctx.project_id,
        lang=lang,
        text=text,
        source_text=row.text,
        status="ok",
        provider_id=provider_id,
        model=model,
    )


def _mark_failed(
    ctx: TaskContext, lang: str, row: repo_utterances.UttRow, error: str
) -> None:
    repo_translations.mark_status(
        row.id,
        ctx.project_id,
        lang,
        source_text=row.text,
        status="failed",
        error=error,
    )


async def _translate_with_llm(
    ctx: TaskContext,
    lang: str,
    rows: list[repo_utterances.UttRow],
    *,
    provider: Any,
    glossary_terms: list[str],
    on_success: Callable[[], None] | None = None,
) -> tuple[int, int]:
    """用大模型翻译一组行；返回 (成功数, 失败数)，不因单批失败丢掉后续可用批次。"""

    translated = failed = 0
    batches = build_batches(rows)
    for batch_no, batch in enumerate(batches, 1):
        for row in batch:
            repo_translations.mark_status(
                row.id, ctx.project_id, lang,
                source_text=row.text, status="running",
            )
        batch_text = "\n".join(row.text for row in batch)
        matched_terms = [term for term in glossary_terms if term in batch_text]
        try:
            result: ChatResult = await chat(
                prompts.build_messages(
                    [(r.id, r.text) for r in batch],
                    target_lang=lang,
                    glossary=matched_terms,
                ),
                settings=ctx.settings,
                provider=provider,
                project_id=ctx.project_id,
                purpose="translation",
                temperature=0.1,
                reasoning=False,
            )
            got = parse_response(result.text, len(batch))
        except LlmBadJson as exc:
            message = str(exc)
            for row in batch:
                _mark_failed(ctx, lang, row, message)
            failed += len(batch)
            log.warning(
                "翻译批次输出不可用 project=%s batch=%d：%s",
                ctx.project_id, batch_no, message,
            )
            continue
        except Exception as exc:
            message = str(exc)
            for row in batch:
                _mark_failed(ctx, lang, row, message)
                failed += 1
            later = [row for b in batches[batch_no:] for row in b]
            for row in later:
                _mark_failed(ctx, lang, row, message)
                failed += 1
            log.warning(
                "翻译调用失败 project=%s batch=%d：%s",
                ctx.project_id, batch_no, message,
            )
            break

        for index, row in enumerate(batch, 1):
            translated_text = got.get(index, "")
            if not translated_text:
                _mark_failed(ctx, lang, row, "模型没有返回这句话的译文")
                failed += 1
                continue
            _save_success(
                ctx, lang, row, translated_text,
                provider_id=provider.id, model=provider.model,
            )
            translated += 1
            if on_success is not None:
                on_success()
    return translated, failed
