"""脱敏工具（硬约定 H6：凭据只经 Settings，任何日志/异常/DB 字段不得含明文）。

两类用法：
1. 显式打码：mask() / mask_url() 用于日志与错误文案；
2. 兜底扫描：Redactor 持有「本机真实凭据值」集合，对任意文本做子串替换，
   防止某个未预料到的代码路径把 .env 的值带出去（TC-013 / 门禁 G2）。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import urlsplit, urlunsplit

# 预签名 URL 的签名参数名（TOS/S3 风格），出现即整段抹掉
_SIGN_PARAMS = re.compile(
    r"(?i)\b(X-Tos-Signature|X-Tos-Credential|X-Amz-Signature|X-Amz-Credential"
    r"|Signature|OSSAccessKeyId)\s*[=:]\s*[^&\s;'\"]+"
)

# 形如 AKLT... 的火山 AK、Bearer/Key 值
_AK_PATTERN = re.compile(r"\bAKLT[A-Za-z0-9]{8,}\b")
_UUID_KEY_PATTERN = re.compile(
    r"(?i)\b(X-Api-Key|api[_-]?key|access[_-]?key|secret[_-]?key|password|token)"
    r"\b(\s*[=:]\s*)(['\"]?)[A-Za-z0-9_\-\.]{6,}\3"
)


def mask(value: str, *, head: int = 4) -> str:
    """保留前 head 位，其余抹掉。永不输出尾部字符（尾部最有区分度）。

    >>> mask("1111aaaa-2222-bbbb-3333-cccc4444dddd")
    '1111***'
    """

    if not value:
        return ""
    if len(value) <= head:
        return "*" * len(value)
    return value[:head] + "***"


def mask_url(url: str) -> str:
    """预签名 URL 脱敏：保留 scheme/host/path，抹掉 query 中的签名与凭据参数。"""

    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:  # 畸形 URL 直接整体打码，不冒险
        return mask(url)
    query = _SIGN_PARAMS.sub(lambda m: m.group(0).split("=")[0] + "=***", parts.query)
    if parts.query:
        query = query or "***"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def scrub(text: str) -> str:
    """正则兜底：抹掉 AK 样式与常见 key=value 凭据。用于无法枚举真实值的场景。"""

    if not text:
        return text
    out = _AK_PATTERN.sub(lambda m: mask(m.group(0)), text)
    out = _UUID_KEY_PATTERN.sub(lambda m: m.group(1) + m.group(2) + "***", out)
    return _SIGN_PARAMS.sub(lambda m: m.group(0).split("=")[0] + "=***", out)


class Redactor:
    """持有真实凭据值的脱敏器（进程级单例，由 logging_setup 安装）。

    为什么需要它：正则只能识别「长得像密钥的东西」，而 API Key 是一个普通 UUID，
    正则抓不住。唯一可靠的办法是把本机真实值登记进来做子串替换（TC-008 同源思路）。
    """

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._secrets: set[str] = set()
        for s in secrets:
            self.register(s)

    def register(self, secret: str | None) -> None:
        """登记一个真实凭据值。太短的值（<6 字符）跳过，避免误伤正常文本。"""

        if secret and len(secret) >= 6:
            self._secrets.add(secret)

    @property
    def registered(self) -> int:
        return len(self._secrets)

    def scrub(self, text: str) -> str:
        if not text:
            return text
        out = text
        # 长值优先替换，避免短值是长值前缀时留下残片
        for s in sorted(self._secrets, key=len, reverse=True):
            if s in out:
                out = out.replace(s, mask(s))
        return scrub(out)
