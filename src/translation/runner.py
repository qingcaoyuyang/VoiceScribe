"""双语逐字稿翻译作业（A2）。

只翻译 missing / stale / failed / pending / running 的句子；状态仍为 ok 且
source_hash 匹配当前原文的句子永不重复调用模型。一次调用处理一批句子，
任何漏译都落 failed，下一次重试只带失败项。
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

from src.constants import STAGE_TRANSLATION
from src.llm import prompts as llm_prompts
from src.llm.client import ChatResult, chat
from src.llm.cost import compute_cost_yuan
from src.llm.registry import resolve
from src.logging_setup import get_logger
from src.pipeline.errors import LlmBadJson, TranslationFailed
from src.pipeline.events import make_event
from src.pipeline.orchestrator import TaskContext
from src.storage import repo_projects, repo_translations, repo_utterances
from src.translation import prompts

log = get_logger(__name__)

BATCH_MAX_ITEMS = 20
BATCH_MAX_CHARS = 5000
PROMPT_OVERHEAD_TOKENS = 280
OUTPUT_CHARS_RATIO = 1.25


def translation_candidates(
    project_id: str, lang: str
) -> tuple[list[repo_utterances.UttRow], list[repo_utterances.UttRow]]:
    """返回 (全部句子, 需要翻译的句子)。成功且指纹匹配的句子被排除。"""

    rows = repo_utterances.all_by_project(project_id)
    current = repo_translations.project_rows(project_id, lang)
    pending: list[repo_utterances.UttRow] = []
    for row in rows:
        tr = current.get(row.id)
        usable = (
            tr is not None
            and tr.status == "ok"
            and bool(tr.text.strip())
            and tr.source_hash == repo_translations.source_hash(row.text)
        )
        if not usable:
            pending.append(row)
    return rows, pending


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


def parse_response(text: str, valid_ids: set[str]) -> dict[str, str]:
    """解析严格 JSON；只接受已知 id 的非空译文。"""

    body = llm_prompts.strip_fences(text)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise LlmBadJson(f"翻译结果不是 JSON：{exc.msg}（位置 {exc.pos}）") from None
    items = data.get("translations") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise LlmBadJson("翻译结果的 translations 不是数组")
    out: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("id") or "")
        translated = item.get("text")
        if uid in valid_ids and isinstance(translated, str) and translated.strip():
            out[uid] = translated.strip()
    if not out:
        raise LlmBadJson("翻译结果里没有任何可用的 id + 译文")
    return out


async def run(ctx: TaskContext) -> dict[str, Any]:
    project = repo_projects.get_project(ctx.project_id)
    if project is None:
        raise TranslationFailed(f"工程不存在：{ctx.project_id}")
    lang = project.translation_lang or "en"
    rows, pending = translation_candidates(ctx.project_id, lang)
    skipped = len(rows) - len(pending)
    if not project.translation_enabled:
        return {"lang": lang, "translated": 0, "failed": 0, "skipped": skipped,
                "disabled": True}
    if not pending:
        return {"lang": lang, "translated": 0, "failed": 0, "skipped": skipped}

    task = repo_projects.get_task(ctx.task_id)
    provider = resolve(ctx.settings, str(task.ref_id) if task and task.ref_id else None)
    batches = build_batches(pending)
    translated = failed = 0

    def emit(done: int, total: int, detail: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            ctx.bus.publish(make_event(
                ctx.project_id,
                ctx.task_id,
                STAGE_TRANSLATION,
                done / max(1, total),
                detail,
            ))

    emit(0, len(batches), {
        "stage": "prepare", "lang": lang, "sentences": len(pending),
        "skipped": skipped, "provider": provider.name, "batches": len(batches),
    })

    for no, batch in enumerate(batches, 1):
        for row in batch:
            repo_translations.mark_status(
                row.id, ctx.project_id, lang,
                source_text=row.text, status="running",
            )
        emit(no - 1, len(batches), {
            "stage": "translate", "batch": no, "total": len(batches),
            "sentences": len(batch),
        })
        valid_ids = {r.id for r in batch}
        try:
            result: ChatResult = await chat(
                prompts.build_messages([(r.id, r.text) for r in batch], target_lang=lang),
                settings=ctx.settings,
                provider=provider,
                project_id=ctx.project_id,
                purpose="translation",
            )
            got = parse_response(result.text, valid_ids)
        except LlmBadJson as exc:
            message = str(exc)
            for row in batch:
                repo_translations.mark_status(
                    row.id, ctx.project_id, lang,
                    source_text=row.text, status="failed", error=message,
                )
            failed += len(batch)
            log.warning("翻译批次输出不可用 project=%s batch=%d：%s",
                        ctx.project_id, no, message)
            continue
        except Exception as exc:
            message = str(exc)
            for row in batch:
                repo_translations.mark_status(
                    row.id, ctx.project_id, lang,
                    source_text=row.text, status="failed", error=message,
                )
            failed += len(batch)
            log.warning("翻译调用失败 project=%s batch=%d：%s",
                        ctx.project_id, no, message)
            break

        for row in batch:
            translated_text = got.get(row.id, "")
            if not translated_text:
                repo_translations.mark_status(
                    row.id, ctx.project_id, lang,
                    source_text=row.text, status="failed",
                    error="模型没有返回这句话的译文",
                )
                failed += 1
                continue
            repo_translations.upsert_result(
                utterance_id=row.id,
                project_id=ctx.project_id,
                lang=lang,
                text=translated_text,
                source_text=row.text,
                status="ok",
                provider_id=provider.id,
                model=provider.model,
            )
            translated += 1

    emit(len(batches), len(batches), {
        "stage": "done", "translated": translated, "failed": failed,
        "skipped": skipped, "lang": lang,
    })
    if failed:
        raise TranslationFailed(
            f"双语逐字稿已翻译 {translated} 句，失败 {failed} 句；"
            "成功译文已保留，可在工程页只重试失败项",
            detail={"translated": translated, "failed": failed, "skipped": skipped},
        )
    log.info("翻译完成 project=%s lang=%s translated=%d skipped=%d batches=%d",
             ctx.project_id, lang, translated, skipped, len(batches))
    return {
        "lang": lang,
        "translated": translated,
        "failed": 0,
        "skipped": skipped,
        "batches": len(batches),
    }
