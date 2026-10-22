"""双语翻译执行计划。

设置值只在**入队时**固化成 task.ref_id，避免任务跑到一半用户改设置导致同一次作业
前后使用不同引擎。兼容三类 ref_id：

  * ``<provider_id>``：历史任务，只用大模型 Provider；
  * ``volc_mt``：只用火山机器翻译；
  * ``auto:<provider_id>``：优先火山，失败句回退到指定 Provider。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from src.config import Settings
from src.llm import registry
from src.pipeline.errors import InvalidRequest
from src.storage import repo_llm

EngineName = Literal["volc_mt", "llm"]

ENGINE_AUTO = "auto"
ENGINE_VOLC_MT: EngineName = "volc_mt"
ENGINE_LLM: EngineName = "llm"
VALID_ENGINES = frozenset({ENGINE_AUTO, ENGINE_VOLC_MT, ENGINE_LLM})
AUTO_PREFIX = "auto:"


@dataclass(frozen=True)
class TranslationPlan:
    mode: str
    primary: EngineName
    ref_id: str
    provider: repo_llm.ProviderRow | None
    fallback_provider: repo_llm.ProviderRow | None

    @property
    def can_fallback(self) -> bool:
        return self.primary == ENGINE_VOLC_MT and self.fallback_provider is not None


def _default_provider() -> repo_llm.ProviderRow | None:
    """可选地取默认 Provider；没有不算错误 —— 专用翻译可以独立工作。"""

    return repo_llm.get_default_provider()


def build_plan(
    settings: Settings, provider_id: str | None = None
) -> TranslationPlan:
    """按当前设置生成一次入队计划；入队后不再受设置变化影响。"""

    mode = str(settings.translation_engine or ENGINE_AUTO).strip().lower()
    has_mt = bool(settings.speech_api_key)

    if mode == ENGINE_VOLC_MT:
        if not has_mt:
            raise InvalidRequest(
                "火山机器翻译需要语音 API Key，但当前未配置。"
                "请在 .env 配置 VS_SPEECH_API_KEY，或把翻译引擎改为「大模型 Provider」。"
            )
        return TranslationPlan(
            mode=mode,
            primary=ENGINE_VOLC_MT,
            ref_id=ENGINE_VOLC_MT,
            provider=None,
            fallback_provider=None,
        )

    if mode == ENGINE_LLM:
        provider = registry.resolve(settings, provider_id)
        return TranslationPlan(
            mode=mode,
            primary=ENGINE_LLM,
            ref_id=provider.id,
            provider=provider,
            fallback_provider=None,
        )

    if mode != ENGINE_AUTO:
        raise InvalidRequest(
            f"不支持的翻译引擎：{mode}（可选：auto、volc_mt、llm）"
        )

    # 显式指定 Provider 时必须存在；未指定则“有没有默认 Provider”都可继续。
    optional_provider = (
        registry.resolve(settings, provider_id) if provider_id else _default_provider()
    )
    if has_mt and optional_provider is not None:
        return TranslationPlan(
            mode=mode,
            primary=ENGINE_VOLC_MT,
            ref_id=AUTO_PREFIX + optional_provider.id,
            provider=optional_provider,
            fallback_provider=optional_provider,
        )
    if has_mt:
        return TranslationPlan(
            mode=mode,
            primary=ENGINE_VOLC_MT,
            ref_id=ENGINE_VOLC_MT,
            provider=None,
            fallback_provider=None,
        )
    if optional_provider is not None:
        return TranslationPlan(
            mode=mode,
            primary=ENGINE_LLM,
            ref_id=optional_provider.id,
            provider=optional_provider,
            fallback_provider=None,
        )
    raise InvalidRequest(
        "自动翻译没有可用引擎：请确认 VS_SPEECH_API_KEY 已配置，"
        "或到「设置 → AI 纪要」添加一个大模型 Provider。"
    )


def plan_from_ref(settings: Settings, ref_id: str | None) -> TranslationPlan:
    """从任务快照恢复执行计划；旧任务（ref_id=Provider ID）保持原行为。"""

    ref = str(ref_id or "").strip()
    if ref == ENGINE_VOLC_MT:
        return TranslationPlan(
            mode=ENGINE_VOLC_MT,
            primary=ENGINE_VOLC_MT,
            ref_id=ENGINE_VOLC_MT,
            provider=None,
            fallback_provider=None,
        )
    if ref.startswith(AUTO_PREFIX):
        pid = ref[len(AUTO_PREFIX):].strip()
        provider = repo_llm.get_provider(pid) if pid else None
        if provider is not None and not provider.enabled:
            provider = None
        return TranslationPlan(
            mode=ENGINE_AUTO,
            primary=ENGINE_VOLC_MT,
            ref_id=ref,
            provider=provider,
            fallback_provider=provider,
        )
    if ref:
        provider = registry.resolve(settings, ref)
        return TranslationPlan(
            mode=ENGINE_LLM,
            primary=ENGINE_LLM,
            ref_id=provider.id,
            provider=provider,
            fallback_provider=None,
        )
    return build_plan(settings)


def status(settings: Settings) -> dict[str, Any]:
    """设置页展示用的可用性摘要；不包含任何 Key 明文/后缀。"""

    provider = _default_provider()
    return {
        "translation_engine": settings.translation_engine,
        "volc_mt_configured": bool(settings.speech_api_key),
        "llm_configured": provider is not None,
        "llm_provider_name": provider.name if provider is not None else "",
    }


def view(plan: TranslationPlan) -> dict[str, Any]:
    """估价弹窗展示：主引擎、能否回退以及具体回退 Provider。"""

    primary_label = "火山机器翻译大模型" if plan.primary == ENGINE_VOLC_MT else "大模型 Provider"
    return {
        "mode": plan.mode,
        "primary": plan.primary,
        "primary_label": primary_label,
        "can_fallback": plan.can_fallback,
        "fallback_provider": (
            {
                "id": plan.fallback_provider.id,
                "name": plan.fallback_provider.name,
                "model": plan.fallback_provider.model,
            }
            if plan.fallback_provider is not None
            else None
        ),
    }
