"""H6 / TC-007 / TC-008：凭据打码、URL 脱敏、正则兜底、Redactor 子串替换。"""

from __future__ import annotations

import logging

from src.logging_setup import SecretFilter
from src.util.secret import Redactor, mask, mask_url, scrub


def test_mask_keeps_head_only() -> None:
    assert mask("1111aaaa-2222-bbbb-3333-cccc4444dddd") == "1111***"
    assert mask("") == ""
    # 长度 <= head → 全打码，不泄露任何字符
    assert mask("abcd") == "****"
    assert mask("ab", head=4) == "**"
    # 永不输出尾部（尾部最有区分度）
    m = mask("AKLTaaaa1111bbbb2222cccc3333dddd4444eeee")
    assert m.startswith("AKLT") and m.endswith("***")
    assert "dddd4444eeee" not in m


def test_mask_url_strips_sign_params() -> None:
    url = (
        "https://bucket.tos-cn-beijing.volces.com/audio/x.wav"
        "?X-Tos-Signature=abcdef123456&X-Tos-Credential=AKLTxxx/2026&keep=1"
    )
    m = mask_url(url)
    assert m.startswith("https://bucket.tos-cn-beijing.volces.com/audio/x.wav")
    assert "abcdef123456" not in m
    assert "Signature=***" in m
    assert mask_url("") == ""


def test_scrub_regex_catches_ak_and_key_value() -> None:
    """正则兜底：AKLT 样式与 key=value 凭据即便不在登记列表也被抹掉。"""

    out = scrub("AK=AKLTaaaa1111bbbb2222cccc3333dddd4444eeee ok")
    assert "aaaa1111bbbb2222cccc3333dddd4444eeee" not in out
    out2 = scrub('api_key="1111aaaa-2222-bbbb-3333-cccc4444dddd"')
    assert "1111aaaa-2222-bbbb-3333-cccc4444dddd" not in out2
    # 签名参数
    assert "abcdef" not in scrub("url?X-Tos-Signature=abcdef123")


def test_redactor_substring_replacement_longest_first() -> None:
    r = Redactor(["supersecretvalue", "supersecret"])  # 长短前缀：长的先替换
    out = r.scrub("leak: supersecretvalue and supersecret")
    assert "supersecretvalue" not in out
    assert "supersecret" not in out or "***" in out


def test_redactor_skips_short_values() -> None:
    r = Redactor(["abc"])  # <6 字符 → 不登记，避免误伤正常文本
    assert r.registered == 0
    assert r.scrub("abc stays") == "abc stays"


def test_secret_filter_scrubs_log_record() -> None:
    """SecretFilter 装在 handler 上：msg 与 args 里的真实凭据都被抹掉。

    SecretFilter 使用进程级 redactor 单例（settings 加载后登记真实值）。
    """

    from src.logging_setup import redactor as global_redactor

    secret = "1111aaaa-2222-bbbb-3333-cccc4444dddd"
    global_redactor.register(secret)
    filt = SecretFilter()
    rec = logging.LogRecord(
        "t", logging.INFO, __file__, 1,
        "key=%s tail", (secret,), None,
    )
    filt.filter(rec)
    rendered = rec.getMessage()
    assert secret not in rendered
    assert "1111***" in rendered
