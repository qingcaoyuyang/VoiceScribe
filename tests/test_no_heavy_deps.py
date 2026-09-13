"""依赖纪律门禁（H2/D6：轻量、可离线、可容器化的个人工具）。

用户明确要求「使用稳定、操作简单、不遗留一堆服务」。本用例锁死技术栈边界：
  * 源码不 import 重型推理框架（torch / tensorflow / modelscope 等）——
    声纹只用 sherpa-onnx 的 CAM++ ONNX，CPU 可跑、体积小；
  * pyproject 不引入消息队列 / 分布式任务框架（redis/celery/rabbitmq/kafka/…）——
    队列是进程内 asyncio.Queue，单进程即可，无需外部中间件；
  * 全部第三方 import 都在 pyproject 声明的依赖白名单内（防止偷偷加重依赖）。
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"

HEAVY_IMPORTS = {
    "torch", "torchaudio", "torchvision", "tensorflow", "tf_keras", "keras",
    "modelscope", "funasr", "transformers", "paddle", "paddlespeech",
    "sklearn", "scipy", "librosa", "soundfile", "pandas",
}
BANNED_DEPS = {
    "redis", "celery", "rabbitmq", "pika", "kafka", "kafka-python",
    "confluent-kafka", "pika-stubs", "dramatiq", "huey", "rq", "dask",
    "ray", "minio", "boto3", "grpcio",
}
# 允许出现的顶层第三方包（其余 import 必须是标准库 / src.* / tests.*）
ALLOWED_TOP = {
    "fastapi", "uvicorn", "httpx", "numpy", "sherpa_onnx", "tos", "dotenv",
    "multipart", "python_multipart", "pytest", "starlette", "pydantic",
    # S6 T-161：AES-GCM 加密（API Key 与声纹向量落库）。标准库没有，且不该自己造 AES。
    # 已获用户确认的唯一新增依赖；macOS 有预编译 wheel，无后台服务。
    "cryptography",
    # S8 实时转写：ws 客户端。纯 Python，无后台服务、无额外端口（仍走同一个 8787）。
    "websockets",
}


def _iter_src_py() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts)


def _imports_of(path: Path) -> set[str]:
    """AST 收集顶层 import 的根包名（不执行代码，静态即可）。"""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_source_has_no_heavy_ml_frameworks() -> None:
    """声纹/转写全走 ONNX + 云端 API，源码不得出现重型框架 import。"""

    offenders: dict[str, set[str]] = {}
    for p in _iter_src_py():
        hit = _imports_of(p) & HEAVY_IMPORTS
        if hit:
            offenders[str(p.relative_to(REPO_ROOT))] = hit
    assert offenders == {}, f"源码引入重型依赖：{offenders}"


def test_pyproject_has_no_queue_or_middleware() -> None:
    """pyproject 依赖里不得出现消息队列/分布式框架（进程内队列足矣）。"""

    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = list(data["project"].get("dependencies", []))
    for group in data.get("dependency-groups", {}).values():
        deps += list(group)
    names = {re.split(r"[<>=!~\[ ]", d.strip())[0].lower() for d in deps if d.strip()}
    hit = names & BANNED_DEPS
    assert not hit, f"引入了中间件/队列依赖：{hit}"
    # 核心依赖确实在（防误删）
    for core in ("fastapi", "uvicorn", "numpy", "sherpa-onnx", "tos", "python-dotenv"):
        assert core in names, f"核心依赖缺失：{core}"


def test_all_third_party_imports_are_declared() -> None:
    """src 里所有非标准库、非 src/tests 的顶层包都在白名单内（防止隐性重依赖）。"""

    import sys

    stdlib = set(sys.stdlib_module_names)
    unknown: dict[str, set[str]] = {}
    for p in _iter_src_py():
        for root in _imports_of(p):
            if root in stdlib or root in {"src", "tests"}:
                continue
            if root not in ALLOWED_TOP:
                unknown.setdefault(str(p.relative_to(REPO_ROOT)), set()).add(root)
    assert unknown == {}, f"未声明/未预期的第三方 import：{unknown}"
