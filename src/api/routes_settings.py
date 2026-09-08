"""阈值在线调参、成本审计、TOS 云端副本清理（T-066/R8，《03》§3.10）。

H5：阈值只此一处可改，写 settings 表 → reload_settings 生效（重启不丢）。
H6：GET 只回 safe_summary（凭据打码），绝不回明文。
H9：TOS 删除走 TosClient（cloud/），非付费调用。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from src.api.schemas import SettingsPutBody, ok, vs
from src.config import TUNABLE_KEYS, apply_db_overrides
from src.logging_setup import get_logger
from src.pipeline.errors import VoiceScribeError
from src.storage import db, repo_projects
from src.util.ids import now_sec

log = get_logger(__name__)

router = APIRouter(tags=["settings"])


def _db_overrides() -> dict[str, str]:
    try:
        return {
            str(r["key"]): str(r["value"])
            for r in db.query("SELECT key,value FROM settings")
        }
    except Exception:
        return {}


def _tunable_view(st: Any) -> dict[str, Any]:
    return {
        "tunable": {k: getattr(st.settings, k) for k in TUNABLE_KEYS},
        "tunable_keys": list(TUNABLE_KEYS),
        "overrides": _db_overrides(),
        "config": st.settings.safe_summary(),
    }


@router.get("/api/settings")
async def get_settings(request: Request) -> dict[str, Any]:
    """当前生效阈值 + 凭据打码摘要（H6）。"""

    return ok(_tunable_view(vs(request)))


@router.put("/api/settings")
async def put_settings(request: Request, body: SettingsPutBody) -> dict[str, Any]:
    """写可调参数（白名单 TUNABLE_KEYS）。语义非法（如 high<low）→ 拒绝并不落库。"""

    st = vs(request)
    accepted = {k: v for k, v in body.values.items() if k in TUNABLE_KEYS}
    rejected = [k for k in body.values if k not in TUNABLE_KEYS]
    if not accepted:
        raise VoiceScribeError(
            f"没有可更新的参数（仅支持：{', '.join(TUNABLE_KEYS)}）",
            detail={"rejected": rejected},
        )

    # 先验证：用 apply_db_overrides 模拟合并（内部 _validate 会对语义冲突抛 ConfigError）
    try:
        candidate = apply_db_overrides(
            st.settings, {k: str(v) for k, v in accepted.items()}
        )
    except Exception as exc:  # ConfigError 或类型错误
        raise VoiceScribeError(f"参数非法，未保存：{exc}") from None

    for k, v in accepted.items():
        db.execute(
            "INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES(?,?,?)",
            (k, str(v), now_sec()),
        )
    st.reload_settings()
    log.info("更新设置 keys=%s rejected=%s", list(accepted), rejected)
    view = _tunable_view(st)
    view["rejected"] = rejected
    view["validated"] = {k: getattr(candidate, k) for k in accepted}
    return ok(view)


@router.get("/api/settings/costs")
async def get_costs(request: Request) -> dict[str, Any]:
    """付费审计（asr_calls 汇总）：总花费、付费次数、复用归档次数、最近明细。"""

    return ok(repo_projects.costs_summary())


@router.post("/api/settings/tos-cleanup")
async def tos_cleanup(request: Request, project_id: str | None = None) -> dict[str, Any]:
    """手动重试删除云端中转副本（R8）。project_id 为空 → 清理所有未清理工程。"""

    st = vs(request)
    from src.cloud.tos_client import TosClient  # 局部导入：H9 外网只在 cloud/*

    if project_id:
        rows = [r for r in repo_projects.list_projects(limit=1000) if r.id == project_id]
    else:
        rows = [r for r in repo_projects.list_projects(limit=1000) if not r.tos_cleaned]

    tos = TosClient(st.settings)
    cleaned: list[str] = []
    failed: list[dict[str, Any]] = []
    skipped: list[str] = []
    for row in rows:
        task = repo_projects.latest_task(row.id)
        key = task.tos_key if task else None
        if not key:
            skipped.append(row.id)
            repo_projects.update_project(row.id, tos_cleaned=True)
            continue
        try:
            await tos.delete(key)
            gone = not await tos.exists(key)
        except Exception as exc:
            failed.append({"project_id": row.id, "tos_key": key, "error": str(exc)})
            continue
        repo_projects.update_project(row.id, tos_cleaned=bool(gone))
        if gone:
            cleaned.append(row.id)
        else:
            failed.append({"project_id": row.id, "tos_key": key, "error": "删除后仍可访问"})

    log.info("TOS 清理 cleaned=%d failed=%d skipped=%d", len(cleaned), len(failed), len(skipped))
    return ok({
        "cleaned": cleaned,
        "failed": failed,
        "skipped": skipped,
        "cleaned_count": len(cleaned),
        "failed_count": len(failed),
    })
