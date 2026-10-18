"""FastAPI 实例、静态托管、路由注册（《01》§2.6：前后端同进程同端口）。

约束：H7 不新增端口、不新增常驻服务 —— 全部 31 条路径都挂在 8787 上。
"""

from __future__ import annotations

import os
import platform
import shutil
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy
import sherpa_onnx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.types import Scope

from src import __version__ as VS_VERSION
from src.api import (
    routes_audio,
    routes_glossary,
    routes_llm,
    routes_notes,
    routes_profiles,
    routes_projects,
    routes_realtime,
    routes_settings,
    routes_speakers,
    routes_tasks,
    routes_transcript,
)
from src.api.security import LocalOnlyGuard, allowed_hosts_for
from src.config import Settings, load_settings
from src.constants import ErrorCode
from src.logging_setup import get_logger, setup_logging
from src.pipeline.errors import VoiceScribeError
from src.state import AppState, set_current
from src.storage import db
from src.storage.files import UnsafeProjectId
from src.util.crypto import CryptoError

log = get_logger(__name__)

WEB_DIR = Path(__file__).resolve().parents[2] / "web"


class FreshStaticFiles(StaticFiles):
    """静态托管：一律回源校验，避免浏览器把旧 JS/CSS 一直留在本地。

    起因（真实故障）：前端改动后服务端发的确实已是新文件，但页面还是老样子。
    根因是没有 Cache-Control —— 浏览器于是按 Last-Modified 做「启发式缓存」，
    在一个不短的时间窗内直接吃本地副本，连问都不问服务端。

    no-cache 不等于「不缓存」：它要求每次带上 If-None-Match 问一次，
    没变就回 304（几乎零成本），变了就立刻拿到新内容。
    本地开发的正确取舍：宁可每次多一次 304，也不要让用户看到已经改掉的界面。
    """

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        # 200 与 304 两条分支都要带这个头，否则浏览器下次又失去校验依据。
        resp = super().file_response(full_path, stat_result, scope, status_code)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


def _ffmpeg_version() -> str | None:
    """ffmpeg 主版本号（健康检查用），不可用时返回 None。"""

    exe = shutil.which("ffmpeg")
    if not exe:
        return None
    try:
        import subprocess

        out = subprocess.run(
            [exe, "-version"], capture_output=True, text=True, timeout=10, check=False
        ).stdout
        head = out.split("\n", 1)[0] if out else ""
        # 'ffmpeg version 8.1 Copyright ...' → '8.1'
        toks = head.split()
        return toks[2] if len(toks) > 2 else (head or None)
    except Exception:
        return None


@lru_cache(maxsize=1)
def _git_rev() -> str | None:
    """当前代码的提交短 sha —— 界面右上角「v0.3.0 · 397059b」里的后半截。

    存在的意义只有一个：让人一眼看出**正在跑的这个进程**对应 GitHub 上的哪一版，
    而不用去猜「我刚才 push 的是不是这一份」。取不到就返回 None（没装 git、不是仓库、
    源码被打包拷走…），界面自动退化成只显示版本号，不因此让健康检查失败。

    缓存一次即可：进程活着期间代码不会变（本项目无热重载，改后端必须重启）。
    """

    import subprocess

    try:
        out = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parents[2]),
             "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    rev = (out.stdout or "").strip()
    return rev or None


def attach_pid_guard(app: FastAPI) -> None:
    """给 app 装上「工程 id 非法 → 404 信封」的 handler。

    单独抽出来是为了可测：路径白名单（storage/files.is_safe_pid）是纵深防御，
    平时被 DB 层的「工程不存在」挡在前面，只有专门的用例才走得到这里。
    """

    @app.exception_handler(UnsafeProjectId)
    async def _bad_pid(request: Request, exc: UnsafeProjectId) -> JSONResponse:
        """工程 id 长得不像 id（含 .. / 分隔符）→ 404，而不是 500。

        对调用方而言这与「工程不存在」无法区分、也不需要区分：路径参数本来就该是
        new_id() 生成的 hex。回 404 而不是 400，是为了不暴露「这个 id 被特殊处理了」。
        """

        log.warning("非法工程 id path=%s err=%s", request.url.path, exc)
        return JSONResponse(status_code=404, content={
            "ok": False,
            "error_code": str(ErrorCode.PROJECT_NOT_FOUND),
            "message": "工程不存在",
            "retryable": False,
            "detail": {},
        })


def create_app(settings: Settings | None = None) -> FastAPI:
    s = settings or load_settings()
    log_file = setup_logging(s)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db.init_db(s.db_path)
        # 启动对账只在 AppState.start() 里做一次（S5 T-151）：它同时负责把遗留任务续跑。
        # 这里若再对一次账，running 行会被先消费掉，续跑永远拿不到 rows（哑故障）。
        state = AppState(settings=s, log_file=log_file)
        await state.start()
        app.state.vs = state
        # S7-new2：把当前状态挂到进程内，供「已定稿 → 自动刷新画像」这类后台钩子取用。
        set_current(state)
        log.info(
            "VoiceScribe 启动 v%s port=%d data=%s ffmpeg=%s sherpa=%s",
            VS_VERSION,
            s.port,
            s.data_dir,
            _ffmpeg_version() or "缺失",
            sherpa_onnx.version,
        )
        try:
            yield
        finally:
            await state.stop()
            set_current(None)
            log.info("VoiceScribe 已停止")

    app = FastAPI(
        title="VoiceScribe",
        version=VS_VERSION,
        description="本地优先的录音转写 + 声纹认名工作台",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    attach_pid_guard(app)

    # 入口守卫（T-216）：Host 白名单挡 DNS rebinding，Origin 白名单挡跨站写操作
    # （shrink / tos-cleanup / 删工程这些「无 body 的简单请求」浏览器不预检就能发）。
    # 细节见 src/api/security.py 顶部说明。VS_HOST=0.0.0.0（对外）时才放行 IP 字面量。
    extra_hosts = [h for h in s.allowed_hosts.split(",") if h.strip()]
    app.add_middleware(
        LocalOnlyGuard,
        allowed_hosts=allowed_hosts_for(extra_hosts),
        allow_ip_literals=s.host in ("0.0.0.0", "::"),
    )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        """H8：任何未分类异常也返回统一结构，且不泄漏凭据（Redactor 已装在日志上）。"""

        log.exception("未处理异常 path=%s", request.url.path)
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error_code": str(ErrorCode.INTERNAL),
                "message": "服务内部错误，详见 logs/voicescribe.log",
            },
        )

    @app.exception_handler(VoiceScribeError)
    async def _vs_error(request: Request, exc: VoiceScribeError) -> JSONResponse:
        """业务异常 → 统一错误信封（H8）：error_code + 中文文案 + retryable。"""

        log.warning("业务异常 path=%s code=%s msg=%s", request.url.path, exc.error_code, exc.message)
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    @app.exception_handler(UnsafeProjectId)
    async def _bad_pid(request: Request, exc: UnsafeProjectId) -> JSONResponse:
        """工程 id 长得不像 id（含 .. / 分隔符）→ 404，而不是 500。

        对调用方而言这与「工程不存在」无法区分、也不需要区分：路径参数本来就该是
        new_id() 生成的 hex。回 404 而不是 400，是为了不暴露「这个 id 被特殊处理了」。
        """

        log.warning("非法工程 id path=%s err=%s", request.url.path, exc)
        return JSONResponse(status_code=404, content={
            "ok": False,
            "error_code": str(ErrorCode.PROJECT_NOT_FOUND),
            "message": "工程不存在",
            "retryable": False,
            "detail": {},
        })
    @app.exception_handler(CryptoError)
    async def _crypto_error(request: Request, exc: CryptoError) -> JSONResponse:
        """T-183：主密钥不可用时说人话 —— 用户能做的是恢复钥匙串或 data/.keyfile。"""

        log.error("主密钥不可用 path=%s", request.url.path)
        return JSONResponse(status_code=500, content={
            "ok": False,
            "error_code": str(ErrorCode.CRYPTO_UNAVAILABLE),
            "message": "主密钥不可用，加密数据打不开：请恢复 macOS 钥匙串条目或 data/.keyfile",
            "retryable": False,
        })

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        """请求体/查询参数不合 Pydantic 契约 → 也走统一信封（H8：不允许裸 422 detail 格式）。

        语义上是「用户可纠正的输入问题」，因此归 400 INVALID_REQUEST 而不是 422，
        与 resolve/改派/改名等手写校验保持同一个错误码口径（前端只需认一种）。
        回给前端的 detail 只带字段名与错误类型，不回原始输入（避免把大文件内容/凭据
        反射回浏览器）。
        """

        errs: list[dict[str, Any]] = []
        for e in exc.errors():
            loc = [str(x) for x in e.get("loc", ()) if x not in ("body", "query", "path")]
            errs.append({"field": ".".join(loc) or "(root)", "type": e.get("type", "")})
        log.warning("入参校验失败 path=%s fields=%s", request.url.path, errs)
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error_code": str(ErrorCode.INVALID_REQUEST),
                "message": "请求参数不合法，请检查后重试",
                "retryable": False,
                "detail": {"invalid_fields": errs},
            },
        )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        """P0 健康检查：db/model/ffmpeg/依赖全绿才算 ok（T-008 / TC-003）。"""

        st: AppState | None = getattr(app.state, "vs", None)
        cur_settings = st.settings if st else s
        model_ok = cur_settings.model_path.exists()
        tables_ok = all(db.check_tables().values()) if db_ok() else False
        ffv = _ffmpeg_version()
        queue = st.orchestrator.snapshot_all() if st else {}
        healthy = bool(model_ok and tables_ok and ffv)
        return {
            "status": "ok" if healthy else "degraded",
            "version": VS_VERSION,
            # 界面右上角显示「v0.3.0 · 397059b」，让「看到的版本」和 GitHub 上那一版一一对应。
            "git_rev": _git_rev(),
            "db": bool(tables_ok),
            "model": bool(model_ok),
            "model_version": cur_settings.model_version,
            "ffmpeg": ffv or False,
            "python": platform.python_version(),
            "sherpa_onnx": sherpa_onnx.version,
            "numpy": numpy.__version__,
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(),
            "port": cur_settings.port,
            "data_dir": str(Path(cur_settings.data_dir).resolve()),
            "credentials_configured": bool(
                cur_settings.speech_api_key and cur_settings.tos_ak and cur_settings.tos_bucket
            ),
            "queue": queue,
        }

    def db_ok() -> bool:
        try:
            return all(db.check_tables().values())
        except Exception:
            return False

    for router in (
        routes_projects.router,
        routes_glossary.router,
        routes_transcript.router,
        routes_audio.router,
        routes_speakers.router,
        routes_tasks.router,
        routes_settings.router,
        routes_llm.router,
        routes_notes.router,
        routes_profiles.router,
        routes_realtime.router,
    ):
        app.include_router(router)

    if WEB_DIR.is_dir():
        app.mount("/", FreshStaticFiles(directory=str(WEB_DIR), html=True), name="web")
    return app


# 供 uvicorn 以字符串方式引用：uvicorn src.api.app:app
def _default_app() -> FastAPI:
    return create_app()

# 刻意不在导入期构造 app。
# create_app() 内部会 load_settings() -> load_dotenv(.env, override=True)，
# 一旦任何测试进程 import 本模块，真实凭据就会被注入 os.environ 并污染后续用例
# （实测曾让 tests/test_config.py 的别名用例读到真 key）。改用 PEP 562 模块级
# __getattr__：只有真的取 app 属性时（uvicorn src.api.app:app）才构造一次。
_LAZY_APP: FastAPI | None = None


def __getattr__(name: str) -> Any:
    global _LAZY_APP
    if name == "app":
        if _LAZY_APP is None:
            _LAZY_APP = _default_app()
        return _LAZY_APP
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
