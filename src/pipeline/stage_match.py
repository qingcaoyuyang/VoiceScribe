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

from src.constants import AUTO_ENROLL_MAX_SAMPLES, MatchState, SampleSource, Stage
from src.logging_setup import get_logger
from src.pipeline.events import make_event
from src.storage import repo_projects, repo_speakers, repo_utterances
from src.storage.repo_speakers import blob_to_emb
from src.util.ids import new_id
from src.voice import matcher
from src.voice.centroid import cos, group_centroid, incremental_update
from src.voice.merge_hint import detect_over_separation

if TYPE_CHECKING:
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)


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
        # ⚠️ T-200：skip_corrected=True —— 机器只改「机器判的」句子，绝不覆盖用户手动
        #    改判过的句子（corrected=1）。旧实现漏了这个参数：工程一旦重跑整条流水线
        #    （重试/续跑都会重跑第⑦阶段），用户逐句校准的结果会被机器口径整组覆盖，
        #    表现就是「一重跑，莫名其妙的人又回来了」。rematch_project 早就传了这个参数
        #    （那里写着「双保险」），阶段⑦与它必须同口径。
        repo_utterances.bulk_update_match(
            ctx.project_id,
            raw,
            speaker_id=res.speaker_id,
            match_state=res.state,
            confidence=res.confidence,
            candidates=cand,
            skip_corrected=True,
        )
        # 短片段：继承本组结论但状态记为 short_follow（UI 显示「跟随同组」而非「新人」）
        # ⚠️ 组内一条长片段都没有时不覆盖 —— 否则整组会被抹成 short_follow，
        #    用户在待确认列表里再也看不到这个说话人。
        if has_long:
            repo_utterances.bulk_update_match(
                ctx.project_id,
                raw,
                # T-113：只有「本组已自动认名」时短句才继承人名。待确认/新人的组
                # 只继承「无归属」——短句不该展示一个还没被确认的名字（用户实测
                # 「说了一个『好的』就被安上别人的名字」）。
                speaker_id=res.speaker_id if res.state == MatchState.AUTO else None,
                match_state=MatchState.SHORT_FOLLOW,
                confidence=res.confidence,
                candidates=cand,
                only_short=True,
                skip_corrected=True,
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

    # ⚠️ T-200：corrected=1 的句子是用户亲手改判过的（或者被判定过归属于别人），
    #    它们的嵌入绝不能当成「机器这一档结论」的样本人库 —— 否则用户刚纠正的
    #    句子会在下一次重跑时把错误写入中心，越纠正越错。
    usable = [r for r in group if bool(r.enrollable) and r.embedding and not r.corrected]
    if not usable:
        return
    usable.sort(
        key=lambda r: (float(r.seg_dur_ms or (r.end_ms - r.start_ms)))
        * (float(r.quality) if r.quality else 1.0),
        reverse=True,
    )

    sp = repo_speakers.get_speaker(speaker_id)
    if sp is None:
        return

    # 离群闸门：整组判 AUTO 只说明「组中心像他」，不保证组里**每一句**都是他。
    # 实测现场案例：某工程一个 18 句的组被自动认名后入库 12 条，其中 3 条与本人中心
    # 只有 0.32~0.43、却与另一位已建档人员 0.61~0.67 —— 混组里的旁人半句被当成他的
    # 样本写进了档案。这里逐句与**该人当前中心**比一次，明显对不上的不入库。
    # 宁可少入几条（样本只用于审计与重算，不参与实时比对），也不要污染声纹库。
    # 阈值来自 Settings.outlier_cos（H5）；拦下只记日志，绝不改任何认名结论。
    min_cos = float(ctx.settings.outlier_cos)
    picked: list[Any] = []
    skipped = 0
    for row in usable[:AUTO_ENROLL_MAX_SAMPLES]:
        vec = blob_to_emb(row.embedding)
        if vec is None:
            continue
        if cos(vec, sp.center) < min_cos:
            skipped += 1
            continue
        picked.append(row)
    if skipped:
        log.info(
            "自动入库闸门 speaker=%s 拦下 %d 条与本人中心余弦 < %.2f 的样本（组内可入库 %d 条）",
            speaker_id, skipped, min_cos, len(usable),
        )
    if not picked:
        return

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
            scene=ctx.scene,
        )

    # 中心增量只用**过了闸门**的片段：被拦下的正是最像别人的那几条，
    # 拿它们推中心等于绕开闸门把污染写进去。
    group_center = group_centroid(picked)
    if group_center is None:
        return
    new_center = incremental_update(sp.center, group_center, ctx.settings.emb_update_w)
    repo_speakers.bump_center(
        speaker_id, center=new_center, version=sp.center_version + 1
    )
    repo_speakers.touch_seen(speaker_id, ctx.project_id)


def _detect_merge_hints(ctx: TaskContext, by_raw: dict[int, list[Any]]) -> list[Any]:
    """过度分离检测（M3/R9/TC-046）：同录音内两组中心 cos > merge_hint_cos → 提示合并。

    实测黄金样本 6 个中心两两最高 ≈0.659 < 0.85 → 不触发，但逻辑必须存在。
    幂等：重跑先清空本工程的旧提示，避免同一对被提示多次。
    """

    centroids: dict[int, np.ndarray] = {}
    for raw, group in by_raw.items():
        c = group_centroid(group)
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
