"""Provider 的读写与凭据解密（T-121/T-123）。

api_key 落库走 crypto.SecretBox（AES-GCM + 钥匙串/.keyfile 主密钥），
读出来只在本次 HTTP 请求的内存里存在；对外视图一律回打码值（TC-132）。
"""

from __future__ import annotations

import json
from typing import Any

from src.config import Settings
from src.logging_setup import get_logger
from src.pipeline.errors import LlmError, ProviderNotFound
from src.storage import repo_llm
from src.util.crypto import CryptoError, get_box
from src.util.secret import mask

log = get_logger(__name__)


def resolve(settings: Settings, provider_id: str | None = None) -> repo_llm.ProviderRow:
    """取 Provider：指定 id 就取它，否则取默认（启用的、最新的）。"""

    p = repo_llm.get_provider(provider_id) if provider_id else repo_llm.get_default_provider()
    if p is None:
        raise ProviderNotFound(
            f"大模型 Provider 不存在或未启用：{provider_id}" if provider_id
            else "还没有配置任何大模型 Provider，请先到「设置 → AI 纪要」里添加一个"
        )
    if not p.enabled:
        raise ProviderNotFound(f"Provider「{p.name}」已停用")
    return p


def api_key(p: repo_llm.ProviderRow, settings: Settings) -> str:
    """解密 api_key。主密钥不可用 → 明确报错，绝不静默用空 key 去请求。"""

    if not p.api_key_enc:
        return ""
    try:
        return get_box(settings.data_dir).decrypt(p.api_key_enc)
    except CryptoError as exc:
        raise LlmError(f"无法解密 Provider「{p.name}」的 API Key：{exc}") from None


def encrypt_key(settings: Settings, plaintext: str) -> bytes | None:
    if not plaintext:
        return None
    return get_box(settings.data_dir).encrypt(plaintext)


def extra_headers(p: repo_llm.ProviderRow) -> dict[str, str]:
    """extra_headers 是用户手填的 JSON 字符串；坏了就当空（不因为一行 JSON 挡住调用）。"""

    try:
        raw = json.loads(p.extra_headers or "{}")
    except json.JSONDecodeError:
        log.warning("Provider %s 的 extra_headers 不是合法 JSON，已忽略", p.id)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def public_view(p: repo_llm.ProviderRow, settings: Settings) -> dict[str, Any]:
    """对外视图：api_key 只回打码值 + 是否已配置。"""

    try:
        key = api_key(p, settings)
        has_key = bool(key)
    except LlmError:
        key, has_key = "", True   # 有密文但解不开：不谎报"未配置"
    return {
        "id": p.id,
        "name": p.name,
        "protocol": p.protocol,
        "base_url": p.base_url,
        "model": p.model,
        "api_key": mask(key) if key else "",
        "has_api_key": has_key,
        "temperature": p.temperature,
        "timeout_sec": p.timeout_sec,
        "max_tokens": p.max_tokens,
        "reasoning_effort": p.reasoning_effort,
        "extra_headers": p.extra_headers,
        "price_in": p.price_in,
        "price_out": p.price_out,
        "enabled": bool(p.enabled),
        "is_default": bool(p.is_default),
        "created_at": p.created_at,
        "updated_at": p.updated_at,
    }
