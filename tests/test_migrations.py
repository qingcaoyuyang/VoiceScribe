"""迁移完整性与幂等（《05》§8 / §10.4-4）。

两个断言主题：
  1. 新库建完即含全部 v2 列，且 migrations 表登记了全部迁移 id；
  2. 老库缺列时，重跑 init_db 会把列补回来（ALTER 路径真的走通），且重复执行不报错。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest


def test_expected_tables_match_schema() -> None:
    """健康检查的表清单必须与 schema.sql 的建表集合完全一致。"""

    from src.storage import db

    schema = db.SCHEMA_PATH.read_text(encoding="utf-8")
    schema_tables = set(re.findall(r"CREATE (?:VIRTUAL )?TABLE IF NOT EXISTS\s+(\w+)", schema))
    assert set(db.EXPECTED_TABLES) == schema_tables
    assert "glossary" in db.EXPECTED_TABLES
    assert "utterance_fts" in db.EXPECTED_TABLES


def test_fresh_db_has_all_migrations(tmp_db: Path) -> None:
    from src.storage import db

    ids = {r["id"] for r in db.query("SELECT id FROM migrations")}
    assert ids == {mid for mid, _ in db.MIGRATIONS}
    for table, col in [
        ("projects", "scene"),
        ("utterances", "recheck_flag"),
        ("utterances", "recheck_delta"),
        ("speaker_samples", "scene"),
        ("speakers", "role"),
        ("speakers", "org"),
        ("speakers", "enc_version"),
        ("tasks", "kind"),
        ("tasks", "ref_id"),
        # S9：思考深度档位 / 纪要版本号 / 每次生成的全部调用 id（审计）
        ("llm_providers", "reasoning_effort"),
        ("notes", "version"),
        ("notes", "call_ids_json"),
        # T-202：一版纪要两份产物（详细 notes_vN.md / 简洁 notes_vN_brief.md）+ 简洁版失败原因
        ("notes", "markdown_brief"),
        ("notes", "brief_error"),
        # S10：声纹属性（据以做更完整的人物画像）+ 标签两张表
        ("speakers", "gender"),
        ("speakers", "birthday"),
        ("speakers", "hobbies"),
        # S7-new：人物画像表（新表，新库直接建好；老库由 schema.sql 的 CREATE IF NOT EXISTS 补齐）
        ("speaker_profiles", "speaker_id"),
        ("speaker_profiles", "content_json"),
        ("speaker_profiles", "overrides_json"),
        ("speaker_profiles", "call_ids_json"),
    ]:
        cols = {r["name"] for r in db.query(f"PRAGMA table_info({table})")}
        assert col in cols, f"{table}.{col} 缺失"


def test_migration_backfills_dropped_column(tmp_db: Path) -> None:
    from src.storage import db

    # 人为把库退回 v1：删列 + 抹掉迁移登记，再启动一次
    db.execute("ALTER TABLE projects DROP COLUMN scene")
    db.execute("DELETE FROM migrations WHERE id='M-01'")

    db.close_thread_connection()
    db.init_db(tmp_db)  # 幂等：第二次执行不报错

    cols = {r["name"] for r in db.query("PRAGMA table_info(projects)")}
    assert "scene" in cols
    assert db.scalar("SELECT COUNT(*) FROM migrations WHERE id='M-01'") == 1


def test_migration_backup_never_overwrites_existing_bak(tmp_db: Path) -> None:
    """已有 .bak 时必须另存时间戳文件，不能删除用户原备份。"""

    from src.storage import db

    bak = tmp_db.with_suffix(tmp_db.suffix + ".bak")
    bak.write_bytes(b"user-owned-backup")
    db.execute("ALTER TABLE projects DROP COLUMN scene")
    db.execute("DELETE FROM migrations WHERE id='M-01'")

    db.close_thread_connection()
    db.init_db(tmp_db)

    assert bak.read_bytes() == b"user-owned-backup"
    backups = list(tmp_db.parent.glob(f"{bak.name}-*"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as con:
        assert con.execute("SELECT COUNT(*) FROM migrations").fetchone()[0] > 0


def _put_setting(key: str, value: str) -> None:
    from src.storage import db

    db.execute(
        "INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES(?,?,0)", (key, value)
    )


def test_s10_columns_and_tables_backfill_on_legacy_db(tmp_db: Path) -> None:
    """S10：把库退回「性别字段出现之前」的样子，重跑 init_db 要把列和两张标签表补回来。

    这条路径是线上那台库真正要走的路：25 条档案建库时根本没有 gender/birthday/hobbies，
    ALTER 必须能补列且默认值是空串（不是 NULL）—— 读取端到处判 None 是会漏的。
    """

    from src.storage import db

    # 先放一条「性别字段出现之前建的」档案，验证补列之后老数据读出来是空串
    db.execute(
        "INSERT INTO speakers(id,name,note,color,center_embedding,center_version,total_dur_ms,"
        "sample_count,model_version,first_seen_project,last_seen_project,owner_id,role,org,"
        "enc_version,archived,created_at,updated_at) "
        "VALUES('legacy-1','老档案','','#3B82F6',X'00',1,1000,1,'mv',NULL,NULL,'local','','',0,0,1,1)"
    )
    for col in ("gender", "birthday", "hobbies"):
        db.execute(f"ALTER TABLE speakers DROP COLUMN {col}")
    db.execute("DROP TABLE IF EXISTS speaker_tags")
    db.execute("DROP TABLE IF EXISTS tags")
    db.execute("DELETE FROM migrations WHERE id LIKE 'M-19%' OR id LIKE 'M-20%'")

    db.close_thread_connection()
    db.init_db(tmp_db)  # 幂等：重复执行不报错

    cols = {r["name"] for r in db.query("PRAGMA table_info(speakers)")}
    assert {"gender", "birthday", "hobbies"} <= cols
    tables = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"tags", "speaker_tags"} <= tables
    # 补列后默认值是空串：老档案读出来是「未填」，不是 None
    assert db.query_one("SELECT gender FROM speakers LIMIT 1")["gender"] == ""


def test_migration_tightens_legacy_auto_name_defaults(tmp_db: Path) -> None:
    """T-201：老库里显式落着**旧默认阈值** → 迁移把它们升级到新默认值。

    为什么必须有这条迁移：settings 表优先级高于 .env/代码默认值（H5 的代价），线上库
    早在历史上就把 auto_confirm_pct=0.6、auto_name_min_ms=1500 显式写进去了 —— 只改
    config.py 的默认值对老库完全无效，用户升级后依然会「莫名其妙被安上名字」。
    """

    from src.storage import db

    _put_setting("auto_confirm_pct", "0.6")
    _put_setting("auto_name_min_ms", "1500")
    db.execute("DELETE FROM migrations WHERE id IN ('M-15','M-16')")

    db.close_thread_connection()
    db.init_db(tmp_db)  # 重跑迁移（幂等：第二次不报错）

    assert db.scalar("SELECT value FROM settings WHERE key='auto_confirm_pct'") == "0.65"
    assert db.scalar("SELECT value FROM settings WHERE key='auto_name_min_ms'") == "3000"


def test_migration_keeps_user_tuned_thresholds(tmp_db: Path) -> None:
    """T-201：用户手动调过的值（非旧默认值）不被迁移「顺手纠正」。"""

    from src.storage import db

    _put_setting("auto_confirm_pct", "0.42")
    _put_setting("auto_name_min_ms", "999")
    db.execute("DELETE FROM migrations WHERE id IN ('M-15','M-16')")

    db.close_thread_connection()
    db.init_db(tmp_db)

    assert db.scalar("SELECT value FROM settings WHERE key='auto_confirm_pct'") == "0.42"
    assert db.scalar("SELECT value FROM settings WHERE key='auto_name_min_ms'") == "999"


def test_sample_orphans_are_cleaned_and_uniqueness_is_enforced(tmp_db: Path) -> None:
    """M-23：清工程/句子孤儿与重复样本，并用唯一索引守住后续写入。"""

    from src.storage import db

    db.execute(
        "INSERT INTO projects(id,name,source_path,source_kind,source_ext,status,"
        "created_at,updated_at) VALUES('p1','工程','p1/source.wav','audio','wav','created',1,1)"
    )
    db.execute(
        "INSERT INTO utterances(id,project_id,seq,start_ms,end_ms,text,speaker_raw,"
        "match_state) VALUES('u1','p1',0,0,1000,'你好',1,'new')"
    )
    db.execute(
        "INSERT INTO speakers(id,name,note,color,center_embedding,center_version,"
        "total_dur_ms,sample_count,model_version,owner_id,role,org,enc_version,"
        "archived,created_at,updated_at) VALUES('s1','甲','','#000',X'00',1,0,0,"
        "'mv','local','','',0,0,1,1)"
    )
    db.close_thread_connection()
    db.init_db(tmp_db)

    con = sqlite3.connect(tmp_db)
    try:
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("DROP INDEX IF EXISTS idx_samples_speaker_utterance")
        for sid in ("bad-p", "bad-u", "dup-1", "dup-2"):
            con.execute(
                "INSERT INTO speaker_samples(id,speaker_id,project_id,utterance_id,embedding,"
                "duration_ms,source,created_at) VALUES(?,?,?,?,X'00',1000,'user_created',1)",
                (
                    sid, "s1",
                    "missing" if sid == "bad-p" else "p1",
                    "u1" if sid == "dup-2" else ("missing" if sid == "bad-u" else None),
                ),
            )
        con.commit()
    finally:
        con.close()

    db.execute("DELETE FROM migrations WHERE id LIKE 'M-23%'")
    db.close_thread_connection()
    db.init_db(tmp_db)

    assert db.scalar("SELECT COUNT(*) FROM speaker_samples WHERE id LIKE 'bad-%'") == 0
    assert db.scalar(
        "SELECT COUNT(*) FROM speaker_samples WHERE utterance_id='u1'"
    ) == 1
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO speaker_samples(id,speaker_id,project_id,utterance_id,embedding,"
            "duration_ms,source,created_at) VALUES('dup-3','s1','p1','u1',X'00',1000,"
            "'user_created',2)"
        )


def test_diagnose_is_read_only_and_does_not_create_backup(tmp_db: Path) -> None:
    """诊断包不能通过 init_db 产生迁移或 .bak。"""

    from src import diag
    from src.config import Settings
    from src.storage import db

    bak = tmp_db.with_suffix(tmp_db.suffix + ".bak")
    bak.unlink(missing_ok=True)
    before = tmp_db.stat().st_mtime_ns
    assert not bak.exists()
    s = Settings(data_dir=tmp_db.parent, model_path=Path("missing.onnx"))
    db.close_thread_connection()
    before = tmp_db.stat().st_mtime_ns
    text = diag._database_text(s)
    assert "表齐全" in text
    assert tmp_db.stat().st_mtime_ns == before
    assert not bak.exists()


def test_connect_does_not_mask_original_error_with_rollback(tmp_db: Path) -> None:
    """无活动事务时抛错，connect() 不能再用 ROLLBACK 覆盖原始异常。"""

    from src.storage import db

    db.close_thread_connection()
    db.init_db(tmp_db)
    with pytest.raises(RuntimeError, match="original"), db.connect():
        raise RuntimeError("original")
