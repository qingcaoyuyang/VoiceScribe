"""SQLite 连接管理、建表、迁移、WAL（T-005）。

单进程单库。连接用线程局部存储：编排器把 CPU 密集活丢到 executor，
每个线程各自一条连接，避免跨线程共享同一 sqlite3.Connection 触发检查。
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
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
    "utterance_translations",
    "speaker_samples",
    "merge_hints",
    "settings",
    "asr_calls",
    "migrations",
    "llm_providers",
    "llm_calls",
    "notes",
    "consents",
    "audit_log",
    "speaker_profiles",
    "tags",
    "speaker_tags",
    "project_tags",
    "project_tag_links",
    "glossary",
    "project_chapters",
    "entities",
    "utterance_entities",
    "utterance_fts",
    "knowledge_connector_config",
    "knowledge_index_state",
    "knowledge_index_docs",
    "pending_generation_dismissals",
)


# schema v1 → v2 增量迁移（《05》§8）。全部 ADD COLUMN / CREATE TABLE，
# 不改现有列、不重建表，因此回退代码不影响数据结构。
# ponytail: 幂等靠「重复列名静默跳过」，不逐列 PRAGMA 探查 —— 少一轮查询；
# schema.sql 已含全部新列（新库直接建好，老库靠 ALTER 补齐）。
MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("M-01", "ALTER TABLE projects ADD COLUMN scene TEXT NOT NULL DEFAULT ''"),
    ("M-02a", "ALTER TABLE utterances ADD COLUMN recheck_flag TEXT"),
    ("M-02b", "ALTER TABLE utterances ADD COLUMN recheck_delta REAL"),
    ("M-03", "ALTER TABLE speaker_samples ADD COLUMN scene TEXT"),
    ("M-04a", "ALTER TABLE speakers ADD COLUMN role TEXT NOT NULL DEFAULT ''"),
    ("M-04b", "ALTER TABLE speakers ADD COLUMN org TEXT NOT NULL DEFAULT ''"),
    ("M-05a", "ALTER TABLE tasks ADD COLUMN kind TEXT NOT NULL DEFAULT 'pipeline'"),
    ("M-05b", "ALTER TABLE tasks ADD COLUMN ref_id TEXT"),
    ("M-08", "ALTER TABLE speakers ADD COLUMN enc_version INTEGER NOT NULL DEFAULT 0"),
    # S9：Provider 收窄成 5 个必填项后，其余参数一律用「够用且安全」的默认值。
    # 旧的 max_tokens=4096 是思考型模型的陷阱 —— DeepSeek V4 默认开思考，
    # 思考内容会把 4096 吃光，正式回复变成空串（纪要「生成失败」的真凶）。
    ("M-09", "ALTER TABLE llm_providers ADD COLUMN reasoning_effort TEXT NOT NULL DEFAULT 'high'"),
    ("M-10", "UPDATE llm_providers SET max_tokens=32768 WHERE max_tokens<=4096"),
    # S9：纪要改成「模型直接回 Markdown」+ 版本号 + 每次生成的全部调用 id（审计）。
    ("M-11", "ALTER TABLE notes ADD COLUMN version INTEGER NOT NULL DEFAULT 1"),
    ("M-12", "ALTER TABLE notes ADD COLUMN call_ids_json TEXT NOT NULL DEFAULT '[]'"),
    (
        "M-13",
        "UPDATE notes SET version=(SELECT COUNT(*) FROM notes n2 WHERE n2.project_id=notes.project_id "
        "AND (n2.created_at<notes.created_at OR (n2.created_at=notes.created_at AND n2.rowid<=notes.rowid)))",
    ),
    # S7-new2：画像的版本轨迹（八维分数 + 语料量）。雷达图的「上一版虚线」与分数变化都读它。
    ("M-14", "ALTER TABLE speaker_profiles ADD COLUMN history_json TEXT NOT NULL DEFAULT '[]'"),
    # T-201：误认治理 —— 收紧「自动认名」的两道闸门。
    # 为什么必须改 settings 表而不是只改代码默认值：settings 表覆盖 .env（优先级最高），
    # 用户库里这两行是历史批量落库写的「旧默认值」，只改 config.py 的默认值对已存在的库
    # 完全无效（H5 的代价）。这里**只在值仍等于旧默认值时**升级，用户手动调过的值不动。
    # 幂等：跑过一次后值已是新值，条件不成立 → 不会重复覆盖。
    ("M-15", "UPDATE settings SET value='0.65' WHERE key='auto_confirm_pct' AND value='0.6'"),
    ("M-16", "UPDATE settings SET value='3000' WHERE key='auto_name_min_ms' AND value='1500'"),
    # T-202：一个纪要版本 = 两份产物（详细 + 简洁）。简洁版正文单独一列而不是新开一行，
    # 因为用户要的是「每一版都跑出详细纪要和简洁纪要」—— 版本号共享，清单上仍是一行一版。
    ("M-17", "ALTER TABLE notes ADD COLUMN markdown_brief TEXT"),
    ("M-18", "ALTER TABLE notes ADD COLUMN brief_error TEXT NOT NULL DEFAULT ''"),
    # S10：声纹属性（性别必填在业务层把关，列本身允许空串以兼容 25 条历史档案）+
    # 标签两张表。表的 CREATE 与 schema.sql 完全同文，重复执行是幂等的。
    ("M-19a", "ALTER TABLE speakers ADD COLUMN gender TEXT NOT NULL DEFAULT ''"),
    ("M-19b", "ALTER TABLE speakers ADD COLUMN birthday TEXT NOT NULL DEFAULT ''"),
    ("M-19c", "ALTER TABLE speakers ADD COLUMN hobbies TEXT NOT NULL DEFAULT ''"),
    (
        "M-20a",
        "CREATE TABLE IF NOT EXISTS tags (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
        "name_key TEXT NOT NULL, color TEXT NOT NULL DEFAULT '', "
        "created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)",
    ),
    ("M-20b", "CREATE UNIQUE INDEX IF NOT EXISTS idx_tags_name_key ON tags(name_key)"),
    (
        "M-20c",
        "CREATE TABLE IF NOT EXISTS speaker_tags (speaker_id TEXT NOT NULL, "
        "tag_id TEXT NOT NULL, created_at INTEGER NOT NULL, "
        "PRIMARY KEY (speaker_id, tag_id))",
    ),
    ("M-20d", "CREATE INDEX IF NOT EXISTS idx_speaker_tags_tag ON speaker_tags(tag_id)"),
    # S11（T-232）：工程标签。工程越攒越多之后，「在列表里找到那个工程」是主要成本。
    # 与声纹标签分成两张表（语义域与计数口径都不同，见 schema.sql 注释），
    # 但「同名归一」复用 repo_speakers.name_key 这一把尺子。
    (
        "M-21a",
        "CREATE TABLE IF NOT EXISTS project_tags (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
        "name_key TEXT NOT NULL, color TEXT NOT NULL DEFAULT '', "
        "created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)",
    ),
    ("M-21b", "CREATE UNIQUE INDEX IF NOT EXISTS idx_project_tags_name_key ON project_tags(name_key)"),
    (
        "M-21c",
        "CREATE TABLE IF NOT EXISTS project_tag_links (project_id TEXT NOT NULL, "
        "tag_id TEXT NOT NULL, created_at INTEGER NOT NULL, "
        "PRIMARY KEY (project_id, tag_id))",
    ),
    ("M-21d", "CREATE INDEX IF NOT EXISTS idx_project_tag_links_tag ON project_tag_links(tag_id)"),
    # v0.16.0：术语表从「每工程一份」升级为「全系统共用一套」。
    # 建表 + 把历史上散在各工程 hotwords_json 里的词**合并**进新表（去重保序），
    # 只做一次数据搬迁，不动 projects.hotwords_json 列本身（导出 .vsproj 还在读它，
    # 见 merge.py:142；老 .vsproj 导进来也还能落地）。
    (
        "M-22a",
        "CREATE TABLE IF NOT EXISTS glossary (id TEXT PRIMARY KEY, term TEXT NOT NULL, "
        "name_key TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0, "
        "created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)",
    ),
    ("M-22b", "CREATE UNIQUE INDEX IF NOT EXISTS idx_glossary_name_key ON glossary(name_key)"),
    (
        "M-22c",
        # json_each 展开每个工程的 hotwords_json，ROW_NUMBER 按「工程创建时间 → 工程内原顺序」
        # 给词排下发顺序；同名（常见：两个工程都填了「颖总」）由 OR IGNORE + 唯一索引收敛，
        # 先出现的那条胜出。长度规则与下发口径一致（2~10 字符），历史脏词不留进新表。
        "INSERT OR IGNORE INTO glossary(id,term,name_key,seq,created_at,updated_at) "
        "SELECT lower(hex(randomblob(16))), j.value, lower(trim(j.value)), "
        "       ROW_NUMBER() OVER (ORDER BY p.created_at, p.rowid, j.key) - 1, "
        "       strftime('%s','now'), strftime('%s','now') "
        "FROM projects p, json_each(p.hotwords_json) j "
        "WHERE json_valid(p.hotwords_json) "
        "  AND length(replace(trim(j.value),' ','')) BETWEEN 2 AND 10",
    ),
    # v0.16.12 数据治理：先清历史孤儿/重复样本，再建立数据库级约束。
    # 顺序不能反：旧库里真实存在 24 个工程孤儿、36 个句子孤儿；直接加唯一索引会失败。
    (
        "M-23a",
        "DELETE FROM speaker_samples "
        "WHERE project_id IS NOT NULL AND project_id NOT IN (SELECT id FROM projects)",
    ),
    (
        "M-23b",
        "DELETE FROM speaker_samples "
        "WHERE utterance_id IS NOT NULL AND utterance_id NOT IN (SELECT id FROM utterances)",
    ),
    (
        "M-23c",
        "DELETE FROM speaker_samples WHERE id NOT IN ("
        "  SELECT id FROM speaker_samples s1 WHERE utterance_id IS NOT NULL "
        "  AND EXISTS (SELECT 1 FROM speaker_samples s2 "
        "              WHERE s2.speaker_id=s1.speaker_id AND s2.utterance_id=s1.utterance_id "
        "              AND (s2.created_at<s1.created_at "
        "                   OR (s2.created_at=s1.created_at AND s2.rowid<=s1.rowid))) "
        "  UNION ALL SELECT id FROM speaker_samples WHERE utterance_id IS NULL"
        ")",
    ),
    (
        "M-23d",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_samples_speaker_utterance "
        "ON speaker_samples(speaker_id, utterance_id) WHERE utterance_id IS NOT NULL",
    ),
    (
        "M-23e",
        "UPDATE speakers SET sample_count=("
        "  SELECT COUNT(*) FROM speaker_samples s "
        "  WHERE s.speaker_id=speakers.id AND s.revoked=0"
        "), total_dur_ms=("
        "  SELECT COALESCE(SUM(duration_ms),0) FROM speaker_samples s "
        "  WHERE s.speaker_id=speakers.id AND s.revoked=0"
        ")",
    ),
    # A2 双语逐字稿：工程级开关/目标语言 + 独立译文表。
    # 表结构必须与 schema.sql 同文；新库虽已直接建好，仍走 CREATE IF NOT EXISTS 登记迁移。
    (
        "M-24a",
        "ALTER TABLE projects ADD COLUMN translation_enabled INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "M-24b",
        "ALTER TABLE projects ADD COLUMN translation_lang TEXT NOT NULL DEFAULT 'en'",
    ),
    (
        "M-24c",
        "CREATE TABLE IF NOT EXISTS utterance_translations ("
        "utterance_id TEXT NOT NULL REFERENCES utterances(id) ON DELETE CASCADE, "
        "project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, "
        "lang TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', "
        "source_hash TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', "
        "provider_id TEXT, model TEXT, error TEXT NOT NULL DEFAULT '', "
        "updated_at INTEGER NOT NULL, PRIMARY KEY (utterance_id, lang))",
    ),
    (
        "M-24d",
        "CREATE INDEX IF NOT EXISTS idx_translations_project "
        "ON utterance_translations(project_id, lang, status)",
    ),
    # B 迭代：FTS5 全文索引（trigram 对中文友好）+ 章节 + 轻量实体。
    (
        "M-25a",
        "CREATE VIRTUAL TABLE IF NOT EXISTS utterance_fts USING fts5("
        "text, content='utterances', content_rowid='rowid', tokenize='trigram')",
    ),
    (
        "M-25b",
        "CREATE TRIGGER IF NOT EXISTS utterances_fts_ai AFTER INSERT ON utterances BEGIN "
        "INSERT INTO utterance_fts(rowid, text) VALUES (new.rowid, new.text); END",
    ),
    (
        "M-25c",
        "CREATE TRIGGER IF NOT EXISTS utterances_fts_ad AFTER DELETE ON utterances BEGIN "
        "INSERT INTO utterance_fts(utterance_fts, rowid, text) "
        "VALUES ('delete', old.rowid, old.text); END",
    ),
    (
        "M-25d",
        "CREATE TRIGGER IF NOT EXISTS utterances_fts_au AFTER UPDATE OF text ON utterances BEGIN "
        "INSERT INTO utterance_fts(utterance_fts, rowid, text) "
        "VALUES ('delete', old.rowid, old.text); "
        "INSERT INTO utterance_fts(rowid, text) VALUES (new.rowid, new.text); END",
    ),
    (
        "M-25e",
        "INSERT INTO utterance_fts(utterance_fts) VALUES('rebuild')",
    ),
    (
        "M-25f",
        "CREATE INDEX IF NOT EXISTS idx_tasks_status_started ON tasks(status, started_at DESC)",
    ),
    (
        "M-26a",
        "CREATE TABLE IF NOT EXISTS project_chapters ("
        "id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, "
        "idx INTEGER NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', "
        "start_seq INTEGER NOT NULL, end_seq INTEGER NOT NULL, "
        "start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, "
        "start_utterance_id TEXT, method TEXT NOT NULL DEFAULT 'local', "
        "created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, UNIQUE(project_id, idx))",
    ),
    (
        "M-26b",
        "CREATE INDEX IF NOT EXISTS idx_chapters_project ON project_chapters(project_id, idx)",
    ),
    (
        "M-27a",
        "CREATE TABLE IF NOT EXISTS entities ("
        "id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, "
        "name_key TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, "
        "UNIQUE(kind, name_key))",
    ),
    (
        "M-27b",
        "CREATE INDEX IF NOT EXISTS idx_entities_name ON entities(name_key)",
    ),
    (
        "M-27c",
        "CREATE TABLE IF NOT EXISTS utterance_entities ("
        "utterance_id TEXT NOT NULL REFERENCES utterances(id) ON DELETE CASCADE, "
        "entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE, "
        "project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, "
        "start_ms INTEGER NOT NULL, created_at INTEGER NOT NULL, "
        "PRIMARY KEY(utterance_id, entity_id))",
    ),
    (
        "M-27d",
        "CREATE INDEX IF NOT EXISTS idx_utt_entities_entity "
        "ON utterance_entities(entity_id, project_id)",
    ),
    (
        "M-27e",
        "CREATE INDEX IF NOT EXISTS idx_utt_entities_project "
        "ON utterance_entities(project_id, entity_id)",
    ),
    (
        "M-28a",
        "CREATE TABLE IF NOT EXISTS knowledge_connector_config ("
        "id INTEGER PRIMARY KEY CHECK (id=1), api_key_enc BLOB, ak_enc BLOB, sk_enc BLOB, "
        "region TEXT NOT NULL DEFAULT 'cn-beijing', "
        "endpoint TEXT NOT NULL DEFAULT 'api-knowledgebase.mlp.cn-beijing.volces.com', "
        "collection_name TEXT NOT NULL DEFAULT '', "
        "project TEXT NOT NULL DEFAULT '', semantic_enabled INTEGER NOT NULL DEFAULT 1, "
        "rerank_enabled INTEGER NOT NULL DEFAULT 1, "
        "connection_status TEXT NOT NULL DEFAULT 'not_configured', last_tested_at INTEGER, "
        "last_error_code TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, "
        "updated_at INTEGER NOT NULL)",
    ),
    # v0.19：章节从「本地停顿切分」升级为「整篇语义整理」。明细事项单独落 JSON，
    # 标题/概述仍走文本列，点击章节定位所需的时间与句号字段保持原样。
    (
        "M-29a",
        "ALTER TABLE project_chapters ADD COLUMN points_json TEXT NOT NULL DEFAULT '[]'",
    ),
    # v0.21：会议逐字稿 → Viking 云端索引。文档版本表保留失败/旧版审计；
    # state 表只记当前活动文档，新版本成功后才切换。
    (
        "M-30a",
        "CREATE TABLE IF NOT EXISTS knowledge_index_state ("
        "project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE, "
        "collection_name TEXT NOT NULL DEFAULT '', active_doc_id TEXT NOT NULL DEFAULT '', "
        "generation INTEGER NOT NULL DEFAULT 0, content_hash TEXT NOT NULL DEFAULT '', "
        "status TEXT NOT NULL DEFAULT 'not_indexed', progress REAL NOT NULL DEFAULT 0, "
        "error TEXT NOT NULL DEFAULT '', last_synced_at INTEGER, updated_at INTEGER NOT NULL)",
    ),
    (
        "M-30b",
        "CREATE INDEX IF NOT EXISTS idx_knowledge_index_state_status "
        "ON knowledge_index_state(status, updated_at DESC)",
    ),
    (
        "M-30c",
        "CREATE TABLE IF NOT EXISTS knowledge_index_docs ("
        "doc_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, "
        "collection_name TEXT NOT NULL, generation INTEGER NOT NULL, content_hash TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'preparing', cloud_status INTEGER, "
        "progress REAL NOT NULL DEFAULT 0, tos_key TEXT NOT NULL DEFAULT '', "
        "cleanup_status TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', "
        "created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, "
        "UNIQUE(project_id, collection_name, generation))",
    ),
    (
        "M-30d",
        "CREATE INDEX IF NOT EXISTS idx_knowledge_index_docs_project "
        "ON knowledge_index_docs(project_id, created_at DESC)",
    ),
    (
        "M-30e",
        "CREATE INDEX IF NOT EXISTS idx_knowledge_index_docs_status "
        "ON knowledge_index_docs(status, updated_at DESC)",
    ),
    # v0.23：待生成任务取消。只存“用户不想再看到当前这一版候选”的指纹；
    # 新工程/新增确认语料会改变指纹，从而让任务自动重新出现，不丢业务事实。
    (
        "M-31a",
        "CREATE TABLE IF NOT EXISTS pending_generation_dismissals ("
        "candidate_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, "
        "created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)",
    ),
    # v0.31：清洗确认状态。样本入库即「待确认」，用户听过并确认「这就是本人」后才写
    # confirmed_at。用户原话：「进去以后看到所有的条数都是已核对……应该有一个待确认和已确认」。
    # 旧版「已核对」按钮只写审计日志、不留状态，所以每次打开都是全量，条数一多就没法做。
    # 存量行保持 NULL = 待确认，符合「入库以后都是待确认」的口径。
    ("M-32", "ALTER TABLE speaker_samples ADD COLUMN confirmed_at INTEGER"),
)


def _apply_migrations(con: sqlite3.Connection, *, backup: bool = True) -> list[str]:
    """按序执行未应用的迁移，返回本次新应用的 id 列表。幂等，可重复调用。"""

    con.execute(
        "CREATE TABLE IF NOT EXISTS migrations (id TEXT PRIMARY KEY, applied_at INTEGER NOT NULL)"
    )
    done = {str(r[0]) for r in con.execute("SELECT id FROM migrations").fetchall()}
    pending = [(mid, sql) for mid, sql in MIGRATIONS if mid not in done]
    if not pending:
        return []
    if backup:
        _backup_db(con)
    applied: list[str] = []
    for mid, sql in pending:
        try:
            con.execute(sql)
        except sqlite3.OperationalError as exc:
            # 新库由 schema.sql 直接建好全部列 → ADD COLUMN 报「重复列名」，视为已应用
            if "duplicate column name" not in str(exc).lower():
                raise
        con.execute(
            "INSERT OR REPLACE INTO migrations(id,applied_at) VALUES(?,strftime('%s','now'))",
            (mid,),
        )
        applied.append(mid)
    log.info("DB 迁移完成：%s", ",".join(applied))
    return applied


def _backup_db(con: sqlite3.Connection) -> None:
    """迁移前落一份备份；已有 .bak 时改用带时间戳的新文件，绝不覆盖旧备份。"""

    path = get_db_path()
    bak = path.with_suffix(path.suffix + ".bak")
    if bak.exists():
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        bak = bak.with_name(f"{bak.name}-{stamp}")
    try:
        con.execute("VACUUM INTO ?", (str(bak),))
    except sqlite3.Error as exc:  # 备份失败不阻塞启动，但必须留痕
        log.warning("迁移前备份失败（继续执行）：%s", exc)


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
        _apply_migrations(c)
        jm = c.execute("PRAGMA journal_mode").fetchone()[0]
        if str(jm).lower() != "wal":
            c.execute("PRAGMA journal_mode=WAL")
        # 存量无颜色标签补色（标签自动配色是后加的能力，老库里的标签 color 为空串）。
        # 放在这里而不是迁移里：选色要跑色差计算，SQL 表达不出来（详见 backfill_colors 注释）。
        # 幂等且是「十几个标签」的量级，每次启动顺手补齐即可。
        from src.storage import repo_project_tags

        filled = repo_project_tags.backfill_colors()
        log.info(
            "DB 就绪 path=%s journal_mode=%s tables=%d tag_colors_filled=%d",
            path,
            jm,
            len(EXPECTED_TABLES),
            filled,
        )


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
        # autocommit 连接通常没有活动事务；无条件 ROLLBACK 会用
        # 「cannot rollback - no transaction is active」覆盖真正异常。
        if con.in_transaction:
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
            if con.in_transaction:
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
    """健康检查用：EXPECTED_TABLES 中的表是否齐全（与 schema.sql 保持一致）。"""

    have = set(list_tables())
    return {t: (t in have) for t in EXPECTED_TABLES}


def close_thread_connection() -> None:
    con = getattr(_local, "con", None)
    if con is not None:
        con.close()
        _local.con = None
