"""纯语气词识别。

只处理“整句只有语气/笑声”的情况，例如「嗯。」「嗯嗯。」「哈哈哈！」。
「对」「好」「明白」「OK」等短答可能承载确认语义，绝不归入语气词。
"""

from __future__ import annotations

import re

FILLER_CHARS = frozenset("嗯呃额啊哦噢唔唉诶欸哎呀哈呵")
_PUNCT_OR_SPACE = re.compile(r"[\s\W_]+", re.UNICODE)


def normalized(text: str) -> str:
    """去掉空白与标点，只保留用于判定的文字。"""

    return _PUNCT_OR_SPACE.sub("", str(text or "")).lower()


def is_filler(text: str) -> bool:
    """是否整句只由无实义语气词组成。

    这是展示层的弱化建议，不是删除依据；未知短句一律返回 False。
    """

    value = normalized(text)
    return bool(value) and all(ch in FILLER_CHARS for ch in value)
