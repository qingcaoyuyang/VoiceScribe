"""人物画像（S7-new T-186）：生成入队、查询、纠正、下载 md。

画像是一个**作业**（TaskKind.PROFILE）：跨工程聚合语料 + 大模型归纳，耗时与费用都按调用计，
所以与纪要走同一条通道（进度事件 + 「AI 交互记录」，用户能看到送给模型的原文与模型返回）。

⚠️ X2 边界：MBTI 与性格只由**发言文本**推断，给百分比与置信度，不作临床诊断；
用户能纠正的四轴与概述写在 overrides_json 里，**重跑不覆盖**。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from src.api.schemas import ProfileBody, ProfilePatchBody, ProfileSyncBody, ok, vs
from src.constants import TaskKind
from src.llm import registry as llm_registry
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest, SpeakerNotFound
from src.profile import runner as profile_runner
from src.profile import sync as profile_sync
from src.state import AppState
from src.storage import repo_audit, repo_profiles, repo_projects, repo_speakers
from src.storage.files import profile_md

log = get_logger(__name__)

router = APIRouter(tags=["profiles"])


def _require_speaker(sid: str) -> repo_speakers.SpeakerRow:
    sp = repo_speakers.get_speaker(sid)
    if sp is None:
        raise SpeakerNotFound("声纹档案不存在：" + sid)
    return sp


def _view(sid: str, st: AppState, name: str) -> dict[str, Any]:
    """画像的对外视图：content 已叠上用户纠正（overrides），并附调用 id 供拉交互记录。"""

    exists = profile_md(st.settings.projects_dir, sid, create=False).exists()
    row = repo_profiles.get_profile(sid)
    # 长期积累所需的两个附加视图：
    #   state   —— 这个人的画像「新不新」，以及待更新时**为什么**（有新工程 / 多了发言）；
    #   history —— 版本轨迹（新的在前），雷达图的「上一版虚线」与每维加减分都读它。
    # 两者都算得出来且零费用，所以跟着画像一起下发，前端不必自己拼判断逻辑。
    state = profile_sync.profile_state(sid)
    if row is None:
        return {"speaker_id": sid, "speaker_name": name, "exists": False,
                "status": "none", "generation": 0, "call_ids": [],
                "has_md_file": exists, "state": state, "history": []}
    overrides = row.overrides()
    call_ids = row.call_ids()
    return {
        "speaker_id": sid,
        "speaker_name": name,
        "exists": True,
        "status": row.status,
        "generation": row.generation,
        "corpus_ms": row.corpus_ms,
        "cost_yuan": row.cost_yuan,
        "llm_call_id": row.llm_call_id,
        "call_ids": call_ids,
        "has_md_file": exists,
        "content": repo_profiles.apply_overrides(row.content(), overrides),
        "overrides": overrides,
        "evidence": row.evidence(),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "state": state,
        "history": _backfill_calls(row.history(), row.generation, call_ids),
    }


def _backfill_calls(
    history: list[dict[str, Any]], generation: int, call_ids: list[str]
) -> list[dict[str, Any]]:
    """给「早于 calls 字段」的历史版本补上审计入口：只有最新一版能补。

    row.call_ids 记的就是最新一版的调用，所以 generation 对得上时可以直接填；
    更早的版本调用记录本来就没存，保持缺省（前端显示为「无审计记录」而不是假装没调模型）。
    """

    if not history or not call_ids or "calls" in history[0]:
        return history
    if int(history[0].get("gen") or 0) != int(generation):
        return history
    head = dict(history[0])
    head["calls"] = list(call_ids)
    return [head, *history[1:]]


@router.get("/api/speakers/{sid}/profile")
async def get_profile(request: Request, sid: str) -> dict[str, Any]:
    """读画像。还没生成过也回 200（exists=false）—— 前端据此显示「生成画像」按钮。"""

    sp = _require_speaker(sid)
    return ok(_view(sid, vs(request), str(sp.name)))


@router.post("/api/speakers/{sid}/profile")
async def create_profile(
    request: Request, sid: str, body: ProfileBody | None = None
) -> dict[str, Any]:
    """立即入队一次画像生成作业。没有语料 / 没配 Provider，在这里就明确报错。"""

    st = vs(request)
    sp = _require_speaker(sid)
    anchor = profile_runner.anchor_project(sid)
    if not anchor:
        raise InvalidRequest("这个人还没有已认名的发言，无法生成画像")
    b = body or ProfileBody()
    provider = llm_registry.resolve(st.settings, b.provider_id)
    # 防重复计费：已经有画像作业在跑时不再排第二个。用户连点两下「生成画像」是常事，
    # 而画像要跨工程汇总全量语料 —— 重复排队就是实打实的两倍 token 账单。
    row = repo_profiles.get_profile(sid)
    if row is not None and row.status in ("pending", "running"):
        raise InvalidRequest("这个人已有一个画像作业在跑，等它跑完再看结果（避免重复计费）")
    # Provider 的选择先记在画像行的 evidence 里（tasks.ref_id 已用于 speaker_id）
    repo_profiles.upsert_profile(
        sid,
        status="pending",
        evidence_json={
            "requested_provider_id": provider.id,
            "requested_provider_name": provider.name,
            "requested_model": provider.model,
        },
    )
    tid = await st.orchestrator.enqueue(anchor, kind=TaskKind.PROFILE.value, ref_id=sid)
    log.info("画像入队 speaker=%s anchor=%s provider=%s", sid, anchor, provider.name)
    return ok({
        "speaker_id": sid,
        "speaker_name": str(sp.name),
        "task_id": tid,
        "project_id": anchor,
        "provider_name": provider.name,
        "model": provider.model,
    })


@router.patch("/api/speakers/{sid}/profile")
async def patch_profile(
    request: Request, sid: str, body: ProfilePatchBody
) -> dict[str, Any]:
    """用户纠正：只收 MBTI 四轴百分比与性格概述，写进 overrides（**重跑不覆盖**）。"""

    st = vs(request)
    sp = _require_speaker(sid)
    row = repo_profiles.get_profile(sid)
    if row is None:
        raise InvalidRequest("这个人还没有画像，先生成一次再纠正")
    if body.reset:                       # 恢复 AI 原值 = 清空 overrides（content 里 AI 产出本就没动）
        ov: dict[str, Any] = {}
    else:
        ov = row.overrides()
        if body.mbti is not None:
            ov["mbti"] = body.mbti
        if body.summary is not None:
            ov["summary"] = body.summary
    repo_profiles.upsert_profile(sid, overrides_json=ov)
    repo_audit.record("profile_correct", target=str(sp.name),
                      detail="speaker=" + sid + (" reset=1" if body.reset else ""))
    log.info("画像纠正 speaker=%s reset=%s", sid, body.reset)
    return ok(_view(sid, st, str(sp.name)))


@router.get("/api/speakers/{sid}/profile/markdown")
async def download_profile_markdown(request: Request, sid: str) -> Response:
    """下载画像的 Markdown 资产。文件不在就现渲染一份 —— 永远不让用户拿不到东西。"""

    from src.api.routes_transcript import _download, _safe_filename

    st = vs(request)
    sp = _require_speaker(sid)
    row = repo_profiles.get_profile(sid)
    if row is None:
        raise InvalidRequest("这个人还没有画像，先生成一次再下载")
    path = profile_md(st.settings.projects_dir, sid, create=False)
    if path.exists():
        body = path.read_text(encoding="utf-8")
    else:
        content = repo_profiles.apply_overrides(row.content(), row.overrides())
        body = profile_runner.render_md(
            content, str(sp.name), row.evidence(), max(1, row.generation))
    if not body.strip():
        raise InvalidRequest("这个人的画像还没有内容，先生成一次再下载")
    repo_audit.record("export", target="画像-" + str(sp.name) + ".md",
                      detail="speaker=" + sid)
    name = _safe_filename(str(sp.name), sid)
    return _download(body.encode("utf-8"), name + "-画像.md",
                     "text/markdown; charset=utf-8")


# ---------------- 长期积累（S7-new2 T-195）：总览 / 批量补跑 ----------------

@router.get("/api/profiles/overview")
async def profiles_overview(request: Request, include_archived: bool = False) -> dict[str, Any]:
    """声纹库里每个人的画像状态一览 —— 声纹库页顶部那张「画像总览」卡片的唯一数据源。

    回答用户最常问的两句：**谁的画像还没做**、**为什么说它过期了**。纯本地计算，零费用。
    """

    st = vs(request)
    data = profile_sync.overview(include_archived=include_archived)
    data["state_labels"] = profile_sync.STATE_LABEL
    data["active_jobs"] = [
        st.orchestrator.task_view(row)
        for row in repo_projects.running_tasks(TaskKind.PROFILE.value)
    ]
    return ok(data)


@router.post("/api/profiles/sync")
async def profiles_sync(
    request: Request, body: ProfileSyncBody | None = None
) -> dict[str, Any]:
    """批量补跑画像（用户说的「先把历史的记录跑一次，为每个人生成画像」）。

    语料不足的人**不入队、不花钱**，只列在 skipped 里说明原因 —— 这条规则写死在
    src/profile/sync.batch 里，接口层不再各判一次。
    """

    st = vs(request)
    b = body or ProfileSyncBody()
    try:
        if b.dry_run:
            preview = profile_sync.estimate_batch(
                st, scope=b.scope, provider_id=b.provider_id
            )
            return ok({**preview, "scope": b.scope, "dry_run": True})
        result = await profile_sync.batch(st, scope=b.scope, provider_id=b.provider_id)
    except ValueError as exc:
        raise InvalidRequest(str(exc)) from None
    repo_audit.record(
        "profile_sync", target="画像批量补跑",
        detail=("scope=" + b.scope + " 入队=" + str(result["enqueued_count"])
                + " 跳过=" + str(result["skipped_count"])),
    )
    log.info("画像批量补跑 scope=%s 入队=%d 跳过=%d",
             b.scope, result["enqueued_count"], result["skipped_count"])
    return ok({**result, "scope": b.scope})
