"""结构化日志 + 密钥脱敏过滤器（H6 / 门禁 G2）。

日志同时写 stdout 与 logs/voicescribe.log。所有 record 经 SecretFilter，
把本机真实凭据值替换为打码形式；异常栈（exc_info）也走同一过滤器 —— 
否则一次 traceback 就可能把 .env 的值带进日志文件。
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path
from typing import Final

from src.config import Settings
from src.util.secret import Redactor

LOG_FORMAT: Final[str] = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"
DATE_FORMAT: Final[str] = "%H:%M:%S"

# 进程级脱敏器：settings 加载后登记真实凭据值
redactor: Final[Redactor] = Redactor()


class SecretFilter(logging.Filter):
    """对消息与参数做脱敏。永远不抛异常（日志失败不能拖垮业务）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = redactor.scrub(record.msg)
            if record.args:
                if isinstance(record.args, dict):
                    record.args = {
                        k: redactor.scrub(v) if isinstance(v, str) else v
                        for k, v in record.args.items()
                    }
                else:
                    record.args = tuple(
                        redactor.scrub(a) if isinstance(a, str) else a for a in record.args
                    )
            if record.exc_text:
                record.exc_text = redactor.scrub(record.exc_text)
        except Exception:
            pass
        return True


class SecretFormatter(logging.Formatter):
    """格式化后再整体脱敏一次，覆盖 exc_info 渲染出的栈内容。"""

    def format(self, record: logging.LogRecord) -> str:
        return redactor.scrub(super().format(record))


def setup_logging(settings: Settings, *, force: bool = True) -> Path:
    """安装日志。返回日志文件路径。重复调用幂等（force=True 清掉旧 handler）。"""

    for secret in settings.secret_values():
        redactor.register(secret)

    log_dir: Path = settings.log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "voicescribe.log"

    root = logging.getLogger()
    if force:
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()
    root.setLevel(settings.log_level.upper())

    fmt = SecretFormatter(LOG_FORMAT, datefmt=DATE_FORMAT)
    filt = SecretFilter()

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    stream.addFilter(filt)
    root.addHandler(stream)

    # 轮转：单文件 5MB × 3，避免长期运行把磁盘塞满（N6：不给用户留麻烦）
    fileh = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    fileh.setFormatter(fmt)
    fileh.addFilter(filt)
    root.addHandler(fileh)

    # 第三方库降噪：uvicorn/httpx/tos 的 INFO 太吵
    for noisy in ("uvicorn.access", "httpx", "httpcore", "urllib3", "tos"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return log_file


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
