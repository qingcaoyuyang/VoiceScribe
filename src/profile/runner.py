"""人物画像作业（S7-new T-185）：本地统计 + 大模型归纳。

流程：跨工程语料 → 本地统计（¥0）→ 语料不足直接短路（**不调模型**）→ 否则大模型归纳
→ 本地三条防幻觉校验 → 落 speaker_profiles + md 资产。

与纪要作业同口径的三条硬约定：
  * 所有模型调用只走 src.llm.client.chat，因此**每一次调用都会落 llm_calls**
    （用户能在「AI 交互记录」里看到完整的请求与响应）；
  * 作业失败只标任务失败 + 把画像标 failed，**不改工程状态、不写 last_stage**；
  * 画像跨工程，所以 llm_calls.project_id 传 None —— 把它算到某一场会议上属于误导。
"""

from __future__ import annotations

import datetime
from typing import Any

from src.constants import STABLE_PROJECT_STATUSES, STAGE_PROFILE
from src.llm import prompts as llm_prompts
from src.llm.client import ChatResult, chat
from src.llm.registry import resolve
from src.logging_setup import get_logger
from src.pipeline.errors import LlmBadJson, ProfileFailed
from src.pipeline.orchestrator import TaskContext
from src.profile import axes, mbti, prompts, stats
from src.storage import (
    repo_audit,
    repo_llm,
    repo_profiles,
    repo_projects,
    repo_speakers,
    repo_utterances,
)
from src.storage.files import profile_md
from src.util.ids import now_sec

log = get_logger(__name__)

# 画像的推断口径说明：跟着证据一起落库、一起回显给用户，避免「AI 给我做了个性格诊断」的误解。
BASIS_NOTE = "性格与风格依据发言文本推断，非临床诊断；语速、音色等声学线索不参与判断。"

MAX_HISTORY = 30      # 画像版本轨迹（雷达图上的「上一版」与分数变化都从这里来）


def _group_by_project(speaker_id: str) -> dict[str, list[Any]]:
    """这个人出现在哪些工程 → 每个工程取**全量**逐字稿。

    取全量而不是只取这个人的：话语占比与对话邻接都要跟同场的其他人比对才算得出来。
    只纳入已完成/已定稿工程，避免用户仍在确认认名时提前固化画像证据。
    """

    mine = repo_utterances.all_by_speaker(speaker_id)
    pids: list[str] = []
    seen: set[str] = set()
    for row in mine:
        pid = str(row.project_id)
        if pid in seen:
            continue
        seen.add(pid)
        project = repo_projects.get_project(pid)
        if project is not None and str(project.status) in STABLE_PROJECT_STATUSES:
            pids.append(pid)
    return {pid: repo_utterances.all_by_project(pid) for pid in pids}


def anchor_project(speaker_id: str) -> str:
    """画像任务挂在哪个工程下（tasks.project_id 非空且有外键约束）。

    选「这个人发言最多」的工程：任务列表里出现的位置与语料重心一致，最不突兀。
    没有发言就返回空串 —— 调用方据此拒绝入队。
    """

    counts: dict[str, int] = {}
    for r in repo_utterances.all_by_speaker(speaker_id):
        pid = str(r.project_id)
        project = repo_projects.get_project(pid)
        if project is None or str(project.status) not in STABLE_PROJECT_STATUSES:
            continue
        counts[pid] = counts.get(pid, 0) + 1
    if not counts:
        return ""
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _project_list(
    by_project: dict[str, list[Any]], proj_names: dict[str, str]
) -> list[dict[str, Any]]:
    return [
        {
            "project_id": pid,
            "name": proj_names.get(pid, pid),
            "sentences": len(by_project[pid]),
            # 新证据同时记录有效语音时长与文本量；老画像没有这两个键，
            # profile_state 会退回句子数口径，保证旧数据仍可判断。
            "corpus_ms": sum(
                max(0, int(r.end_ms) - int(r.start_ms)) for r in by_project[pid]
            ),
            "chars": sum(len(str(r.text or "")) for r in by_project[pid]),
        }
        for pid in by_project
    ]


def _proj_names(pids: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pid in pids:
        proj = repo_projects.get_project(pid)
        out[pid] = str(proj.name) if proj and proj.name else pid
    return out


def _resolve_provider(ctx: TaskContext, sid: str) -> Any:
    """优先用入队时记下的 Provider（用户在界面上选的），否则回落到默认。

    记下的 id 已失效（Provider 被删）时静默回落默认 —— 画像作业不该因为这行记录失败。
    """

    row = repo_profiles.get_profile(sid)
    wanted = str(row.evidence().get("requested_provider_id") or "") if row else ""
    if wanted and repo_llm.get_provider(wanted) is not None:
        return resolve(ctx.settings, wanted)
    return resolve(ctx.settings, None)


def _next_generation(sid: str) -> int:
    row = repo_profiles.get_profile(sid)
    return (row.generation if row else 0) + 1


def _old_quotes(sid: str) -> list[dict[str, Any]]:
    """库里已经沉淀下来的金句（累积合并用）。没生成过画像 / 没有金句就返回空表。"""

    row = repo_profiles.get_profile(sid)
    if row is None:
        return []
    quotes = row.content().get("quotes")
    if not isinstance(quotes, list):
        return []
    return [q for q in quotes if isinstance(q, dict)]


def _old_history(sid: str) -> list[dict[str, Any]]:
    """历史版本轨迹（新的在前）。缺失/脏数据一律当空表处理 —— 轨迹是锦上添花，不该拖垮作业。"""

    row = repo_profiles.get_profile(sid)
    if row is None:
        return []
    rows = row.history()
    return [r for r in rows if isinstance(r, dict)]


def _history_entry(
    gen: int,
    content: dict[str, Any],
    stats_view: dict[str, Any],
    call_ids: list[str] | None = None,
) -> dict[str, Any]:
    """一版轨迹：只留「能画在图上、能算出变化」的少量数字，避免历史表越滚越大。

    call_ids 让每一版都能回溯到当次「喂给模型的原文 + 模型的回复」—— 版本清单上
    直接点得进审计日志，不用去翻整份作业的调用记录。
    """

    mbti_content = content.get("mbti")
    jung = content.get("jung")
    jung_rows = jung.get("functions") if isinstance(jung, dict) else []
    rows = jung_rows if isinstance(jung_rows, list) else []
    return {
        "gen": gen,
        "ts": now_sec(),
        "axes": axes.axis_scores(content.get("axes")),
        "mbti": {
            "type": str(mbti_content.get("type") or "????"),
            **{axis: mbti_content.get(axis) for axis in ("EI", "SN", "TF", "JP")
               if isinstance(mbti_content, dict) and isinstance(mbti_content.get(axis), dict)},
        } if isinstance(mbti_content, dict) else {},
        "jung": {
            str(row.get("key")): row.get("score")
            for row in rows
            if isinstance(row, dict) and row.get("key") in mbti.FUNCTION_KEYS
        },
        "stats": {
            "utterances": int(stats_view.get("utterances") or 0),
            "seconds": int(stats_view.get("seconds") or 0),
            "projects": int(stats_view.get("projects") or 0),
        },
        "insufficient": bool(content.get("insufficient")),
        "calls": list(call_ids or []),
    }


def _save(
    ctx: TaskContext,
    sid: str,
    speaker_name: str,
    content: dict[str, Any],
    evidence: dict[str, Any],
    gen: int,
    call_ids: list[str],
    cost: float,
    corpus_ms: int,
    history: list[dict[str, Any]] | None = None,
) -> None:
    """落库 + 写 md 资产。落盘失败只告警 —— DB 里的全文才是权威副本。"""

    fields: dict[str, Any] = {
        "content_json": content,
        "evidence_json": evidence,
        "corpus_ms": corpus_ms,
        "llm_call_id": call_ids[-1] if call_ids else None,
        "call_ids_json": call_ids,
        "generation": gen,
        "cost_yuan": round(cost, 6),
        "status": "ok",
    }
    if history is not None:
        fields["history_json"] = history
    repo_profiles.upsert_profile(sid, **fields)
    try:
        profile_md(ctx.settings.projects_dir, sid).write_text(
            render_md(content, speaker_name, evidence, gen), encoding="utf-8")
    except OSError as exc:
        log.warning("画像 md 落盘失败（DB 里仍有全文）speaker=%s：%s", sid, exc)


def render_md(
    content: dict[str, Any], speaker_name: str, evidence: dict[str, Any], gen: int
) -> str:
    """画像 → 带抬头的 Markdown（资产文件与「下载」共用这一份渲染）。"""

    when = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    src = str(evidence.get("provider_name") or "—") + " / " + str(evidence.get("model") or "—")
    meta = "第 " + str(gen) + " 版 · 由 " + src + " 于 " + when + " 生成（VoiceScribe）"
    return prompts.to_markdown(content, speaker_name, meta)


async def run(ctx: TaskContext) -> dict[str, Any]:
    """编排器作业入口（与 notes.run 同签名）。"""

    task = repo_projects.get_task(ctx.task_id)
    sid = str(getattr(task, "ref_id", None) or "")
    speaker = repo_speakers.get_speaker(sid) if sid else None
    if speaker is None:
        raise ProfileFailed("声纹档案不存在：" + (sid or "（任务缺 ref_id）"))
    name = str(speaker.name)

    def emit(ratio: float, detail: dict[str, Any]) -> None:
        ctx.report(STAGE_PROFILE, ratio, detail)

    by_project = _group_by_project(sid)
    name_of = {s.id: s.name for s in repo_speakers.list_speakers(include_archived=True)}
    local = stats.local_stats(sid, by_project, name_of)
    corpus = stats.build_corpus(by_project, sid, name_of)
    # 八维基线**先本地算**（¥0、确定性）：语料不足时它就是全部内容，够门槛时它是模型的尺子。
    local_axes = axes.local_axes(corpus)
    axis_hint = axes.render_local_axes(local_axes)
    # S10：建档时填的性别/生日/爱好作为「背景已知信息」随语料一起给模型（自述事实，非证据）。
    speaker_info = prompts.render_speaker_info({
        "gender": speaker.gender, "birthday": speaker.birthday, "hobbies": speaker.hobbies,
    })
    corpus_ms = sum(max(0, int(c["end_ms"]) - int(c["start_ms"])) for c in corpus)
    proj_names = _proj_names(list(by_project))
    emit(0.05, {"stage": "prepare", "sentences": len(corpus), "projects": len(by_project)})

    reason = ""
    if not corpus:
        reason = "这个人还没有已认名的发言，先确认认名再来生成画像。"
    elif local.get("insufficient"):
        reason = ("语料不足（" + str(local["stats"].get("seconds", 0)) + " 秒 / "
                  + str(len(corpus)) + " 句，低于 180 秒或 20 句的门槛），暂不做人格分析"
                  " —— 多确认几场他的发言再来。")
    if reason:
        content: dict[str, Any] = {
            "stats": local["stats"], "fillers": local["fillers"],
            "top_words": local["top_words"], "relations": local["relations"],
            "axes": axes.merge_model({}, local_axes),   # 只有本地基线，没有模型分
            "insufficient": True, "insufficient_reason": reason,
        }
        gen = _next_generation(sid)
        carried = _old_quotes(sid)
        if carried:
            content["quotes"] = carried   # 一次「语料不足」不该把已经沉淀下来的金句抹掉
        # 语料不足也要记一版轨迹：雷达图上「这条线为什么是浅的」要说得清。
        history = [_history_entry(gen, content, local["stats"]), *_old_history(sid)][:MAX_HISTORY]
        _save(ctx, sid, name, content, {
            "provider_name": "（未调用模型）", "model": "", "sentences": len(corpus),
            "corpus_ms": corpus_ms, "projects": _project_list(by_project, proj_names),
            "calls": [], "warnings": [], "basis_note": BASIS_NOTE,
        }, gen, [], 0.0, corpus_ms, history)
        log.info("画像语料不足，已短路未调模型 speaker=%s 句数=%d", sid, len(corpus))
        emit(1.0, {"stage": "done", "insufficient": True})
        return {
            "speaker_id": sid, "speaker_name": name, "generation": gen,
            "insufficient": True, "sentences": len(corpus), "corpus_ms": corpus_ms,
            "calls": 0, "total_tokens": 0, "cost_yuan": 0.0, "warnings": [],
        }

    provider = _resolve_provider(ctx, sid)
    chunks = prompts.split_corpus(corpus, ctx.settings.notes_chunk_chars)
    calls: list[ChatResult] = []

    async def generate(extra: str) -> tuple[dict[str, Any], list[str]]:
        """一轮生成：必要时 map-reduce，每调用一次模型就往 calls 里记一条。"""

        if len(chunks) > 1:
            partials: list[dict[str, Any]] = []
            for i, chunk in enumerate(chunks, 1):
                emit(0.1 + 0.5 * i / len(chunks),
                     {"stage": "map", "part": i, "total": len(chunks)})
                res = await chat(
                    prompts.build_map_messages(chunk, proj_names, part=i, total=len(chunks)),
                    settings=ctx.settings, provider=provider, project_id=None,
                    purpose="profile_map",
                )
                calls.append(res)
                partials.append(llm_prompts.parse_json(res.text))
            emit(0.7, {"stage": "reduce"})
            res = await chat(
                prompts.build_reduce_messages(partials, local, proj_names, axis_hint=axis_hint,
                                              speaker_info=speaker_info),
                settings=ctx.settings, provider=provider, project_id=None,
                purpose="profile_reduce",
            )
        else:
            emit(0.35, {"stage": "call"})
            res = await chat(
                prompts.build_messages(corpus, local, proj_names, extra=extra, axis_hint=axis_hint,
                                        speaker_info=speaker_info),
                settings=ctx.settings, provider=provider, project_id=None,
                purpose="profile_final",
            )
        calls.append(res)
        return prompts.validate(llm_prompts.parse_json(res.text), corpus)

    try:
        try:
            content, warns = await generate("")
        except LlmBadJson as exc:
            # 与纪要同规矩：输出没法用就带错重试 1 次（钱照记，用户能在交互记录里看到两次调用）
            emit(0.9, {"stage": "retry", "reason": str(exc)})
            log.warning("画像输出无法解析，带错重试一次 speaker=%s：%s", sid, exc)
            try:
                content, warns = await generate(prompts.PROFILE_RETRY_INSTRUCTION)
            except LlmBadJson as exc2:
                raise LlmBadJson("模型连续两次都没吐出可用的画像：" + str(exc2)
                                 + "（完整输出见「AI 交互记录」）") from None
    except Exception:
        repo_profiles.upsert_profile(sid, status="failed")
        raise

    full: dict[str, Any] = {
        "stats": local["stats"], "fillers": local["fillers"],
        "top_words": local["top_words"], "relations": local["relations"],
    }
    full.update(content)
    jung = full.get("jung")
    if isinstance(jung, dict) and isinstance(jung.get("functions"), list):
        function_rows = [row for row in jung["functions"] if isinstance(row, dict)]
        full["mbti"] = mbti.derive_mbti(function_rows)
        derived_type = str(full["mbti"].get("type") or "????")
        if derived_type in mbti.TYPE_STACKS:
            by_key = {str(row.get("key")): row for row in function_rows}
            jung["stack"] = [
                {"key": key, "role": role, "score": by_key.get(key, {}).get("score")}
                for role, key in zip(("主导", "辅助", "第三", "劣势"),
                                     mbti.TYPE_STACKS[derived_type], strict=True)
            ]
        jung["model_used"] = any(row.get("score") is not None for row in function_rows)
    # 八维分数在这里融合：模型的判断与本地基线等权，两个数都留在 items 里给用户看。
    model_axes = full.pop("axes_model", None)
    scores = model_axes.get("scores") if isinstance(model_axes, dict) else None
    notes = model_axes.get("notes") if isinstance(model_axes, dict) else None
    full["axes"] = axes.merge_model(scores, local_axes, notes)
    call_ids = [c.call_id for c in calls if c.call_id]
    cost = round(sum(c.cost_yuan for c in calls), 6)
    tokens = sum(int(c.usage.get("total_tokens") or 0) for c in calls)
    gen = _next_generation(sid)
    # 金句是累积资产：本轮抽到的在前，库里已有的在后（去重、超上限淘汰最旧的）
    full["quotes"] = prompts.merge_quotes(
        _old_quotes(sid), full.get("quotes") or [], gen, corpus
    )
    history = [_history_entry(gen, full, local["stats"], call_ids), *_old_history(sid)][:MAX_HISTORY]
    _save(ctx, sid, name, full, {
        "provider_id": provider.id, "provider_name": provider.name, "model": provider.model,
        "sentences": len(corpus), "corpus_ms": corpus_ms,
        "projects": _project_list(by_project, proj_names),
        "calls": call_ids, "warnings": warns, "basis_note": BASIS_NOTE,
    }, gen, call_ids, cost, corpus_ms, history)
    repo_audit.record("profile_generate", target=name, project_id=ctx.project_id,
                      detail="speaker=" + sid + " gen=" + str(gen))
    log.info("画像完成 speaker=%s gen=%d 调用=%d chunk=%d 费用=¥%.6f",
             sid, gen, len(calls), len(chunks), cost)
    emit(1.0, {"stage": "done"})
    return {
        "speaker_id": sid, "speaker_name": name, "generation": gen,
        "provider": provider.name, "model": provider.model,
        "sentences": len(corpus), "corpus_ms": corpus_ms, "chunks": len(chunks),
        "calls": len(calls), "total_tokens": tokens, "cost_yuan": cost, "warnings": warns,
        "axes": axes.axis_scores(full.get("axes")),
    }
