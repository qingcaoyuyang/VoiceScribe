"""本机服务的入口守卫：Host 校验（挡 DNS rebinding）+ Origin 校验（挡本机 CSRF）。

为什么需要这两层（真实攻击面，不是理论洁癖）：
  1. **DNS rebinding**：用户打开恶意页面，页面把 evil.com 解析到 127.0.0.1，
     浏览器于是把「本机服务」当成 evil.com 上的资源去访问 —— 同源策略失效。
     这一条靠**校验 Host 头**拦住：rebind 后浏览器发来的 Host 是 evil.com，
     不在允许名单里，直接 400。Host 是浏览器按 URL 写的，页面改不了。
  2. **本机 CSRF（无 body 的简单请求）**：shrink?apply=true 这类请求没有 JSON body，
     属于「简单请求」，浏览器**不发预检**就能发出去；公网页面于是能静默触发
     删工程 / 清云端副本 / 抹声纹。这类请求的 Host 恰好是 127.0.0.1（合法），
     所以**只有 Origin/Referer 能拦**。规则：带 Origin/Referer 的一律要求它是
     本机来源；都不带则放行（同源导航、curl、原生客户端本就不带）。

两条规则都是「白名单 + 明确的中文报错」，返回统一错误信封，前端能直接 toast。
"""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Iterable, Sequence
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from src.constants import ErrorCode

# 恒允许的主机名（含 IPv6 回环的字面量与括号写法）。
#
# testserver 是 starlette TestClient 的默认 Host，放在这里是为了不改动十几处
# 测试夹具；它本身是**惰性**的：testserver 不是可注册的域名（没有对应的顶级域），
# 浏览器要发出 Host: testserver 得先解析这个名字，攻击者控制不了受害机的解析结果，
# 所以它不构成 DNS rebinding 的入口。
BUILTIN_HOSTS: tuple[str, ...] = ("127.0.0.1", "localhost", "::1", "0.0.0.0", "testserver")

# 只读方法无需 Origin 校验（GET 不改状态）
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def strip_port(host_header: str) -> str:
    """取主机名部分：127.0.0.1:8787 → 127.0.0.1；[::1]:8787 → ::1。"""

    h = (host_header or "").strip()
    if h.startswith("["):                      # [::1]:8787
        return h[1:].split("]", 1)[0].lower()
    return h.split(":", 1)[0].lower()


def host_allowed(host: str, allowed: Sequence[str], *, allow_ip_literals: bool) -> bool:
    """主机名是否在允许名单内。

    allow_ip_literals：VS_HOST=0.0.0.0（对局域网开放）时打开，这样同事用
    http://192.168.1.9:8787 能访问；DNS rebinding 必须借道**域名**（Host 头是
    攻击者的域名），所以放行 IP 字面量不会打开那条路。
    """

    if not host:
        return False
    if "*" in allowed:
        return True
    if host in allowed:
        return True
    if allow_ip_literals:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return False
        return True
    return False


def origin_allowed(origin: str, allowed: Sequence[str], *, allow_ip_literals: bool) -> bool:
    """Origin（或 Referer）是否为本机来源。

    只有 http/https 且主机名在允许名单内才算通过；null（沙箱 iframe、file://）
    一律拒绝 —— 它正是最该防的那一类。
    """

    parts = urlsplit(origin.strip())
    if parts.scheme not in ("http", "https"):
        return False
    return host_allowed((parts.hostname or "").lower(), allowed,
                        allow_ip_literals=allow_ip_literals)


def allowed_hosts_for(settings_extra: Iterable[str] = ()) -> tuple[str, ...]:
    """组装允许的主机名：内置本机名 + .env 里额外声明的（VS_ALLOWED_HOSTS）。"""

    out: list[str] = list(BUILTIN_HOSTS)
    for raw in settings_extra:
        name = strip_port(str(raw))
        if name and name not in out:
            out.append(name)
    return tuple(out)


class LocalOnlyGuard:
    """ASGI 中间件：先校验 Host，再对写操作校验 Origin。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_hosts: Sequence[str],
        allow_ip_literals: bool = False,
    ) -> None:
        self.app = app
        self.allowed_hosts = tuple(allowed_hosts)
        self.allow_ip_literals = allow_ip_literals

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        host = strip_port(headers.get("host", ""))
        if not host_allowed(host, self.allowed_hosts, allow_ip_literals=self.allow_ip_literals):
            await self._reject(scope, receive, send, kind="host", host=host)
            return

        if scope["type"] == "http" and scope.get("method", "GET") not in _SAFE_METHODS:
            origin = headers.get("origin")
            if origin is None:
                # 同源表单/导航可能只有 Referer；都没有 → 非浏览器客户端，放行
                origin = headers.get("referer")
            if origin is not None and not origin_allowed(
                origin, self.allowed_hosts, allow_ip_literals=self.allow_ip_literals
            ):
                await self._reject(scope, receive, send, kind="origin", origin=origin)
                return

        await self.app(scope, receive, send)

    async def _reject(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        kind: str,
        host: str = "",
        origin: str = "",
    ) -> None:
        if kind == "host":
            error_code = ErrorCode.BAD_HOST
            message = (
                f"请求的 Host（{host or '空'}）不在允许列表内。VoiceScribe 只服务本机，"
                "如果是想从局域网访问，请在 .env 里设 VS_ALLOWED_HOSTS=你的IP或域名 后重启"
            )
        else:
            error_code = ErrorCode.FORBIDDEN_ORIGIN
            message = (
                f"拒绝跨站写操作（Origin: {origin}）。VoiceScribe 只接受本机页面的改动，"
                "请直接打开 http://127.0.0.1:8787 操作"
            )

        if scope["type"] == "websocket":
            # 未 accept 先关：浏览器侧表现为握手失败（不进入业务逻辑）
            await receive()
            await send({"type": "websocket.close", "code": 1008, "reason": message[:120]})
            return

        body = json.dumps({
            "ok": False,
            "error_code": str(error_code),
            "message": message,
            "retryable": False,
            "detail": {},
        }, ensure_ascii=False).encode()
        await send({
            "type": "http.response.start",
            "status": 403 if kind == "origin" else 400,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": body})

