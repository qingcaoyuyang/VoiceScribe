"""日志目录隔离门禁（N6：测试跑动绝不能污染生产 logs/voicescribe.log）。

曾经的 bug：Settings.log_dir 返回 CWD 相对的 ./logs，而 pytest 用的是 tmp data_dir，
结果每个用例的「DB 就绪」INFO 全被 RotatingFileHandler 写进了生产日志（实测 126 行）。
修复后 log_dir = data_dir.parent / "logs"，测试写 tmp，生产写 ./logs，容器写 /app/logs。
"""

from __future__ import annotations

import logging
from pathlib import Path

from src.config import Settings

REPO_LOG_FILE = Path(__file__).resolve().parents[1] / "logs" / "voicescribe.log"


def test_log_dir_follows_data_dir(tmp_path: Path) -> None:
    """tmp data_dir → tmp logs；生产 ./data → ./logs（与 start.sh 的 LOG_DIR 一致）。"""

    s = Settings(data_dir=tmp_path / "data")
    assert s.log_dir == tmp_path / "logs"
    assert Settings().log_dir == Path("logs")  # Path("./data").parent / "logs"
    # 容器：compose 设 VS_DATA_DIR=/app/data 并挂载 ./logs:/app/logs
    assert Settings(data_dir=Path("/app/data")).log_dir == Path("/app/logs")


def test_setup_logging_writes_only_to_data_sibling_dir(tmp_path: Path) -> None:
    """真实跑一次 setup_logging：文件落在 tmp，生产日志体积一字节不变。"""

    from src.logging_setup import setup_logging

    prod_before = REPO_LOG_FILE.stat().st_size if REPO_LOG_FILE.exists() else 0
    root = logging.getLogger()
    saved = list(root.handlers)
    try:
        s = Settings(data_dir=tmp_path / "data", speech_api_key="1111aaaa-2222-bbbb-3333-cccc4444dddd")
        log_file = setup_logging(s)
        assert log_file == tmp_path / "logs" / "voicescribe.log"
        assert log_file.parent == s.log_dir
        logging.getLogger("vs.test").info("这条只该进 tmp 日志 MARKER-7f3a")
        for h in root.handlers:
            h.flush()
        assert "MARKER-7f3a" in log_file.read_text(encoding="utf-8")
        # 凭据仍被脱敏（H6）
        assert "cccc4444" not in log_file.read_text(encoding="utf-8")
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()
        for h in saved:
            root.addHandler(h)

    prod_after = REPO_LOG_FILE.stat().st_size if REPO_LOG_FILE.exists() else 0
    assert prod_after == prod_before, "测试写动了生产日志"
    if REPO_LOG_FILE.exists():
        assert "MARKER-7f3a" not in REPO_LOG_FILE.read_text(encoding="utf-8")

