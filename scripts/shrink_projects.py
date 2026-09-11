#!/usr/bin/env python3
"""S0 音频层瘦身迁移：清掉既有工程目录里多余的派生音频。

只删这三样（名字写死，其余一律不碰）：
  * audio_16k.wav   旧版归一化 PCM —— 体积是源的 2~4 倍，甚至与源逐字节重复
  * segments/       旧版逐句切片 —— 试听早已走 /segment 即时切片，纯冗余的第二份实现
  * peaks.json      波形缓存 —— 播放源换了，下次请求按新音源自动重算
同时把 DB 的 utterances.seg_path 置空（切片不存在了，路径必须失效）。

安全兜底：若某工程目录里**没有** source.*，先把 audio_16k.wav 改名为 source.wav，
绝不留下「删完一个音频都没有」的工程。所有操作都限定在 data/projects/<pid>/ 之内。

用法：
  .venv/bin/python scripts/shrink_projects.py --dry-run   # 只报告会删什么
  .venv/bin/python scripts/shrink_projects.py --apply     # 真正执行
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

PROJECTS = REPO / "data" / "projects"
DB_PATH = REPO / "data" / "voicescribe.db"
LEGACY_AUDIO = "audio_16k.wav"
LEGACY_SEGMENTS = "segments"


def dir_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def mib(n: float) -> str:
    return f"{n / 1048576.0:8.1f}MB"


def plan(project_dir: Path) -> tuple[list[str], list[tuple[str, str]]]:
    """→ (将删除的相对路径, 将重命名的 (src, dst))。"""

    delete: list[str] = []
    rename: list[tuple[str, str]] = []
    legacy = project_dir / LEGACY_AUDIO
    if legacy.exists():
        if list(project_dir.glob("source.*")):
            delete.append(LEGACY_AUDIO)
        else:  # 唯一音源，改名保命，绝不删
            rename.append((LEGACY_AUDIO, "source.wav"))
    if (project_dir / LEGACY_SEGMENTS).is_dir():
        delete.append(LEGACY_SEGMENTS)
    if (project_dir / "peaks.json").exists():
        delete.append("peaks.json")
    return delete, rename


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正执行删除（默认只预演）")
    ap.add_argument("--dry-run", action="store_true", help="只报告，不落盘（默认行为）")
    args = ap.parse_args()
    apply = bool(args.apply)

    if not PROJECTS.is_dir():
        print(f"找不到工程根目录：{PROJECTS}")
        return 2

    before_total = dir_bytes(PROJECTS)
    root = PROJECTS.resolve()
    rows: list[tuple[str, int, int]] = []

    for pdir in sorted(p for p in PROJECTS.iterdir() if p.is_dir()):
        delete, rename = plan(pdir)
        if not delete and not rename:
            continue
        before = dir_bytes(pdir)
        if apply:
            for src, dst in rename:  # 兜底改名先做，再删
                (pdir / src).replace(pdir / dst)
            for rel in delete:
                target = (pdir / rel).resolve()
                if root not in target.parents:  # 越界保护（理论上不会发生）
                    raise SystemExit(f"拒绝越界操作：{target}")
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
            after = dir_bytes(pdir)
        else:  # 预演：把将删的体积扣掉，给出预计值
            freed = sum(
                dir_bytes(pdir / rel) if (pdir / rel).is_dir() else (pdir / rel).stat().st_size
                for rel in delete
            )
            after = before - freed
        rows.append((pdir.name, before, after))
        done = "已瘦身" if apply else "可瘦身"
        print(f"{done} {pdir.name[:8]}  {mib(before)} → {mib(after)}  删除 {delete}"
              + (f" 改名 {rename}" if rename else ""))

    after_total = before_total + sum(a - b for _n, b, a in rows)
    n_seg = 0
    if apply and DB_PATH.exists():
        conn = sqlite3.connect(DB_PATH)
        with conn:
            cur = conn.execute("UPDATE utterances SET seg_path = NULL WHERE seg_path IS NOT NULL")
            n_seg = int(cur.rowcount)
        conn.close()

    print("-" * 68)
    print(f"工程数 {len(rows)}  总占用 {mib(before_total)} → {mib(after_total)}"
          f"（省 {(before_total - after_total) / 1048576.0:.1f}MB）")
    if apply:
        print(f"DB 置空 seg_path 的行数：{n_seg}")
    else:
        print("以上为预演。加 --apply 才真正执行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
