#!/usr/bin/env python3
"""S0 音频层瘦身迁移 CLI —— 清掉既有工程目录里多余的派生音频。

真正的判定与删除逻辑只有一份：src/storage/files.shrink_legacy_derived
（设置页 T-106 的「只保留必要切片」按钮走同一个函数，不另写一套）。

只删这三样（名字写死，其余一律不碰）：
  * audio_16k.wav   旧版归一化 PCM —— 体积是源的 2~4 倍，甚至与源逐字节重复
  * segments/       旧版逐句切片 —— 试听早已走 /segment 即时切片
  * peaks.json      波形缓存 —— 播放源换了，下次请求按新音源自动重算
安全兜底：若某工程目录里**没有** source.*，先把 audio_16k.wav 改名为 source.wav，
绝不留下「删完一个音频都没有」的工程；所有操作都限定在 data/projects/<pid>/ 之内。
同时把 DB 的 utterances.seg_path 置空（切片不存在了，路径必须失效）。

用法：
  .venv/bin/python scripts/shrink_projects.py --dry-run   # 只报告会删什么
  .venv/bin/python scripts/shrink_projects.py --apply     # 真正执行
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from src.storage.files import shrink_legacy_derived  # noqa: E402

PROJECTS = REPO / "data" / "projects"
DB_PATH = REPO / "data" / "voicescribe.db"


def mib(n: float) -> str:
    return f"{n / 1048576.0:8.1f}MB"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正执行删除（默认只预演）")
    ap.add_argument("--dry-run", action="store_true", help="只报告，不落盘（默认行为）")
    args = ap.parse_args()
    apply = bool(args.apply)

    if not PROJECTS.is_dir():
        print(f"找不到工程根目录：{PROJECTS}")
        return 2

    report = shrink_legacy_derived(PROJECTS, apply=apply)
    for it in report["projects"]:
        done = "已瘦身" if apply else "可瘦身"
        rename = it["rename"]
        print(
            f"{done} {it['project_id'][:8]}  {mib(it['before_bytes'])} → "
            f"{mib(it['before_bytes'] - it['freed_bytes'])}  删除 {it['delete']}"
            + (f" 改名 {rename}" if rename else "")
        )

    n_seg = 0
    if apply and report["file_count"] and DB_PATH.exists():
        conn = sqlite3.connect(DB_PATH)
        with conn:
            cur = conn.execute("UPDATE utterances SET seg_path = NULL WHERE seg_path IS NOT NULL")
            n_seg = int(cur.rowcount)
        conn.close()

    print("-" * 68)
    print(
        f"工程数 {report['project_count']}  总占用 {mib(report['before_bytes'])} → "
        f"{mib(report['after_bytes'])}（省 {report['freed_bytes'] / 1048576.0:.1f}MB）"
    )
    if apply:
        print(f"DB 置空 seg_path 的行数：{n_seg}")
    else:
        print("以上为预演。加 --apply 才真正执行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

