"""后台任务坞的“待生成”候选推导。

候选只从现有业务事实实时计算，不建第二张任务表，也不写 note/profile/task/llm_call。
用户取消时只记录候选指纹到 ``pending_generation_dismissals``；用户确认后才调用既有
单条接口，因此刷新页面、开关设置或取消都不会产生费用。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from src.api.routes_notes import estimate_note_cost
from src.constants import STABLE_PROJECT_STATUSES, TaskKind
from src.llm import registry as llm_registry
from src.pipeline.errors import VoiceScribeError
from src.profile import sync as profile_sync
from src.storage import repo_llm, repo_pending, repo_projects, repo_utterances

NOTE_RUNNING_STATUSES = frozenset({"ok", "pending", "running"})


def _all_projects() -> list[repo_projects.ProjectRow]:
    """分页遍历全部工程，避免只看见最近 100 个。"""

    out: list[repo_projects.ProjectRow] = []
    offset = 0
    while True:
        batch = repo_projects.list_projects(limit=200, offset=offset)
        out.extend(batch)
        if len(batch) < 200:
            return out
        offset += len(batch)


def _provider_snapshot(settings: Any) -> tuple[Any | None, dict[str, Any] | None, str]:
    try:
        provider = llm_registry.resolve(settings)
    except VoiceScribeError:
        return None, None, "还没有配置可用的大模型 Provider，请先到设置页添加并启用"
    return provider, {
        "id": provider.id,
        "name": provider.name,
        "model": provider.model,
        "price_in": provider.price_in,
        "price_out": provider.price_out,
    }, ""


def _note_reason(note: repo_llm.NoteRow | None) -> str:
    if note is None:
        return "工程已完成，还没有生成会议纪要"
    if note.status == "failed":
        return "上次会议纪要生成失败，可重新生成"
    if note.status == "partial":
        return "上次只生成了部分纪要产物，可重新生成"
    return "有新的会议纪要需要生成"


def _fingerprint(payload: dict[str, Any]) -> str:
    """候选内容的稳定指纹；任何来源语料或状态变化都应得到新值。"""

    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _note_items(settings: Any, provider: Any | None, disabled: str) -> list[dict[str, Any]]:
    if not bool(getattr(settings, "auto_notes", True)):
        return []
    items: list[dict[str, Any]] = []
    for proj in _all_projects():
        if str(proj.status) not in STABLE_PROJECT_STATUSES:
            continue
        sentence_count = repo_utterances.count_by_project(proj.id)
        if sentence_count <= 0:
            continue
        latest = repo_llm.list_notes(proj.id, limit=1)
        note = latest[0] if latest else None
        if note is not None and note.status in NOTE_RUNNING_STATUSES:
            continue
        rows = repo_utterances.all_by_project(proj.id)
        chars = sum(len(str(row.text or "")) for row in rows)
        cost: dict[str, Any] | None = None
        if provider is not None:
            estimate = estimate_note_cost(
                chars=chars,
                chunk_chars=settings.notes_chunk_chars,
                price_in=provider.price_in,
                price_out=provider.price_out,
            )
            cost = {
                "est_cost_yuan": estimate["min_yuan"],
                "est_cost_max_yuan": estimate["max_yuan"],
                "est_calls": [estimate["min_calls"], estimate["max_calls"]],
                "priced": estimate["priced"],
                "basis": estimate["basis"],
            }
        items.append({
            "key": f"notes:{proj.id}",
            "kind": TaskKind.NOTES.value,
            "kind_label": "会议纪要",
            "target_id": proj.id,
            "project_id": proj.id,
            "project_name": str(proj.name),
            "title": "会议纪要",
            "reason": _note_reason(note),
            "sentences": sentence_count,
            "chars": chars,
            "source_projects": [{
                "project_id": proj.id,
                "name": str(proj.name),
                "sentences": sentence_count,
                "is_new": note is None,
            }],
            "eligible": provider is not None,
            "disabled_reason": disabled,
            "cost": cost,
            "fingerprint": _fingerprint({
                "kind": "notes",
                "project_id": proj.id,
                "sentences": sentence_count,
                "chars": chars,
                "note_id": note.id if note is not None else "",
                "note_status": note.status if note is not None else "",
            }),
        })
    return items


def _profile_items(settings: Any, provider: Any | None, disabled: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for cand in profile_sync.profile_candidates():
        enabled = bool(getattr(
            settings,
            "profile_auto_update" if cand["state"] != "missing" else "profile_auto_create",
            True,
        ))
        if not enabled:
            continue
        enough = bool(cand["enough"])
        # 语料不足的画像既不可能生成，也不该用一条“不可生成”任务反复打扰用户。
        # 等这个人的已定稿语料达到门槛后，profile_candidates 会自然把它重新纳入。
        if not enough:
            continue
        disabled_reason = disabled
        cost: dict[str, Any] | None = None
        if provider is not None:
            cost = profile_sync.estimate_profile_cost(cand, settings, provider)
        source_names = "、".join(src["name"] for src in cand["source_projects"])
        items.append({
            "key": f"profile:{cand['speaker_id']}",
            "kind": TaskKind.PROFILE.value,
            "kind_label": "人物画像",
            "target_id": cand["speaker_id"],
            "speaker_id": cand["speaker_id"],
            "name": cand["name"],
            "color": cand["color"],
            "title": cand["name"] + " · 人物画像",
            "reason": cand["reason"],
            "state": cand["state"],
            "sentences": cand["sentences"],
            "seconds": cand["seconds"],
            "chars": cand["chars"],
            "source_projects": cand["source_projects"],
            "source_label": source_names,
            "new_project_ids": cand["new_project_ids"],
            "eligible": provider is not None,
            "disabled_reason": disabled_reason,
            "cost": cost,
            "fingerprint": _fingerprint({
                "kind": "profile",
                "speaker_id": cand["speaker_id"],
                "state": cand["state"],
                "sentences": cand["sentences"],
                "seconds": cand["seconds"],
                "chars": cand["chars"],
                "sources": [
                    {
                        "project_id": src["project_id"],
                        "sentences": src["sentences"],
                        "seconds": src.get("seconds", 0),
                    }
                    for src in cand["source_projects"]
                ],
            }),
        })
    return items


def pending_generation(settings: Any) -> dict[str, Any]:
    """返回任务坞完整快照；调用方只读展示，不在这里执行任何生成动作。"""

    provider, provider_view, disabled = _provider_snapshot(settings)
    all_items = [
        *_note_items(settings, provider, disabled),
        *_profile_items(settings, provider, disabled),
    ]
    dismissed = repo_pending.dismissed_fingerprints()
    items = [
        item for item in all_items
        if dismissed.get(str(item["key"])) != item["fingerprint"]
    ]
    notes = sum(1 for item in items if item["kind"] == TaskKind.NOTES.value)
    profiles = sum(1 for item in items if item["kind"] == TaskKind.PROFILE.value)
    eligible = [item for item in items if item["eligible"] and item["cost"]]
    unpriced = sum(1 for item in eligible if not item["cost"]["priced"])
    return {
        "items": items,
        "provider": provider_view,
        "summary": {
            "total": len(items),
            "notes": notes,
            "profiles": profiles,
            "eligible": len(eligible),
            "blocked": len(items) - len(eligible),
            "priced": bool(eligible) and unpriced == 0,
            "unpriced": unpriced,
            "est_cost_yuan": round(
                sum(float(item["cost"]["est_cost_yuan"]) for item in eligible), 6
            ),
            "est_cost_max_yuan": round(
                sum(float(item["cost"]["est_cost_max_yuan"]) for item in eligible), 6
            ),
        },
    }


def cancel_pending_generation(
    settings: Any,
    *,
    keys: list[str] | None = None,
    cancel_all: bool = False,
) -> dict[str, Any]:
    """把当前候选移出“待生成”；不删除业务数据，也不产生任何模型调用。"""

    before = pending_generation(settings)
    visible = list(before["items"])
    if cancel_all:
        targets = visible
    else:
        wanted = set(keys or [])
        targets = [item for item in visible if str(item["key"]) in wanted]
    count = repo_pending.dismiss([
        (str(item["key"]), str(item["fingerprint"])) for item in targets
    ])
    after = pending_generation(settings)
    return {
        "cancelled": count,
        "remaining": int(after["summary"]["total"]),
    }
