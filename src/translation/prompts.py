"""翻译提示词与语言元数据。

提示词要求严格 JSON，逐句带稳定 id 返回；宁可整批失败让用户重试，
也不猜测模型自由文本与句子的对应关系。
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
5. JSON shape: {{"translations":[{{"id":"source id","text":"translated text"}}]}}
6. Return exactly one translation item for every input id.
"""


def build_messages(
    rows: list[tuple[str, str]], *, target_lang: str
) -> list[dict[str, str]]:
    language = language_name(target_lang)
    payload = [{"id": str(uid), "text": str(text)} for uid, text in rows]
    return [
        {"role": "system", "content": SYSTEM_PROMPT.format(language=language)},
        {
            "role": "user",
            "content": json.dumps(
                {"target_language": language, "sentences": payload},
                ensure_ascii=False,
                indent=2,
            ),
        },
    ]
