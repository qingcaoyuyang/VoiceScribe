#!/usr/bin/env python3
"""声纹向量落库无明文（T-161 验收）：扫 speakers / speaker_samples，凡不是密文即报错。

只认魔数，不解密 —— 密钥可以不在场。期望输出「0 命中」并退出码 0。
用法：uv run python scripts/verify_no_plaintext_embedding.py [db_path]
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

MAGIC = b"VSE1"
TARGETS = [("speakers", "center_embedding"), ("speaker_samples", "embedding")]


def scan(dbfile: Path) -> list[tuple[str, str]]:
    """返回明文行 [(表, id), ...]。"""

    con = sqlite3.connect(f"file:{dbfile}?mode=ro", uri=True)
    try:
        hits: list[tuple[str, str]] = []
        for table, col in TARGETS:
            rows = con.execute(f"SELECT id,{col} FROM {table} WHERE {col} IS NOT NULL")
            for rid, blob in rows:
                if not bytes(blob).startswith(MAGIC):
                    hits.append((table, str(rid)))
        return hits
    finally:
        con.close()


def main() -> int:
    dbfile = Path(sys.argv[1] if len(sys.argv) > 1 else "data/voicescribe.db")
    if not dbfile.exists():
        print(f"跳过：库不存在 {dbfile}")
        return 0
    hits = scan(dbfile)
    total = 0
    con = sqlite3.connect(f"file:{dbfile}?mode=ro", uri=True)
    try:
        for table, col in TARGETS:
            total += con.execute(f"SELECT count(*) FROM {table} WHERE {col} IS NOT NULL").fetchone()[0]
    finally:
        con.close()
    if hits:
        print(f"发现明文向量 {len(hits)} 行（共查 {total} 行）：")
        for table, rid in hits[:20]:
            print(f"  - {table}.{rid}")
        print("修复：重启一次服务让它跑 encrypt_legacy()，或检查主密钥是否可用。")
        return 1
    print(f"0 命中（共查 {total} 行，全部为密文 {MAGIC.decode()}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
