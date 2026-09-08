"""SQLite 连接管理、建表、迁移、WAL（T-005）。

单进程单库。连接用线程局部存储：编排器把 CPU 密集活丢到 executor，
每个线程各自一条连接，避免跨线程共享同一 sqlite3.Connection 触发检查。
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

from src.constants import SCHEMA_VERSION
from src.logging_setup import get_logger

log = get_logger(__name__)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_local = threading.local()
_db_path: Path | None = None
_lock = threading.Lock()

EXPECTED_TABLES: tuple[str, ...] = (
    "projects",
    "tasks",
    "speakers",
    "utterances",
    "speaker_samples",
    "merge_hints",
    "settings",
    "asr_calls",
)


def init_db(path: Path) -> None:
    """建库建表（幂等）。设置全局 db_path 并开启 WAL。"""

    global _db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    _db_path = path
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    con = _raw_connect(path)
    try:
        con.executescript(sql)
        con.commit()
    finally:
        con.close()
    # executescript 内的 PRAGMA 在部分驱动下不进 transaction，显式再确认一次
    with connect() as c:
        _ensure_meta(c)
        jm = c.execute("PRAGMA journal_mode").fetchone()[0]
        if str(jm).lower() != "wal":
            c.execute("PRAGMA journal_mode=WAL")
        log.info("DB 就绪 path=%s journal_mode=%s tables=%d", path, jm, len(EXPECTED_TABLES))


def _raw_connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def _ensure_meta(c: sqlite3.Connection) -> None:
    """迁移元表：记录 schema_version，为后续加列/改结构留位。"""

    c.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)")
    cur = c.execute("SELECT value FROM schema_meta WHERE key='version'")
    row = cur.fetchone()
    if row is None:
        c.execute(
            "INSERT INTO schema_meta(key,value) VALUES('version',?)", (str(SCHEMA_VERSION),)
        )


def get_db_path() -> Path:
    if _db_path is None:
        raise RuntimeError("DB 未初始化：请先调用 init_db()")
    return _db_path


def _thread_con() -> sqlite3.Connection:
    """线程局部连接：executor 里每个线程各自一条，避免跨线程共享触发检查。"""

    con = getattr(_local, "con", None)
    if con is None:
        con = _raw_connect(get_db_path())
        _local.con = con
    return con


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """线程局部连接（contextmanager 用法）。

    isolation_level=None（autocommit）下无需显式 commit；事务由 transaction() 控制。
    """

    con = _thread_con()
    try:
        yield con
    except Exception:
        con.execute("ROLLBACK")
        raise


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """显式事务：批量写入（352 句 / 1760 句）必须走这里，否则逐行 fsync 会很慢。"""

    with _lock:
        con = _thread_con()
        con.execute("BEGIN")
        try:
            yield con
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise


def query(sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    with connect() as c:
        return list(c.execute(sql, params).fetchall())


def query_one(sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
    with connect() as c:
        return cast("sqlite3.Row | None", c.execute(sql, params).fetchone())


def scalar(sql: str, params: tuple[Any, ...] = (), default: Any = None) -> Any:
    row = query_one(sql, params)
    if row is None:
        return default
    return row[0]


def execute(sql: str, params: tuple[Any, ...] = ()) -> int:
    """执行写语句，返回 lastrowid（对本项目的 TEXT 主键无意义，仅保持接口一致）。"""

    with transaction() as c:
        cur = c.execute(sql, params)
        return cur.lastrowid or 0


def executemany(sql: str, rows: list[tuple[Any, ...]]) -> None:
    if not rows:
        return
    with transaction() as c:
        c.executemany(sql, rows)


def list_tables() -> list[str]:
    rows = query("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    return [str(r["name"]) for r in rows]


def check_tables() -> dict[str, bool]:
    """健康检查用：8 张表是否齐全。"""

    have = set(list_tables())
    return {t: (t in have) for t in EXPECTED_TABLES}


def close_thread_connection() -> None:
    con = getattr(_local, "con", None)
    if con is not None:
        con.close()
        _local.con = None
