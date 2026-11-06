"""画像的「长期积累」机制（S7-new2 T-195）：过期判定、总览、批量补跑、自动更新。

画像不是一次性的：每来一个新工程、每次声纹认名有变动，这个人的语料就变了一份。
所以这里回答三个问题：
  1. **谁的画像过期了**（有新工程 / 新增发言没纳入）—— 纯计算，零费用、零网络；
  2. **批量补跑**：用户在新机上（或补历史）一次把所有该生成的生成掉；
  3. **自动更新**：工程定稿（声纹认完了）时，把它涉及的每个人的画像排队刷新。

过期判定刻意**不用任何时间戳标记**，而是「当前语料覆盖的工程集合 vs 上次生成的记录」：
标记位会漏（认名来回改、工程后来被删），而集合比对永远算得对，也没有要维护的状态。
"""

from __future__ import annotations

import asyncio
from typing import Any

from src.constants import STABLE_PROJECT_STATUSES, TaskKind
from src.logging_setup import get_logger
from src.profile import runner as profile_runner
from src.profile import stats
from src.storage import repo_profiles, repo_projects, repo_speakers, repo_utterances

log = get_logger(__name__)

# 与 stats 同门槛：过不了就别排作业（否则只是白写一行「语料不足」）
MIN_CORPUS_MS = stats.MIN_CORPUS_MS
MIN_UTTERANCES = stats.MIN_UTTERANCES
STALE_CORPUS_RATIO = 1.2     # 有效语料量（语音时长 / 字符数）增长 20% → 该重算

STATE_LABEL = {
    "missing": "未生成",
    "pending": "排队中",
    "running": "生成中",
    "ok": "已是最新",
    "stale": "待更新",
    "insufficient": "语料不足",
    "failed": "生成失败",
}


def coverage(sid: str, *, stable_only: bool = False) -> dict[str, Any]:
    """这个人的当前语料覆盖：工程集合 + 句数 + 时长 + 文本量。

    ``stable_only`` 供待生成与画像作业使用：工程仍在待确认时，用户可能继续改认名，
    提前汇总既会让画像来源不稳定，也会违背“工程完成后再出现待生成任务”的产品约定。
    """

    rows = repo_utterances.all_by_speaker(sid)
    if stable_only:
        status_cache: dict[str, str] = {}
        stable_rows = []
        for row in rows:
            pid = str(row.project_id)
            if pid not in status_cache:
                project = repo_projects.get_project(pid)
                status_cache[pid] = str(project.status) if project is not None else ""
            if status_cache[pid] in STABLE_PROJECT_STATUSES:
                stable_rows.append(row)
        rows = stable_rows
    per_project: dict[str, int] = {}
    ms_per_project: dict[str, int] = {}
    chars_per_project: dict[str, int] = {}
    total_ms = 0
    total_chars = 0
    for r in rows:
        pid = str(r.project_id)
        dur = max(0, int(r.end_ms) - int(r.start_ms))
        n_chars = len(str(r.text or ""))
        per_project[pid] = per_project.get(pid, 0) + 1
        ms_per_project[pid] = ms_per_project.get(pid, 0) + dur
        chars_per_project[pid] = chars_per_project.get(pid, 0) + n_chars
        total_ms += dur
        total_chars += n_chars
    return {
        "sentences": len(rows),
        "seconds": round(total_ms / 1000),
        "corpus_ms": total_ms,
        "chars": total_chars,
        "project_ids": sorted(per_project),
        "per_project": per_project,
        "ms_per_project": ms_per_project,
        "chars_per_project": chars_per_project,
        "enough": len(rows) >= MIN_UTTERANCES and total_ms >= MIN_CORPUS_MS,
    }


def _project_names(pids: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pid in pids:
        proj = repo_projects.get_project(pid)
        out[pid] = str(proj.name) if proj and proj.name else pid
    return out


def profile_state(sid: str, *, cov: dict[str, Any] | None = None) -> dict[str, Any]:
    """一个人的画像状态：未生成 / 待更新（说明为什么）/ 已是最新 / 语料不足 / 失败。

    返回的 state 同时给界面标签与批量筛选用，避免前端各自拼一套判断。
    """

    cov = cov if cov is not None else coverage(sid)
    row = repo_profiles.get_profile(sid)
    base: dict[str, Any] = {
        "sentences": cov["sentences"], "seconds": cov["seconds"],
        "corpus_ms": cov["corpus_ms"], "chars": cov["chars"],
        "projects": len(cov["project_ids"]), "enough": cov["enough"],
        "generation": int(row.generation) if row else 0,
        "updated_at": int(row.updated_at) if row else 0,
        "has_md": False, "stale": False, "reason": "", "new_projects": [],
        "new_sentences": 0, "cost_yuan": float(row.cost_yuan) if row else 0.0,
    }
    # 顺序有意为之：**在跑 / 失败** 比「生成过没有」更该先说出口。首次生成时 generation
    # 还是 0，若先判 generation，排队中的作业会显示成「未生成」——列表说没生成、点下去却
    # 报「已有作业在跑」，用户看到的界面自相矛盾；首跑失败同理会被说成没生成过。
    if row is not None and row.status in ("pending", "running"):
        base["state"] = row.status
        return base
    if row is not None and row.status == "failed":
        base["state"] = "failed"
        base["reason"] = "上次生成失败，可重试"
        return base
    if row is None or int(row.generation or 0) == 0:
        base["state"] = "missing"
        base["reason"] = ("还没有画像" if cov["enough"]
                          else "语料不足（需 ≥180 秒且 ≥20 句已认名发言）")
        return base

    evidence = row.evidence()
    content = row.content()
    jung = content.get("jung")
    function_rows = jung.get("functions") if isinstance(jung, dict) else None
    if content and not (
        isinstance(function_rows, list)
        and len(function_rows) == 8
        and {str(item.get("key")) for item in function_rows if isinstance(item, dict)}
        == {"Se", "Si", "Ne", "Ni", "Te", "Ti", "Fe", "Fi"}
    ):
        base["state"] = "stale"
        base["stale"] = True
        base["schema_upgrade"] = True
        base["reason"] = "旧版画像，需按荣格八功能重算一次"
        return base
    recorded_pids = {
        str(p.get("project_id"))
        for p in (evidence.get("projects") or []) if isinstance(p, dict)
    }
    recorded_sentences = sum(
        int(p.get("sentences") or 0)
        for p in (evidence.get("projects") or []) if isinstance(p, dict)
    )
    recorded_ms = sum(
        int(p.get("corpus_ms") or 0)
        for p in (evidence.get("projects") or []) if isinstance(p, dict)
    )
    recorded_chars = sum(
        int(p.get("chars") or 0)
        for p in (evidence.get("projects") or []) if isinstance(p, dict)
    )
    new_pids = [p for p in cov["project_ids"] if p not in recorded_pids]
    base["new_projects"] = [
        {"project_id": p, "name": name, "sentences": cov["per_project"].get(p, 0)}
        for p, name in _project_names(new_pids).items()
    ]
    base["new_sentences"] = max(0, cov["sentences"] - recorded_sentences)
    base["covered_projects"] = len(recorded_pids)
    base["covered_sentences"] = recorded_sentences

    if content.get("insufficient") and not cov["enough"]:
        base["state"] = "insufficient"
        base["reason"] = "语料仍然不足，未调用模型（不产生费用）"
        return base
    if not cov["enough"]:
        # 画像已经生成过，但后来语料被删/改少到门槛以下：不重算，只说明。
        base["state"] = "insufficient"
        base["reason"] = "当前语料已低于门槛，保留上一版结果"
        return base
    if not recorded_pids:
        base["state"] = "stale"
        base["reason"] = "这份画像没有记录语料来源，建议重算一次"
        base["stale"] = True
        return base
    if new_pids:
        base["state"] = "stale"
        base["stale"] = True
        base["reason"] = "有 " + str(len(new_pids)) + " 个新工程还没纳入画像"
        return base
    # 新证据优先用有效语音时长与文本量：短句大量增加不再被误判成「语料翻倍」。
    # 老画像两者都没有时退回句子数，保持向后兼容。
    measured = [
        (int(cov["corpus_ms"]), recorded_ms),
        (int(cov["chars"]), recorded_chars),
    ]
    if any(old > 0 and new > old * STALE_CORPUS_RATIO for new, old in measured):
        base["state"] = "stale"
        base["stale"] = True
        base["reason"] = "同一批工程里的有效语音或文本量增长了 20% 以上"
        return base
    if not any(old > 0 for _, old in measured) and (
        cov["sentences"] > recorded_sentences * STALE_CORPUS_RATIO and cov["sentences"]
    ):
        base["state"] = "stale"
        base["stale"] = True
        base["reason"] = "同一批工程里又新增了 " + str(base["new_sentences"]) + " 句发言"
        return base
    base["state"] = "ok"
    return base


def overview(*, include_archived: bool = False) -> dict[str, Any]:
    """声纹库里每个人的画像状态一览（声纹库页的「画像总览」整块由它渲染）。"""

    agg = repo_utterances.speaker_coverage_map()
    items: list[dict[str, Any]] = []
    for sp in repo_speakers.list_speakers(include_archived=include_archived):
        c = agg.get(sp.id, {})
        corpus_ms = int(c.get("corpus_ms") or 0)
        cov = {
            "sentences": int(c.get("sentences") or 0),
            "seconds": round(corpus_ms / 1000),
            "corpus_ms": corpus_ms,
            "chars": int(c.get("chars") or 0),
            "project_ids": list(c.get("project_ids") or []),
            "per_project": {},
            "ms_per_project": {},
            "chars_per_project": {},
            "enough": int(c.get("sentences") or 0) >= MIN_UTTERANCES
            and corpus_ms >= MIN_CORPUS_MS,
        }
        st = profile_state(sp.id, cov=cov)
        items.append({"speaker_id": sp.id, "name": str(sp.name),
                      "color": sp.color, "archived": bool(sp.archived), **st})
    items.sort(key=lambda x: (x["state"] == "ok", -int(x["seconds"] or 0), x["name"]))
    counts: dict[str, int] = {}
    for it in items:
        counts[str(it["state"])] = counts.get(str(it["state"]), 0) + 1
    return {
        "items": items,
        "summary": {
            "total": len(items),
            "counts": counts,
            "needs_work": sum(counts.get(k, 0) for k in ("missing", "stale", "failed")),
            "ready": sum(1 for it in items if it.get("enough")),
        },
    }


def profile_candidates() -> list[dict[str, Any]]:
    """待生成画像候选：把每个人的全部来源工程一次算清，纯读、零费用。

    任务坞必须让用户看到“这个人来自哪几场会议”再决定是否生成；只给总数不够，
    因为同一人的旧画像可能已覆盖部分工程，只有新工程才是本次要确认的范围。
    """

    items: list[dict[str, Any]] = []
    for sp in repo_speakers.list_speakers(include_archived=False):
        cov = coverage(sp.id, stable_only=True)
        if not cov["project_ids"]:
            # 没有已完成/已定稿工程时，画像没有可用语料；不要把一个
            # “来源工程 0 个项目”的无效候选塞进待生成列表。
            continue
        state = profile_state(sp.id, cov=cov)
        if state["state"] not in ("missing", "stale", "failed"):
            continue
        new_ids = {
            str(p.get("project_id"))
            for p in state.get("new_projects") or []
            if isinstance(p, dict)
        }
        sources: list[dict[str, Any]] = []
        for pid in cov["project_ids"]:
            proj = repo_projects.get_project(pid)
            sources.append({
                "project_id": pid,
                "name": str(proj.name) if proj and proj.name else pid,
                "sentences": int(cov["per_project"].get(pid, 0)),
                "seconds": round(int(cov["ms_per_project"].get(pid, 0)) / 1000),
                "is_new": state["state"] == "missing" or pid in new_ids,
            })
        items.append({
            "speaker_id": sp.id,
            "name": str(sp.name),
            "color": sp.color,
            "state": state["state"],
            "reason": state.get("reason") or STATE_LABEL.get(state["state"], state["state"]),
            "sentences": int(state.get("sentences") or 0),
            "seconds": int(state.get("seconds") or 0),
            "chars": int(state.get("chars") or 0),
            "enough": bool(state.get("enough")),
            "source_projects": sources,
            "new_project_ids": sorted(new_ids),
        })
    order = {"failed": 0, "stale": 1, "missing": 2}
    items.sort(key=lambda x: (order.get(str(x["state"]), 9), -int(x["sentences"]), x["name"]))
    return items


async def enqueue_profile(st: Any, sid: str, *, provider_id: str | None = None) -> str | None:
    """给一个人排一次画像作业。有语料门槛与「已在跑」双重闸门 → 返回 task_id，否则 None。

    ⚠️ 入队前先把 Provider 记进行 evidence（与单人生成走同一条路）：自动更新用的就是
    用户在设置里选的默认 Provider，不会因为「没人在旁边点按钮」而用错模型。
    """

    cov = coverage(sid, stable_only=True)
    if not cov["enough"]:
        return None
    row = repo_profiles.get_profile(sid)
    if row is not None and row.status in ("pending", "running"):
        return None
    anchor = profile_runner.anchor_project(sid)
    if not anchor:
        return None
    from src.llm import registry as llm_registry

    try:
        provider = llm_registry.resolve(st.settings, provider_id)
    except Exception as exc:      # 没配 Provider / 指定的那个被删了
        log.info("画像入队跳过（无法解析 Provider）speaker=%s：%s", sid, exc)
        return None
    evidence = dict(row.evidence()) if row is not None else {}
    evidence.update({"requested_provider_id": provider.id,
                     "requested_provider_name": provider.name,
                     "requested_model": provider.model})
    repo_profiles.upsert_profile(sid, status="pending", evidence_json=evidence)
    tid: str = await st.orchestrator.enqueue(anchor, kind=TaskKind.PROFILE.value, ref_id=sid)
    return tid


async def batch(st: Any, *, scope: str = "needs_work", provider_id: str | None = None) -> dict[str, Any]:
    """批量补跑（用户说的「先把历史记录跑一次，为每个人生成画像」）。

    scope：needs_work（未生成 + 待更新 + 失败）/ missing（只补没生成过的）/ all（全部重算）。
    先按门槛筛一遍再入队 —— 语料不足的人**不排队、不花钱**，只列在 skipped 里说明原因。
    """

    want = {"needs_work": ("missing", "stale", "failed"),
            "missing": ("missing",),
            "stale": ("stale",),
            "all": ("missing", "stale", "failed", "ok", "insufficient")}.get(scope)
    if want is None:
        raise ValueError("未知的 scope：" + str(scope))
    enqueued: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for sp in repo_speakers.list_speakers():
        state = profile_state(sp.id, cov=coverage(sp.id, stable_only=True))
        if state["state"] not in want:
            continue
        if not state.get("enough"):
            skipped.append({"speaker_id": sp.id, "name": str(sp.name),
                            "reason": state.get("reason") or "语料不足"})
            continue
        tid = await enqueue_profile(st, sp.id, provider_id=provider_id)
        if tid:
            enqueued.append({"speaker_id": sp.id, "name": str(sp.name),
                             "task_id": tid, "from": state["state"]})
        else:
            skipped.append({"speaker_id": sp.id, "name": str(sp.name), "reason": "已在队列中"})
    log.info("画像批量入队 scope=%s 入队=%d 跳过=%d", scope, len(enqueued), len(skipped))
    return {"enqueued": enqueued, "skipped": skipped,
            "enqueued_count": len(enqueued), "skipped_count": len(skipped)}


def estimate_profile_cost(state: dict[str, Any], settings: Any, provider: Any) -> dict[str, Any]:
    """按单个人当前语料量估算画像成本；任务坞与批量预演共用同一口径。"""

    from src.llm.cost import compute_cost_yuan

    chars = int(state.get("chars") or 0)
    chunks = max(1, (chars + settings.notes_chunk_chars - 1) // settings.notes_chunk_chars)
    calls_lo = chunks + 1 if chunks > 1 else 1
    calls_hi = calls_lo * 2
    prompt_tokens = max(1, int(chars / 1.6)) + 900
    lo = compute_cost_yuan(
        prompt_tokens=prompt_tokens * calls_lo,
        completion_tokens=1800 * calls_lo,
        price_in=provider.price_in,
        price_out=provider.price_out,
    )
    hi = compute_cost_yuan(
        prompt_tokens=prompt_tokens * calls_hi,
        completion_tokens=1800 * calls_hi,
        price_in=provider.price_in,
        price_out=provider.price_out,
    )
    return {
        "est_cost_yuan": lo,
        "est_cost_max_yuan": hi,
        "est_calls": [calls_lo, calls_hi],
        "priced": bool(provider.price_in or provider.price_out),
    }


def estimate_batch(
    st: Any, *, scope: str = "needs_work", provider_id: str | None = None
) -> dict[str, Any]:
    """批量补跑的**入队前**费用预览：不写库、不排队、不调用模型。"""

    from src.llm import registry as llm_registry

    want = {"needs_work": ("missing", "stale", "failed"),
            "missing": ("missing",),
            "stale": ("stale",),
            "all": ("missing", "stale", "failed", "ok", "insufficient")}.get(scope)
    if want is None:
        raise ValueError("未知的 scope：" + str(scope))
    provider = llm_registry.resolve(st.settings, provider_id)
    items: list[dict[str, Any]] = []
    total_lo = 0.0
    total_hi = 0.0
    for sp in repo_speakers.list_speakers():
        state = profile_state(sp.id)
        if state["state"] not in want:
            continue
        if not state.get("enough"):
            items.append({"speaker_id": sp.id, "name": str(sp.name),
                          "skip": state.get("reason") or "语料不足"})
            continue
        # 画像与纪要共用分段阈值；每段一次 map + 一次 reduce，另留一次重试余量。
        cost = estimate_profile_cost(state, st.settings, provider)
        lo = float(cost["est_cost_yuan"])
        hi = float(cost["est_cost_max_yuan"])
        total_lo += lo
        total_hi += hi
        items.append({"speaker_id": sp.id, "name": str(sp.name),
                      **cost})
    return {
        "items": items,
        "eligible": sum(1 for x in items if "est_cost_yuan" in x),
        "skipped": sum(1 for x in items if "skip" in x),
        "estimated_count": sum(1 for x in items if "est_cost_yuan" in x),
        "est_cost_yuan": round(total_lo, 6),
        "est_cost_max_yuan": round(total_hi, 6),
        "priced": bool(provider.price_in or provider.price_out),
        "provider": provider.name,
        "basis": "按字符数、分段阈值与 Provider 单价估算；实际以调用记录为准",
    }


async def on_project_finalized(st: Any, pid: str) -> dict[str, Any]:
    """工程定稿后只刷新“待生成”视图，不再自动调用模型。

    画像是否需要重算由 ``profile_candidates()`` 在读取任务坞时实时推导。这里保留
    异步钩子的形状，是为了兼容标注接口现有的 fire-and-forget 调用，同时明确返回
    ``enqueued=[]``：任何模型调用都必须等用户确认。
    """

    proj = repo_projects.get_project(pid)
    if proj is None or str(proj.status) != "finalized":
        return {"enqueued": [], "pending": [], "enqueued_count": 0, "skipped_count": 0}
    pending = [
        item for item in profile_candidates()
        if any(src["project_id"] == pid for src in item["source_projects"])
    ]
    log.info("工程定稿刷新待生成画像 project=%s 候选=%d（未入队、未计费）",
             pid, len(pending))
    return {
        "enqueued": [],
        "pending": pending,
        "enqueued_count": 0,
        "skipped_count": 0,
    }


def kick_on_finalized(pid: str) -> None:
    """标注接口把工程刷成「已定稿」时喊一声 —— 同步、fire-and-forget、绝不抛异常。

    为什么要有这一层：真正干活的 on_project_finalized 需要 AppState（编排器、设置里的
    开关），而 _refresh_status 拿不到 Request。于是从进程内注册表取状态（src.state），
    把协程丢给 AppState.spawn 后台跑：失败只写日志，标注接口该返回什么还返回什么。
    """

    from src import state as app_state

    st = app_state.current()
    if st is None:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:              # 同步上下文（脚本 / 测试直调）：不硬造事件循环
        return
    st.spawn(on_project_finalized(st, pid))
