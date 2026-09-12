#!/usr/bin/env python3
"""声纹评测（T-119 / TC-126）：Top-1 / FAR / 短句占比 / 待确认占比，按场景分列。"""

# 用法：
#   python scripts/eval_speakers.py --report /tmp/m8.md
#   python scripts/eval_speakers.py --leave-one-out --report /tmp/m8-loo.md
#   python scripts/eval_speakers.py --project <pid>
#
# 口径（离线、零云端调用）：
#   探针 = 每个工程里「已认名」（speaker_id 非空）的 speaker_raw 组中心；
#   画廊 = 声纹库当前中心的 L2 归一化矩阵；
#   --leave-one-out → 画廊剔除探针所在工程的样本后重算中心（避免自己喂自己；
#                     真值人因此掉出画廊的探针记「画廊缺人」并从分母剔除）；
#   Top-1 = state=AUTO 且认回真值人；FAR = state=AUTO 但认成别人（最危险的错）。

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from src.config import load_settings  # noqa: E402
from src.storage import repo_projects, repo_speakers, repo_utterances  # noqa: E402
from src.voice import matcher  # noqa: E402
from src.voice.centroid import group_centroid, l2_normalize, rebuild_centroid  # noqa: E402


def _gallery(settings: Any, exclude_pid: str | None) -> tuple[list[Any], np.ndarray]:
    """库中心矩阵；exclude_pid 非空 → 剔除该工程样本后重算（留一）。"""

    speakers, matrix = repo_speakers.active_centers()
    if not exclude_pid or not speakers:
        return list(speakers), matrix
    kept: list[Any] = []
    rows: list[np.ndarray] = []
    for sp in speakers:
        samples = [x for x in repo_speakers.list_samples(sp.id) if x.project_id != exclude_pid]
        if not samples:
            continue
        kept.append(sp)
        rows.append(l2_normalize(rebuild_centroid(samples)))
    if not kept:
        return [], np.zeros((0, 0), dtype=np.float32)
    return kept, np.asarray(rows, dtype=np.float32)


def _probes(pid: str) -> list[tuple[str, np.ndarray]]:
    """[(真值 speaker_id, 组中心)]，只取已认名且有可建库片段的组。"""

    by_raw: dict[int, list[Any]] = {}
    for r in repo_utterances.all_by_project(pid):
        by_raw.setdefault(int(r.speaker_raw), []).append(r)
    out: list[tuple[str, np.ndarray]] = []
    for group in by_raw.values():
        sid = next((r.speaker_id for r in group if r.speaker_id), None)
        center = group_centroid(group)
        if sid and center is not None:
            out.append((str(sid), center))
    return out


def _stat_bucket(
    settings: Any, projects: list[Any], leave_one_out: bool
) -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    """按场景分桶统计六项指标 + 全局短句占比。"""

    buckets: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    totals: dict[str, int] = defaultdict(int)
    for proj in projects:
        rows = repo_utterances.all_by_project(proj.id)
        if not rows:
            continue
        totals["utt"] += len(rows)
        totals["short"] += sum(1 for r in rows if not bool(r.enrollable))
        speakers, matrix = _gallery(settings, proj.id if leave_one_out else None)
        in_gallery = {sp.id for sp in speakers}
        b = buckets[str(proj.scene or "(未标场景)")]
        for truth, center in _probes(str(proj.id)):
            if truth not in in_gallery:
                b["gallery_miss"] += 1
                continue
            b["probes"] += 1
            res = matcher.match_one(center, matrix, speakers, settings)
            if res.state.value == "auto" and res.speaker_id == truth:
                b["top1"] += 1
            elif res.state.value == "auto":
                b["far"] += 1
            elif res.state.value == "candidate":
                b["candidate"] += 1
            else:
                b["new"] += 1
    return buckets, totals


def _pct(n: int, d: int) -> str:
    return f"{100.0 * n / d:.1f}%" if d else "-"


def _row(name: str, b: dict[str, int]) -> str:
    p = int(b["probes"])
    cells = [
        name, str(p), str(int(b["top1"])), _pct(int(b["top1"]), p),
        str(int(b["far"])), _pct(int(b["far"]), p), str(int(b["candidate"])),
        str(int(b["new"])), str(int(b["gallery_miss"])),
    ]
    return "| " + " | ".join(cells) + " |"


def _report(buckets: dict[str, dict[str, int]], totals: dict[str, int]) -> str:
    lines = [
        "| 场景 | 探针组 | Top-1 | Top-1 率 | FAR | FAR 率 | 待确认 | 新人 | 画廊缺人 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    agg: dict[str, int] = defaultdict(int)
    for scene in sorted(buckets):
        for k, v in buckets[scene].items():
            agg[k] += v
        lines.append(_row(scene, buckets[scene]))
    lines.append(_row("**合计**", agg))
    lines.append("")
    short, utt = int(totals["short"]), int(totals["utt"])
    lines.append(f"短句占比（enrollable=0）：{_pct(short, utt)}（{short}/{utt} 句）")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="声纹评测（离线，零云端调用）")
    ap.add_argument("--report", help="把 Markdown 表写到这个路径")
    ap.add_argument("--project", help="只看这个工程（默认全库）")
    ap.add_argument("--leave-one-out", action="store_true", help="画廊剔除探针所在工程的样本")
    args = ap.parse_args()
    settings = load_settings()
    if args.project:
        proj = repo_projects.get_project(args.project)
        if proj is None:
            print(f"工程不存在：{args.project}", file=sys.stderr)
            return 1
        projects = [proj]
    else:
        projects = repo_projects.list_projects(limit=1000)
    buckets, totals = _stat_bucket(settings, projects, args.leave_one_out)
    if not buckets:
        print("没有任何已认名的组可评测（先在工程里认名或建档）")
        return 0
    table = _report(buckets, totals)
    print(table)
    if args.report:
        head = f"# 声纹评测（留一={args.leave_one_out}）\n\n"
        Path(args.report).write_text(head + table + "\n", encoding="utf-8")
        print(f"已写入 {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
