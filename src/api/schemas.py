"""请求/响应模型与统一信封（《03》§6：ok 信封 / 错误信封）。

路由模块一律经 ok() 出参；错误由 VoiceScribeError → app 级 handler 转信封。
请求体用这里的 Pydantic 模型收参，避免裸 dict 在业务层里流动（mypy strict 友好）。
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from pydantic import BaseModel, Field

from src.state import AppState

# ---------------- 统一信封 ----------------

def ok(data: Any = None) -> dict[str, Any]:
    return {"ok": True, "data": data}


def vs(request: Request) -> AppState:
    """取进程级共享状态（lifespan 里挂到 app.state.vs）。"""

    state: AppState = request.app.state.vs
    return state


# ---------------- 请求体模型 ----------------

class ResolveBody(BaseModel):
    """POST /api/projects/{id}/speakers/{raw}/resolve

    action:
      confirm  → 确认候选（speaker_id 必填），组内批量应用 + 增量写回中心
      new      → 新建人员建档（name 必填），center = 组内加权中心
      unassign → 撤销认名（组回到 new，误判样本 revoked）
    apply_all=False 时只改 utterance_id 指定的单句（改派 → manual + corrected）。
    """

    action: str = Field(pattern="^(confirm|new|unassign)$")
    speaker_id: str | None = None
    utterance_id: str | None = None
    apply_all: bool = True
    name: str | None = None
    note: str = ""
    color: str | None = None


class UttPatchBody(BaseModel):
    """PATCH /api/projects/{id}/utterances/{uid}：单句改派（manual + corrected=1）。"""

    speaker_id: str | None = None
    text: str | None = None


class ReplaceTextBody(BaseModel):
    """POST /api/projects/{id}/utterances/replace-text：批量替换逐字稿文本。

    场景：STT 把「颖总」整篇识别成「尹总」，用户一次性改回来。
    scope="all" → 全工程；scope={"speaker_raw": N} → 只替换该说话人组的句子。
    纯子串替换（str.replace，非正则），与用户直觉一致。
    ⚠️ 被改的句子词级时间戳清空（words_json="[]"）：旧词切分与新文本不再对应，
    该句卡拉OK降级为整句高亮（诚实降级，见 transcript.js buildRow 的空 words 回落）。
    """

    find: str
    replace: str
    scope: str = Field(default="all", pattern="^(all|speaker_raw:\\d+)$")


class MergeHintResolveBody(BaseModel):
    action: str = Field(pattern="^(merge|dismiss)$")


class SpeakerMergeBody(BaseModel):
    """POST /api/speakers/merge：source 并入 target，source 归档。"""

    source_id: str
    target_id: str


class SpeakerPatchBody(BaseModel):
    name: str | None = None
    note: str | None = None
    color: str | None = None


class SettingsPutBody(BaseModel):
    """PUT /api/settings：只接受 TUNABLE_KEYS 白名单里的键（H5：阈值集中管理）。"""

    values: dict[str, Any] = Field(default_factory=dict)
