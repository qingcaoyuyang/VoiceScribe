"""入口：装配 app + 启动 uvicorn（单端口，H7/N6）。

两种用法等价：
    uv run python -m src.main          # 前台运行，Ctrl+C 停止
    ./start.sh                         # 后台运行 + PID 文件（内部也是调这里）

刻意不做的事：不加第二个端口、不起额外进程、不装守护服务 ——
用户明确要求「不要遗留一堆服务，滥用端口」（《01》§2.6 决策 D6）。
"""

from __future__ import annotations

import sys


def main() -> int:
    import uvicorn

    from src.config import ConfigError, load_settings
    from src.logging_setup import setup_logging

    try:
        s = load_settings()
    except ConfigError as exc:
        print(f"[启动失败] {exc}", file=sys.stderr)
        return 2
    setup_logging(s)
    print(f"[服务] http://{s.host}:{s.port}  （Ctrl+C 停止）", flush=True)
    uvicorn.run(
        "src.api.app:create_app",
        factory=True,
        host=s.host,
        port=s.port,
        log_level="warning",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
