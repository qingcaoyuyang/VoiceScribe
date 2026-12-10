"""说话人卡片、标注 resolve、合并提示、声纹库管理（T-042~T-049，《03》§3.10）。

认名三态（《01》§6.2/6.3）：auto（已认名）/ candidate（待确认，附候选+pct）/ new（待建档）。
标注 resolve 三个 action：confirm（确认候选）/ new（建档）/ unassign（撤销）。
H4：只与 center_embedding 比对；H5：阈值只从 Settings 读。
"""

from __future__ import annotations

import asyncio
import datetime
import re
from typing import Any, Final

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from src.api.schemas import (
    ContaminationRepairBody,
    GroupMergeBody,
    GroupSplitBody,
    MergeHintResolveBody,
    ResolveBody,
    SampleHygieneActionBody,
    SamplePatchBody,
    SpeakerMergeBody,
    SpeakerPatchBody,
    TagBody,
    UttEnrollBody,
    ok,
    vs,
)
from src.constants import (
    AUTO_ENROLL_MAX_SAMPLES,
    MatchState,
    SampleSource,
    TaskKind,
    palette_color,
)
from src.logging_setup import get_logger
from src.pipeline.errors import (
    ConsentRequired,
    DuplicateSpeakerName,
    InvalidRequest,
    NoEnrollableSegment,
    ProjectNotFound,
    SpeakerNotFound,
    VoiceScribeError,
)
from src.profile import sync as profile_sync
from src.storage import repo_audit, repo_projects, repo_speakers, repo_utterances
from src.storage.repo_speakers import blob_to_emb, emb_to_blob
from src.util import ffmpeg
from src.util.color import norm_hex, suggest_color
from src.util.ids import new_id
from src.voice import contamination as contamination_mod
from src.voice import hygiene as hygiene_mod
from src.voice import matcher
from src.voice import split as split_mod
from src.voice.centroid import cos, group_centroid, incremental_update, rebuild_centroid
from src.voice.merge_hint import detect_over_separation

log = get_logger(__name__)

router = APIRouter(tags=["speakers"])


# ---------------- 内部工具 ----------------

def _enroll_group(
    pid: str, speaker_id: str, rows: list[repo_utterances.UttRow], source: str,
) -> int:
    """把该组的可建库片段作为样本入库（confirm→user_confirmed，new→user_created）。

    ⚠️ 这里**不过任何闸门**：调用方（_do_confirm）已按「与本人中心余弦」筛过，
    传进来的 rows 就是要入库的。闸门只做一次，别在这里重复实现 ——
    两处各筛一遍，阈值一漂移就会出现「拦下了却又入库了」的矛盾态。
    """

    # 来源场景跟着工程走（T-116）：同一个人的会议样本与培训样本可分开算中心。
    proj = repo_projects.get_project(pid)
    scene = str(proj.scene or "") if proj else ""

    usable = [r for r in rows if bool(r.enrollable) and r.embedding]
    usable.sort(
        key=lambda r: (float(r.seg_dur_ms or (r.end_ms - r.start_ms)))
        * (float(r.quality) if r.quality else 1.0),
        reverse=True,
    )
    n = 0
    for row in usable[:AUTO_ENROLL_MAX_SAMPLES]:
        vec = blob_to_emb(row.embedding)
        if vec is None:
            continue
        repo_speakers.add_sample(
            sample_id=new_id(), speaker_id=speaker_id, embedding=vec,
            duration_ms=int(row.seg_dur_ms or (row.end_ms - row.start_ms)),
            project_id=pid, utterance_id=row.id, quality=row.quality, source=source,
            scene=scene,
        )
        n += 1
    return n


def _rebuild_center(sid: str, scene: str | None = None) -> None:
    """从有效样本重算中心（合并 / 误判纠正 / 漂移修复共用）；scene 非空则只用该场景样本。"""

    sp = repo_speakers.get_speaker(sid)
    if sp is None:
        return
    samples = repo_speakers.list_samples(sid, scene=scene)
    if not samples:
        return
    try:
        center = rebuild_centroid(samples)
    except VoiceScribeError:
        return
    repo_speakers.bump_center(sid, center=center, version=sp.center_version + 1)
    repo_speakers.recount_speaker(sid)


def _refresh_status(pid: str) -> None:
    """标注后刷新工程终态（T-051）：无 candidate/new → finalized。"""

    counts = repo_utterances.match_state_counts(pid)
    pending = counts.get("candidate", 0) + counts.get("new", 0)
    proj = repo_projects.get_project(pid)
    if proj is None or proj.status in ("failed", "processing", "created"):
        return
    target = "completed_need_review" if pending > 0 else "finalized"
    if proj.status != target:
        repo_projects.set_status(pid, target)
        if target == "finalized":
            # S7-new2：定稿 = 这一场的声音归属稳定了 → 把它牵涉到的人的画像排队刷新。
            # 做不做、花不花钱由 sync 里的门槛与设置开关决定；这里只喊一声（后台跑，
            # 失败也不影响标注接口的返回）。
            profile_sync.kick_on_finalized(pid)


def _require_project(pid: str) -> repo_projects.ProjectRow:
    proj = repo_projects.get_project(pid)
    if proj is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    return proj


def _project_name(pid: str | None) -> str:
    """工程名（体检按工程聚合离群样本时用）；工程已删则给一个不误导的占位。"""

    if not pid:
        return "（来源不明）"
    proj = repo_projects.get_project(pid)
    return str(proj.name) if proj else "（工程已删除）"


# ---------------- S10 声纹属性校验 ----------------
# 「性别必填」的落点。为什么不在 Pydantic / SQL 层强制：
#   1. 库里 25 条历史档案是在性别字段存在之前建的，数据层 NOT NULL 会让老库直接起不来；
#   2. 建档接口的老调用方（脚本化导入、.vsproj 还原、既有测试）都没这个字段，
#      在这里硬性要求会大面积破坏「不带属性也能建档」这条既有契约。
# 所以口径是：**不传 = 保持现状（兼容历史档案）；传了空值 = 用户明确要清空/没选，
# 这时才算错**。界面表单把「必填」摆在明面上，用户不会走到这一步。

GENDER_VALUES: Final[tuple[str, ...]] = ("male", "female", "other")


def _check_gender(value: str, *, required: bool) -> str:
    """性别白名单校验。required=True 时空值即错（建档路径上「显式传了空性别」的情形）。"""

    v = str(value or "").strip().lower()
    if not v:
        if required:
            raise InvalidRequest("性别为必填项，请选择男 / 女 / 其他")
        return ""
    if v not in GENDER_VALUES:
        raise InvalidRequest("性别只能是 male / female / other（收到：" + v + "）")
    return v


def _check_birthday(value: str) -> str:
    """生日：允许 YYYY-MM-DD 或 MM-DD（只记得月日的人很多，不该因此不填）。

    分隔符 `-` 与 `/` 都收（用户按习惯敲「1985/3/12」不该被退回来），月日补零后
    统一存 YYYY-MM-DD / MM-DD —— 下游画像 prompt 只认这一种形式。
    """

    v = str(value or "").strip()
    if not v:
        return ""
    # 年份段与月日段都必须「自带分隔符」：写 `[-/]?` 会让「198503-12」这种
    # 粘连的输入被悄悄读成 1985-03-12（用户没打算这么填）。
    m = re.match(r"^(?:(\d{4})[-/])?(\d{1,2})[-/](\d{1,2})$", v)
    if not m:
        raise InvalidRequest("生日格式：YYYY-MM-DD 或 MM-DD（例：1985-03-12 / 03-12）")
    month, day = int(m.group(2)), int(m.group(3))
    full = m.group(1)
    if not (1 <= month <= 12 and 1 <= day <= 31):
        raise InvalidRequest("生日不是一个合法日期：" + v)
    if full:
        try:
            datetime.date(int(full), month, day)      # 2 月 30 日这类要挡掉
        except ValueError:
            raise InvalidRequest("生日不是一个合法日期：" + v) from None
        return f"{full}-{month:02d}-{day:02d}"
    return f"{month:02d}-{day:02d}"


def _gender_required(body: BaseModel) -> bool:
    """这个请求是不是**显式带了** gender 字段？

    区分「没传」与「传了空值」是这里唯一要紧的事：
      * 没传 —— 脚本化导入、导出包还原、以及性别字段出现之前就写好的调用方，
        一律放行（老库里 25 条档案建库时根本没有这一列，硬性要求会连启动都过不去）；
      * 传了空值 —— 那就是表单漏选，按「必填」拒掉，别让它悄悄存成空档。

    前端表单同样把关（提交前就拦住），这里是不依赖界面的一道兜底。
    """

    return "gender" in body.model_fields_set


def _norm_color(value: str | None) -> str | None:
    """颜色规范化：空值返回 None（调用方据此改走 suggest_color 自动配色）。

    非法值直接报错而不是静默吞掉 —— 配色是用户能看见的东西，悄悄换成一个
    他没选的颜色比报错更让人困惑。"""

    v = str(value or "").strip()
    if not v:
        return None
    out = norm_hex(v)
    if not out:
        raise InvalidRequest("颜色格式应为 #RRGGBB（收到：" + v + "）")
    return out
# ---------------- 工程内说话人卡片 ----------------

def _unnamed_card(pid: str, raw: int, rows: list[repo_utterances.UttRow]) -> dict[str, Any]:
    """混组时补的一张「说话人 N」卡：只代表这一组里**还没归属**的句子。

    为什么需要它：右侧卡片是按 speaker_raw 一张卡，卡片的代表状态取「组内第一条可建库
    片段」，所以 A、B 被切成同一编号后，卡片顶着 A 的名字 —— 逐字稿里满屏的「说话人 2」
    在右侧清单、顶部筛选、匹配分析三处**都点不到**（用户原话：「撤销认名之后，改成了
    说话人2，但在右侧的说话人窗口之中没有找到说话 2」）。

    这张卡与主卡同 speaker_raw（筛同一个编号时两张都亮），靠 kind 区分：
    前端把它渲染成「说话人 N · 25 句未认名」，主按钮就是把这批句子独立成新编号，
    或者直接给这批句子认名（scope=unnamed）。
    """

    pending = repo_utterances.unnamed_rows(pid, raw)
    if not pending:
        pending = [r for r in rows if not r.speaker_id]
    enrollable = [r for r in pending if r.enrollable]
    reps = sorted(
        enrollable, key=lambda r: float(r.seg_dur_ms or (r.end_ms - r.start_ms)), reverse=True
    )[:3]
    return {
        "kind": "unnamed",
        "speaker_raw": raw,
        "match_state": MatchState.NEW.value,
        "utterance_count": len(pending),
        "duration_ms": sum(int(r.seg_dur_ms or (r.end_ms - r.start_ms)) for r in pending),
        "named_count": 0,
        "own_named_count": 0,
        "other_named_count": 0,
        "unnamed_count": len(pending),
        "no_need_count": 0,
        "first_ms": int(min(r.start_ms for r in pending)) if pending else 0,
        "last_ms": int(max(r.end_ms for r in pending)) if pending else 0,
        "enrollable_count": len(enrollable),
        "speaker_id": None,
        "name": None,
        # 与主卡同色：用户一眼能看出这两张卡说的是同一个编号下的两拨句子
        "color": palette_color(raw - 1),
        "confidence": None,
        "candidates": [],
        "representatives": [
            {"utterance_id": r.id, "start_ms": r.start_ms, "end_ms": r.end_ms,
             "duration_ms": r.seg_dur_ms or (r.end_ms - r.start_ms),
             "text": r.text[:40], "has_segment": True}
            for r in reps
        ],
    }


@router.get("/api/projects/{pid}/speakers")
async def project_speakers(request: Request, pid: str) -> dict[str, Any]:
    """本工程说话人卡片（T-042）：每个 speaker_raw 一张卡，含三态 + 候选 + pct + 代表片段。"""

    _require_project(pid)
    stats = repo_utterances.speaker_group_stats(pid)
    counts = repo_utterances.match_state_counts(pid)
    cards: list[dict[str, Any]] = []
    for g in stats:
        raw = int(g["speaker_raw"])
        rows = repo_utterances.rows_by_speaker_raw(pid, raw)
        if not rows:
            continue
        # 代表状态：优先展示组内已认名人数最多的那个人。
        # 旧逻辑取第一条长片段，组里若残留一句 no_need，整张卡就会被它抢走状态，
        # 用户看到「无需识别」而以为刚才的确认根本没生效。
        enrollable = [r for r in rows if r.enrollable]
        named_rows = [r for r in rows if r.speaker_id]
        own_named_count = 0
        if named_rows:
            counts_by_sid: dict[str, int] = {}
            for r in named_rows:
                named_sid = str(r.speaker_id)
                counts_by_sid[named_sid] = counts_by_sid.get(named_sid, 0) + 1
            dominant_sid = max(counts_by_sid, key=lambda key: counts_by_sid[key])
            own_named_count = counts_by_sid[dominant_sid]
            dominant_rows = [r for r in named_rows if r.speaker_id == dominant_sid]
            probe = next((r for r in dominant_rows if r.enrollable), dominant_rows[0])
        else:
            probe = enrollable[0] if enrollable else rows[0]
        state = probe.match_state
        sid = probe.speaker_id
        sp = repo_speakers.get_speaker(sid) if sid else None
        reps = repo_utterances.longest_segments(pid, raw, n=3)
        cards.append({
            # kind 区分两类卡：「group」= 这一组的代表卡（顶着已认名那个人的名字）；
            # 「unnamed」= 混组时额外补的那张「说话人 N」（见下方 mixed 分支）。
            # 有了它，别处用 speaker_raw 索引卡片时必须显式说明要哪一张。
            "kind": "group",
            "speaker_raw": raw,
            "match_state": state,
            "utterance_count": int(g["n"]),
            "duration_ms": int(g["dur_ms"] or 0),
            "named_count": int(g["named_n"] or 0),
            "own_named_count": own_named_count,
            "other_named_count": int(g["named_n"] or 0) - own_named_count,
            # S9：组内还有多少句没认名。长片段认名后，短句（short_follow）会被有意留空
            # speaker_id —— 只看 named_count 会以为整组处理完了，「说话人2」就是这么被漏掉的。
            "unnamed_count": int(g["unnamed_n"] or 0),
            # no_need 不计入未认名，但整组确认时必须让用户看见它会一并恢复。
            "no_need_count": int(g["no_need_n"] or 0),
            "first_ms": int(g["first_ms"] or 0),
            "last_ms": int(g["last_ms"] or 0),
            "enrollable_count": len(enrollable),
            "speaker_id": sid,
            "name": sp.name if sp else None,
            "color": sp.color if sp else palette_color(raw - 1),
            "confidence": probe.confidence,
            "candidates": probe.candidates,
            "representatives": [
                {"utterance_id": r.id, "start_ms": r.start_ms, "end_ms": r.end_ms,
                 "duration_ms": r.seg_dur_ms or (r.end_ms - r.start_ms),
                 "text": r.text[:40], "has_segment": True}  # S0：即时切片，恒可试听
                for r in reps
            ],
        })
        # 混组（bug2 收尾）：这一组里既有「已认给某人」的句子，又有还挂着 NULL 的句子。
        # 成因就是 A、B 被切成同一编号、用户把 B 那批「撤销认名」。老形态下这张卡顶着
        # A 的名字，于是「说话人 N」在右侧清单、顶部筛选、匹配分析三处**都隐身** ——
        # 用户原话「撤销后改成了说话人2，但在右侧的说话人窗口里找不到说话人2」。
        # 这里额外补一张「说话人 N」卡：与主卡同 raw（所以筛同一个编号能一起看到），
        # 但 kind="unnamed" —— 前端据此单独渲染、单独筛选（只显示这批没归属的句子）。
        named_n = int(g["named_n"] or 0)
        unnamed_n = int(g["unnamed_n"] or 0)
        if named_n > 0 and unnamed_n > 0:
            cards.append(_unnamed_card(pid, raw, rows))
    pending = counts.get("candidate", 0) + counts.get("new", 0)
    return ok({
        "project_id": pid,
        "cards": cards,
        "match_states": counts,
        "pending_count": pending,
        # 有句子挂着没认名的**组数**（与 candidate/new 口径分开报，前端两处都要看得见）。
        # 只数 kind="group" 的代表卡：混组时跟着的那张 kind="unnamed" 与它同属一组，
        # 一并计入会把「1 个混组」报成「2 组有未认名句」。
        "unlabeled_group_count": sum(
            1 for c in cards if c["kind"] == "group" and c["unnamed_count"] > 0
        ),
    })


# ---------------- 全库匹配度（用户可指定归属的看板）----------------

def _match_view(
    raw: int,
    rows: list[repo_utterances.UttRow],
    speakers: list[Any],
    centers: Any,
    s: Any,
) -> dict[str, Any]:
    """一个说话人组 vs 声纹库全体的排行 + 建议（只读，零费用、零副作用）。

    特意不做「先筛 Top-K」：用户要的是能**自己确认**的清单 —— 库里每个人都在，
    分数很低的也在，这样「确实不是他」才看得见，也才敢新建档。
    """

    gq = matcher.group_query(rows)
    if gq is None:
        # 无可比片段 ≠ 把库藏起来：短句/环境差异让相似度算不出来，不代表这个人不在库里。
        # 全库照列（score=None 表示「未比对」，绝不伪装成 0 分），用户听代表片段后仍可直接
        # 指认已有人员 —— 否则弹窗只剩「新建档案」，逼用户给库里已有的人重复建档。
        active = [sp for sp in speakers if not getattr(sp, "archived", False)]
        res = matcher.RankResult(
            items=[
                matcher.RankedCandidate(
                    speaker_id=str(sp.id), name=str(sp.name), color=str(sp.color),
                    score=None, pct=None,
                )
                for sp in active
            ],
            reason="这一组没有可建库的长片段（全是短句 / 无嵌入），无法计算相似度。"
                   "下面仍列出库里全部人员：请试听代表片段后直接指认，匹配不上不代表不是本人",
        )
    else:
        res = matcher.rank_all(gq[0], centers, speakers, s)
    return {
        "speaker_raw": raw,
        "enrollable_count": sum(1 for r in rows if r.enrollable),
        "enrollable_ms": int(matcher.enrollable_dur_ms(rows)),
        "library_size": len(speakers),
        "items": [c.to_json() for c in res.items],
        "suggestion": res.suggestion.to_json() if res.suggestion else None,
        "reason": res.reason,
        # 阈值随排行一起下发：界面要能原话解释「为什么建议 / 为什么不建议」，
        # 硬编码在前端就会与 Settings 漂移（H5）。
        "thresholds": {
            "high": s.threshold_high,
            "low": s.threshold_low,
            "auto_confirm_pct": s.auto_confirm_pct,
        },
    }


@router.get("/api/projects/{pid}/speakers/{raw}/matches")
async def speaker_matches(
    request: Request,
    pid: str,
    raw: int,
    only_unnamed: bool = False,
    speaker_id: str | None = None,
) -> dict[str, Any]:
    """某个说话人组与声纹库里**每个人**的匹配度排行（降序）。

    场景（用户原话）：「点开说话人的时候可以看到说话人的声纹，在声纹库里跟每一个人
    匹配的百分比」—— 便于用户直接按排行把这一组指定给某个人，而不是靠系统替他猜。
    纯读：不算新中心、不写入库、不花一分钱。

    only_unnamed=1：只拿这一组里**还没归属**的那批句子去比 —— 右侧那张「说话人 N」卡
    用的就是它。否则排行会被同组已认给别人的几百句话语中心带偏，用户按排行指定就等于
    又一次把 A 认成 B（这正是用户抱怨「总是匹配错」的机制之一）。

    speaker_id=<id>：只拿当前编号里已经归属这个人的句子去比。工程页的快速确认入口用它，
    避免一个混组里的其他人员把当前人的匹配排行带偏。
    """

    st = vs(request)
    _require_project(pid)
    if only_unnamed and speaker_id:
        raise InvalidRequest("only_unnamed 与 speaker_id 不能同时使用")
    rows = repo_utterances.rows_by_speaker_raw(pid, raw)
    if not rows:
        raise InvalidRequest(f"工程内不存在说话人编号 {raw}")
    if only_unnamed:
        rows = [r for r in rows if r.speaker_id is None and r.match_state != MatchState.NO_NEED]
        if not rows:
            raise InvalidRequest(f"说话人 {raw} 里已经没有未认名的句子了")
    elif speaker_id:
        rows = [r for r in rows if r.speaker_id == speaker_id]
        if not rows:
            raise InvalidRequest(f"说话人 {raw} 下没有归属于该人员的句子")
    speakers, centers = repo_speakers.active_centers()
    log.info(
        "匹配排行 project=%s raw=%d 库内=%d 可建库=%d 仅未认名=%s 限定人员=%s",
        pid, raw, len(speakers), sum(1 for r in rows if r.enrollable),
        only_unnamed, speaker_id or "-",
    )
    return ok(_match_view(raw, rows, speakers, centers, st.settings))


@router.get("/api/projects/{pid}/match-analysis")
async def match_analysis(request: Request, pid: str) -> dict[str, Any]:
    """整工程的匹配分析：每个说话人组一行排行，供「重新认名」弹窗**一次看全**。

    与 rematch 的分工：这里只分析与建议（不动库），认不认、认给谁由用户在弹窗里点；
    rematch 才是那个「按机器口径自动认领」的写操作。分开是为了让用户先看清楚再动手。
    """

    st = vs(request)
    _require_project(pid)
    rows = repo_utterances.all_by_project(pid)
    if not rows:
        raise InvalidRequest("该工程还没有逐字稿，无法做匹配分析")

    speakers, centers = repo_speakers.active_centers()
    by_raw: dict[int, list[repo_utterances.UttRow]] = {}
    for r in rows:
        by_raw.setdefault(int(r.speaker_raw), []).append(r)

    groups: list[dict[str, Any]] = []
    suggested = 0
    for raw in sorted(by_raw):
        g = by_raw[raw]
        enrollable = [r for r in g if r.enrollable]
        probe = enrollable[0] if enrollable else g[0]
        sp = repo_speakers.get_speaker(probe.speaker_id) if probe.speaker_id else None
        view = _match_view(raw, g, speakers, centers, st.settings)
        group_center = group_centroid(g)
        mixed = contamination_mod.detect_contamination(
            g,
            speakers,
            centers,
            current_speaker_id=probe.speaker_id,
            group_center=group_center,
            threshold=st.settings.threshold_high,
            margin=st.settings.recheck_margin,
        )
        if view["suggestion"]:
            suggested += 1
        groups.append({
            **view,
            # kind="group"：这一组的代表行（顶着已认名那个人的名字）。
            # 混组时后面还会跟一条 kind="unnamed"（见下），别处按 kind 区分。
            "kind": "group",
            "match_state": probe.match_state,
            "speaker_id": probe.speaker_id,
            "name": sp.name if sp else None,
            "utterance_count": len(g),
            "duration_ms": sum(int(r.seg_dur_ms or (r.end_ms - r.start_ms)) for r in g),
            "named_count": sum(1 for r in g if r.speaker_id),
            # 混组提示：组内还有多少句挂着「说话人N」（没认给任何人）。A、B 被切成同一个
            # 编号、用户已把 B 那批撤销认名时，这一组就长这样 —— 只看 named_count 会
            # 以为它处理完了，界面上就会「找不到说话人2」（用户原话）。no_need 不算。
            "unnamed_count": sum(
                1 for r in g if r.speaker_id is None and r.match_state != MatchState.NO_NEED
            ),
            # A 组里混入 B：只看整组中心是发现不了的（中心会被多数派 A 拉走）。
            # 这里逐句和全库中心比，给出“更像 B”的句子清单，由用户确认后拆出。
            "contamination": [h.to_json() for h in mixed],
        })
        # 混组时补一行「说话人 N」（窄条）：用户第二个入口「重新认名」此前只有代表行，
        # 顶着 A 的名字，于是「说话人 2」在整工程分析里也隐身了（用户原话：在『重新认名』
        # 里也找不到『说话人2』）。这里给它一条**独立可点的条目** —— 排行只由未认名的那批
        # 句子算（不掺 A 的几百句），之后可以按排行直接认给库里某个人。
        named_n = sum(1 for r in g if r.speaker_id)
        pending_rows = [r for r in g if r.speaker_id is None and r.match_state != MatchState.NO_NEED]
        if named_n > 0 and pending_rows:
            uview = _match_view(raw, pending_rows, speakers, centers, st.settings)
            if uview["suggestion"]:
                suggested += 1
            groups.append({
                **uview,
                "kind": "unnamed",
                "match_state": MatchState.NEW.value,
                "speaker_id": None,
                "name": None,
                "utterance_count": len(pending_rows),
                "duration_ms": sum(
                    int(r.seg_dur_ms or (r.end_ms - r.start_ms)) for r in pending_rows
                ),
                "named_count": 0,
                "unnamed_count": len(pending_rows),
            })
    log.info("匹配分析 project=%s 组=%d 库内=%d 有建议=%d", pid, len(groups), len(speakers), suggested)
    return ok({
        "project_id": pid,
        "library_size": len(speakers),
        "groups": groups,
        "suggested_count": suggested,
        "match_states": repo_utterances.match_state_counts(pid),
    })


@router.post("/api/projects/{pid}/speakers/{raw}/resolve")
async def resolve_speaker(
    request: Request, pid: str, raw: int, body: ResolveBody
) -> dict[str, Any]:
    """标注（T-045/T-046/T-047）：confirm / new / unassign，整组或单句。"""

    st = vs(request)
    _require_project(pid)
    rows = repo_utterances.rows_by_speaker_raw(pid, raw)
    if not rows:
        raise InvalidRequest(f"工程内不存在说话人编号 {raw}")
    if body.only_unnamed and body.only_speaker_id:
        raise InvalidRequest("only_unnamed 与 only_speaker_id 不能同时使用")
    if body.only_speaker_id and body.action != "confirm":
        raise InvalidRequest("only_speaker_id 只用于快速确认当前匹配")

    target: list[repo_utterances.UttRow] = rows
    single = None
    if not body.apply_all:
        if not body.utterance_id:
            raise InvalidRequest("apply_all=false 时必须指定 utterance_id")
        single = repo_utterances.get(body.utterance_id)
        if single is None or single.project_id != pid:
            raise InvalidRequest(f"逐字稿条目不存在：{body.utterance_id}")
        if int(single.speaker_raw) != int(raw):
            raise InvalidRequest(
                f"句子不属于说话人 {raw}（实际为 {single.speaker_raw}），请刷新后重试"
            )
        target = [single]
    elif body.only_unnamed:
        # 「说话人 N」卡的作用域：只动这一组里还挂着 NULL 的那批句子，已认名的一句不碰。
        # 用户现场就是这个诉求 —— A、B 被切到同一编号后，右侧那张「说话人 N」卡若按整组
        # 生效，点一次「建档命名」就会把 A 的几百句一起改写（撤销认名的反向事故）。
        target = repo_utterances.unnamed_rows(pid, raw)
        if not target:
            raise InvalidRequest(
                f"说话人 {raw} 里已经没有未认名的句子了（可能已被处理或标为无需识别）"
            )
    elif body.only_speaker_id:
        # 快速确认只处理“当前归属于这个人”的句子。混组里同编号可能还有别人或未认名句，
        # 它们必须原样保留；否则一次快速确认就会变成隐形的整组改判。
        target = [r for r in rows if r.speaker_id == body.only_speaker_id]
        if not target:
            raise InvalidRequest(f"说话人 {raw} 下没有归属于该人员的句子")
    only_unnamed = bool(body.only_unnamed) and single is None
    only_speaker_id = body.only_speaker_id if single is None else None

    # T-162：confirm / new 都会把这段声音写进本地声纹库 —— 先要一句「已获得本人同意」。
    if body.action in ("confirm", "new") and not body.consent:
        raise ConsentRequired(
            "建档或确认认名会把这段声音存入本地声纹库，请先勾选「已获得说话人同意」"
        )

    if body.action == "confirm":
        return ok(_do_confirm(pid, raw, target, body, single is not None,
                              st.settings.emb_update_w, only_unnamed, only_speaker_id,
                              gate_cos=float(st.settings.outlier_cos)))
    if body.action == "new":
        return ok(_do_new(pid, raw, target, body, st.settings.model_version, only_unnamed))
    if body.action == "unassign":
        return ok(_do_unassign(pid, raw, target, single is not None, only_unnamed))
    if body.action == "no_need":
        return ok(_do_no_need(pid, raw, target, single is not None, only_unnamed))
    raise InvalidRequest(f"未知 action：{body.action}")


def _do_confirm(
    pid: str,
    raw: int,
    target: list[repo_utterances.UttRow],
    body: ResolveBody,
    is_single: bool,
    emb_w: float,
    only_unnamed: bool = False,
    only_speaker_id: str | None = None,
    gate_cos: float = 0.0,
) -> dict[str, Any]:
    """确认候选：关联到既有人员 + 增量写回中心（TC-049：新旧 cos 0.98~1.0）。

    only_unnamed=True（「说话人 N」那张卡）时只写这批未认名的句子：样本、中心增量、
    时长统计全部只取 target，不再按整组算 —— 否则「给这 25 句认名」会把同组另外 504 句
    一起喂进中心，等于把 A 的声音又写进 B 的档案（用户撤销认名要避免的正是这件事）。

    only_speaker_id（工程页快速确认）时 target 已收窄为仍归属该人员的句子；
    后续样本、中心增量与时长统计同样只取 target，绝不顺手改写同编号下的其他人。

    gate_cos（v0.32 确认闸门）：逐句与**该人当前中心**比一次，余弦低于它的不入库、
    不参与中心增量，但**认名照写**（句子仍归属他，只是不进声纹库）。
    拦下的明细原样返回，界面据此提示「有 N 句不像本人，已跳过入库」。
    """

    if not body.speaker_id:
        raise InvalidRequest("confirm 必须提供 speaker_id")
    sp = repo_speakers.get_speaker(body.speaker_id)
    if sp is None or sp.archived:
        raise SpeakerNotFound(f"声纹档案不存在或已归档：{body.speaker_id}")

    # 误判保护（TC-050）：组内原本关联到别人 → 撤销那些样本并重算其中心
    old_sids = {u.speaker_id for u in target if u.speaker_id and u.speaker_id != sp.id}
    revoked = 0
    for u in target:
        if u.speaker_id and u.speaker_id != sp.id:
            revoked += repo_speakers.revoke_by_utterance(u.id)
    for osid in old_sids:
        _rebuild_center(osid)
    restored_no_need = sum(
        1 for u in target if u.match_state == MatchState.NO_NEED.value
    )
    applied_count = len(target)

    if is_single:
        u = target[0]
        repo_utterances.update_utt(
            u.id, speaker_id=sp.id, match_state=MatchState.MANUAL.value, corrected=True
        )
    elif only_unnamed:
        # 逐句写回这批未认名的句子（口径与 unnamed_rows 严格一致，宽口径不含 no_need）。
        # 不用 bulk_update_match：那是「整组 + 条件」的形状，而这里的作用域是一份现成的 uid 列表。
        for u in target:
            repo_utterances.update_utt(
                u.id, speaker_id=sp.id, match_state=MatchState.AUTO.value,
                confidence=None, candidates=[], corrected=False,
            )
        log.info("认名未认名子集 project=%s raw=%d → %s（%d 句）", pid, raw, sp.id, len(target))
    elif only_speaker_id:
        # 用户明确确认的是当前这个人的这一批声音：写 manual + corrected，避免机器重认再翻掉。
        for u in target:
            repo_utterances.update_utt(
                u.id, speaker_id=sp.id, match_state=MatchState.MANUAL.value,
                confidence=None, candidates=[], corrected=True,
            )
        log.info(
            "快速确认匹配 project=%s raw=%d %s → %s（%d 句）",
            pid, raw, only_speaker_id, sp.id, len(target),
        )
    else:
        # ⚠️ skip_revoked：整组确认**不吞掉用户亲手撤销出来的句子**（corrected=1、
        #   speaker_id=NULL 且不是 no_need）。典型场景：A、B 被切成同一编号，用户把 B
        #   的那批「撤销认名」（match_state=new）。整组确认若把它们一并写回 A，撤销就白做了。
        #   no_need 则是另一种状态：用户现在明确把整组认给某人，旧的「无需识别」必须恢复，
        #   否则卡片会永远残留一个与用户刚做出的决定相冲突的标签。
        n = repo_utterances.bulk_update_match(
            pid, raw, speaker_id=sp.id, match_state=MatchState.AUTO.value,
            confidence=None, candidates=None, corrected=False, skip_revoked=True,
        )
        applied_count = n
        log.info("批量确认 project=%s raw=%d → %s（%d 句）", pid, raw, sp.id, n)

    # 增量写回中心 + 入库样本（用整组加权中心，不逐段推 → 避免漂移）
    scoped = only_unnamed or only_speaker_id is not None
    current_rows = repo_utterances.rows_by_speaker_raw(pid, raw)
    if is_single or scoped:
        target_ids = {u.id for u in target}
        group_rows = [r for r in current_rows if r.id in target_ids]
    else:
        # 被 skip_revoked 保护的人工撤销句不能进中心或样本，否则会把 B 的声音写进 A。
        # no_need 此时已被恢复为 auto，不在排除范围内。
        group_rows = [
            r for r in current_rows
            if not (
                r.corrected
                and r.speaker_id is None
                and r.match_state != MatchState.NO_NEED.value
            )
        ]
    # 确认闸门（v0.32）：先用**该人当前中心**逐句过滤，再算中心增量。
    # 顺序不能反 —— 先算中心再入库，等于「拦了样本却照样把污染写进中心」，
    # 下一场会议那个人还是会被认成他。
    trusted = []
    blocked: list[dict[str, Any]] = []
    for r in group_rows:
        if not bool(r.enrollable) or not r.embedding:
            continue
        vec = blob_to_emb(r.embedding)
        if vec is None:
            continue
        own = float(cos(vec, sp.center))
        if own < gate_cos:
            blocked.append({
                "utterance_id": str(r.id), "seq": int(r.seq),
                "start_ms": int(r.start_ms), "end_ms": int(r.end_ms),
                "text": str(r.text or ""), "own_cos": round(own, 4),
            })
            continue
        trusted.append(r)
    if blocked:
        log.info(
            "确认闸门拦下 speaker=%s %d 条（余弦 < %.2f），不参与中心增量与入库",
            sp.id, len(blocked), gate_cos,
        )

    centroid = group_centroid(trusted)
    dur_added = 0
    added = 0
    if centroid is not None:
        new_center = incremental_update(sp.center, centroid, emb_w)
        dur_added = sum(
            int(r.seg_dur_ms or (r.end_ms - r.start_ms))
            for r in trusted
        )
        repo_speakers.bump_center(sp.id, center=new_center, version=sp.center_version + 1,
                                  add_dur_ms=0 if (is_single or scoped) else dur_added)
        added = _enroll_group(pid, sp.id, trusted, SampleSource.USER_CONFIRMED.value)
        log.info("确认写回中心 speaker=%s cos=%.4f 新样本=%d",
                 sp.id, cos(sp.center, new_center), added)
    repo_speakers.touch_seen(sp.id, pid)
    repo_speakers.add_consent(speaker_id=sp.id, kind="enroll", note=f"project={pid}")
    repo_audit.record(
        "speaker_confirm", target=f"{sp.name}({sp.id})", project_id=pid,
        detail=f"说话人{raw} · {applied_count} 句 · 恢复无需识别 {restored_no_need} 句"
               f" · 剔除旧样本 {revoked} · 闸门拦下 {len(blocked)} 句",
    )
    _refresh_status(pid)
    return {
        "action": "confirm", "speaker_id": sp.id, "name": sp.name,
        "applied": applied_count, "revoked_samples": revoked,
        "restored_no_need": restored_no_need,
        "enrolled_samples": added,
        "gate_blocked": blocked,
        "gate_cos": gate_cos,
        "match_state": MatchState.MANUAL.value if is_single else MatchState.AUTO.value,
    }


def _do_new(
    pid: str, raw: int, target: list[repo_utterances.UttRow],
    body: ResolveBody, model_version: str, only_unnamed: bool = False,
) -> dict[str, Any]:
    """新人建档（T-045）：center = 组内加权中心，center_version=1，样本 user_created。

    only_unnamed=True 时中心与样本只取「还没认名的那批」—— 新档案本来就该只由这批声音
    定义；同组已认给别人的句子掺进来，等于给新人建了一个混了别人声音的档案。
    """

    name = (body.name or "").strip()
    if not name:
        raise InvalidRequest("新建人员必须提供 name")
    if repo_speakers.get_speaker_by_name(name) is not None:
        raise DuplicateSpeakerName(name)

    group_rows = target if only_unnamed else repo_utterances.rows_by_speaker_raw(pid, raw)
    centroid = group_centroid(group_rows)
    if centroid is None:
        raise NoEnrollableSegment(
            f"说话人 {raw} 这{('批未认名的句子' if only_unnamed else '一组')}"
            "没有 ≥1.5s 的可建库片段，无法建档"
        )

    sid = new_id()
    # S10：不传颜色就按「离库里已有色最远」自动分配（旧口径是 10 色循环，
    # 第 11 个人会和第 1 个人同色 —— 用户就再也分不出这两行了）。
    color = _norm_color(body.color) or suggest_color(repo_speakers.colors_in_use())
    repo_speakers.create_speaker(
        sid=sid, name=name, center=centroid, color=color, model_version=model_version,
        note=body.note or "", first_seen_project=pid, last_seen_project=pid,
        # 「必填」的口径见 _gender_required：显式传了空性别才拒，没传就放行
        # （脚本化导入、导出包还原、以及性别字段出现之前的历史档案都不带它）。
        gender=_check_gender(body.gender, required=_gender_required(body)),
        birthday=_check_birthday(body.birthday),
        hobbies=body.hobbies.strip(),
    )
    if body.tags:
        repo_speakers.set_speaker_tags(sid, body.tags)
    if only_unnamed:
        for u in group_rows:
            repo_utterances.update_utt(
                u.id, speaker_id=sid, match_state=MatchState.AUTO.value,
                confidence=None, candidates=[], corrected=False,
            )
    else:
        repo_utterances.bulk_update_match(
            pid, raw, speaker_id=sid, match_state=MatchState.AUTO.value,
            confidence=None, candidates=None,
        )
    # 新人建档没有「当前中心」可对照（中心就是这批声音算出来的），所以不过闸门。
    added = _enroll_group(pid, sid, group_rows, SampleSource.USER_CREATED.value)
    repo_speakers.recount_speaker(sid)
    repo_speakers.add_consent(speaker_id=sid, kind="enroll", note=f"project={pid}")
    repo_audit.record(
        "speaker_create", target=f"{name}({sid})", project_id=pid,
        detail=f"说话人{raw} · 样本 {added}",
    )
    log.info("新建人员 project=%s raw=%d → %s(%s) 样本=%d", pid, raw, name, sid, added)
    _refresh_status(pid)
    return {"action": "new", "speaker_id": sid, "name": name, "applied": len(group_rows),
            "samples": added}


def _do_unassign(
    pid: str,
    raw: int,
    target: list[repo_utterances.UttRow],
    is_single: bool = False,
    only_unnamed: bool = False,
) -> dict[str, Any]:
    """撤销认名：组回到 new，关联样本 revoked（TC-050 误判保护）。

    is_single=True（apply_all=false + utterance_id）时只撤这一句 —— 早先这里不分单句
    整组一律 bulk_update_match，于是「单句撤销认名」实际清空了整组几百句（用户点了
    一句，一个组的人全没了归属）。单句走逐句 update_utt，与 _do_no_need / 批量改派同语义。
    """

    old_sids = {u.speaker_id for u in target if u.speaker_id}
    revoked = 0
    for u in target:
        if u.speaker_id:
            revoked += repo_speakers.revoke_by_utterance(u.id)
    if is_single or only_unnamed:
        for u in target:
            repo_utterances.update_utt(
                u.id, speaker_id=None, match_state=MatchState.NEW.value,
                confidence=None, candidates=[], corrected=True,
            )
    else:
        repo_utterances.bulk_update_match(
            pid, raw, speaker_id=None, match_state=MatchState.NEW.value,
            confidence=None, candidates=None,
        )
    for osid in old_sids:
        _rebuild_center(osid)
    repo_audit.record(
        "speaker_unassign", target=f"说话人{raw}", project_id=pid,
        detail=("单句" if is_single else ("未认名子集" if only_unnamed else "整组"))
        + f"撤销 {len(target)} 句 · 剔除样本 {revoked}",
    )
    _refresh_status(pid)
    log.info("撤销认名 project=%s raw=%d 单句=%s revoked=%d", pid, raw, is_single, revoked)
    return {
        "action": "unassign", "speaker_raw": raw, "revoked_samples": revoked,
        "applied": len(target),
    }


def _do_no_need(
    pid: str,
    raw: int,
    target: list[repo_utterances.UttRow],
    is_single: bool,
    only_unnamed: bool = False,
) -> dict[str, Any]:
    """T-202：标「无需识别」—— 旁听者只说了一两句，用户不需要知道他是谁。

    与 unassign 的区别：unassign 回到 new（仍算待确认，等着建档）；no_need 是
    **终局判定**：corrected=1（机器重认不再碰）+ 不在 pending 口径里（工程能定稿）+
    绝不建档、绝不动声纹库。若这句曾指向某人，同 unassign 口径撤销样本并重算中心。
    """

    old_sids = {u.speaker_id for u in target if u.speaker_id}
    revoked = changed = 0
    for u in target:
        if u.match_state == MatchState.NO_NEED.value and u.speaker_id is None:
            continue  # 幂等：已经是无需识别
        repo_utterances.update_utt(
            u.id, speaker_id=None, match_state=MatchState.NO_NEED.value,
            corrected=True, candidates=[],
        )
        revoked += repo_speakers.revoke_by_utterance(u.id)
        changed += 1
    for osid in old_sids:
        _rebuild_center(osid)
    repo_audit.record(
        "speaker_no_need", target=f"说话人{raw}", project_id=pid,
        detail=("单句" if is_single else ("未认名子集" if only_unnamed else "整组")) +
               f"标无需识别 · {changed} 句 · 剔除样本 {revoked}",
    )
    _refresh_status(pid)
    log.info("无需识别 project=%s raw=%d 句=%d revoked=%d", pid, raw, changed, revoked)
    return {"action": "no_need", "speaker_raw": raw, "applied": changed,
            "revoked_samples": revoked}


def _slice_embed(st: Any, path: Any, start_ms: int, end_ms: int) -> Any:
    """同步：按时间窗解码 → 声纹向量。走线程池调用，别堵事件循环。"""

    return st.extractor.embed_window(path, int(start_ms), int(end_ms))


@router.post("/api/projects/{pid}/utterances/{uid}/enroll")
async def enroll_utterance(
    request: Request, pid: str, uid: str, body: UttEnrollBody
) -> dict[str, Any]:
    """用**单句**建声纹（S9）：新建人员 / 补进既有人员。见 UttEnrollBody 的说明。

    这一句的向量是**就地从音频重新算的**，不依赖它是否进过 ⑤ 声纹阶段（短句通常没算过）；
    算完顺手写回 embedding/seg_dur_ms/quality，这一句从此既是结论也是可复用样本。
    """

    st = vs(request)
    proj = _require_project(pid)
    if not body.consent:
        raise ConsentRequired(
            "建档或补充样本会把这段声音存入本地声纹库，请先勾选「已获得说话人同意」"
        )
    u = repo_utterances.get(uid)
    if u is None or u.project_id != pid:
        raise InvalidRequest(f"逐字稿条目不存在：{uid}")

    dur_ms = int(u.seg_dur_ms or (u.end_ms - u.start_ms))
    min_ms = int(float(st.settings.min_seg_sec) * 1000)
    if dur_ms < min_ms:
        raise NoEnrollableSegment(
            f"这一句只有 {dur_ms / 1000:.1f}s，短于建库下限 {st.settings.min_seg_sec:.1f}s；"
            " 请挑这一组里更长的一句话来建档"
        )

    from src.storage import files as files_mod

    path = files_mod.ProjectFiles(st.settings.projects_dir, pid).play_audio()
    if path is None or not path.exists():
        raise InvalidRequest("这个工程找不到可用的音频文件，取不到声纹（可能已被清理）")

    loop = asyncio.get_running_loop()
    try:
        vec = await loop.run_in_executor(None, _slice_embed, st, path, u.start_ms, u.end_ms)
    except ValueError as exc:      # embed_slice 对 <100ms 的兜底
        raise NoEnrollableSegment(f"这一句太短，取不到声纹：{exc}") from None

    # 粗略质量分：与阶段口径一致，3s 以上记满分（只用于样本排序，不参与阈值判定）
    quality = float(min(1.0, max(0.0, dur_ms / 3000.0)))
    scene = str(proj.scene or "")

    if body.action == "new":
        name = (body.name or "").strip()
        if not name:
            raise InvalidRequest("新建人员必须提供 name")
        if repo_speakers.get_speaker_by_name(name) is not None:
            raise DuplicateSpeakerName(name)
        sid = new_id()
        repo_speakers.create_speaker(
            sid=sid, name=name, center=vec,
            # S10：不传颜色走自动配色（与 _do_new 同口径），不再按 speaker_raw 取模上色。
            color=_norm_color(body.color) or suggest_color(repo_speakers.colors_in_use()),
            model_version=st.settings.model_version, note=body.note or "",
            first_seen_project=pid, last_seen_project=pid,
            gender=_check_gender(body.gender, required=_gender_required(body)),
            birthday=_check_birthday(body.birthday), hobbies=body.hobbies.strip(),
        )
        if body.tags:
            repo_speakers.set_speaker_tags(sid, body.tags)
        source = SampleSource.USER_CREATED.value
        audit_action = "speaker_create"
    else:
        if not body.speaker_id:
            raise InvalidRequest("confirm 必须提供 speaker_id")
        sp = repo_speakers.get_speaker(body.speaker_id)
        if sp is None or sp.archived:
            raise SpeakerNotFound(f"声纹档案不存在或已归档：{body.speaker_id}")
        sid = sp.id
        # 一句算不得多硬的证据 → 只按 emb_update_w 把中心挪一小步，避免一句带偏整个声纹
        new_center = incremental_update(sp.center, vec, st.settings.emb_update_w)
        repo_speakers.bump_center(sid, center=new_center, version=sp.center_version + 1)
        source = SampleSource.USER_CONFIRMED.value
        audit_action = "speaker_confirm"

    repo_speakers.add_sample(
        sample_id=new_id(), speaker_id=sid, embedding=vec, duration_ms=dur_ms,
        project_id=pid, utterance_id=u.id, quality=quality, source=source, scene=scene,
    )
    repo_speakers.recount_speaker(sid)
    repo_speakers.touch_seen(sid, pid)
    repo_utterances.update_utt(
        uid, speaker_id=sid, match_state=MatchState.MANUAL.value, corrected=True,
        embedding=emb_to_blob(vec), enrollable=1, seg_dur_ms=dur_ms, quality=quality,
    )
    sp2 = repo_speakers.get_speaker(sid)
    name2 = sp2.name if sp2 else (body.name or "")
    repo_speakers.add_consent(speaker_id=sid, kind="enroll",
                              note=f"project={pid} · utterance={uid}")
    repo_audit.record(
        audit_action, target=f"{name2}({sid})", project_id=pid,
        detail=f"单句建档 说话人{u.speaker_raw} · {dur_ms}ms · {u.text[:30]}",
    )
    _refresh_status(pid)
    log.info("单句建档 project=%s uid=%s → %s(%s) %dms", pid, uid, name2, sid, dur_ms)
    return ok({
        "action": body.action, "speaker_id": sid, "name": name2,
        "utterance_id": uid, "dur_ms": dur_ms, "quality": quality,
        "match_state": MatchState.MANUAL.value,
    })


# ---------------- 合并提示（R9 / M3）----------------

@router.get("/api/projects/{pid}/merge-hints")
async def list_merge_hints(request: Request, pid: str, only_open: bool = True) -> dict[str, Any]:
    _require_project(pid)
    hints = repo_projects.list_merge_hints(pid, only_open=only_open)
    return ok({"project_id": pid, "hints": hints, "count": len(hints)})


@router.post("/api/projects/{pid}/merge-hints/{hid}/resolve")
async def resolve_merge_hint(
    request: Request, pid: str, hid: str, body: MergeHintResolveBody
) -> dict[str, Any]:
    """合并提示处理：merge → 合并两个 speaker_raw 组；dismiss → 仅标记已处理。

    ⚠️ 这里合并的是「同一录音内被拆成两个编号」的组（speaker_raw），
    不是声纹库人员合并（那走 POST /api/speakers/merge）。
    """

    _require_project(pid)
    hints = repo_projects.list_merge_hints(pid, only_open=False)
    hint = next((h for h in hints if h["id"] == hid), None)
    if hint is None:
        raise InvalidRequest(f"合并提示不存在：{hid}")
    repo_projects.resolve_merge_hint(hid)

    if body.action == "dismiss":
        return ok({"action": "dismiss", "hint_id": hid})

    a, b = int(hint["speaker_raw_a"]), int(hint["speaker_raw_b"])
    keep, drop = (a, b) if a <= b else (b, a)
    # 把 drop 组的句子并到 keep 组（统一 speaker_raw），认名结论沿用 keep 组
    keep_rows = repo_utterances.rows_by_speaker_raw(pid, keep)
    probe = next((r for r in keep_rows if r.enrollable), keep_rows[0] if keep_rows else None)
    sid = probe.speaker_id if probe else None
    state = probe.match_state if probe else MatchState.NEW.value
    for u in repo_utterances.rows_by_speaker_raw(pid, drop):
        repo_utterances.update_utt(
            u.id, speaker_raw=keep, speaker_id=sid, match_state=state, corrected=True
        )
    log.info("合并组 project=%s %d←%d", pid, keep, drop)
    repo_audit.record(
        "speaker_group_merge", target=f"{keep}←{drop}", project_id=pid, detail=f"合并提示 {hid}"
    )
    _refresh_status(pid)
    return ok({"action": "merge", "hint_id": hid, "merged_into": keep, "merged_from": drop})




def _name_of(sid: str | None) -> str | None:
    if not sid:
        return None
    sp = repo_speakers.get_speaker(sid)
    return sp.name if sp else None


def _relabel_groups(pid: str, raws: list[int], settings: Any) -> dict[int, dict[str, Any]]:
    """对这些组用当前声纹库重新认名并写回（拆组 / 并组后用）。"""
    # 与「重新认名」不同：用户刚亲手拆过/并过组，组身份已变，整组重判（不过滤 corrected）。

    speakers, centers = repo_speakers.active_centers()
    rows = [r for raw in raws for r in repo_utterances.rows_by_speaker_raw(pid, raw)]
    if not speakers or not rows:
        return {}
    results = matcher.match_project(rows, centers, speakers, settings)
    out: dict[int, dict[str, Any]] = {}
    for raw in raws:
        res = results.get(raw)
        if res is None:
            continue
        cand = [c.to_json() for c in res.candidates]
        repo_utterances.bulk_update_match(
            pid, raw, speaker_id=res.speaker_id, match_state=res.state,
            confidence=res.confidence, candidates=cand,
        )
        out[raw] = {
            "state": str(res.state),
            "speaker_id": res.speaker_id,
            "speaker_name": _name_of(res.speaker_id),
            "candidates": cand,
        }
    return out


@router.get("/api/projects/{pid}/separation-report")
async def separation_report(request: Request, pid: str) -> dict[str, Any]:
    """分离质检矩阵（T-118）：各组中心两两余弦 + 每组时长/句数。只给人看，不自动动作。"""

    st = vs(request)
    _require_project(pid)
    rows = repo_utterances.all_by_project(pid)
    by_raw: dict[int, list[repo_utterances.UttRow]] = {}
    for r in rows:
        by_raw.setdefault(int(r.speaker_raw), []).append(r)
    centroids: dict[int, Any] = {}
    for raw, group in by_raw.items():
        c = group_centroid(group)
        if c is not None:
            centroids[raw] = c
    raws = sorted(centroids)
    matrix = [[round(cos(centroids[a], centroids[b]), 4) for b in raws] for a in raws]
    groups: list[dict[str, Any]] = []
    for raw in sorted(by_raw):
        group = by_raw[raw]
        probe = next((r for r in group if r.speaker_id), None)
        sid = probe.speaker_id if probe else None
        groups.append({
            "speaker_raw": raw,
            "utt_count": len(group),
            "enrollable_count": sum(1 for r in group if bool(r.enrollable) and r.embedding),
            "dur_sec": round(sum(r.end_ms - r.start_ms for r in group) / 1000.0, 1),
            "speaker_id": sid,
            "speaker_name": _name_of(sid),
            "match_state": (probe.match_state if probe else MatchState.NEW.value),
            "has_centroid": raw in centroids,
        })
    hints = detect_over_separation(centroids, st.settings.merge_hint_cos)
    # 欠分离建议（T-112）：本地 2-means 现算，界面据此让用户「看一眼再决定拆不拆」。
    # 只有一组时算不出什么，group_centroid 为 None 的组（无可建库片段）也跳过。
    splits: list[dict[str, Any]] = []
    for raw, group in sorted(by_raw.items()):
        sug = split_mod.suggest_split(
            group, cos_max=st.settings.split_cos, min_sec=st.settings.split_min_sec
        )
        if sug is not None:
            splits.append({"speaker_raw": raw, **(sug.to_json())})
    return ok({
        "project_id": pid,
        "raws": raws,
        "matrix": matrix,
        "groups": groups,
        "merge_hint_cos": st.settings.merge_hint_cos,
        "split_cos": st.settings.split_cos,
        "split_min_sec": st.settings.split_min_sec,
        "suspects": [h.to_json() for h in hints],
        "splits": splits,
    })


@router.post("/api/speakers/groups/{pid}/merge")
async def merge_groups(request: Request, pid: str, body: GroupMergeBody) -> dict[str, Any]:
    """同一录音内两组并成一组（T-117）：并组 → 重跑认名 → 重算中心 → 刷新状态。"""

    st = vs(request)
    _require_project(pid)
    a, b = int(body.a), int(body.b)
    if a == b:
        raise InvalidRequest("自己和自己合并不需要走这个接口")
    if not repo_utterances.rows_by_speaker_raw(pid, a):
        raise InvalidRequest(f"组 {a} 不存在或没有句子")
    if not repo_utterances.rows_by_speaker_raw(pid, b):
        raise InvalidRequest(f"组 {b} 不存在或没有句子")
    keep, drop = (a, b) if a <= b else (b, a)
    probe = next((r for r in repo_utterances.rows_by_speaker_raw(pid, keep) if r.speaker_id), None)
    sid = probe.speaker_id if probe else None
    state = probe.match_state if probe else MatchState.NEW.value
    moved = 0
    for u in repo_utterances.rows_by_speaker_raw(pid, drop):
        repo_utterances.update_utt(
            u.id, speaker_raw=keep, speaker_id=sid, match_state=state, corrected=True
        )
        moved += 1
    repo_projects.clear_merge_hints_for(pid, drop)
    relabeled = _relabel_groups(pid, [keep], st.settings)
    if sid:
        _rebuild_center(sid)
    _refresh_status(pid)
    log.info("并组 project=%s %d<-%d 句数=%d", pid, keep, drop, moved)
    repo_audit.record(
        "speaker_group_merge", target=f"{keep}←{drop}", project_id=pid, detail=f"移动 {moved} 句"
    )
    return ok({
        "merged_into": keep,
        "merged_from": drop,
        "moved": moved,
        "relabeled": relabeled,
    })


@router.post("/api/speakers/groups/{pid}/{raw}/split")
async def split_group(
    request: Request, pid: str, raw: int, body: GroupSplitBody
) -> dict[str, Any]:
    """把一组拆成两组（T-112）：用户点确认才拆，绝不自动。"""

    st = vs(request)
    _require_project(pid)
    group = repo_utterances.rows_by_speaker_raw(pid, raw)
    if not group:
        raise InvalidRequest(f"组 {raw} 不存在或没有句子")
    uids = list(body.uids or [])
    sug = None
    if not uids:
        sug = split_mod.suggest_split(
            group, cos_max=st.settings.split_cos, min_sec=st.settings.split_min_sec
        )
        if sug is None:
            raise InvalidRequest("这一组看不出两个人：余弦与两侧时长没有同时满足，或片段太少")
        uids = list(sug.uids_b)
    new_raw = repo_utterances.max_speaker_raw(pid) + 1
    moved = repo_utterances.move_group(pid, from_raw=raw, to_raw=new_raw, uids=uids)
    if moved == 0:
        raise InvalidRequest("给的句子不属于这一组，没有可拆的")
    # 建议拆分/整组拆分沿用自动重认；用户手工划出“这是另一个人”时必须保持未认名，
    # 否则新组会立刻被当前声纹库认回原说话人，等于否定用户刚做的拆分。
    relabeled = _relabel_groups(pid, [raw, new_raw], st.settings) if body.relabel else {}
    _refresh_status(pid)
    log.info("拆组 project=%s %d->%d 句数=%d", pid, raw, new_raw, moved)
    repo_audit.record(
        "speaker_split", target=f"{raw}→{new_raw}", project_id=pid, detail=f"拆分 {moved} 句"
    )
    return ok({
        "raw": raw,
        "new_raw": new_raw,
        "moved": moved,
        "suggest": (sug.to_json() if sug else None),
        "relabeled": relabeled,
    })


@router.post("/api/speakers/groups/{pid}/{raw}/detach-unnamed")
async def detach_unnamed(request: Request, pid: str, raw: int) -> dict[str, Any]:
    """把一组里**还没认名**的句子独立成一个新编号（用户手动收拾混组用）。

    用户场景（原话）：「系统把 AB 两个人认成了同一个人……用户听到 B 的声音时，发现指派
    错误……只好把关于 B 的发言部分批量改派为『撤销认名』，撤销后系统恢复这部分为
    『说话人2』，之后却无法在右侧发言人里找到『说话人2』」。

    为什么会「找不到」：撤销只把**选中句**的 speaker_id 置空，同组其余句（属于 A）仍是
    某人 —— 这一组于是成了「混组」，卡片顶着 A 的名字，rematch 又（改前）整组跳过它。
    这里给出一步到位的出口：把组内所有还没归属的句子**整体挪到一个新编号**，于是

      * 右侧立刻多出一张「说话人 N」卡片（就是用户找不到的那个「说话人2」）；
      * 原组只剩已认名的句子，卡片名与逐字稿不再打架；
      * 新组的句子 corrected=0（move_group mark_corrected=False），「重新认名」/「声纹匹配」
        都还能接着把它们认出去 —— 刚独立出来就被锁死是最坏的体验。

    刻意**不**对新组跑 _relabel_groups：那会拿当前声纹库立刻再认一遍，很可能又被认回 A
    （B 本就与 A 相似），用户眼睁睁看着自己刚分出来的组被机器合回去。用户点名要做的事，
    交给用户用手上的「声纹匹配 / 建档命名」来收尾。
    """

    _require_project(pid)
    group = repo_utterances.rows_by_speaker_raw(pid, raw)
    if not group:
        raise InvalidRequest(f"组 {raw} 不存在或没有句子")

    pending = repo_utterances.pending_unnamed_rows(pid, raw)
    if not pending:
        raise InvalidRequest(
            f"说话人 {raw} 没有「还没认名」的句子可独立 —— 这一组要么已全部认名，"
            "要么剩下的都是你标过的『无需识别』"
        )
    # ⚠️ 判据是「组内有没有已认名的句子」，不是「pending 是否等于整组」：后者是个弱代理
    #   —— pristine 形态的整组未认名组里，短句（short_follow）本来就不在 pending 口径内，
    #   于是 len(pending) = 26 < len(group) = 46，弱判据会放行一次没有意义的「独立」。
    #   本功能的语义只有一种：**把「不属于本组已认名那个人」的句子分出去**；
    #   组里一个人都没认过时无从谈起（直接改标注 / 重新认名即可）。
    if not any(r.speaker_id for r in group):
        raise InvalidRequest(
            f"说话人 {raw} 整组都还没认名，没有可分离的部分（直接改标注或重新认名即可）"
        )

    new_raw = repo_utterances.max_speaker_raw(pid) + 1
    moved = repo_utterances.move_group(
        pid, from_raw=raw, to_raw=new_raw, uids=[r.id for r in pending], mark_corrected=False,
    )
    _refresh_status(pid)
    repo_audit.record(
        "speaker_detach_unnamed", target=f"{raw}→{new_raw}", project_id=pid,
        detail=f"把 {moved} 句未认名的句子独立成说话人 {new_raw}",
    )
    log.info("独立未认名 project=%s %d->%d 句数=%d", pid, raw, new_raw, moved)
    return ok({
        "raw": raw,
        "new_raw": new_raw,
        "moved": moved,
        # 旧组留下来的是已认名的句子数（用户据此确认「A 没被顺走」）
        "remain": len(group) - moved,
    })


@router.post("/api/projects/{pid}/speakers/{raw}/repair-contamination")
async def repair_contamination(
    request: Request, pid: str, raw: int, body: ContaminationRepairBody
) -> dict[str, Any]:
    """把组内已确认更像另一位人员的句子拆出并改判（用户点确认后执行）。

    与 split_group 的分工：
      * split_group 是“这一组看起来像两个人”，把一侧另起编号，之后可重认；
      * 本接口是“这些句子已经明确更像库里某个人”，直接移到那个人的编号下并写 manual，
        一步完成。两者都不自动执行，必须由用户在混入检测结果上点确认。
    """

    if not body.consent:
        raise ConsentRequired("改判并把声音写入本地声纹库前，必须确认已获得本人同意")
    st = vs(request)
    _require_project(pid)
    group = repo_utterances.rows_by_speaker_raw(pid, raw)
    if not group:
        raise InvalidRequest(f"组 {raw} 不存在或没有句子")
    target = repo_speakers.get_speaker(body.speaker_id)
    if target is None or target.archived:
        raise SpeakerNotFound(f"声纹档案不存在或已归档：{body.speaker_id}")

    wanted = set(body.uids)
    moving = [r for r in group if r.id in wanted]
    if not moving:
        raise InvalidRequest("给的句子不属于这个说话人组，没有可拆的")
    if any(r.speaker_id == target.id for r in moving):
        raise InvalidRequest("这些句子已经归属目标人员，无需重复拆出")

    # 目标人若已在本工程有编号，直接并过去；否则另起一个新编号。
    target_raw = next(
        (int(r.speaker_raw) for r in repo_utterances.all_by_project(pid)
         if r.speaker_id == target.id and int(r.speaker_raw) != int(raw)),
        None,
    )
    if target_raw is None:
        target_raw = repo_utterances.max_speaker_raw(pid) + 1

    old_sids = sorted({str(r.speaker_id) for r in moving if r.speaker_id})
    moved = repo_utterances.move_group(
        pid, from_raw=int(raw), to_raw=int(target_raw),
        uids=[r.id for r in moving], mark_corrected=True,
    )
    if moved == 0:
        raise InvalidRequest("没有可拆出的句子")

    for r in moving:
        repo_utterances.update_utt(
            r.id,
            speaker_id=target.id,
            match_state=MatchState.MANUAL.value,
            corrected=True,
            confidence=None,
            candidates=[],
        )
        repo_speakers.revoke_by_utterance(r.id)
    for sid in old_sids:
        _rebuild_center(sid)

    moved_rows = repo_utterances.rows_by_speaker_raw(pid, int(target_raw))
    moved_rows = [r for r in moved_rows if r.id in {x.id for x in moving}]
    centroid = group_centroid(moved_rows)
    added = 0
    if centroid is not None:
        new_center = incremental_update(
            target.center, centroid, st.settings.emb_update_w
        )
        repo_speakers.bump_center(
            target.id, center=new_center, version=target.center_version + 1
        )
        # 混入修复走的是「用户已逐句点选」的口径（uids 由前端给出），不再过闸门 ——
        # 闸门只拦「整组确认」这条用户无法逐句把关的路径。
        added = _enroll_group(
            pid, target.id, moved_rows, SampleSource.USER_CONFIRMED.value
        )
    repo_speakers.touch_seen(target.id, pid)
    repo_speakers.add_consent(
        speaker_id=target.id, kind="enroll",
        note=f"project={pid} · 混入修复 {raw}→{target_raw}",
    )
    _refresh_status(pid)
    repo_audit.record(
        "speaker_contamination_repair",
        target=f"{raw}→{target_raw}",
        project_id=pid,
        detail=f"拆出 {moved} 句 → {target.name}({target.id}) · 新增样本 {added}",
    )
    log.info(
        "混入修复 project=%s %d→%d 目标=%s 句数=%d 新样本=%d",
        pid, raw, target_raw, target.id, moved, added,
    )
    return ok({
        "from_raw": int(raw),
        "to_raw": int(target_raw),
        "speaker_id": target.id,
        "speaker_name": target.name,
        "moved": moved,
        "added_samples": added,
    })


@router.post("/api/projects/{pid}/recheck")
async def start_recheck(request: Request, pid: str) -> dict[str, Any]:
    """触发逐句复核作业（T-111）。kind=recheck 不碰云端，永远 ¥0。"""

    st = vs(request)
    _require_project(pid)
    if repo_utterances.count_by_project(pid) == 0:
        raise InvalidRequest("该工程还没有逐字稿，无法复核")
    tid = await st.orchestrator.enqueue(pid, kind=TaskKind.RECHECK.value)
    return ok({"task_id": tid, "kind": TaskKind.RECHECK.value, "est_cost_yuan": 0.0})


# ---------------- 声纹库管理（F6）----------------

def _speaker_view(s: repo_speakers.SpeakerRow) -> dict[str, Any]:
    return {
        "id": s.id, "name": s.name, "note": s.note, "color": s.color,
        "role": s.role, "org": s.org,
        "gender": s.gender, "birthday": s.birthday, "hobbies": s.hobbies,
        "center_version": s.center_version, "total_dur_ms": s.total_dur_ms,
        "sample_count": s.sample_count, "model_version": s.model_version,
        "first_seen_project": s.first_seen_project, "last_seen_project": s.last_seen_project,
        "archived": s.archived, "created_at": s.created_at, "updated_at": s.updated_at,
    }


def _tag_view(t: repo_speakers.TagRow) -> dict[str, Any]:
    return {"id": t.id, "name": t.name, "color": t.color, "count": t.count}


@router.get("/api/speakers")
async def list_speakers(
    request: Request, include_archived: bool = False, tag: str | None = None
) -> dict[str, Any]:
    """声纹库清单。tag=<标签id> 时只回该标签下的人（S10 按标签筛选取人）。

    标签随卡片一起返回（tags_map 一次查完）：前端要在卡片上显示标签，
    让 N+1 次请求去逐个补是最容易在库变大时把列表拖慢的写法。
    """

    rows = repo_speakers.list_speakers(include_archived=include_archived)
    if tag:
        allowed = set(repo_speakers.speaker_ids_with_tag(tag, include_archived=include_archived))
        rows = [s for s in rows if s.id in allowed]
    tmap = repo_speakers.tags_map([s.id for s in rows])
    items = []
    for s in rows:
        view = _speaker_view(s)
        view["tags"] = [_tag_view(t) for t in tmap.get(s.id, [])]
        items.append(view)
    return ok({"items": items, "total": len(items)})


# ---------------- S10 标签（T-220）----------------
# 标签是声纹库的全局属性，作为选人时的筛选维度。三个入口都写审计：
# 标签是「多人共用的分类」，谁改了会影响所有人，事后要查得到。


@router.get("/api/tags")
async def list_tags(request: Request) -> dict[str, Any]:
    rows = repo_speakers.list_tags(with_counts=True)
    return ok({"items": [_tag_view(t) for t in rows], "total": len(rows)})


@router.post("/api/tags")
async def create_tag(request: Request, body: TagBody) -> dict[str, Any]:
    """建标签。同名（归一后）**返回已有标签**而不是报错 —— 用户的意图是「用这个标签」。"""

    nm = body.name.strip()
    if not nm:
        raise InvalidRequest("标签名不能为空")
    before = repo_speakers.get_tag_by_name(nm)
    t = repo_speakers.create_tag(nm, color=body.color)
    if before is None:
        repo_audit.record("tag_create", target=t.name, detail="标签 " + t.name)
    return ok({"tag": _tag_view(t), "existed": before is not None})


@router.patch("/api/tags/{tid}")
async def update_tag(request: Request, tid: str, body: TagBody) -> dict[str, Any]:
    t = repo_speakers.get_tag(tid)
    if t is None:
        raise SpeakerNotFound(f"标签不存在：{tid}")
    try:
        updated = repo_speakers.update_tag(tid, name=body.name, color=body.color)
    except ValueError as exc:      # 改名撞到别的标签 → 400 + 人话
        raise InvalidRequest(str(exc)) from None
    repo_audit.record("tag_rename", target=str(body.name), detail=f"原「{t.name}」→「{body.name}」")
    assert updated is not None
    return ok({"tag": _tag_view(updated)})


@router.delete("/api/tags/{tid}")
async def delete_tag(request: Request, tid: str) -> dict[str, Any]:
    t = repo_speakers.get_tag(tid)
    if t is None:
        raise SpeakerNotFound(f"标签不存在：{tid}")
    n = repo_speakers.delete_tag(tid)
    repo_audit.record("tag_delete", target=t.name, detail=f"解除 {n} 处关联")
    return ok({"deleted": tid, "name": t.name, "unlinked": n})


@router.post("/api/speakers/recolor")
async def recolor_speakers(request: Request) -> dict[str, Any]:
    """整库重排配色（S10）：库大了之后旧口径会撞色，给一个人工可控的重排开关。

    只改 speakers.color，不动任何声纹数据与工程标注 —— 因此不需要确认流程，
    但写审计（用户之后发现「颜色怎么变了」有个可查的解释）。
    """

    result = repo_speakers.recolor_speakers(include_archived=False)
    repo_audit.record(
        "speaker_recolor", target="声纹库",
        detail=f"重排 {result['total']} 人，改色 {result['changed']} 人",
    )
    return ok(result)
@router.get("/api/speakers/{sid}")
async def get_speaker(request: Request, sid: str) -> dict[str, Any]:
    s = repo_speakers.get_speaker(sid)
    if s is None:
        raise SpeakerNotFound(f"声纹档案不存在：{sid}")
    samples = repo_speakers.list_samples(sid)
    return ok({
        **_speaker_view(s),
        "tags": [_tag_view(t) for t in repo_speakers.tags_of_speaker(sid)],
        "consents": repo_speakers.list_consents(sid),   # T-162：同意记录可查
        "samples": [
            {"id": sm.id, "project_id": sm.project_id, "utterance_id": sm.utterance_id,
             "duration_ms": sm.duration_ms, "quality": sm.quality, "source": sm.source,
             "created_at": sm.created_at}
            for sm in samples
        ],
    })


@router.get("/api/speakers/{sid}/samples")
async def list_speaker_samples(
    request: Request,
    sid: str,
    include_revoked: bool = True,
    scene: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """多样本治理清单：来源、场景、质量、SNR 与撤销状态一次看全。"""

    s = repo_speakers.get_speaker(sid)
    if s is None:
        raise SpeakerNotFound(f"声纹档案不存在：{sid}")
    rows = repo_speakers.list_samples(
        sid, include_revoked=include_revoked, scene=scene
    )
    if source:
        rows = [row for row in rows if row.source == source]
    active = sum(1 for row in rows if not row.revoked)
    return ok({
        "speaker_id": sid,
        "items": [
            {
                "id": sm.id,
                "project_id": sm.project_id,
                "utterance_id": sm.utterance_id,
                "duration_ms": sm.duration_ms,
                "quality": sm.quality,
                "snr": sm.snr,
                "source": sm.source,
                "scene": sm.scene,
                "revoked": bool(sm.revoked),
                "created_at": sm.created_at,
                "anomaly": bool(
                    (sm.quality is not None and float(sm.quality) < 0.35)
                    or (sm.snr is not None and float(sm.snr) < 10)
                    or int(sm.duration_ms) < max(1000, int(vs(request).settings.min_seg_sec * 1000))
                ),
            }
            for sm in rows
        ],
        "total": len(rows),
        "active": active,
        "revoked": len(rows) - active,
        "scenes": sorted({str(sm.scene or "") for sm in rows if sm.scene}),
        "sources": sorted({str(sm.source or "") for sm in rows if sm.source}),
    })


@router.patch("/api/speakers/{sid}/samples/{sample_id}")
async def patch_speaker_sample(
    request: Request, sid: str, sample_id: str, body: SamplePatchBody
) -> dict[str, Any]:
    """撤销/恢复一条样本；成功后立即按剩余有效样本重算中心。"""

    s = repo_speakers.get_speaker(sid)
    if s is None:
        raise SpeakerNotFound(f"声纹档案不存在：{sid}")
    sm = repo_speakers.get_sample(sample_id)
    if sm is None or sm.speaker_id != sid:
        raise SpeakerNotFound(f"样本不存在：{sample_id}")
    if body.revoked:
        remaining = repo_speakers.sample_count(sid, include_revoked=False)
        if not sm.revoked and remaining <= 1:
            raise InvalidRequest("这是最后一条有效样本，撤销后无法重算声纹中心")
    changed = repo_speakers.set_sample_revoked(sample_id, body.revoked)
    repo_speakers.recount_speaker(sid)
    if changed:
        _rebuild_center(sid)
    repo_audit.record(
        "sample_revoke" if body.revoked else "sample_restore",
        target=sample_id, detail=f"{s.name}({sid}) · changed={changed}",
    )
    fresh = repo_speakers.get_sample(sample_id)
    return ok({
        "sample_id": sample_id,
        "revoked": bool(fresh.revoked) if fresh else body.revoked,
        "changed": changed,
        "active_samples": repo_speakers.sample_count(sid, include_revoked=False),
        "center_version": (repo_speakers.get_speaker(sid) or s).center_version,
    })


@router.get("/api/speakers/{sid}/hygiene")
async def speaker_hygiene(request: Request, sid: str) -> dict[str, Any]:
    """声纹库清洗体检（纯读 · 零费用 · 不写库）。

    回答「这个档案有没有被写脏」：哪些样本离群、是不是混进了两个人、
    剔除后中心会怎么变。**只标不动** —— 动手必须走
    POST /api/speakers/{sid}/samples/hygiene，用户逐条勾选。
    """

    st = vs(request)
    sp = repo_speakers.get_speaker(sid)
    if sp is None:
        raise SpeakerNotFound(f"声纹档案不存在：{sid}")
    samples = repo_speakers.list_samples(sid, include_revoked=False)
    speakers, centers = repo_speakers.active_centers()
    report = hygiene_mod.inspect_speaker(
        sp, samples, speakers, centers,
        outlier_cos=st.settings.outlier_cos,
        outlier_margin=st.settings.outlier_margin,
        mixed_gap=st.settings.mixed_gap,
        scene_shift_cos=st.settings.scene_shift_cos,
        polluted_ratio=st.settings.polluted_ratio,
        loose_median_cos=st.settings.loose_median_cos,
    )
    log.info(
        "声纹体检 speaker=%s 样本=%d 离群=%d 结论=%s",
        sid, len(samples), len(report.outliers),
        report.cluster.verdict if report.cluster else "-",
    )
    # 离群样本按**来源工程**聚合：污染几乎总是「某一场会议把别人整段确认成了他」，
    # 逐条看 28 条离群没意义，按工程看就是「SMA运营方案沟通会 11 条」—— 一次剔干净。
    by_project: dict[str, dict[str, Any]] = {}
    for f in report.outliers:
        key = str(f.project_id or "")
        g = by_project.setdefault(key, {
            "project_id": f.project_id,
            "project_name": _project_name(f.project_id),
            "count": 0, "total_ms": 0, "sample_ids": [],
            "worst_cos": 1.0, "confirmed": 0,
        })
        g["count"] += 1
        g["total_ms"] += int(f.duration_ms or 0)
        g["sample_ids"].append(f.sample_id)
        g["worst_cos"] = round(min(float(g["worst_cos"]), float(f.own_cos)), 4)
        if f.confirmed_at:
            g["confirmed"] += 1
    # 污染重的排前面：先剔「整场都是别人声音」的，而不是零散的一两条
    project_groups = sorted(
        by_project.values(), key=lambda g: (-int(g["count"]), float(g["worst_cos"]))
    )
    return ok({
        **report.to_json(),
        "confirmed": repo_speakers.confirmed_count(sid),
        "outlier_projects": project_groups,
        "thresholds": {
            "outlier_cos": st.settings.outlier_cos,
            "outlier_margin": st.settings.outlier_margin,
            "mixed_gap": st.settings.mixed_gap,
            "scene_shift_cos": st.settings.scene_shift_cos,
            "polluted_ratio": st.settings.polluted_ratio,
            "loose_median_cos": st.settings.loose_median_cos,
        },
    })


@router.post("/api/speakers/{sid}/samples/hygiene")
async def apply_sample_hygiene(
    request: Request, sid: str, body: SampleHygieneActionBody
) -> dict[str, Any]:
    """对体检出的样本执行批量动作：剔除 / 改判归属 / 明确保留。

    三个动作的共同点：**都是用户逐条勾选后的决定**，系统不替用户判断哪条该删。
    revoke 与 reassign 都会立即重算受影响档案的中心。
    """

    sp = repo_speakers.get_speaker(sid)
    if sp is None:
        raise SpeakerNotFound(f"声纹档案不存在：{sid}")
    wanted = list(dict.fromkeys(body.sample_ids))
    owned = {sm.id: sm for sm in repo_speakers.list_samples(sid, include_revoked=True)}
    missing = [i for i in wanted if i not in owned]
    if missing:
        raise InvalidRequest(f"有 {len(missing)} 条样本不属于这个档案：{missing[:3]}")

    if body.action == "keep":
        # 清洗确认状态是**持久化的**：写 confirmed_at，而不是像旧版那样只留审计日志。
        # 用户原话：「进去以后看到所有的条数都是已核对……应该有一个待确认和已确认」。
        # 样本本身不动（它一直参与中心重算），只是从「待确认」清单里消掉。
        changed = repo_speakers.set_sample_confirmed(wanted, True)
        repo_audit.record(
            "sample_keep", target=f"{sp.name}({sid})",
            detail=f"人工确认是本人 {changed} 条",
        )
        log.info("声纹清洗确认 speaker=%s 条数=%d", sid, changed)
        return ok({
            "action": "keep", "applied": changed,
            "active_samples": repo_speakers.sample_count(sid, include_revoked=False),
            "confirmed_samples": repo_speakers.confirmed_count(sid),
        })

    if body.action == "unconfirm":
        changed = repo_speakers.set_sample_confirmed(wanted, False)
        repo_audit.record(
            "sample_unconfirm", target=f"{sp.name}({sid})",
            detail=f"撤销确认 {changed} 条",
        )
        log.info("声纹清洗撤销确认 speaker=%s 条数=%d", sid, changed)
        return ok({
            "action": "unconfirm", "applied": changed,
            "active_samples": repo_speakers.sample_count(sid, include_revoked=False),
            "confirmed_samples": repo_speakers.confirmed_count(sid),
        })

    if body.action == "revoke":
        active = repo_speakers.sample_count(sid, include_revoked=False)
        # 预留：被剔的样本里已排除的不占额度，真正减少的只有有效样本。
        to_revoke = [i for i in wanted if not owned[i].revoked]
        if active - len(to_revoke) < 1:
            raise InvalidRequest(
                f"剔除后这个档案就没有任何有效样本了（当前 {active} 条），中心无法重算"
            )
        changed = sum(1 for i in to_revoke if repo_speakers.set_sample_revoked(i, True))
        repo_speakers.recount_speaker(sid)
        if changed:
            _rebuild_center(sid)
        repo_audit.record(
            "sample_revoke", target=f"{sp.name}({sid})",
            detail=f"清洗批量剔除 {changed} 条",
        )
        fresh = repo_speakers.get_speaker(sid) or sp
        log.info("声纹清洗剔除 speaker=%s 条数=%d", sid, changed)
        return ok({
            "action": "revoke", "applied": changed,
            "active_samples": repo_speakers.sample_count(sid, include_revoked=False),
            "center_version": fresh.center_version,
        })

    # ---- reassign：迁到另一个档案 ----
    if not body.to_speaker_id:
        raise InvalidRequest("改判归属必须提供 to_speaker_id")
    if body.to_speaker_id == sid:
        raise InvalidRequest("改判的目标不能是这个档案自己")
    if not body.consent:
        raise ConsentRequired(
            "把这段声音迁到另一个人的档案前，必须确认已获得本人同意"
        )
    dst = repo_speakers.get_speaker(body.to_speaker_id)
    if dst is None or dst.archived:
        raise SpeakerNotFound(f"目标声纹档案不存在或已归档：{body.to_speaker_id}")

    moved = repo_speakers.reassign_samples(wanted, sid, dst.id)
    if moved:
        repo_speakers.recount_speaker(sid)
        repo_speakers.recount_speaker(dst.id)
        _rebuild_center(sid)
        _rebuild_center(dst.id)
        repo_speakers.add_consent(
            speaker_id=dst.id, kind="sample", note=f"从 {sp.name}({sid}) 清洗改判 {moved} 条",
        )
    repo_audit.record(
        "sample_reassign",
        target=f"{sp.name}({sid})→{dst.name}({dst.id})",
        detail=f"清洗改判 {moved} 条样本",
    )
    log.info("声纹清洗改判 %s→%s 条数=%d", sid, dst.id, moved)
    return ok({
        "action": "reassign", "applied": moved,
        "from_speaker_id": sid, "to_speaker_id": dst.id, "to_speaker_name": dst.name,
        "active_samples": repo_speakers.sample_count(sid, include_revoked=False),
        "target_active_samples": repo_speakers.sample_count(dst.id, include_revoked=False),
    })


@router.get("/api/speakers/{sid}/samples/{sample_id}/audio")
async def sample_audio(request: Request, sid: str, sample_id: str) -> StreamingResponse:
    """样本试听（T-044 试听对比）：从样本来源工程的时间轴基准音频即时切片。"""

    st = vs(request)
    sm = repo_speakers.get_sample(sample_id)
    if sm is None or sm.speaker_id != sid:
        raise SpeakerNotFound(f"样本不存在：{sample_id}")
    if not sm.project_id or not sm.utterance_id:
        raise VoiceScribeError("该样本无来源音频，无法试听")
    u = repo_utterances.get(sm.utterance_id)
    if u is None:
        raise VoiceScribeError("样本对应的逐字稿条目已不存在")
    from src.storage import files as files_mod

    pf = files_mod.ProjectFiles(st.settings.projects_dir, sm.project_id)
    path = pf.play_audio()
    if path is None or not path.exists():
        raise VoiceScribeError("来源工程音频缺失")
    return StreamingResponse(
        ffmpeg.slice_to_stream(path, u.start_ms, u.end_ms),
        media_type="audio/wav",
        headers={"Cache-Control": "private, max-age=600"},
    )


@router.patch("/api/speakers/{sid}")
async def patch_speaker(request: Request, sid: str, body: SpeakerPatchBody) -> dict[str, Any]:
    """重命名 / 备注 / 颜色 / 属性 / 标签（T-049，S10 扩展）。同名唯一约束生效（TC-056）。"""

    s = repo_speakers.get_speaker(sid)
    if s is None:
        raise SpeakerNotFound(f"声纹档案不存在：{sid}")
    fields: dict[str, Any] = {}
    if body.name is not None:
        nm = body.name.strip()
        if not nm:
            raise InvalidRequest("姓名不能为空")
        dup = repo_speakers.get_speaker_by_name(nm)
        if dup is not None and dup.id != sid:
            raise DuplicateSpeakerName(nm)
        fields["name"] = nm
    if body.note is not None:
        fields["note"] = body.note
    if body.color is not None:
        # 归一存储：非法色值不收（否则前端 style 里会出现一个渲染不出来的颜色，
        # 看起来像「这人的色块丢了」）。空串 = 用库里的自动配色重新分配。
        if body.color == "":
            fields["color"] = suggest_color(repo_speakers.colors_in_use())
        else:
            normalized = norm_hex(body.color)
            if normalized is None:
                raise InvalidRequest(f"颜色格式不对（要 #RRGGBB）：{body.color}")
            fields["color"] = normalized
    if body.role is not None:
        fields["role"] = body.role.strip()
    if body.org is not None:
        fields["org"] = body.org.strip()
    if body.gender is not None:
        fields["gender"] = _check_gender(body.gender, required=False)
    if body.birthday is not None:
        fields["birthday"] = _check_birthday(body.birthday)
    if body.hobbies is not None:
        fields["hobbies"] = body.hobbies.strip()
    if fields:
        repo_speakers.update_speaker(sid, **fields)
    if body.tags is not None:
        repo_speakers.set_speaker_tags(sid, body.tags)
    changed = sorted(set(fields) | ({"tags"} if body.tags is not None else set()))
    if changed:
        repo_audit.record(
            "speaker_update", target=f"{s.name}({sid})", detail="改：" + "、".join(changed),
        )
    # 带上 tags，与 GET /api/speakers/{sid} 同形：调用方拿到这一次的返回就能直接重绘，
    # 不必为了看标签再补一次请求（PATCH 的响应与 GET 不同形是最容易让人写错的地方）。
    fresh = repo_speakers.get_speaker(sid) or s
    view = {**_speaker_view(fresh),
            "tags": [_tag_view(t) for t in repo_speakers.tags_of_speaker(sid)]}
    return ok(view)


@router.post("/api/speakers/merge")
async def merge_speakers(request: Request, body: SpeakerMergeBody) -> dict[str, Any]:
    """人员合并（T-048/R9）：样本迁移 → 整体重算中心 → utterance 全局重指向 → source 归档。"""

    src = repo_speakers.get_speaker(body.source_id)
    dst = repo_speakers.get_speaker(body.target_id)
    if src is None or dst is None:
        raise SpeakerNotFound("合并的源或目标人员不存在")
    if src.id == dst.id:
        raise InvalidRequest("不能把自己合并到自己")

    moved = repo_speakers.move_samples(src.id, dst.id)
    reassigned = repo_utterances.reassign_speaker_global(src.id, dst.id)
    _rebuild_center(dst.id)
    repo_speakers.archive_speaker(src.id)
    log.info("合并人员 %s→%s 样本=%d 重指向=%d", src.id, dst.id, moved, reassigned)
    repo_audit.record(
        "speaker_merge", target=f"{src.name}({src.id})→{dst.name}({dst.id})",
        detail=f"迁移样本 {moved} · 重指向 {reassigned}",
    )
    return ok({
        "source_id": src.id, "target_id": dst.id, "moved_samples": moved,
        "reassigned_utterances": reassigned,
        "target": _speaker_view(repo_speakers.get_speaker(dst.id) or dst),
    })


@router.post("/api/speakers/{sid}/rebuild")
async def rebuild_speaker(
    request: Request, sid: str, scene: str | None = None
) -> dict[str, Any]:
    """从样本全量重算中心（DR3 漂移修复 / model_version 变更后）；scene 非空则只用该场景样本。"""

    s = repo_speakers.get_speaker(sid)
    if s is None:
        raise SpeakerNotFound(f"声纹档案不存在：{sid}")
    samples = repo_speakers.list_samples(sid, scene=scene)
    if not samples:
        raise NoEnrollableSegment(f"人员 {s.name} 无可用样本" + (f"（场景 {scene}）" if scene else ""))
    old = s.center
    center = rebuild_centroid(samples)
    repo_speakers.bump_center(sid, center=center, version=s.center_version + 1)
    repo_speakers.recount_speaker(sid)
    log.info("重算中心 speaker=%s 样本=%d cos(old,new)=%.4f", sid, len(samples), cos(old, center))
    return ok({
        "speaker_id": sid, "samples": len(samples), "cos_old_new": round(cos(old, center), 4),
        "center_version": s.center_version + 1,
    })


@router.delete("/api/speakers/{sid}")
async def archive_speaker(
    request: Request, sid: str, purge: bool = False
) -> dict[str, Any]:
    """归档（软删除，保留历史关联）。

    purge=true 时是物理删除（优化点4）：
      * 全部工程里标为该人的片段回到「未标识」（new），含用户手动改派过的——
        人没了，标注也就失去指向对象；
      * 受影响工程逐个刷新终态（会多出 new，退回 completed_need_review）；
      * 删样本、删档案行，不可恢复。想「只是别再出现」请用归档。
    """

    s = repo_speakers.get_speaker(sid)
    if s is None:
        raise SpeakerNotFound(f"声纹档案不存在：{sid}")
    if purge:
        return ok(_purge_speaker(s))
    repo_speakers.archive_speaker(sid)
    repo_audit.record("speaker_archive", target=f"{s.name}({s.id})")
    log.info("归档人员 %s(%s)", s.name, sid)
    return ok({"archived": sid, "name": s.name})


def _purge_speaker(s: repo_speakers.SpeakerRow) -> dict[str, Any]:
    """物理抹除（T-163）：工程内引用回到「未标识」→ 删样本 → 删同意记录 → 删档案行。

    S0 起不再落切片文件（试听按时间轴即时切片），所以「删切片」这一步天然为空。
    audit_log 留一条 speaker_purge（姓名 + 计数）：人没了，但「确实抹除过」要查得到。
    """

    reset_n, pids = repo_utterances.reset_speaker_global(s.id)
    for p in pids:
        _refresh_status(p)
    deleted_samples = repo_speakers.delete_samples(s.id)
    deleted_consents = repo_speakers.delete_consents(s.id)
    repo_speakers.delete_speaker(s.id)
    repo_audit.record(
        "speaker_purge", target=f"{s.name}({s.id})",
        detail=f"重置片段 {reset_n} · 删样本 {deleted_samples} · 影响工程 {len(pids)}",
    )
    log.info(
        "物理删除人员 %s(%s) 重置片段=%d 受影响工程=%s 删样本=%d 删同意=%d",
        s.name, s.id, reset_n, pids, deleted_samples, deleted_consents,
    )
    return {
        "purged": s.id, "name": s.name, "reset_utterances": reset_n,
        "affected_projects": pids, "deleted_samples": deleted_samples,
        "deleted_consents": deleted_consents,
    }


@router.post("/api/speakers/{sid}/erase")
async def erase_speaker(request: Request, sid: str) -> dict[str, Any]:
    """一键抹除（T-163）：DELETE ?purge=true 的同义接口，名字更直白（撤回同意 → 全删）。"""

    s = repo_speakers.get_speaker(sid)
    if s is None:
        raise SpeakerNotFound(f"声纹档案不存在：{sid}")
    return ok(_purge_speaker(s))


@router.get("/api/audit-log")
async def get_audit_log(
    request: Request, limit: int = 100, project_id: str | None = None
) -> dict[str, Any]:
    """审计日志（T-164）：创建 / 确认 / 改派 / 合并 / 拆分 / 删除 / 导出。"""

    items = repo_audit.list_recent(limit=limit, project_id=project_id)
    return ok({"items": items, "total": len(items), "actions": repo_audit.ACTIONS})
