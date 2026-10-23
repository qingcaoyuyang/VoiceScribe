"""知识库连接配置的数据访问（单例，凭据密文由路由层负责加解密）。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, fields
from typing import Any

from src.util.ids import now_sec


@dataclass
class KnowledgeConfigRow:
    id: int
    api_key_enc: bytes | None
    ak_enc: bytes | None
    sk_enc: bytes | None
    region: str
    endpoint: str
    collection_name: str
    project: str
    semantic_enabled: int
    rerank_enabled: int
    connection_status: str
    last_tested_at: int | None
    last_error_code: str
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> KnowledgeConfigRow:
        return cls(**{field.name: row[field.name] for field in fields(cls)})


def get_config() -> KnowledgeConfigRow | None:
    from src.storage import db

    row = db.query_one("SELECT * FROM knowledge_connector_config WHERE id=1")
    return KnowledgeConfigRow.from_row(row) if row else None


def save_config(
    *,
    api_key_enc: bytes | None,
    ak_enc: bytes | None,
    sk_enc: bytes | None,
    region: str,
    endpoint: str,
    collection_name: str,
    project: str,
    semantic_enabled: bool,
    rerank_enabled: bool,
    connection_status: str,
) -> KnowledgeConfigRow:
    """Upsert 单例配置；调用方负责加密凭据与合法性校验。"""

    from src.storage import db

    ts = now_sec()
    existing = get_config()
    if existing is None:
        db.execute(
            """INSERT INTO knowledge_connector_config(
                   id,api_key_enc,ak_enc,sk_enc,region,endpoint,collection_name,project,
                   semantic_enabled,rerank_enabled,connection_status,last_tested_at,
                   last_error_code,created_at,updated_at)
               VALUES(1,?,?,?,?,?,?,?,?,?,?,NULL,'',?,?)""",
            (
                api_key_enc,
                ak_enc,
                sk_enc,
                region,
                endpoint,
                collection_name,
                project,
                1 if semantic_enabled else 0,
                1 if rerank_enabled else 0,
                connection_status,
                ts,
                ts,
            ),
        )
    else:
        db.execute(
            """UPDATE knowledge_connector_config
                  SET api_key_enc=?, ak_enc=?, sk_enc=?, region=?, endpoint=?,
                      collection_name=?, project=?, semantic_enabled=?, rerank_enabled=?,
                      connection_status=?, updated_at=?
                WHERE id=1""",
            (
                api_key_enc,
                ak_enc,
                sk_enc,
                region,
                endpoint,
                collection_name,
                project,
                1 if semantic_enabled else 0,
                1 if rerank_enabled else 0,
                connection_status,
                ts,
            ),
        )
    row = get_config()
    assert row is not None
    return row


def update_preferences(
    *,
    semantic_enabled: bool,
    rerank_enabled: bool,
    collection_name: str,
    project: str,
) -> None:
    from src.storage import db

    db.execute(
        """UPDATE knowledge_connector_config
              SET semantic_enabled=?, rerank_enabled=?, collection_name=?, project=?, updated_at=?
            WHERE id=1""",
        (
            1 if semantic_enabled else 0,
            1 if rerank_enabled else 0,
            collection_name,
            project,
            now_sec(),
        ),
    )


def set_project(project: str) -> None:
    """自动识别项目后只更新目标字段，不碰凭据或连接状态。"""

    from src.storage import db

    db.execute(
        "UPDATE knowledge_connector_config SET project=?, updated_at=? WHERE id=1",
        (project, now_sec()),
    )


def set_test_status(status: str, *, error_code: str = "") -> None:
    from src.storage import db

    db.execute(
        """UPDATE knowledge_connector_config
              SET connection_status=?, last_tested_at=?, last_error_code=?, updated_at=?
            WHERE id=1""",
        (status, now_sec(), error_code, now_sec()),
    )


def reset_test_state(status: str = "untested") -> None:
    """凭据或目标库变化后，旧的连接测试结果不再可信。"""

    from src.storage import db

    db.execute(
        """UPDATE knowledge_connector_config
              SET connection_status=?, last_tested_at=NULL, last_error_code='', updated_at=?
            WHERE id=1""",
        (status, now_sec()),
    )


def delete_config() -> bool:
    from src.storage import db

    with db.transaction() as connection:
        return connection.execute("DELETE FROM knowledge_connector_config WHERE id=1").rowcount > 0


def raw_view(row: KnowledgeConfigRow | None) -> dict[str, Any]:
    """只含非敏感字段；凭据存在性由路由层补充。"""

    if row is None:
        return {
            "collection_name": "",
            "region": "cn-beijing",
            "endpoint": "api-knowledgebase.mlp.cn-beijing.volces.com",
            "project": "",
            "semantic_enabled": True,
            "rerank_enabled": True,
            "connection_status": "not_configured",
            "last_tested_at": None,
            "last_error_code": "",
        }
    return {
        "collection_name": row.collection_name,
        "region": row.region,
        "endpoint": row.endpoint,
        "project": row.project,
        "semantic_enabled": bool(row.semantic_enabled),
        "rerank_enabled": bool(row.rerank_enabled),
        "connection_status": row.connection_status,
        "last_tested_at": row.last_tested_at,
        "last_error_code": row.last_error_code,
    }
