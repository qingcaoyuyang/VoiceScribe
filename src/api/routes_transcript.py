"""逐字稿读取与单句改派（T-030/T-047，《03》§3.10）。

虚拟滚动一次拉全量（/transcript）；筛选/搜索走分页（/utterances）。
TC-030：1760 句全量响应 <1.5s —— 所以这里不逐句查库，只一次 all_by_project。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import Response

from src.api.schemas import (
    RematchBody,
    ReplaceTextBody,
    UttBatchBody,
    UttPatchBody,
    UttRangeBody,
    UttRestoreBody,
    ok,
    vs,
)
from src.constants import MatchState
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest, ProjectNotFound, SpeakerNotFound, VoiceScribeError
from src.profile import sync as profile_sync
from src.storage import (
    repo_audit,
    repo_projects,
    repo_speakers,
    repo_translations,
    repo_utterances,
)
from src.translation.fillers import is_filler
from src.util.timefmt import ms_to_clock
from src.voice import matcher

log = get_logger(__name__)

router = APIRouter(tags=["transcript"])

# 全量拉取的硬上限：超过说明前端该用分页接口（1760 句压力样本的 3 倍余量）
MAX_FULL_TRANSCRIPT = 6000


def _utt_view(
    u: repo_utterances.UttRow,
    *,
    with_words: bool = True,
    translation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": u.id,
        "seq": u.seq,
        "start_ms": u.start_ms,
        "end_ms": u.end_ms,
        "text": u.text,
        "speaker_raw": u.speaker_raw,
        "speaker_id": u.speaker_id,
        "match_state": u.match_state,
        "confidence": u.confidence,
        "candidates": u.candidates,
        "seg_dur_ms": u.seg_dur_ms,
        "quality": u.quality,
        "enrollable": u.enrollable,
        "corrected": u.corrected,
        # 整句只有语气词：前端弱化展示，但不删除、不影响时间轴和导出。
        "is_filler": is_filler(u.text),
        # S2 T-111：复核作业的疑似错分标记（flag=建议改派的组号，delta=证据强度）
        "recheck_flag": u.recheck_flag,
        "recheck_delta": u.recheck_delta,
        "has_segment": True,  # S0：不再落盘切片，任意片段都可即时试听（/segment）
    }
    if with_words:
        d["words"] = u.words
    if translation is not None:
        d["translation"] = translation
    return d


def _translation_for_utterance(
    u: repo_utterances.UttRow,
    translations: dict[str, dict[str, Any]],
    *,
    enabled: bool,
    lang: str,
) -> dict[str, Any]:
    """单句译文的展示视图。

    译文只是派生层：工程未开启、状态非 ok、文本为空或原文指纹已变化时，
    一律把 text 清空并标 usable=false，由页面/导出层回退原文。
    """

    raw = translations.get(u.id)
    status = str(raw.get("status") or "missing") if raw else "missing"
    source_hash = str(raw.get("source_hash") or "") if raw else ""
    text = str(raw.get("text") or "").strip() if raw else ""
    usable = bool(
        enabled
        and raw
        and status == "ok"
        and text
        and source_hash == repo_translations.source_hash(u.text)
    )
    return {
        "lang": lang,
        "text": text if usable else "",
        "status": status,
        "usable": usable,
    }


@router.get("/api/projects/{pid}/utterances")
async def list_utterances(
    request: Request,
    pid: str,
    offset: int = 0,
    limit: int = 500,
    speaker_id: str | None = None,
    speaker_raw: int | None = None,
    match_state: str | None = None,
    q: str | None = None,
) -> dict[str, Any]:
    """分页 + 筛选（说话人 / 认名状态 / 全文搜索）。"""

    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    rows = repo_utterances.list_by_project(
        pid, limit=limit, offset=offset, speaker_id=speaker_id,
        speaker_raw=speaker_raw, match_state=match_state, q=q,
    )
    total = repo_utterances.count_by_project(
        pid, speaker_id=speaker_id, speaker_raw=speaker_raw, match_state=match_state, q=q
    )
    return ok({
        "items": [_utt_view(r) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    })


@router.get("/api/projects/{pid}/transcript")
async def get_transcript(request: Request, pid: str, words: bool = True) -> dict[str, Any]:
    """整份逐字稿（前端虚拟滚动一次拉取，TC-030）。

    附带 speaker 汇总：前端渲染说话人色条与卡片时不必再发一次请求。
    """

    st = vs(request)
    proj = repo_projects.get_project(pid)
    if proj is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    lang = proj.translation_lang or st.settings.translation_default_lang
    enabled = bool(proj.translation_enabled)
    translations = (
        repo_translations.project_map(pid, lang) if enabled else {}
    )
    total = repo_utterances.count_by_project(pid)
    degraded = total > MAX_FULL_TRANSCRIPT
    # 超长逐字稿不能让整页打不开：降级为前 6,000 句 + 明示还有多少句，
    # 前端据此提示用户用搜索/筛选或导出查看其余内容。导出接口仍读全量。
    rows = repo_utterances.all_by_project(pid)
    if len(rows) > MAX_FULL_TRANSCRIPT:
        rows = rows[:MAX_FULL_TRANSCRIPT]

    spk_rows = repo_speakers.list_speakers(include_archived=True)
    spk_by_id = {s.id: s for s in spk_rows}
    speakers = [
        {
            "id": s.id,
            "name": s.name,
            "color": s.color,
            "note": s.note,
            "archived": s.archived,
        }
        for s in spk_rows
        if any(u.speaker_id == s.id for u in rows)
    ]

    return ok({
        "project": {"id": pid, "name": proj.name, "duration_ms": proj.duration_ms,
                    "status": proj.status,
                    "translation": {
                        "enabled": enabled,
                        "lang": lang,
                        "display_mode": st.settings.translation_display_mode,
                    }},
        "utterances": [
            _utt_view(
                u,
                with_words=words,
                translation=_translation_for_utterance(
                    u, translations, enabled=enabled, lang=lang
                ),
            )
            for u in rows
        ],
        "speakers": speakers,
        "speaker_index": {
            s.id: {"name": spk_by_id[s.id].name, "color": spk_by_id[s.id].color}
            for s in spk_rows if s.id in spk_by_id
        },
        "stats": repo_utterances.project_stats(pid),
        "match_states": repo_utterances.match_state_counts(pid),
        "karaoke": bool(words),
        "degraded": degraded,
        "total": total,
        "loaded": len(rows),
        "limit": MAX_FULL_TRANSCRIPT,
    })


@router.patch("/api/projects/{pid}/utterances/{uid}")
async def patch_utterance(
    request: Request, pid: str, uid: str, body: UttPatchBody
) -> dict[str, Any]:
    """单句改派说话人（T-047）：match_state=manual + corrected=1。

    ⚠️ 误判保护（TC-050）：被改走的句子若曾自动入库为样本 → revoked=1 剔除。
    """

    u = repo_utterances.get(uid)
    if u is None or u.project_id != pid:
        raise InvalidRequest(f"逐字稿条目不存在：{uid}", detail={"project_id": pid})

    fields: dict[str, Any] = {}
    if body.text is not None and body.text != u.text:
        fields["text"] = body.text.strip()
        # 改文字必须清词级时间戳：旧词切分与新文本不对应，
        # 否则前端 buildRow 优先显示 words（旧文），改动看起来"没生效"。
        # 清空后该句卡拉OK降级为整句高亮（诚实降级）。
        fields["words_json"] = "[]"

    # S2 T-111：复核出「这句其实是说话人N」后的一键改派 —— 改的是本录音内的
    # speaker_raw 分组，不是全局认名。语义对齐并组（routes_speakers.merge_groups）：
    # 并入哪一组就采纳那一组已有的结论，避免单独一句掉回「新说话人」。
    if body.speaker_raw is not None:
        target = int(body.speaker_raw)
        if target == int(u.speaker_raw):
            return ok(_utt_view(u))   # 本来就在这一组：幂等返回，不报错
        group = repo_utterances.rows_by_speaker_raw(pid, target)
        if not group:
            raise InvalidRequest(f"目标说话人组不存在或没有句子：{target}")
        probe = next((r for r in group if r.speaker_id), None)
        old_sid = u.speaker_id
        new_sid = probe.speaker_id if probe else None
        repo_utterances.update_utt(
            uid,
            speaker_raw=target,
            speaker_id=new_sid,
            match_state=(probe.match_state if probe else MatchState.NEW.value),
            corrected=True,
            candidates_json="[]",
            recheck_flag=None,
            recheck_delta=None,
        )
        revoked = repo_speakers.revoke_by_utterance(uid)
        if revoked and old_sid and old_sid != new_sid:
            _rebuild_center(old_sid)
        if new_sid:
            repo_speakers.touch_seen(new_sid, pid)
        log.info(
            "复核改派 project=%s utt=%s %s→组%d(%s) revoked=%d",
            pid, uid, u.speaker_raw, target, new_sid, revoked,
        )
        _refresh_status(pid)
        return ok(_utt_view(repo_utterances.get(uid) or u))

    if body.speaker_id is not None:
        # 下面这段是「认名」路径（改到全局声纹库的某个人）。
        sp = repo_speakers.get_speaker(body.speaker_id)
        if sp is None or sp.archived:
            raise SpeakerNotFound(f"声纹档案不存在或已归档：{body.speaker_id}")
        old_sid = u.speaker_id
        fields.update(
            speaker_id=sp.id,
            match_state=MatchState.MANUAL.value,
            corrected=True,
        )
        repo_utterances.update_utt(uid, **fields)
        revoked = repo_speakers.revoke_by_utterance(uid)
        if revoked and old_sid and old_sid != sp.id:
            _rebuild_center(old_sid)
        if old_sid != sp.id:
            repo_speakers.touch_seen(sp.id, pid)
        log.info(
            "单句改派 project=%s utt=%s %s→%s revoked=%d",
            pid, uid, old_sid, sp.id, revoked,
        )
        repo_audit.record(
            "utterance_reassign", target=uid, project_id=pid,
            detail=f"单句改派 → {sp.name}({sp.id}) · 撤销样本 {revoked}",
        )
        _refresh_status(pid)
        return ok(_utt_view(repo_utterances.get(uid) or u))

    if not fields:
        raise InvalidRequest("没有需要更新的字段")
    repo_utterances.update_utt(uid, **fields)
    return ok(_utt_view(repo_utterances.get(uid) or u))


def _resolve_reassign_target(action: str, speaker_id: str | None) -> str | None:
    """校验并解析批量改派的目标人（只有 assign 需要；confirm/unassign 返回 None）。"""

    if action != "assign":
        return None
    if not speaker_id:
        raise InvalidRequest("批量改派必须指定 speaker_id")
    sp = repo_speakers.get_speaker(speaker_id)
    if sp is None or sp.archived:
        raise SpeakerNotFound(f"声纹档案不存在或已归档：{speaker_id}")
    return sp.id


def _reassign_uids(
    pid: str, uids: list[str], action: str, target_id: str | None
) -> dict[str, Any]:
    """批量改派的公共内核：多选 与 按编码区间 两条入口共用同一套语义（T-201 抽取）。

    语义（与单句改派 patch_utterance 一致）：写 manual + corrected=1 + 撤销该句自动入库的样本。
    批量只作用点名的那 N 句，不动同组其他句子；老中心按说话人**去重后重算一次**，
    不是每句重算一次（几十句连改也只重建一次中心）。
    调用方负责先校验工程存在与目标人合法（_resolve_reassign_target）。
    """

    uids = list(dict.fromkeys(uids))  # 去重保序：同一句被点两次也只写一次
    stale_centers: set[str] = set()
    changed = skipped = 0
    for uid in uids:
        u = repo_utterances.get(uid)
        if u is None or u.project_id != pid:
            skipped += 1
            continue
        old_sid = u.speaker_id
        if action == "assign":
            if old_sid == target_id and u.corrected:
                skipped += 1
                continue
            repo_utterances.update_utt(
                uid, speaker_id=target_id, match_state=MatchState.MANUAL.value, corrected=True
            )
        elif action == "confirm":
            if old_sid is None:
                skipped += 1  # 没人可确认：这句现在是「说话人N」
                continue
            repo_utterances.update_utt(uid, match_state=MatchState.MANUAL.value, corrected=True)
        elif action == "no_need":
            # T-202：旁听者只说了一两句 → 标「无需识别」：清空归属（若有）+ no_need + corrected。
            # corrected=1 让「重新认名」等机器路径不再碰它；no_need 不在 pending 口径里，
            # 工程因此能正常走到定稿 —— 用户不必为不认识的路人建声纹档。
            if u.match_state == MatchState.NO_NEED.value and old_sid is None:
                skipped += 1  # 已经是无需识别：幂等跳过
                continue
            repo_utterances.update_utt(
                uid, speaker_id=None, match_state=MatchState.NO_NEED.value, corrected=True,
                candidates=[],
            )
        else:  # unassign
            if old_sid is None and u.corrected:
                skipped += 1
                continue
            repo_utterances.update_utt(
                uid, speaker_id=None, match_state=MatchState.NEW.value, corrected=True
            )
        repo_speakers.revoke_by_utterance(uid)
        if old_sid and old_sid != target_id:
            stale_centers.add(old_sid)
        changed += 1

    for sid in stale_centers:
        _rebuild_center(sid)
    if target_id:
        repo_speakers.touch_seen(target_id, pid)
    _refresh_status(pid)
    return {
        "action": action,
        "selected": len(uids),
        "changed": changed,
        "skipped": skipped,
        "centers_rebuilt": len(stale_centers),
        "match_states": repo_utterances.match_state_counts(pid),
    }


@router.post("/api/projects/{pid}/utterances/reassign")
async def batch_reassign(request: Request, pid: str, body: UttBatchBody) -> dict[str, Any]:
    """多选批量改派 / 确认 / 撤销认名（S1 T-104）。

    与单句改派（patch_utterance）同语义：manual + corrected=1 + 撤销该句自动入库的样本。
    区别只在「循环作用于选中项」，且老中心按说话人**去重后重算一次**，不是每句重算一次。
    批量只作用选中句 —— 用户点名的那 N 句，不动同组其他句子。
    内核见 _reassign_uids（与「按编码区间改派」共用）。
    """

    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")

    target_id = _resolve_reassign_target(body.action, body.speaker_id)
    out = _reassign_uids(pid, body.uids, body.action, target_id)
    log.info(
        "批量改派 project=%s action=%s 选中=%d 改动=%d 跳过=%d 重算中心=%d",
        pid, body.action, out["selected"], out["changed"], out["skipped"],
        out["centers_rebuilt"],
    )
    repo_audit.record(
        "utterance_reassign", target=f"批量 {body.action}", project_id=pid,
        detail=f"选中 {out['selected']} · 改动 {out['changed']} · 跳过 {out['skipped']}",
    )
    return ok(out)


@router.post("/api/projects/{pid}/utterances/reassign-range")
async def reassign_range(request: Request, pid: str, body: UttRangeBody) -> dict[str, Any]:
    """按**行编码区间**批量改派（T-201）。

    用户原话：「AB 两个人识别成同一个人，我要分头去修改……每一行的讲话需要有一个编码，
    然后我可以指定从编码多少到多少，把这些都调成同一个人」—— 取代 Shift 逐行连选。

    ⚠️ 编码口径：1-based、闭区间，与界面逐字稿左侧的 #N 完全一致。序号是**全工程**顺序号
       （utterances.seq），不是「第几个可见行」—— 与筛选/搜索无关，用户看到 #12 永远是 #12。
    取不到任何句子（区间越界 / 反向）→ 400，并把范围与工程总句数一并告知，便于自查。
    """

    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    if body.from_seq > body.to_seq:
        raise InvalidRequest(
            f"起始编码不能大于结束编码（收到 {body.from_seq} → {body.to_seq}）"
        )

    target_id = _resolve_reassign_target(body.action, body.speaker_id)
    uids = repo_utterances.uids_in_seq_range(pid, body.from_seq, body.to_seq)
    if not uids:
        total = len(repo_utterances.all_by_project(pid))
        raise InvalidRequest(
            f"编码 {body.from_seq}~{body.to_seq} 之间没有句子（本工程共 {total} 句，"
            f"有效编码 1~{total}）"
        )

    out = _reassign_uids(pid, uids, body.action, target_id)
    out["from_seq"] = body.from_seq
    out["to_seq"] = body.to_seq
    log.info(
        "区间改派 project=%s 编码=%d~%d action=%s 命中=%d 改动=%d 跳过=%d 重算中心=%d",
        pid, body.from_seq, body.to_seq, body.action,
        out["selected"], out["changed"], out["skipped"], out["centers_rebuilt"],
    )
    repo_audit.record(
        "utterance_reassign", target=f"区间 {body.action} #{body.from_seq}-#{body.to_seq}",
        project_id=pid,
        detail=f"编码 {body.from_seq}~{body.to_seq} · 命中 {out['selected']} 句 · "
               f"改动 {out['changed']} · 跳过 {out['skipped']}",
    )
    return ok(out)


@router.post("/api/projects/{pid}/utterances/restore")
async def restore_utterances(
    request: Request, pid: str, body: UttRestoreBody
) -> dict[str, Any]:
    """按 uid 把若干列还原到旧值（S1 T-103：撤销 / 重做的唯一写库入口）。

    只有出现在请求体里的字段会被写（model_fields_set），其余列一律不动 ——
    撤销「只改文字」的操作不会顺手把说话人状态也改了。
    改文字同样清空词级时间戳（与 patch_utterance 同口径：旧词切分已不匹配新文本）。
    涉及 speaker_id 变化时，与改派同口径做样本撤销 + 中心重算 + 状态刷新。
    """

    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")

    stale_centers: set[str] = set()
    touched_people: set[str] = set()
    changed = skipped = 0
    valid_states = {m.value for m in MatchState}

    for item in body.items:
        u = repo_utterances.get(item.uid)
        if u is None or u.project_id != pid:
            skipped += 1
            continue
        given = item.model_fields_set
        fields: dict[str, Any] = {}
        if "text" in given and item.text is not None:
            fields["text"] = item.text.strip()
            fields["words_json"] = "[]"
        if "speaker_raw" in given and item.speaker_raw is not None:
            fields["speaker_raw"] = int(item.speaker_raw)
        if "match_state" in given and item.match_state in valid_states:
            fields["match_state"] = item.match_state
        if "corrected" in given and item.corrected is not None:
            fields["corrected"] = item.corrected
        if "speaker_id" in given:
            sid = item.speaker_id
            if sid is not None:
                sp = repo_speakers.get_speaker(sid)
                if sp is None or sp.archived:
                    skipped += 1
                    continue
                touched_people.add(sid)
            if sid != u.speaker_id:
                fields["speaker_id"] = sid
                repo_speakers.revoke_by_utterance(item.uid)
                if u.speaker_id:
                    stale_centers.add(u.speaker_id)
        if not fields:
            skipped += 1
            continue
        repo_utterances.update_utt(item.uid, **fields)
        changed += 1

    for sid in stale_centers:
        _rebuild_center(sid)
    for sid in touched_people:
        repo_speakers.touch_seen(sid, pid)
    _refresh_status(pid)
    log.info(
        "还原逐字稿 project=%s 条目=%d 改动=%d 跳过=%d 重算中心=%d",
        pid, len(body.items), changed, skipped, len(stale_centers),
    )
    return ok({
        "requested": len(body.items),
        "changed": changed,
        "skipped": skipped,
        "match_states": repo_utterances.match_state_counts(pid),
    })


@router.post("/api/projects/{pid}/utterances/replace-text")
async def replace_text(request: Request, pid: str, body: ReplaceTextBody) -> dict[str, Any]:
    """批量替换逐字稿文本（优化点3）：如「尹总」整篇被识别错，一次改回「颖总」。

    纯子串替换（str.replace，非正则），scope="all" 或 "speaker_raw:N"（只替换
    当前筛选说话人组的句子）。⚠️ 被改句子词级时间戳清空（words_json="[]"）：
    旧词切分与新文本不再对应，该句卡拉OK降级为整句高亮。
    只改文字，不动说话人/认名状态/corrected（那是改派的职责）。
    """

    find = body.find
    if not find.strip():
        raise InvalidRequest("查找内容不能为空")
    if body.replace == find:
        raise InvalidRequest("替换内容与查找内容相同，无需替换")
    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")

    scope_raw: int | None = None
    if body.scope != "all":
        scope_raw = int(body.scope.split(":", 1)[1])

    rows = repo_utterances.all_by_project(pid)
    occurrences = 0
    touched = 0
    for u in rows:
        if scope_raw is not None and u.speaker_raw != scope_raw:
            continue
        if find not in u.text:
            continue
        occurrences += u.text.count(find)
        repo_utterances.update_utt(
            u.id, text=u.text.replace(find, body.replace), words_json="[]"
        )
        touched += 1

    if touched == 0:
        raise InvalidRequest(
            f"没有找到包含「{find}」的句子"
            + (f"（说话人 {scope_raw} 范围内）" if scope_raw is not None else "")
        )
    log.info(
        "批量替换文本 project=%s scope=%s %r→%r 句=%d 次=%d",
        pid, body.scope, find, body.replace, touched, occurrences,
    )
    return ok({
        "replaced": occurrences,
        "utterances": touched,
        "scope": body.scope,
        "find": find,
        "replace": body.replace,
    })


def _rebuild_center(sid: str) -> None:
    """误判样本剔除后整体重算中心（TC-050：从样本全量重算，不做逆向减法）。"""

    sp = repo_speakers.get_speaker(sid)
    if sp is None:
        return
    samples = repo_speakers.list_samples(sid)
    if not samples:
        log.warning("人员 %s 已无有效样本，保留原中心", sid)
        return
    from src.voice.centroid import rebuild_centroid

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
            # S7-new2：定稿后自动刷新画像（与 routes_speakers 的同名钩子同一套逻辑）。
            profile_sync.kick_on_finalized(pid)


# ---------------- 逐字稿导出（优化点2：txt / pdf，文件名 = 工程名）----------------

# 与 routes_projects 的工程导出同口径：文件名里不能出现路径/通配字符
_SAFE_NAME_CHARS = '/\\:*?"<>|'


def _safe_filename(base: str, pid: str) -> str:
    safe = "".join(c for c in base if c not in _SAFE_NAME_CHARS)[:60]
    return safe or pid


def _download(body: bytes, filename: str, media_type: str) -> Response:
    """中文文件名走 RFC 6266 的 filename*=UTF-8''（前端 api.js 的正则也认它）。"""

    return Response(
        content=body,
        media_type=media_type,
        headers={"content-disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


def _export_context(request: Request, pid: str) -> dict[str, Any]:
    """导出所需的同一次快照：工程、全量句子、说话人名、译文与展示模式。"""

    st = vs(request)
    proj = repo_projects.get_project(pid)
    if proj is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    rows = repo_utterances.all_by_project(pid)
    if not rows:
        raise InvalidRequest("该工程还没有逐字稿，无法导出")
    lang = proj.translation_lang or st.settings.translation_default_lang
    enabled = bool(proj.translation_enabled)
    return {
        "name": proj.name,
        "rows": rows,
        "names": {
            s.id: s.name
            for s in repo_speakers.list_speakers(include_archived=True)
        },
        "display_mode": st.settings.translation_display_mode,
        "translation_enabled": enabled,
        "translation_lang": lang,
        "translations": (
            repo_translations.project_map(pid, lang) if enabled else {}
        ),
    }


def _translation_text(
    u: repo_utterances.UttRow, ctx: dict[str, Any]
) -> str:
    item = _translation_for_utterance(
        u,
        ctx["translations"],
        enabled=bool(ctx["translation_enabled"]),
        lang=str(ctx["translation_lang"]),
    )
    return str(item["text"]) if item["usable"] else ""


def _transcript_lines(request: Request, pid: str) -> tuple[str, list[str]]:
    """全篇逐字稿行：「说话人 [起 → 止] 文本」；返回 (工程名, 行列表)。

    bilingual 时译文另起一行并缩进；second_only 时主位置只放可用译文，
    缺译/失效则回退原文。工程未开启双语时行为与原导出一致。
    """

    ctx = _export_context(request, pid)
    names: dict[str, str] = ctx["names"]
    lines: list[str] = []
    for u in ctx["rows"]:
        speaker = names.get(u.speaker_id or "") or f"说话人{u.speaker_raw}"
        prefix = f"{speaker} [{ms_to_clock(u.start_ms)} → {ms_to_clock(u.end_ms)}] "
        translated = _translation_text(u, ctx)
        if ctx["display_mode"] == "second_only" and translated:
            lines.append(prefix + translated)
            continue
        lines.append(prefix + u.text)
        if ctx["display_mode"] == "bilingual" and translated:
            lines.append("    " + translated)
    return str(ctx["name"]), lines


@router.get("/api/projects/{pid}/export/transcript.txt")
async def export_transcript_txt(request: Request, pid: str) -> Response:
    name, lines = _transcript_lines(request, pid)
    body = (name + "\n\n" + "\n".join(lines) + "\n").encode("utf-8")
    log.info("导出逐字稿 txt project=%s 行=%d", pid, len(lines))
    repo_audit.record("export", target="逐字稿.txt", project_id=pid, detail=f"{len(lines)} 行")
    return _download(body, f"{_safe_filename(name, pid)}.txt", "text/plain; charset=utf-8")


@router.get("/api/projects/{pid}/export/transcript.md")
async def export_transcript_md(request: Request, pid: str) -> Response:
    name, lines = _transcript_lines(request, pid)
    body = (f"# {name}\n\n" + "\n".join(lines) + "\n").encode("utf-8")
    log.info("导出逐字稿 markdown project=%s 行=%d", pid, len(lines))
    repo_audit.record(
        "export", target="逐字稿.md", project_id=pid, detail=f"{len(lines)} 行"
    )
    return _download(
        body,
        f"{_safe_filename(name, pid)}.md",
        "text/markdown; charset=utf-8",
    )


@router.get("/api/projects/{pid}/export/transcript.pdf")
async def export_transcript_pdf(request: Request, pid: str) -> Response:
    from src.util.pdfwriter import make_pdf

    name, lines = _transcript_lines(request, pid)
    log.info("导出逐字稿 pdf project=%s 行=%d", pid, len(lines))
    repo_audit.record("export", target="逐字稿.pdf", project_id=pid, detail=f"{len(lines)} 行")
    return _download(make_pdf(name, lines), f"{_safe_filename(name, pid)}.pdf",
                     "application/pdf")


def _stamp(ms: int | None, sep: str) -> str:
    """毫秒 → 字幕时间戳 hh:mm:ss<sep>mmm（srt 用逗号，vtt 用点）。"""

    total = max(0, int(ms or 0))
    h, rem = divmod(total // 1000, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{total % 1000:03d}"


def _speaker_of(u: Any, names: dict[str, str]) -> str:
    return names.get(u.speaker_id or "") or f"说话人{u.speaker_raw}"


def _subtitle_text(u: Any, ctx: dict[str, Any]) -> str:
    speaker = _speaker_of(u, ctx["names"])
    translated = _translation_text(u, ctx)
    if ctx["display_mode"] == "second_only" and translated:
        return f"{speaker}: {translated}"
    if ctx["display_mode"] == "bilingual" and translated:
        return f"{speaker}: {u.text}\n{translated}"
    return f"{speaker}: {u.text}"


@router.get("/api/projects/{pid}/export/transcript.srt")
async def export_transcript_srt(request: Request, pid: str) -> Response:
    ctx = _export_context(request, pid)
    name, rows = str(ctx["name"]), ctx["rows"]
    blocks = [
        f"{i}\n{_stamp(u.start_ms, ',')} --> {_stamp(u.end_ms, ',')}\n"
        f"{_subtitle_text(u, ctx)}\n"
        for i, u in enumerate(rows, 1)
    ]
    log.info("导出逐字稿 srt project=%s 行=%d", pid, len(rows))
    repo_audit.record("export", target="字幕.srt", project_id=pid, detail=f"{len(rows)} 行")
    return _download("\n".join(blocks).encode("utf-8"),
                     f"{_safe_filename(name, pid)}.srt", "application/x-subrip; charset=utf-8")


@router.get("/api/projects/{pid}/export/transcript.vtt")
async def export_transcript_vtt(request: Request, pid: str) -> Response:
    ctx = _export_context(request, pid)
    name, rows = str(ctx["name"]), ctx["rows"]
    blocks = [
        f"{_stamp(u.start_ms, '.')} --> {_stamp(u.end_ms, '.')}\n"
        f"{_subtitle_text(u, ctx)}\n"
        for u in rows
    ]
    body = "WEBVTT\n\n" + "\n".join(blocks)
    log.info("导出逐字稿 vtt project=%s 行=%d", pid, len(rows))
    repo_audit.record("export", target="字幕.vtt", project_id=pid, detail=f"{len(rows)} 行")
    return _download(body.encode("utf-8"),
                     f"{_safe_filename(name, pid)}.vtt", "text/vtt; charset=utf-8")


@router.get("/api/projects/{pid}/export/transcript.docx")
async def export_transcript_docx(request: Request, pid: str) -> Response:
    from src.util.docxwriter import make_docx

    name, lines = _transcript_lines(request, pid)
    blocks = [("title", name), ("meta", f"共 {len(lines)} 句")]
    blocks += [("p", line) for line in lines]
    log.info("导出逐字稿 docx project=%s 行=%d", pid, len(lines))
    repo_audit.record("export", target="逐字稿.docx", project_id=pid, detail=f"{len(lines)} 行")
    return _download(
        make_docx(blocks), f"{_safe_filename(name, pid)}.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


# ---------------- 跨工程检索（T-132）----------------

def _speaker_label(sid: str | None, raw: int, names: dict[str, str]) -> str:
    return names.get(sid or "") or f"说话人{raw}"


@router.get("/api/search")
async def search_all(
    request: Request,
    q: str = "",
    limit: int = 100,
    project_id: str | None = None,
    speaker_id: str | None = None,
) -> dict[str, Any]:
    """跨工程逐字稿检索（B1）。空词/无命中都返回空列表，不报错。"""

    rows = repo_utterances.search_text(
        q,
        limit=max(1, min(limit, 300)),
        project_id=project_id,
        speaker_id=speaker_id,
    )
    names = {s.id: s.name for s in repo_speakers.list_speakers(include_archived=True)}
    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        g = groups.setdefault(str(r["project_id"]), {
            "project_id": r["project_id"], "project_name": r["project_name"], "hits": [],
        })
        g["hits"].append({
            "id": r["id"], "seq": r["seq"], "text": r["text"],
            "start_ms": r["start_ms"], "end_ms": r["end_ms"],
            "speaker": _speaker_label(r["speaker_id"], int(r["speaker_raw"] or 0), names),
        })
    items = list(groups.values())
    terms = repo_utterances.search_terms(q)
    return ok({
        "query": q, "terms": terms, "items": items,
        "total": len(rows), "projects": len(items),
        "engine": "fts5" if terms and all(len(t) >= 3 for t in terms) else "like",
    })


# ---------------- 重新认名（优化点3：只重跑比对，不动转写/提取/用户校准）----------------

@router.post("/api/projects/{pid}/rematch")
async def rematch_project(
    request: Request, pid: str, body: RematchBody | None = None
) -> dict[str, Any]:
    """拿当前声纹库对整工程重新认名一遍。

    两种明确口径：
      * scope="pending"（默认，兼容旧调用）：只补认还没归属的句子，绝不碰已认名 /
        无需识别。这是“声纹库新增了人，加载一下”的安全模式。
      * scope="all"：真正重新匹配。先清空本轮允许机器重算的旧结果，再按当前声纹库
        重算；默认 preserve_manual=true 保护人工确认，include_no_need=false 保护
        “无需识别”终局判定。用户误把整批句子标成无需识别时，可显式 include_no_need=true
        恢复后再认名。

    ⚠️ scope="pending" 不能改回 skip_corrected=True：用户「撤销认名」写出的正是
       corrected=1 的句子（match_state=new）—— 那批句子本来就等着被重认，跳过它们
       等于撤销白做。no_need 句虽然也是 speaker_id IS NULL，但由 match_state<>'no_need'
       谓词挡住。
    """

    st = vs(request)
    body = body or RematchBody()
    proj = repo_projects.get_project(pid)
    if proj is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    rows = repo_utterances.all_by_project(pid)
    if not rows:
        raise InvalidRequest("该工程还没有逐字稿，无法重新认名")

    speakers, centers = repo_speakers.active_centers()
    if not speakers:
        raise InvalidRequest("声纹库还是空的，没有可比对的人；先在标注里建个档吧")

    reset_count = 0
    reset_uids: set[str] = set()
    old_sids: list[str] = []
    if body.scope == "all":
        reset = repo_utterances.reset_match_scope(
            pid,
            preserve_manual=body.preserve_manual,
            include_no_need=body.include_no_need,
        )
        reset_count = int(reset["reset"])
        reset_uids = set(reset["uids"])
        old_sids = list(reset["old_speaker_ids"])
        if reset_count:
            # reset 已改库，重新取一遍，后续按真实行状态分组。
            rows = repo_utterances.all_by_project(pid)

    by_raw: dict[int, list[repo_utterances.UttRow]] = {}
    for r in rows:
        by_raw.setdefault(int(r.speaker_raw), []).append(r)

    def _pending(r: repo_utterances.UttRow) -> bool:
        """与 repo_utterances.PENDING_UNNAMED_SQL 同一口径（一处 SQL、一处 Python）。"""
        if r.speaker_id is not None or r.match_state == MatchState.NO_NEED.value:
            return False
        return bool(r.enrollable) or r.match_state != MatchState.SHORT_FOLLOW.value

    if body.scope == "all":
        # 只重算本轮被 reset 的句子。人工确认 / 无需识别若被保留，不进入 query 中心，
        # 否则混组里被保护的人工句子仍会污染这一轮重算。
        open_rows = [r for r in rows if r.id in reset_uids]
        open_raws = sorted({int(r.speaker_raw) for r in open_rows})
    else:
        # 挑「还有句子等着认名」的组。判据从整组级放宽到组内有未认名句：
        # 混组里已认名的 A 不动，用户撤销出来的 B 那批仍能重认。
        open_raws = [raw for raw in sorted(by_raw) if any(_pending(r) for r in by_raw[raw])]
        open_rows = [r for raw in open_raws for r in by_raw[raw] if _pending(r)]

    skipped = len(by_raw) - len(open_raws)
    if not open_raws:
        counts = repo_utterances.match_state_counts(pid)
        log.info(
            "重新认名：无需重算 project=%s scope=%s 组=%d reset=%d",
            pid, body.scope, len(by_raw), reset_count,
        )
        return ok({
            "scope": body.scope,
            "groups": len(by_raw), "open_groups": 0, "skipped_groups": skipped,
            "reset_count": reset_count,
            "preserved_manual": body.preserve_manual,
            "included_no_need": body.include_no_need,
            "library_size": len(speakers), "auto_named_groups": 0,
            "candidate_groups": 0, "states": counts,
        })

    # ⚠️ 只把本轮要重算的句子喂给比对：match_project 内部按 speaker_raw 分组、用组内
    #    enrollable 片段算加权中心。若把已经认给 A 的几百句一起传进去，B 那批句子的中心
    #    会被 A 的声纹污染（query 中心偏向 A）→ B 又被认成 A，撤销白做。
    results = matcher.match_project(open_rows, centers, speakers, st.settings)

    named = 0
    pending = 0
    skip_manual = body.scope == "all" and body.preserve_manual
    for raw in open_raws:
        res = results[raw]
        group = [r for r in open_rows if int(r.speaker_raw) == raw]
        # 与 stage_match 同口径：这批待认名句里一条长片段都没有时，不覆盖短片段状态
        has_long = any(bool(r.enrollable) and r.embedding for r in group)
        cand = [c.to_json() for c in res.candidates]
        # only_unnamed：只写「NULL 且非 no_need」的句子。
        # 刻意**不用** skip_corrected：用户「撤销认名」写出的正是 corrected=1 的句子，
        # 那批句子正好需要被重认一遍；已认名的句子由 speaker_id IS NULL 谓词挡在外面。
        if has_long:
            # 长句先写本组结论；短句不能走 only_unnamed —— 旧的 short_follow
            # 不在 PENDING_UNNAMED_SQL 里，会被漏掉，结果就是卡片按 raw 显示
            # 182 段、逐句处理按 speaker_id 只剩 2 段。
            repo_utterances.bulk_update_match(
                pid, raw, speaker_id=res.speaker_id, match_state=res.state,
                confidence=res.confidence, candidates=cand,
                only_unnamed=True, only_long=True, skip_manual=skip_manual,
            )
            # 短句单独跟随：包含旧的 short_follow，但只限「还没归属且不是
            # no_need」的行；其他人员、人工确认和无需识别句一律不动。
            repo_utterances.bulk_update_match(
                pid, raw,
                speaker_id=res.speaker_id if res.state == MatchState.AUTO else None,
                match_state=MatchState.SHORT_FOLLOW, confidence=res.confidence,
                candidates=cand, only_short=True, only_unassigned_short=True,
                skip_manual=skip_manual,
            )
        else:
            # 整组没有可建库长片段时仍按原口径处理待认名短句；
            # 不把它们硬改成 short_follow（那会让整组在待确认列表里隐身）。
            repo_utterances.bulk_update_match(
                pid, raw, speaker_id=res.speaker_id, match_state=res.state,
                confidence=res.confidence, candidates=cand, only_unnamed=True,
                skip_manual=skip_manual,
            )
        if res.state == MatchState.AUTO and res.speaker_id:
            named += 1
            repo_speakers.touch_seen(res.speaker_id, pid)
        elif res.state == MatchState.CANDIDATE:
            pending += 1

    # 全量重认撤销过旧自动样本：重算仍存在的样本中心，避免被清掉的旧结论继续占权重。
    if old_sids:
        from src.voice.centroid import rebuild_centroid

        for sid in old_sids:
            sp = repo_speakers.get_speaker(sid)
            samples = repo_speakers.list_samples(sid)
            if sp is None or not samples:
                continue
            try:
                center = rebuild_centroid(samples)
            except VoiceScribeError:
                continue
            repo_speakers.bump_center(sid, center=center, version=sp.center_version + 1)
            repo_speakers.recount_speaker(sid)

    _refresh_status(pid)
    counts = repo_utterances.match_state_counts(pid)
    log.info(
        "重新认名完成 project=%s scope=%s reset=%d 库内=%d 组=%d 重算组=%d 跳过=%d "
        "自动认名=%d 待确认=%d 状态=%s",
        pid, body.scope, reset_count, len(speakers), len(by_raw), len(open_raws),
        skipped, named, pending, counts,
    )
    return ok({
        "scope": body.scope,
        "groups": len(by_raw),
        "open_groups": len(open_raws),
        "skipped_groups": skipped,
        "reset_count": reset_count,
        "preserved_manual": body.preserve_manual,
        "included_no_need": body.include_no_need,
        "library_size": len(speakers),
        "auto_named_groups": named,
        "candidate_groups": pending,
        "states": counts,
    })
