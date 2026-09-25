"""迁移完整性与幂等（《05》§8 / §10.4-4）。

两个断言主题：
  1. 新库建完即含全部 v2 列，且 migrations 表登记了全部迁移 id；
  2. 老库缺列时，重跑 init_db 会把列补回来（ALTER 路径真的走通），且重复执行不报错。
"""

from __future__ import annotations

from pathlib import Path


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
