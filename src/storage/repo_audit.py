"""审计日志（T-164，S6）：谁在什么时候动了谁的声纹。

只记「动作 + 对象 id + 计数」，**绝不记逐字稿原文或音频** —— 审计日志要能随手转发
（和诊断包一个口径）。对象带上当时的名字，便于档案已删后仍读得懂。
"""

from __future__ import annotations

from typing import Any

from src.logging_setup import get_logger
from src.storage import db
from src.util.ids import new_id, now_sec

log = get_logger(__name__)

# 动作名集中定义（CLI / 前端展示用同一批字符串，避免各处拼错）
ACTIONS: dict[str, str] = {
    "speaker_create": "新建声纹档案",
    "speaker_confirm": "确认认名",
    "speaker_unassign": "撤销认名",
    "speaker_no_need": "标为无需识别",
    "utterance_reassign": "改派片段",
    "speaker_group_merge": "合并说话人组",
    "speaker_split": "拆分说话人组",
    "speaker_merge": "合并人员",
    "speaker_archive": "归档人员",
    "speaker_purge": "抹除人员",
    # S10：档案属性/标签/配色变更。这几类都「不是识别动作」，但会改变用户看到的东西
    # （谁的颜色变了、谁的标签被取消了），所以照样留痕 —— 事后能解释「怎么变了」。
    "speaker_update": "修改档案",
    "speaker_recolor": "重排配色",
    "tag_create": "新建标签",
    "tag_rename": "重命名标签",
    "tag_delete": "删除标签",
    # S11（T-232）：工程标签。与声纹标签分开记，事后能分清「这 5 个标签是给工程的」。
    "project_tag_create": "新建工程标签",
    "project_tag_rename": "重命名工程标签",
    "project_tag_delete": "删除工程标签",
    "project_tag_set": "调整工程标签",
    "profile_generate": "生成画像",
    "profile_correct": "纠正画像",
    "project_merge": "合并工程",
    "export": "导出",
    "settings_update": "修改设置",
}


def record(
    action: str, *, target: str = "", project_id: str | None = None, detail: str = ""
) -> None:
    """写一条审计。**失败不影响主流程** —— 审计是旁路，不该把用户的操作搞挂掉。"""

    try:
        db.execute(
            "INSERT INTO audit_log(id,action,target,project_id,detail,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (new_id(), action, target, project_id, detail, now_sec()),
        )
    except Exception:
        log.warning("审计写入失败 action=%s target=%s", action, target, exc_info=True)


def list_recent(*, limit: int = 100, project_id: str | None = None) -> list[dict[str, Any]]:
    """倒序取最近若干条。limit 上限 500，防前端一次拉爆。"""

    sql = "SELECT * FROM audit_log"
    params: list[Any] = []
    if project_id:
        sql += " WHERE project_id=?"
        params.append(project_id)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 500)))
    return [
        {
            "id": str(r["id"]),
            "action": str(r["action"]),
            "label": ACTIONS.get(str(r["action"]), str(r["action"])),
            "target": str(r["target"] or ""),
            "project_id": r["project_id"],
            "detail": str(r["detail"] or ""),
            "created_at": int(r["created_at"]),
        }
        for r in db.query(sql, tuple(params))
    ]
