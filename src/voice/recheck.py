"""S2 分离复核 · 疑似错分检出（《05》§3.2 T-111）。

对每一句有嵌入的 utterance：
    own  = cos(emb, 本组中心)      —— 本组 = 该句所属 speaker_raw 的加权中心
    best = max over 其他组 cos(emb, 他组中心)
    best - own >= recheck_margin → 疑似错分，建议改派给 best 那组

⚠️ 这是「同一录音内两个 speaker 编号之间」的相对判断，与 ⑦ 认名阶段「跟声纹库比对」
   语义不同，别合并实现（《05》§6 坑 7：rematch 只认无人认领的组）。
⚠️ 中心只由 enrollable=1 的片段构成；本组一个可建库片段都没有 → 该组整组跳过（无依据）。
⚠️ 只标不改：检出结果写 utterances.recheck_flag，改派必须由用户点（绝不自动）
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

from src.constants import STAGE_RECHECK
from src.logging_setup import get_logger
from src.pipeline.events import make_event
from src.storage import repo_utterances
from src.storage.repo_speakers import blob_to_emb
from src.voice.centroid import cos, group_centroid
from src.voice.merge_hint import detect_over_separation
from src.voice.split import suggest_split

if TYPE_CHECKING:
    from src.config import Settings
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)


@dataclass
class Misassign:
    """一句「疑似错分」的完整依据（UI 要拿它显示「更像说话人N」并给出试听）。"""

    utterance_id: str
    seq: int
    own_raw: int
    suggest_raw: int
    own_cos: float
    best_cos: float
    delta: float
    start_ms: int
    end_ms: int
    text: str

    def to_json(self) -> dict[str, Any]:
        return {
            "utterance_id": self.utterance_id,
            "seq": self.seq,
            "speaker_raw": self.own_raw,
            "suggest_raw": self.suggest_raw,
            "own_cos": round(self.own_cos, 4),
            "best_cos": round(self.best_cos, 4),
            "delta": round(self.delta, 4),
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.text,
        }


def detect(
    utts: list[Any], centroids: dict[int, np.ndarray], margin: float
) -> list[Misassign]:
    """逐句比对组中心 → 疑似错分列表（按 delta 降序）。"""

    if len(centroids) < 2:
        return []  # 只有一个说话人，无所谓「错分」
    keys = sorted(centroids)
    found: list[Misassign] = []
    for u in utts:
        if not u.embedding:
            continue
        own_raw = int(u.speaker_raw)
        if own_raw not in centroids:
            continue
        vec = blob_to_emb(u.embedding)
        if vec is None:
            continue
        own = cos(vec, centroids[own_raw])
        best_raw, best = own_raw, own
        for k in keys:
            if k == own_raw:
                continue
            c = cos(vec, centroids[k])
            if c > best:
                best_raw, best = k, c
        if best_raw != own_raw and (best - own) >= margin:
            found.append(Misassign(
                utterance_id=u.id,
                seq=int(u.seq),
                own_raw=own_raw,
                suggest_raw=best_raw,
                own_cos=own,
                best_cos=best,
                delta=best - own,
                start_ms=int(u.start_ms),
                end_ms=int(u.end_ms),
                text=u.text,
            ))
    found.sort(key=lambda m: m.delta, reverse=True)
    return found


def run_project(
    project_id: str,
    settings: Settings,
    emit: Any = None,
) -> dict[str, Any]:
    """复核一个工程：算组中心 → 逐句检出 → 落 recheck_flag（幂等，先清后写）。

    三类结论一次给全（《05》§3.1 的作业返回口径）——
    错分只标不改；欠分离与过度分离都只是「建议」，是否动手由用户在界面上点。
    """

    rows = repo_utterances.all_by_project(project_id)
    by_raw: dict[int, list[Any]] = {}
    for r in rows:
        by_raw.setdefault(int(r.speaker_raw), []).append(r)
    centroids: dict[int, np.ndarray] = {}
    for raw, group in by_raw.items():
        c = group_centroid(group)
        if c is not None:
            centroids[raw] = c
    if emit is not None:
        emit(0.4, {"groups": len(centroids)})

    found = detect(rows, centroids, settings.recheck_margin)

    # 欠分离：逐组算 2-means 子中心余弦（纯本地、确定性），只统计不落库
    splits: list[dict[str, Any]] = []
    for raw, group in sorted(by_raw.items()):
        sug = suggest_split(group, cos_max=settings.split_cos, min_sec=settings.split_min_sec)
        if sug is not None:
            splits.append({"speaker_raw": int(raw), **sug.to_json()})
    merges = [h.to_json() for h in detect_over_separation(centroids, settings.merge_hint_cos)]
    if emit is not None:
        emit(
            0.7,
            {"flag_misassign": len(found), "suggest_split": len(splits)},
        )

    repo_utterances.clear_recheck_flags(project_id)
    for m in found:
        repo_utterances.set_recheck_flag(
            m.utterance_id, suggest_raw=m.suggest_raw, delta=round(m.delta, 4)
        )
    log.info(
        "分离复核 project=%s 组数=%d 疑似错分=%d 疑似两人组=%d 阈值=%.2f",
        project_id, len(centroids), len(found), len(splits), settings.recheck_margin,
    )
    return {
        "flag_misassign": len(found),
        "suggest_split": len(splits),
        "suggest_merge": len(merges),
        "groups": len(centroids),
        "items": [m.to_json() for m in found[:200]],
        "splits": splits,
        "merges": merges,
    }


async def run(ctx: TaskContext) -> dict[str, Any]:
    """编排器作业入口（与阶段函数同签名）。复核纯本地计算，零费用、不碰云端。"""

    def emit(ratio: float, detail: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):  # 进度事件失败不能拖垮复核
            ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, STAGE_RECHECK, ratio, detail))

    return run_project(ctx.project_id, ctx.settings, emit)
