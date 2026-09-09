"""逐字稿读取与单句改派（T-030/T-047，《03》§3.10）。

虚拟滚动一次拉全量（/transcript）；筛选/搜索走分页（/utterances）。
TC-030：1760 句全量响应 <1.5s —— 所以这里不逐句查库，只一次 all_by_project。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from src.api.schemas import UttPatchBody, ok
from src.constants import MatchState
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest, ProjectNotFound, SpeakerNotFound, VoiceScribeError
from src.storage import repo_projects, repo_speakers, repo_utterances

log = get_logger(__name__)

router = APIRouter(tags=["transcript"])

# 全量拉取的硬上限：超过说明前端该用分页接口（1760 句压力样本的 3 倍余量）
MAX_FULL_TRANSCRIPT = 6000


def _utt_view(u: repo_utterances.UttRow, *, with_words: bool = True) -> dict[str, Any]:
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
        "has_segment": bool(u.seg_path),
    }
    if with_words:
        d["words"] = u.words
    return d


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
        pid, speaker_id=speaker_id, match_state=match_state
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

    proj = repo_projects.get_project(pid)
    if proj is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    rows = repo_utterances.all_by_project(pid)
    if len(rows) > MAX_FULL_TRANSCRIPT:
        raise VoiceScribeError(
            f"逐字稿过长（{len(rows)} 句），请改用分页接口 /utterances?offset=&limit="
        )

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
                    "status": proj.status},
        "utterances": [_utt_view(u, with_words=words) for u in rows],
        "speakers": speakers,
        "speaker_index": {
            s.id: {"name": spk_by_id[s.id].name, "color": spk_by_id[s.id].color}
            for s in spk_rows if s.id in spk_by_id
        },
        "stats": repo_utterances.project_stats(pid),
        "match_states": repo_utterances.match_state_counts(pid),
        "karaoke": bool(words),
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
    if body.speaker_id is not None:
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
        _refresh_status(pid)
        return ok(_utt_view(repo_utterances.get(uid) or u))

    if not fields:
        raise InvalidRequest("没有需要更新的字段")
    repo_utterances.update_utt(uid, **fields)
    return ok(_utt_view(repo_utterances.get(uid) or u))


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
