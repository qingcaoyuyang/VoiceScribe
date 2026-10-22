"""阈值在线调参、成本审计、TOS 云端副本清理（T-066/R8，《03》§3.10）。

H5：阈值只此一处可改，写 settings 表 → reload_settings 生效（重启不丢）。
H6：GET 只回 safe_summary（凭据打码），绝不回明文。
H9：TOS 删除走 TosClient（cloud/），非付费调用。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse

from src.api.schemas import SettingsPutBody, ok, vs
from src.config import TUNABLE_KEYS, Settings, apply_db_overrides
from src.llm import prompts as llm_prompts
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest
from src.storage import db, repo_audit, repo_llm, repo_projects, repo_utterances
from src.storage.files import global_disk_stats, shrink_legacy_derived
from src.translation import engine as translation_engine
from src.util.ids import now_sec

log = get_logger(__name__)

router = APIRouter(tags=["settings"])

PRIVACY_DOC = Path(__file__).resolve().parents[2] / "docs" / "隐私声明.md"


@router.get("/privacy", include_in_schema=False)
async def privacy_statement() -> FileResponse:
    """隐私声明（T-165）：docs/隐私声明.md 原样给浏览器，不引 Markdown 渲染依赖。"""

    if not PRIVACY_DOC.is_file():
        raise InvalidRequest("隐私声明文件缺失（docs/隐私声明.md）")
    return FileResponse(PRIVACY_DOC, media_type="text/plain; charset=utf-8")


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
        "engine_status": translation_engine.status(st.settings),
    }


def _factory_defaults() -> dict[str, Any]:
    """出厂默认值：Settings 的 dataclass 默认（**不是** .env、不是 settings 表）。

    用途只有一个 —— 设置页「恢复默认」要在界面上显示「改回去是多少」。
    刻意不用 load_settings()：那样会把 .env 与库里的覆盖一起读进来，
    用户点「恢复默认」等于什么都没恢复。
    """

    base = Settings()
    return {k: getattr(base, k) for k in TUNABLE_KEYS}


@router.get("/api/settings")
async def get_settings(request: Request) -> dict[str, Any]:
    """当前生效阈值 + 凭据打码摘要（H6）。"""

    view = _tunable_view(vs(request))
    view["defaults"] = _factory_defaults()
    return ok(view)


# S10：内置提示词原文**只读**暴露一份 —— 设置页那两个 Prompt 留空即回落内置默认，
# 但用户看不到「内置默认长什么样」，等于蒙着眼改。这里把事实源（src/llm/prompts.py）
# 原样给前端做对照，不新增任何可写路径：提示词仍然只能经 PUT /api/settings 落库。
@router.get("/api/settings/prompt-defaults")
async def get_prompt_defaults() -> dict[str, Any]:
    """内置纪要提示词原文（只读）。

    `system`           = 该留空时真正发给大模型的系统提示词；
    `reduce_appendix`  = 逐字稿超过「纪要分段阈值」时额外追加的 reduce 段话术
                          （自定义模板也照加，所以对照时要知道它存在）。
    """

    return ok({"prompts": {
        "notes_prompt_template": {
            "system": llm_prompts.MD_SYSTEM_PROMPT,
            "reduce_appendix": llm_prompts.MD_REDUCE_PROMPT,
        },
        "notes_brief_prompt_template": {
            "system": llm_prompts.MD_BRIEF_SYSTEM_PROMPT,
            "reduce_appendix": llm_prompts.MD_BRIEF_REDUCE_PROMPT,
        },
    }})


@router.put("/api/settings")
async def put_settings(request: Request, body: SettingsPutBody) -> dict[str, Any]:
    """写可调参数（白名单 TUNABLE_KEYS）。语义非法（如 high<low）→ 拒绝并不落库。"""

    st = vs(request)
    accepted = {k: v for k, v in body.values.items() if k in TUNABLE_KEYS}
    rejected = [k for k in body.values if k not in TUNABLE_KEYS]
    if not accepted:
        raise InvalidRequest(
            f"没有可更新的参数（仅支持：{', '.join(TUNABLE_KEYS)}）",
            detail={"rejected": rejected},
        )

    # 先验证：用 apply_db_overrides 模拟合并（内部 _validate 会对语义冲突抛 ConfigError）
    try:
        candidate = apply_db_overrides(
            st.settings, {k: str(v) for k, v in accepted.items()}
        )
    except Exception as exc:  # ConfigError 或类型错误
        raise InvalidRequest(f"参数非法，未保存：{exc}") from None

    for k, v in accepted.items():
        db.execute(
            "INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES(?,?,?)",
            (k, str(v), now_sec()),
        )
    st.reload_settings()
    # 审计：谁在什么时候把哪几项设置改成了什么（只记键与值，不记凭据 —— 凭据不在白名单里）。
    # 设置直接决定认名松紧与花费，改完不留痕会让「为什么这次老是认错」无从回溯。
    repo_audit.record(
        "settings_update", target=",".join(sorted(accepted)),
        detail="; ".join(f"{k}={getattr(candidate, k)}" for k in sorted(accepted)),
    )
    log.info("更新设置 keys=%s rejected=%s", list(accepted), rejected)
    view = _tunable_view(st)
    view["defaults"] = _factory_defaults()
    view["rejected"] = rejected
    view["validated"] = {k: getattr(candidate, k) for k in accepted}
    return ok(view)


@router.get("/api/settings/costs")
async def get_costs(request: Request) -> dict[str, Any]:
    """付费审计：ASR 累计与最近明细 + AI（LLM）本月合计与预算（S4 T-143）。

    「本月合计」指 AI 花费 —— 预算是给大模型调用设的（monthly_budget_yuan）。
    ASR 是按时长固定计费，超预算也只提示、不拦（拦了就丢掉用户已经付钱的转写）。
    """

    st = vs(request)
    out: dict[str, Any] = repo_projects.costs_summary()
    llm = repo_llm.spend_summary(since_sec=repo_llm.month_start_sec())
    budget = float(st.settings.monthly_budget_yuan or 0.0)
    out.update({
        "calls": out["paid_calls"],
        "reused": out["reused_archive_calls"],
        "month_total_yuan": llm["cost_yuan"],
        "month_llm_calls": llm["calls"],
        "month_llm_tokens": llm["tokens"],
        "monthly_budget_yuan": budget,
        "over_budget": bool(budget > 0 and llm["cost_yuan"] > budget),
    })
    return ok(out)


# ---------------- 磁盘看板与保留策略（T-106）----------------


@router.get("/api/settings/disk")
async def get_disk(request: Request) -> dict[str, Any]:
    """全局磁盘看板：数据目录总量、分项、工程数、分工程明细、是否越过告警阈值。

    F7：明细里带上工程名（files 层只认目录，改名/软删的判断属于 DB 侧）。
    查不到名字的工程（目录还在、DB 记录已物理删除）回落成 id，不隐藏 ——
    「有个目录没人认领」本身就是要让用户看见的信息。
    """

    st = vs(request)
    out = global_disk_stats(st.settings)
    names = {row.id: row.name for row in repo_projects.list_projects(limit=1000)}
    for item in out.get("projects", []):
        item["name"] = names.get(item["id"]) or item["id"]
    out["keep_minimal_slices"] = st.settings.keep_minimal_slices
    return ok(out)


@router.post("/api/settings/shrink")
async def shrink_disk(request: Request, apply: bool = False) -> dict[str, Any]:
    """清理老工程的派生文件（切片/波形缓存/旧归一化音频）。

    默认只预演（apply=false，一个字节不动）。真正删除需要两道门：
      ① 设置里打开「只保留必要切片」（keep_minimal_slices）——默认关，关着就拒绝；
      ② 显式传 apply=true（前端据此弹二次确认）。
    """

    st = vs(request)
    if apply and not st.settings.keep_minimal_slices:
        raise InvalidRequest(
            "「只保留必要切片」当前是关闭状态，未删除任何文件。"
            "确认要清理请先在设置里打开该开关。"
        )
    report = shrink_legacy_derived(st.settings.projects_dir, apply=apply)
    if apply and report["file_count"]:
        # 切片删了，DB 里的路径一并失效（否则老工程会指向不存在的文件）
        report["cleared_seg_paths"] = repo_utterances.clear_seg_paths()
    log.info("磁盘清理 apply=%s 工程 %d 删文件 %d 释放 %d B",
             apply, report["project_count"], report["file_count"], report["freed_bytes"])
    return ok(report)


# ---------------- 工程状态说明（优化点2：状态判定条件的单一事实源）----------------

# ⚠️ 与真实流转逻辑一一对应：
#   created/processing/failed → orchestrator（创建→created；跑→processing；阶段失败→failed）
#   completed_* → orchestrator._finalize（有 candidate/new 或无认名结果 → need_review）
#   finalized  → routes_speakers/_routes_transcript 的 _refresh_status（标注完，无待确认）
#   archived   → repo_projects.delete_project(hard=False) 软删
STATUS_HELP: list[dict[str, str]] = [
    {"key": "created", "label": "已创建",
     "condition": "刚上传建好工程，还没开始处理（等待后台队列调度）。"},
    {"key": "empty", "label": "空工程",
     "condition": "刚建的空壳，还没有音频。进工程页「导入音频」或「开始录制」后才会开始处理（此前不花一分钱）。"},
    {"key": "processing", "label": "处理中",
     "condition": "流水线正在跑：解析音频 → 云端转写 → 切片 → 声纹提取 → 认名。"},
    {"key": "completed_named", "label": "已完成",
     "condition": "处理完成，所有说话人组都自动认上了名（或库里本来就没人需要认）。"},
    {"key": "completed_need_review", "label": "待确认",
     "condition": "处理完成，但有说话人组是「待确认」或「新说话人」——需要你听判认名、建档，"
                  "或对旁听者标「无需识别」（标了就不算待确认）。"},
    {"key": "finalized", "label": "已定稿",
     "condition": "所有待确认的组都处理完毕（认名/建档/标无需识别），工程里没有「待确认」「新说话人」了。"},
    {"key": "failed", "label": "失败",
     "condition": "某个阶段出错（网络/凭据/音频问题），工程页会显示失败原因，可点「重试」续跑。"},
    {"key": "archived", "label": "已归档",
     "condition": "工程被软删除（文件还在，列表默认不显示）。当前界面不提供软删入口，保留兼容。"},
]


@router.get("/api/meta/status-help")
async def status_help(request: Request) -> dict[str, Any]:
    """工程状态判定条件（优化点2）：前端 ❓ 弹窗展示，避免各页面复制文案。"""

    return ok({"items": STATUS_HELP})


@router.post("/api/settings/tos-cleanup")
async def tos_cleanup(request: Request, project_id: str | None = None) -> dict[str, Any]:
    """手动重试删除云端中转副本（R8）。project_id 为空 → 清理所有未清理工程。"""

    st = vs(request)
    from src.cloud.tos_client import TosClient  # 局部导入：H9 外网只在 cloud/*

    rows: list[repo_projects.ProjectRow] = []
    offset = 0
    page = 500
    while True:
        batch = repo_projects.list_projects(limit=page, offset=offset)
        if not batch:
            break
        if project_id:
            rows.extend(r for r in batch if r.id == project_id)
        else:
            rows.extend(r for r in batch if not r.tos_cleaned)
        if len(batch) < page:
            break
        offset += page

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
