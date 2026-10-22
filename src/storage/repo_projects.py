"""projects / tasks / asr_calls / merge_hints 数据访问（H10：DB 访问只在 repo_*）。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from src.constants import ProjectStatus, TaskKind, TaskStatus
from src.util.ids import now_sec


@dataclass
class ProjectRow:
    id: str
    name: str
    source_path: str
    source_kind: str
    source_ext: str
    duration_ms: int | None
    size_bytes: int | None
    sample_rate: int | None
    channels: int | None
    language_hint: str
    ssd_version: str
    hotwords: list[str]
    scene: str
    status: str
    last_stage: int
    error: str | None
    tos_cleaned: bool
    cost_yuan: float
    translation_enabled: bool
    translation_lang: str
    owner_id: str
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> ProjectRow:
        return cls(
            id=r["id"],
            name=r["name"],
            source_path=r["source_path"],
            source_kind=r["source_kind"],
            source_ext=r["source_ext"],
            duration_ms=r["duration_ms"],
            size_bytes=r["size_bytes"],
            sample_rate=r["sample_rate"],
            channels=r["channels"],
            language_hint=r["language_hint"] or "",
            ssd_version=r["ssd_version"] or "300",
            hotwords=json.loads(r["hotwords_json"] or "[]"),
            scene=r["scene"] or "",
            status=r["status"],
            last_stage=r["last_stage"] or 0,
            error=r["error"],
            tos_cleaned=bool(r["tos_cleaned"]),
            cost_yuan=float(r["cost_yuan"] or 0.0),
            translation_enabled=bool(r["translation_enabled"]),
            translation_lang=str(r["translation_lang"] or "en"),
            owner_id=r["owner_id"] or "local",
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )


@dataclass
class TaskRow:
    id: str
    project_id: str
    stage: int
    kind: str
    ref_id: str | None
    progress: float
    stage_label: str | None
    asr_task_id: str | None
    tos_key: str | None
    status: str
    error_code: str | None
    error: str | None
    poll_count: int
    started_at: int
    finished_at: int | None
    duration_ms: int | None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> TaskRow:
        return cls(
            id=r["id"],
            project_id=r["project_id"],
            stage=r["stage"],
            kind=r["kind"] or "pipeline",
            ref_id=r["ref_id"],
            progress=float(r["progress"] or 0.0),
            stage_label=r["stage_label"],
            asr_task_id=r["asr_task_id"],
            tos_key=r["tos_key"],
            status=r["status"],
            error_code=r["error_code"],
            error=r["error"],
            poll_count=r["poll_count"] or 0,
            started_at=r["started_at"],
            finished_at=r["finished_at"],
            duration_ms=r["duration_ms"],
        )


@dataclass
class ActiveTaskRow:
    """全局任务坞的联合视图：任务本体 + 工程名 + 画像/纪要的人类可读对象名。"""

    task: TaskRow
    project_name: str
    ref_name: str | None = None
    note_version: int | None = None


_PROJ_COLS = (
    "id,name,source_path,source_kind,source_ext,duration_ms,size_bytes,sample_rate,channels,"
    "language_hint,ssd_version,hotwords_json,scene,status,last_stage,error,tos_cleaned,cost_yuan,"
    "translation_enabled,translation_lang,owner_id,created_at,updated_at"
)


def create_project(
    *,
    pid: str,
    name: str,
    source_path: str,
    source_kind: str,
    source_ext: str,
    size_bytes: int | None = None,
    duration_ms: int | None = None,
    sample_rate: int | None = None,
    channels: int | None = None,
    language_hint: str = "",
    ssd_version: str = "300",
    hotwords: list[str] | None = None,
) -> ProjectRow:
    from src.storage import db

    ts = now_sec()
    db.execute(
        """INSERT INTO projects(id,name,source_path,source_kind,source_ext,duration_ms,size_bytes,
               sample_rate,channels,language_hint,ssd_version,hotwords_json,status,last_stage,
               tos_cleaned,cost_yuan,owner_id,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            pid,
            name,
            source_path,
            source_kind,
            source_ext,
            duration_ms,
            size_bytes,
            sample_rate,
            channels,
            language_hint,
            ssd_version,
            json.dumps(hotwords or [], ensure_ascii=False),
            ProjectStatus.CREATED.value,
            0,
            0,
            0.0,
            "local",
            ts,
            ts,
        ),
    )
    row = get_project(pid)
    assert row is not None
    return row


def get_project(pid: str) -> ProjectRow | None:
    from src.storage import db

    r = db.query_one(f"SELECT {_PROJ_COLS} FROM projects WHERE id=?", (pid,))
    return ProjectRow.from_row(r) if r else None


def list_projects(
    *, limit: int = 100, offset: int = 0, status: str | None = None, tag: str | None = None
) -> list[ProjectRow]:
    from src.storage import db

    sql = f"SELECT {_PROJ_COLS} FROM projects"
    where: list[str] = []
    params: list[Any] = []
    if status:
        where.append("status=?")
        params.append(status)
    if tag:
        # S11（T-232）：按标签筛工程。用 IN 子查询而不是 JOIN —— JOIN 在「一个工程
        # 贴两个同一标签」时不会重复（主键去重），但 IN 的意图更直白，也更好读。
        where.append("id IN (SELECT project_id FROM project_tag_links WHERE tag_id=?)")
        params.append(tag)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    return [ProjectRow.from_row(r) for r in db.query(sql, tuple(params))]


def count_projects(status: str | None = None, tag: str | None = None) -> int:
    from src.storage import db

    if tag:
        sql = "SELECT COUNT(*) FROM projects WHERE id IN (SELECT project_id FROM project_tag_links WHERE tag_id=?)"
        if status:
            sql += " AND status=?"
            return int(db.scalar(sql, (tag, status), 0))
        return int(db.scalar(sql, (tag,), 0))
    if status:
        return int(db.scalar("SELECT COUNT(*) FROM projects WHERE status=?", (status,), 0))
    return int(db.scalar("SELECT COUNT(*) FROM projects", (), 0))


def update_project(pid: str, **fields: Any) -> None:
    """部分更新，自动刷新 updated_at。hotwords 传 list 会转 JSON。"""

    from src.storage import db

    if not fields:
        return
    fields = dict(fields)
    if "hotwords" in fields:
        fields["hotwords_json"] = json.dumps(fields.pop("hotwords"), ensure_ascii=False)
    if "tos_cleaned" in fields:
        fields["tos_cleaned"] = int(bool(fields["tos_cleaned"]))
    if "translation_enabled" in fields:
        fields["translation_enabled"] = int(bool(fields["translation_enabled"]))
    if "translation_lang" in fields:
        fields["translation_lang"] = str(fields["translation_lang"] or "en").strip() or "en"
    fields["updated_at"] = now_sec()
    cols = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE projects SET {cols} WHERE id=?", (*fields.values(), pid))


def set_status(
    pid: str,
    status: ProjectStatus | str,
    *,
    error: str | None = None,
    last_stage: int | None = None,
    clear_error: bool = False,
) -> None:
    """写工程状态。

    error 只在非 None 时写入（= 不动）；要**抹掉**上次失败留下的文案，
    得显式 `clear_error=True` —— 否则取消/重跑后工程会挂着一条早就不成立的错误。
    """

    fields: dict[str, Any] = {"status": status.value if isinstance(status, ProjectStatus) else status}
    if clear_error:
        fields["error"] = None
    elif error is not None:
        fields["error"] = error
    if last_stage is not None:
        fields["last_stage"] = last_stage
    update_project(pid, **fields)


def delete_project(pid: str, *, hard: bool = False) -> bool:
    """软删（archived 状态）或物理删。级联删 utterances/tasks（TC-027），speakers 保留。"""

    from src.storage import db

    if hard:
        # 老库没有 speaker_samples 外键，不能只依赖 ON DELETE CASCADE。
        # 显式清理样本，保证硬删后审计/重算不会读到孤儿向量。
        with db.transaction() as c:
            c.execute("DELETE FROM speaker_samples WHERE project_id=?", (pid,))
            c.execute("DELETE FROM projects WHERE id=?", (pid,))
        return True
    update_project(pid, status="archived")
    return True


# ---------------- tasks ----------------


def create_task(
    *,
    tid: str,
    project_id: str,
    stage: int = 1,
    stage_label: str | None = None,
    kind: str = TaskKind.PIPELINE,
    ref_id: str | None = None,
) -> TaskRow:
    from src.storage import db

    db.execute(
        """INSERT INTO tasks(id,project_id,stage,progress,stage_label,status,poll_count,
                          started_at,kind,ref_id)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (tid, project_id, stage, 0.0, stage_label, TaskStatus.RUNNING.value, 0, now_sec(),
         str(kind), ref_id),
    )
    row = get_task(tid)
    assert row is not None
    return row


def get_task(tid: str) -> TaskRow | None:
    from src.storage import db

    r = db.query_one("SELECT * FROM tasks WHERE id=?", (tid,))
    return TaskRow.from_row(r) if r else None


def latest_task(project_id: str) -> TaskRow | None:
    from src.storage import db

    r = db.query_one(
        "SELECT * FROM tasks WHERE project_id=? ORDER BY started_at DESC LIMIT 1", (project_id,)
    )
    return TaskRow.from_row(r) if r else None


def latest_task_of_kind(project_id: str, kind: str) -> TaskRow | None:
    """某类作业在工程里的最新一条；rowid 兜底同一秒入队的排序。"""

    from src.storage import db

    r = db.query_one(
        """SELECT * FROM tasks
            WHERE project_id=? AND kind=?
            ORDER BY started_at DESC, rowid DESC LIMIT 1""",
        (project_id, str(kind)),
    )
    return TaskRow.from_row(r) if r else None


def running_tasks(kind: str) -> list[TaskRow]:
    """指定类型的排队/执行中任务，供跨工程作业看板恢复首屏。"""

    from src.storage import db

    rows = db.query(
        """SELECT * FROM tasks
            WHERE kind=? AND status=?
            ORDER BY started_at ASC, rowid ASC""",
        (str(kind), TaskStatus.RUNNING.value),
    )
    return [TaskRow.from_row(r) for r in rows]


def active_tasks(
    *, recent_failed_sec: int = 10 * 60, recent_success_sec: int = 12
) -> list[ActiveTaskRow]:
    """跨工程任务坞：运行中优先，另保留刚失败/刚成功的任务做终态反馈。"""

    from src.storage import db

    now = now_sec()
    rows = db.query(
        """SELECT t.*, p.name AS project_name,
                  s.name AS ref_name, n.version AS note_version
             FROM tasks t
             JOIN projects p ON p.id=t.project_id
             LEFT JOIN speakers s
                    ON t.kind='profile' AND s.id=t.ref_id
             LEFT JOIN notes n
                    ON t.kind='notes' AND n.id=t.ref_id
            WHERE t.status=?
               OR (t.status=? AND COALESCE(t.finished_at,t.started_at)>=?)
               OR (t.status=? AND COALESCE(t.finished_at,t.started_at)>=?)
            ORDER BY CASE t.status WHEN 'running' THEN 0 ELSE 1 END,
                     t.started_at ASC, t.rowid ASC
            LIMIT 50""",
        (
            TaskStatus.RUNNING.value,
            TaskStatus.FAILED.value,
            now - max(0, recent_failed_sec),
            TaskStatus.SUCCEEDED.value,
            now - max(0, recent_success_sec),
        ),
    )
    return [
        ActiveTaskRow(
            task=TaskRow.from_row(r),
            project_name=str(r["project_name"] or ""),
            ref_name=(str(r["ref_name"]) if r["ref_name"] else None),
            note_version=(int(r["note_version"]) if r["note_version"] is not None else None),
        )
        for r in rows
    ]


def update_task(tid: str, **fields: Any) -> None:
    from src.storage import db

    if not fields:
        return
    if "status" in fields and isinstance(fields["status"], TaskStatus):
        fields["status"] = fields["status"].value
    cols = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), tid))


def finish_task(
    tid: str,
    status: TaskStatus,
    *,
    error_code: str | None = None,
    error: str | None = None,
) -> None:

    row = get_task(tid)
    started = row.started_at if row else now_sec()
    dur = max(0, (now_sec() - started) * 1000)
    update_task(
        tid,
        status=status,
        error_code=error_code,
        error=error,
        finished_at=now_sec(),
        duration_ms=dur,
    )


def reconcile_interrupted() -> dict[str, Any]:
    """启动对账：把上一进程遗留的 running 任务标为「中断」（T-151，可自动续跑）。

    背景：任务只活在进程内队列里，进程异常退出（kill / 断电 / 收尾写丢失这类
    极端边角）后，tasks 会永远停在 running、工程卡在 processing，前端进度页
    一直转圈且重试按钮不出现。启动时统一标 interrupted（**不是 failed**：
    用户没做错任何事，也不是运行的错），由 AppState.start() 自动重新入队续跑
    （已有云端归档时从④起，零付费）。只动 running 任务与其 processing 工程。

    返回 {"tasks","projects","rows"}：rows 含续跑所需的 project/stage/kind/ref_id 与
    计费凭证，调用方直接拿它重新入队。
    """

    from src.storage import db

    rows = db.query(
        """SELECT id, project_id, stage, kind, ref_id, asr_task_id, tos_key
             FROM tasks WHERE status='running'"""
    )
    for row in rows:
        finish_task(
            str(row["id"]),
            TaskStatus.INTERRUPTED,
            error_code="INTERRUPTED",
            error="服务重启导致任务中断，已自动从断点续跑（已有云端归档则不重复计费）",
        )
    pids = {str(row["project_id"]) for row in rows}
    for pid in pids:
        proj = get_project(pid)
        if proj is not None and proj.status == "processing":
            set_status(
                pid,
                "processing",
                error=None,
                last_stage=max(0, int(proj.last_stage or 0)),
            )
    return {"tasks": len(rows), "projects": len(pids), "rows": [dict(r) for r in rows]}


# ---------------- asr_calls（付费审计）----------------


def record_asr_call(
    *,
    cid: str,
    project_id: str | None,
    asr_task_id: str,
    audio_dur_ms: int,
    cost_yuan: float,
    status_code: str | None = None,
    reused_archive: bool = False,
) -> None:
    from src.storage import db

    db.execute(
        """INSERT INTO asr_calls(id,project_id,asr_task_id,audio_dur_ms,cost_yuan,status_code,
               reused_archive,created_at) VALUES(?,?,?,?,?,?,?,?)""",
        (
            cid,
            project_id,
            asr_task_id,
            audio_dur_ms,
            cost_yuan,
            status_code,
            int(reused_archive),
            now_sec(),
        ),
    )


def costs_summary() -> dict[str, Any]:
    """付费审计汇总（cli costs / 设置页）。"""

    from src.storage import db

    total = float(db.scalar("SELECT COALESCE(SUM(cost_yuan),0) FROM asr_calls", (), 0.0))
    paid = int(
        db.scalar("SELECT COUNT(*) FROM asr_calls WHERE reused_archive=0 AND cost_yuan>0", (), 0)
    )
    reused = int(db.scalar("SELECT COUNT(*) FROM asr_calls WHERE reused_archive=1", (), 0))
    rows = db.query(
        """SELECT project_id, asr_task_id, audio_dur_ms, cost_yuan, status_code,
                  reused_archive, created_at FROM asr_calls ORDER BY created_at DESC LIMIT 50"""
    )
    return {
        "total_cost_yuan": round(total, 4),
        "paid_calls": paid,
        "reused_archive_calls": reused,
        "recent": [dict(r) for r in rows],
    }


# ---------------- merge_hints ----------------


def add_merge_hint(
    *, hid: str, project_id: str, a: int, b: int, cos: float
) -> None:
    from src.storage import db

    db.execute(
        """INSERT OR REPLACE INTO merge_hints(id,project_id,speaker_raw_a,speaker_raw_b,cos,
               resolved,created_at) VALUES(?,?,?,?,?,0,?)""",
        (hid, project_id, a, b, cos, now_sec()),
    )


def list_merge_hints(project_id: str, *, only_open: bool = True) -> list[dict[str, Any]]:
    from src.storage import db

    sql = "SELECT * FROM merge_hints WHERE project_id=?"
    if only_open:
        sql += " AND resolved=0"
    sql += " ORDER BY cos DESC"
    return [dict(r) for r in db.query(sql, (project_id,))]


def resolve_merge_hint(hid: str) -> None:
    from src.storage import db

    db.execute("UPDATE merge_hints SET resolved=1 WHERE id=?", (hid,))


def clear_merge_hints(project_id: str) -> None:
    from src.storage import db

    db.execute("DELETE FROM merge_hints WHERE project_id=?", (project_id,))


def clear_merge_hints_for(project_id: str, raw: int) -> None:
    """删掉牵涉某个 speaker_raw 的合并提示（手工并组后这些提示已失效）。"""

    from src.storage import db

    db.execute(
        "DELETE FROM merge_hints WHERE project_id=? AND (speaker_raw_a=? OR speaker_raw_b=?)",
        (project_id, int(raw), int(raw)),
    )
