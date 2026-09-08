"""⑦ Match：整工程声纹认名（T-038/T-040，《03》§3.5 + 《01》§6.2/§6.3）。

职责边界（H4/H5/H10）：
  * 比对只用 speakers.center_embedding（绝不遍历 speaker_samples 取 max）
  * 阈值只从 Settings 读
  * 本阶段可以写库（repo_*），但只经 repo_* 接口，不出现 SQL

三档结论（《01》§6.2 伪代码）：
  best >= threshold_high        → auto      自动认名 + 自动入库样本（越用越准）
  threshold_low <= best < high  → candidate 待用户确认（附 Top-K 候选与 softmax 百分比）
  best <  threshold_low         → new       新说话人，等用户标注建档
  组内 <min_seg_sec 的短片段     → short_follow 继承本组结论（M4/TC-053）

⚠️ candidate/new 阶段**不建档**：建档由用户标注触发（《01》§6.3 第二行），
   否则声纹库会被一堆「说话人1/说话人2」污染。
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import numpy as np

from src.constants import MatchState, SampleSource, Stage
from src.logging_setup import get_logger
from src.pipeline.events import make_event
from src.storage import repo_projects, repo_speakers, repo_utterances
from src.storage.repo_speakers import blob_to_emb
from src.util.ids import new_id
from src.voice import matcher
from src.voice.centroid import incremental_update, weighted_centroid
from src.voice.merge_hint import detect_over_separation

if TYPE_CHECKING:
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)

# 自动认名时每人每工程最多入库的样本数：样本只用于审计与全量重算（不参与比对），
# 取「时长×质量」最高的若干段已足够稳定，同时避免声纹库随工程数线性膨胀。
AUTO_ENROLL_MAX_SAMPLES = 12


async def run(ctx: TaskContext) -> dict[str, Any]:
    """→ detail：各档句数、认名人数、过度分离提示数。"""

    rows = repo_utterances.all_by_project(ctx.project_id)
    if not rows:
        log.warning("工程无逐字稿，跳过认名 project=%s", ctx.project_id)
        return {"matched": 0, "states": {}, "merge_hints": 0}

    speakers, centers = repo_speakers.active_centers()
    _emit(ctx, 0.1, {"library_size": len(speakers)})

    # 空库（第一个工程）：全部判 NEW，等用户标注建档 —— 这是设计内路径，不是错误
    results = matcher.match_project(rows, centers, speakers, ctx.settings)
    _emit(ctx, 0.5, {"groups": len(results)})

    by_raw: dict[int, list[Any]] = {}
    for r in rows:
        by_raw.setdefault(int(r.speaker_raw), []).append(r)

    states: dict[str, int] = {s.value: 0 for s in MatchState}
    named_groups = 0
    for raw in sorted(results):
        res = results[raw]
        group = by_raw.get(raw, [])
        has_long = any(bool(r.enrollable) and r.embedding for r in group)
        cand = [c.to_json() for c in res.candidates]

        # 长片段：写本组结论
        repo_utterances.bulk_update_match(
            ctx.project_id,
            raw,
            speaker_id=res.speaker_id,
            match_state=res.state,
            confidence=res.confidence,
            candidates=cand,
        )
        # 短片段：继承本组结论但状态记为 short_follow（UI 显示「跟随同组」而非「新人」）
        # ⚠️ 组内一条长片段都没有时不覆盖 —— 否则整组会被抹成 short_follow，
        #    用户在待确认列表里再也看不到这个说话人。
        if has_long:
            repo_utterances.bulk_update_match(
                ctx.project_id,
                raw,
                speaker_id=res.speaker_id,
                match_state=MatchState.SHORT_FOLLOW,
                confidence=res.confidence,
                candidates=cand,
                only_short=True,
            )

        if res.state == MatchState.AUTO and res.speaker_id:
            named_groups += 1
            _auto_enroll(ctx, res.speaker_id, group)

    counts = repo_utterances.match_state_counts(ctx.project_id)
    states.update({k: int(v) for k, v in counts.items() if k in states})
    _emit(ctx, 0.8, {"states": states})

    hints = _detect_merge_hints(ctx, by_raw)

    log.info(
        "认名完成 project=%s 库内人数=%d 组数=%d 自动认名组=%d 状态分布=%s 合并提示=%d",
        ctx.project_id, len(speakers), len(results), named_groups, states, len(hints),
    )
    _emit(ctx, 1.0, {"states": states, "merge_hints": len(hints)})
    return {
        "groups": len(results),
        "library_size": len(speakers),
        "auto_named_groups": named_groups,
        "states": states,
        "merge_hints": len(hints),
        "hints": [h.to_json() for h in hints],
    }


def _auto_enroll(ctx: TaskContext, speaker_id: str, group: list[Any]) -> None:
    """自动认名的组：入库样本 + 对中心做一次增量平均（《01》§6.3「越用越准」）。

    ⚠️ 整组只做**一次** incremental_update（用组的加权中心），不是逐段更新：
       逐段更新会让同一个人的 20 段把中心连续推 20 次，漂移不可控。
    ⚠️ 只有 AUTO 才自动入库；candidate 必须等用户确认（认错会污染中心，TC-050）。
    """

    usable = [r for r in group if bool(r.enrollable) and r.embedding]
    if not usable:
        return
    usable.sort(
        key=lambda r: (float(r.seg_dur_ms or (r.end_ms - r.start_ms)))
        * (float(r.quality) if r.quality else 1.0),
        reverse=True,
    )
    picked = usable[:AUTO_ENROLL_MAX_SAMPLES]
    for row in picked:
        vec = blob_to_emb(row.embedding)
        if vec is None:
            continue
        repo_speakers.add_sample(
            sample_id=new_id(),
            speaker_id=speaker_id,
            embedding=vec,
            duration_ms=int(row.seg_dur_ms or (row.end_ms - row.start_ms)),
            project_id=ctx.project_id,
            utterance_id=row.id,
            quality=row.quality,
            source=SampleSource.AUTO_ENROLL.value,
        )

    sp = repo_speakers.get_speaker(speaker_id)
    if sp is None:
        return
    group_center = _group_centroid(usable)
    if group_center is None:
        return
    new_center = incremental_update(sp.center, group_center, ctx.settings.emb_update_w)
    repo_speakers.bump_center(
        speaker_id, center=new_center, version=sp.center_version + 1
    )
    repo_speakers.touch_seen(speaker_id, ctx.project_id)


def _group_centroid(rows: list[Any]) -> np.ndarray | None:
    """该 speaker_raw 组的时长×质量加权中心（与 matcher.match_project 同口径）。"""

    embs: list[np.ndarray] = []
    durs: list[float] = []
    quals: list[float] = []
    for r in rows:
        vec = blob_to_emb(r.embedding)
        if vec is None:
            continue
        embs.append(vec)
        durs.append(max(1.0, float(r.seg_dur_ms or (r.end_ms - r.start_ms))))
        quals.append(float(r.quality) if r.quality else 1.0)
    if not embs:
        return None
    return weighted_centroid(
        np.stack(embs), np.array(durs, dtype=np.float32), np.array(quals, dtype=np.float32)
    )


def _detect_merge_hints(ctx: TaskContext, by_raw: dict[int, list[Any]]) -> list[Any]:
    """过度分离检测（M3/R9/TC-046）：同录音内两组中心 cos > merge_hint_cos → 提示合并。

    实测黄金样本 6 个中心两两最高 ≈0.659 < 0.85 → 不触发，但逻辑必须存在。
    幂等：重跑先清空本工程的旧提示，避免同一对被提示多次。
    """

    centroids: dict[int, np.ndarray] = {}
    for raw, group in by_raw.items():
        c = _group_centroid([r for r in group if bool(r.enrollable)])
        if c is not None:
            centroids[int(raw)] = c
    repo_projects.clear_merge_hints(ctx.project_id)
    hints = detect_over_separation(centroids, ctx.settings.merge_hint_cos)
    for h in hints:
        with contextlib.suppress(Exception):  # 提示是增强信息，写失败不阻断认名结果
            repo_projects.add_merge_hint(
                hid=new_id(), project_id=ctx.project_id, a=h.a, b=h.b, cos=h.cos
            )
        log.warning(
            "疑似同一人被拆成两个编号：speaker %d 与 %d（cos=%.3f > %.2f）",
            h.a, h.b, h.cos, ctx.settings.merge_hint_cos,
        )
    return hints


def _emit(ctx: TaskContext, ratio: float, detail: dict[str, Any]) -> None:
    with contextlib.suppress(Exception):  # 进度事件失败不能拖垮认名
        ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, Stage.MATCH, ratio, detail))
