"""LLM 费用换算（《05》§4.1 T-122/T-133）。

单价单位是「元 / 百万 token」（与火山方舟、DeepSeek 的报价口径一致），
因此费用公式只有一行乘法。Provider 没填单价（0）时费用恒为 0，
调用照样落 llm_calls —— 只是算不出钱，不是「免费」。
"""

from __future__ import annotations

from typing import Any


def compute_cost_yuan(
    *,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    price_in: float,
    price_out: float,
) -> float:
    """(输入单价, 输出单价, 用量) → 元。任一单价为 0 时该项不计价。"""

    p = int(prompt_tokens or 0)
    c = int(completion_tokens or 0)
    total = (p / 1_000_000.0) * float(price_in or 0.0) + (c / 1_000_000.0) * float(price_out or 0.0)
    return round(total, 6)


def usage_of(usage: dict[str, Any] | None) -> dict[str, int]:
    """把两家协议的 usage 字段统一成 {prompt,completion,total}（缺失补 0）。"""

    u = usage or {}
    p = int(u.get("prompt_tokens") or u.get("prompt_eval_count") or 0)
    c = int(u.get("completion_tokens") or u.get("eval_count") or 0)
    return {"prompt_tokens": p, "completion_tokens": c,
            "total_tokens": int(u.get("total_tokens") or (p + c))}
