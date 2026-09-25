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

from src.api.schemas import ProfileBody, ProfilePatchBody, ok, vs
from src.constants import TaskKind
from src.llm import registry as llm_registry
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest, SpeakerNotFound
from src.profile import runner as profile_runner
from src.state import AppState
from src.storage import repo_audit, repo_profiles, repo_speakers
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
    if row is None:
        return {"speaker_id": sid, "speaker_name": name, "exists": False,
                "status": "none", "generation": 0, "call_ids": [],
                "has_md_file": exists}
    overrides = row.overrides()
    return {
        "speaker_id": sid,
        "speaker_name": name,
        "exists": True,
        "status": row.status,
        "generation": row.generation,
        "corpus_ms": row.corpus_ms,
        "cost_yuan": row.cost_yuan,
        "llm_call_id": row.llm_call_id,
        "call_ids": row.call_ids(),
        "has_md_file": exists,
        "content": repo_profiles.apply_overrides(row.content(), overrides),
        "overrides": overrides,
        "evidence": row.evidence(),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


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
