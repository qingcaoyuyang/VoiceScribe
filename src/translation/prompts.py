"""翻译提示词与语言元数据。

批内使用从 1 开始的数字编号，避免每批重复传输长 UUID；运行器负责把编号严格
映射回句子 id。协议仍要求完整 JSON，缺项、重复或越界都由代码校验后拒绝猜测。
"""

from __future__ import annotations

import json
from typing import Final

LANGUAGES: Final[dict[str, str]] = {
    "en": "English",
    "zh": "Simplified Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "ru": "Russian",
    "pt": "Portuguese",
    "it": "Italian",
    "ar": "Arabic",
}


def language_name(code: str) -> str:
    return LANGUAGES.get(str(code or "").strip().lower(), str(code or "English"))


SYSTEM_PROMPT = """You are a professional meeting transcript translator.
Translate each source sentence faithfully into {language}.

Rules:
1. Preserve meaning, names, numbers, dates, acronyms, and speaker intent.
2. Do not summarize, merge, split, explain, or add information.
3. Punctuation and tone should read naturally in {language}.
4. Return ONLY valid JSON, with no Markdown fence and no commentary.
5. JSON shape: {{"translations":[{{"i":1,"text":"translated text"}}]}}
6. Return exactly one translation item for every input index `i`.
7. If glossary terms are provided, keep their intended meaning and preferred wording.
"""


def build_messages(
    rows: list[tuple[str, str]],
    *,
    target_lang: str,
    glossary: list[str] | None = None,
) -> list[dict[str, str]]:
    language = language_name(target_lang)
    # 数字编号只在一批内有效；运行器持有同序的 id 映射，模型永远看不到内部 UUID。
    payload = [{"i": index, "text": str(text)} for index, (_uid, text) in enumerate(rows, 1)]
    body: dict[str, object] = {
        "target_language": language,
        "sentences": payload,
    }
    terms = [str(term).strip() for term in (glossary or []) if str(term).strip()]
    if terms:
        body["glossary"] = terms
    return [
        {"role": "system", "content": SYSTEM_PROMPT.format(language=language)},
        {
            "role": "user",
            "content": json.dumps(
                body,
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        },
    ]
