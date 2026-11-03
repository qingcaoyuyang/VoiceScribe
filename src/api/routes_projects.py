"""工程 CRUD、上传建工程、.vsproj 导出/导入（T-025/T-055，《03》§3.10）。

H7：全部挂 8787；H10：DB 只经 repo_*；H9：本文件不发起付费调用（上传仅落本地）。
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from src import merge
from src.api.schemas import EmptyProjectBody, MergeProjectsBody, ProjectTagBody, ok, vs
from src.constants import (
    MAX_IMPORT_ENTRIES,
    MAX_IMPORT_UNCOMPRESSED_BYTES,
    MAX_UPLOAD_BYTES,
    MP3_BITRATES_KBPS,
)
from src.logging_setup import get_logger
from src.pipeline.errors import (
    AudioTooLarge,
    AudioUnsupported,
    ImportTooLarge,
    InvalidRequest,
    ProjectNotFound,
    VoiceScribeError,
)
from src.storage import files as files_mod
from src.storage import (
    repo_audit,
    repo_glossary,
    repo_project_tags,
    repo_projects,
    repo_speakers,
    repo_translations,
    repo_utterances,
)
from src.util import ffmpeg
from src.util.color import norm_hex, suggest_color
from src.util.ids import new_id

log = get_logger(__name__)

router = APIRouter(tags=["projects"])

CHUNK = 1024 * 1024
_SAFE_NAME_CHARS = '/\\:*?"<>|'


def _too_large(written: int) -> AudioTooLarge:
    """超限文案与错误码只在 errors.AudioTooLarge 一处定义（TC-016 / 《03》§3.9）。"""

    return AudioTooLarge(size_bytes=written)


async def _read_upload_bytes(file: UploadFile, limit: int) -> bytes:
    """把导入包读进内存，**边读边判超限**（T-217）。

    zip 需要随机访问，没法流式解析，所以只能整体进内存 —— 但「整体进内存」不等于
    「无限进内存」：早期实现是一个 file.read() 直接吃下任意大小的包，再逐个 zf.read()
    解压，一个几百 KB 的 zip bomb 就能把进程打爆。
    """

    if file.size is not None and file.size > limit:
        raise ImportTooLarge(size_bytes=file.size)
    buf = io.BytesIO()
    while True:
        chunk = await file.read(CHUNK)
        if not chunk:
            break
        if buf.tell() + len(chunk) > limit:
            raise ImportTooLarge(size_bytes=buf.tell() + len(chunk))
        buf.write(chunk)
    return buf.getvalue()


def _open_import_zip(raw: bytes) -> zipfile.ZipFile:
    """打开导入包并做「解压前」体检：成员数 + 解压后总字节（T-217）。

    ⚠️ 两项检查都必须发生在**任何 zf.read() 之前**。zip 头里的 file_size 是
    写入者声明的值，恶意包当然可以撒谎，所以这只是第一道闸；真正的兜底是
    上面按 limit 读取的原始字节上限（压缩包本身超限同样进不来）。
    """

    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise AudioUnsupported(f"无法解析 .vsproj：{exc}") from None
    infos = zf.infolist()
    if len(infos) > MAX_IMPORT_ENTRIES:
        raise ImportTooLarge(entries=len(infos))
    total = sum(i.file_size for i in infos)
    if total > MAX_IMPORT_UNCOMPRESSED_BYTES:
        raise ImportTooLarge(uncompressed_bytes=total)
    zf._vs_entry_count = len(infos)  # type: ignore[attr-defined]
    zf._vs_uncompressed_used = 0  # type: ignore[attr-defined]
    return zf


def _charge_uncompressed(zf: zipfile.ZipFile, size: int) -> int:
    """累计本次导入**实际**解压的字节数，防止伪造 header 的 zip bomb。"""

    used = int(getattr(zf, "_vs_uncompressed_used", 0)) + int(size)
    if used > MAX_IMPORT_UNCOMPRESSED_BYTES:
        raise ImportTooLarge(uncompressed_bytes=used)
    zf._vs_uncompressed_used = used  # type: ignore[attr-defined]
    return used


def _read_zip_member_limited(zf: zipfile.ZipFile, name: str, limit: int) -> bytes:
    """流式读取 zip 成员并累计**实际**解压字节，防伪造 header 的 zip bomb。"""

    out = bytearray()
    with zf.open(name) as src:
        while True:
            chunk = src.read(CHUNK)
            if not chunk:
                break
            if len(out) + len(chunk) > limit:
                raise ImportTooLarge(uncompressed_bytes=len(out) + len(chunk))
            _charge_uncompressed(zf, len(chunk))
            out.extend(chunk)
    return bytes(out)


def _copy_zip_member_limited(
    zf: zipfile.ZipFile, name: str, dst: Path, limit: int
) -> int:
    """把 zip 成员流式写到目标文件；超限或写入失败时不留半截文件。"""

    written = 0
    try:
        with zf.open(name) as src, dst.open("wb") as out:
            while True:
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                if written + len(chunk) > limit:
                    raise ImportTooLarge(uncompressed_bytes=written + len(chunk))
                _charge_uncompressed(zf, len(chunk))
                out.write(chunk)
                written += len(chunk)
    except Exception:
        with contextlib.suppress(OSError):
            dst.unlink(missing_ok=True)
        raise
    return written


async def _write_upload_path(dst: Path, file: UploadFile) -> int:
    """把上传流式写到指定路径；超限或空文件立刻抛错。"""

    written = 0
    with dst.open("wb") as out:
        while True:
            chunk = await file.read(CHUNK)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                raise _too_large(written)
            out.write(chunk)
    if written == 0:
        raise AudioUnsupported("上传文件为空")
    return written


async def _write_upload(pf: files_mod.ProjectFiles, file: UploadFile, ext: str) -> int:
    """兼容上传建工程：把文件直接写到 source.<ext>。"""

    return await _write_upload_path(pf.source_path(ext), file)


def _proj(pid: str) -> repo_projects.ProjectRow:
    row = repo_projects.get_project(pid)
    if row is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    return row


def _project_view(row: repo_projects.ProjectRow, *, with_stats: bool = False) -> dict[str, Any]:
    """列表/详情通用视图。列表页不查 stats（避免 N+1），详情页才带。"""

    d: dict[str, Any] = {
        "id": row.id,
        "name": row.name,
        "source_kind": row.source_kind,
        "source_ext": row.source_ext,
        "duration_ms": row.duration_ms,
        "size_bytes": row.size_bytes,
        "language_hint": row.language_hint,
        "ssd_version": row.ssd_version,
        "scene": row.scene,
        "status": row.status,
        "last_stage": row.last_stage,
        "error": row.error,
        "tos_cleaned": row.tos_cleaned,
        "cost_yuan": row.cost_yuan,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "translation": {
            "enabled": row.translation_enabled,
            "lang": row.translation_lang,
        },
    }
    if with_stats:
        # v0.16.0：术语表是全局的，工程视图里这个键**保留但值恒为全局表** ——
        # 前端照旧读 p.hotwords 就拿到该工程实际会用到的热词（不会再出现
        # 「界面显示本工程术语、转写却按另一份来」的错位）。放在 with_stats 分支是因为
        # 只有详情页/工程页要用它，列表页读一次等于白白 N+1 查库。
        d["hotwords"] = repo_glossary.list_terms()
        d["stats"] = repo_utterances.project_stats(row.id)
        d["match_states"] = repo_utterances.match_state_counts(row.id)
        d["speaker_groups"] = repo_utterances.speaker_group_stats(row.id)
        d["translation"]["status"] = repo_translations.summary(
            row.id, row.translation_lang
        )
        task = repo_projects.latest_task(row.id)
        d["last_task"] = (
            {
                "id": task.id,
                "stage": task.stage,
                "status": task.status,
                "progress": task.progress,
                "error_code": task.error_code,
            }
            if task
            else None
        )
    return d


# ---------------- 上传建工程 ----------------

@router.post("/api/projects")
async def create_project(
    request: Request, file: UploadFile = File(...), name: str | None = Form(None)
) -> dict[str, Any]:
    """multipart 上传 → 建工程目录 + source 文件 + DB 行 → 自动入队（TC-038/039/040）。

    ⚠️ 不阻塞：只落盘 + 入队即返回，处理在后台 worker 跑（前端连 SSE 看进度）。
    """

    st = vs(request)
    ext = (Path(file.filename or "").suffix or "").lstrip(".").lower()
    if not ffmpeg.is_supported_ext(ext):
        raise AudioUnsupported(f"不支持的媒体格式：.{ext or file.filename or '未知'}")

    pid = new_id()
    pf = files_mod.ProjectFiles(st.settings.projects_dir, pid)
    pf.ensure()
    try:
        written = await _write_upload(pf, file, ext)
    except VoiceScribeError:
        pf.destroy()
        raise

    kind = "video" if ext in ffmpeg.VIDEO_EXTS else "audio"
    disp = name or Path(file.filename or pid).stem
    try:
        row = repo_projects.create_project(
            pid=pid,
            name=disp,
            source_path=f"{pid}/source.{ext}",
            source_kind=kind,
            source_ext=ext,
            size_bytes=written,
        )
        tid = await st.orchestrator.enqueue(pid)
    except Exception:
        # 文件已写、DB 或入队失败：删库行与目录，避免列表出现打不开的孤儿工程。
        with contextlib.suppress(Exception):
            repo_projects.delete_project(pid, hard=True)
        pf.destroy()
        raise
    log.info("上传建工程 project=%s name=%s ext=%s size=%d task=%s", pid, disp, ext, written, tid)
    return ok({"project": _project_view(row), "task_id": tid})


# ---------------- 空工程 / 导入音频（S8a T-171/T-172）----------------

@router.post("/api/projects/empty")
async def create_empty_project(
    request: Request, body: EmptyProjectBody | None = None
) -> dict[str, Any]:
    """建一个还没有音频的空工程（《06》R8-1）。

    与上传建工程的三个刻意差异：
      * **不入队** —— 没有音频可转写，入队只会立刻失败；
      * status="empty" —— 与 created（已入队待调度）区分，进度条不会误亮；
      * source_path 是占位串 —— 导入音频时才写成真实的 source.<ext>。
    """

    st = vs(request)
    name = (body.name if body else "").strip()[:120] or "未命名录音"

    pid = new_id()
    pf = files_mod.ProjectFiles(st.settings.projects_dir, pid)
    pf.ensure()
    repo_projects.create_project(
        pid=pid,
        name=name,
        source_path=f"{pid}/pending",
        source_kind="empty",
        source_ext="",
        size_bytes=0,
    )
    repo_projects.set_status(pid, "empty")
    log.info("建空工程 project=%s name=%s", pid, name)
    # 必须重读：create_project 返回的行还是 status="created"，照它回话就等于
    # 告诉前端「已经入队了」，空工程于是亮起进度条（本次回归抓到的）。
    return ok({"project": _project_view(_proj(pid)), "task_id": None})


@router.post("/api/projects/{pid}/import-audio")
async def import_audio(
    request: Request,
    pid: str,
    file: UploadFile = File(...),
    storage_format: str = Form("wav"),
    mp3_bitrate_kbps: int | None = Form(None),
) -> dict[str, Any]:
    """给空工程补上音频 → 立刻进 8 阶段流水线（《06》R8-2/R8-4）。

    只允许空工程调用：已处理过的工程再塞音频会让逐字稿与音频时间轴错位，
    这种「静默的数据错乱」比报错更坏，所以直接拒绝。
    """

    st = vs(request)
    proj = _proj(pid)
    if proj.source_kind != "empty":
        raise InvalidRequest("只有空工程可以导入音频（已有录音的工程请另建一个）")

    ext = (Path(file.filename or "").suffix or "").lstrip(".").lower()
    if not ffmpeg.is_supported_ext(ext):
        raise AudioUnsupported(f"不支持的媒体格式：.{ext or file.filename or '未知'}")
    if storage_format not in {"wav", "mp3"}:
        raise InvalidRequest("storage_format 只能是 wav 或 mp3")
    rate = (
        mp3_bitrate_kbps
        if mp3_bitrate_kbps is not None
        else st.settings.mp3_bitrate_kbps
    )
    if rate not in MP3_BITRATES_KBPS:
        raise InvalidRequest("MP3 码率只能是 32、64、96 或 128 kbps")

    pf = files_mod.ProjectFiles(st.settings.projects_dir, pid)
    pf.ensure()
    upload_path = pf.dir / f"upload.{ext}"
    transcode_tmp = pf.dir / "transcode.tmp.mp3"
    final_ext = "mp3" if storage_format == "mp3" else ext
    try:
        written = await _write_upload_path(upload_path, file)
        if storage_format == "mp3":
            info = await ffmpeg.transcode_to_mp3(
                upload_path,
                transcode_tmp,
                bitrate_kbps=rate,
            )
            transcode_tmp.replace(pf.source_path("mp3"))
            written = info.size_bytes
            upload_path.unlink(missing_ok=True)
        else:
            upload_path.replace(pf.source_path(ext))

        repo_projects.update_project(
            pid,
            source_path=f"{pid}/source.{final_ext}",
            source_kind="audio",
            source_ext=final_ext,
            size_bytes=written,
        )
        repo_projects.set_status(pid, "created", error=None)
        tid = await st.orchestrator.enqueue(pid)
    except Exception:
        with contextlib.suppress(OSError):
            upload_path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            transcode_tmp.unlink(missing_ok=True)
        for partial in pf.dir.glob("source.*"):
            with contextlib.suppress(OSError):
                partial.unlink(missing_ok=True)
        with contextlib.suppress(Exception):
            repo_projects.update_project(
                pid, source_path=f"{pid}/pending", source_kind="empty",
                source_ext="", size_bytes=0,
            )
            repo_projects.set_status(pid, "empty", clear_error=True)
        raise
    log.info(
        "空工程导入音频 project=%s ext=%s size=%d task=%s",
        pid,
        final_ext,
        written,
        tid,
    )
    return ok({"project": _project_view(_proj(pid)), "task_id": tid})


# ---------------- 工程合并（T-212）----------------

@router.post("/api/projects/merge")
async def merge_projects(request: Request, body: MergeProjectsBody) -> dict[str, Any]:
    """按顺序合并多个工程为一个新工程（同步执行，成功即返回完整详情视图）。

    合并是纯本地操作（ffmpeg 拼接 + DB 搬运），零云端调用、零费用（H9）。
    失败即整体回滚，源工程不受影响 —— 详见 src/merge.py 模块注释。
    """

    st = vs(request)
    out = await merge.merge_projects(st.settings, body.project_ids)
    log.info(
        "工程合并 new=%s sources=%s 句数=%d",
        out["project_id"], ",".join(body.project_ids), out["utterance_count"],
    )
    return ok({
        "project": _project_view(_proj(out["project_id"]), with_stats=True),
        "merged_count": len(out["merged_from"]),
        "utterance_count": out["utterance_count"],
    })


# ---------------- 列表 / 详情 / 删除 ----------------

@router.get("/api/projects")
async def list_projects(
    request: Request,
    limit: int = 100,
    offset: int = 0,
    status: str | None = None,
    tag: str | None = None,
) -> dict[str, Any]:
    """工程清单。tag=<工程标签 id> 时只回贴了该标签的工程（S11 按标签定位工程）。

    标签随卡片一次带回（tags_map 批量查）：卡片上要显示标签，逐个补请求是
    最容易在工程变多时把列表拖慢的写法。
    """

    rows = repo_projects.list_projects(limit=limit, offset=offset, status=status, tag=tag)
    total = repo_projects.count_projects(status=status, tag=tag)
    tmap = repo_project_tags.tags_map([r.id for r in rows])
    items = []
    for r in rows:
        view = _project_view(r)
        view["tags"] = [_ptag_view(t) for t in tmap.get(r.id, [])]
        items.append(view)
    return ok({"items": items, "total": total, "limit": limit, "offset": offset})


@router.get("/api/projects/{pid}")
async def get_project(request: Request, pid: str) -> dict[str, Any]:
    view = _project_view(_proj(pid), with_stats=True)
    st = vs(request)
    pf = files_mod.ProjectFiles(st.settings.projects_dir, pid)
    view["disk"] = pf.disk_stats() if pf.exists() else None
    view["stages"] = pf.stage_timings() if pf.exists() else []   # T-142 耗时面板
    view["tags"] = [_ptag_view(t) for t in repo_project_tags.tags_of_project(pid)]
    return ok(view)


@router.patch("/api/projects/{pid}")
async def patch_project(request: Request, pid: str, body: dict[str, Any]) -> dict[str, Any]:
    """改名 + 术语表（#btn-rename / #btn-glossary 需要）。白名单字段，其余一律不写。"""

    _proj(pid)
    fields: dict[str, Any] = {}
    if "name" in body:
        name = str(body.get("name") or "").strip()
        if not name:
            raise InvalidRequest("工程名不能为空")
        fields["name"] = name[:120]
    # v0.16.0：术语表已升级为「全系统一套」。这里仍收 hotwords（老前端/脚本还在用），
    # 但写的是全局表，不再往 projects.hotwords_json 落 —— 否则又会出现「两处真相」，
    # 转写只读其中一处，界面改的那份等于白改。
    has_hotwords = "hotwords" in body
    if has_hotwords:
        repo_glossary.replace_all(_clean_hotwords(body.get("hotwords")))
    if "scene" in body:
        scene = str(body.get("scene") or "").strip()
        if scene not in ("", "meeting", "training", "daily"):
            raise InvalidRequest("scene 只能是 meeting / training / daily 或留空")
        fields["scene"] = scene
    # S11：工程标签「整组覆盖」语义 —— 前端提交的是最终选中集合，不是差量。
    # 单独走 set_project_tags（多对多表），不能混进 update_project 的字段更新里。
    has_tags = "tags" in body
    if not fields and not has_tags and not has_hotwords:
        raise InvalidRequest("没有可更新的字段（支持 name / hotwords / scene / tags）")
    if fields:
        repo_projects.update_project(pid, **fields)
    if has_tags:
        raw_tags = body.get("tags")
        if not isinstance(raw_tags, list) or any(not isinstance(x, str) for x in raw_tags):
            raise InvalidRequest("tags 必须是字符串数组（工程标签 id）")
        repo_project_tags.set_project_tags(pid, raw_tags)
        repo_audit.record(
            "project_tag_set", target=_proj(pid).name, project_id=pid,
            detail=f"标签设为 {len(set(raw_tags))} 个",
        )
    changed = sorted(set(fields) | ({"tags"} if has_tags else set()))
    if has_hotwords:
        changed = sorted(set(changed) | {"hotwords(全局术语表)"})
    log.info("工程更新 project=%s 字段=%s", pid, ",".join(changed))
    view = _project_view(_proj(pid), with_stats=True)
    # 带上 tags，与 GET /api/projects/{pid} 同形：调用方拿到这一次的返回就能直接重绘。
    view["tags"] = [_ptag_view(t) for t in repo_project_tags.tags_of_project(pid)]
    return ok(view)


MAX_HOTWORDS = 200


def _clean_hotwords(raw: Any) -> list[str]:
    """术语表写入前清洗。规则只此一处 —— 直接复用 /api/glossary 的同一把尺子
    （它内部又复用 src/voice/hotwords 的 _clean/_valid，与下发口径完全一致）。"""

    from src.api.routes_glossary import clean_terms

    return clean_terms(raw)


@router.delete("/api/projects/{pid}")
async def delete_project(request: Request, pid: str, hard: bool = True) -> dict[str, Any]:
    _proj(pid)
    st = vs(request)
    pf = files_mod.ProjectFiles(st.settings.projects_dir, pid)
    repo_projects.delete_project(pid, hard=hard)
    if hard:
        pf.destroy()
        st.bus.clear(pid)
    log.info("删除工程 project=%s hard=%s", pid, hard)
    return ok({"deleted": pid, "hard": hard})


@router.post("/api/projects/{pid}/open-folder")
async def open_project_folder(
    request: Request, pid: str, reveal: bool = False
) -> dict[str, Any]:
    """返回工程目录绝对路径（优化点5）；reveal=1 时在 Finder 中显示该目录。

    ⚠️ 只读操作 + 可选的本地 Finder 唤起（subprocess.Popen 不等待结果）；
    仅 macOS 支持 reveal（用户环境是 Mac；Linux/Windows 静默跳过，路径照常返回）。
    """

    _proj(pid)
    st = vs(request)
    pf = files_mod.ProjectFiles(st.settings.projects_dir, pid)
    if not pf.exists():
        raise ProjectNotFound(f"工程目录不存在：{pid}")
    path = str(pf.dir.resolve())
    revealed = False
    if reveal:
        import platform
        import subprocess

        if platform.system() == "Darwin":
            try:
                # open -R 是 macOS 唤起 Finder 并选中目标的官方方式；不等待结果
                subprocess.Popen(
                    ["open", "-R", path],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                revealed = True
            except OSError as exc:
                log.warning("唤起 Finder 失败 project=%s err=%s", pid, exc)
    log.info("打开工程目录 project=%s path=%s reveal=%s", pid, path, revealed)
    return ok({"path": path, "revealed": revealed})


# ---------------- .vsproj 导出 / 导入（T-055 / TC-065）----------------


# ---------------- S11 工程标签（T-232）----------------
# 与声纹标签同一套交互口径：同名（归一后）**返回已有标签**，不是报错。
# 三个写入口都留审计 —— 标签是「多个工程共用的分类」，谁改了会影响列表的筛选结果。


def _ptag_view(t: repo_project_tags.ProjectTagRow) -> dict[str, Any]:
    return {"id": t.id, "name": t.name, "color": t.color, "count": t.count}


def _norm_tag_color(value: str | None) -> str | None:
    """工程标签颜色规范化：空值 → None（调用方据此走自动配色）。

    与 routes_speakers._norm_color 同一口径：非法色**报错而不是静默换掉** ——
    颜色是用户在列表上认标签的东西，悄悄替换成别的色比报错更费解。
    """

    v = str(value or "").strip()
    if not v:
        return None
    out = norm_hex(v)
    if not out:
        raise InvalidRequest("颜色格式应为 #RRGGBB（收到：" + v + "）")
    return out


@router.get("/api/project-tags")
async def list_project_tags(request: Request) -> dict[str, Any]:
    rows = repo_project_tags.list_tags(with_counts=True)
    return ok({"items": [_ptag_view(t) for t in rows], "total": len(rows)})


@router.post("/api/project-tags")
async def create_project_tag(request: Request, body: ProjectTagBody) -> dict[str, Any]:
    nm = str(body.name or "").strip()
    if not nm:
        raise InvalidRequest("标签名不能为空")
    before = repo_project_tags.get_tag_by_name(nm)
    # 不传色 / 传空串 → 由数据层自动配色（挑「离库里已有色最远」的那个）
    t = repo_project_tags.create_tag(nm, color=_norm_tag_color(body.color) or "")
    if before is None:
        repo_audit.record("project_tag_create", target=t.name, detail="工程标签 " + t.name)
    return ok({"tag": _ptag_view(t), "existed": before is not None})


@router.patch("/api/project-tags/{tid}")
async def update_project_tag(request: Request, tid: str, body: ProjectTagBody) -> dict[str, Any]:
    t = repo_project_tags.get_tag(tid)
    if t is None:
        raise ProjectNotFound(f"标签不存在：{tid}")
    # 名字也是三态：没传 = 只改色（前端点色块就只发 color）；传了 = 改名。
    name: str | None = None
    if "name" in body.model_fields_set:
        name = str(body.name or "").strip()
        if not name:
            raise InvalidRequest("标签名不能为空")
    # 颜色三态：没传 = 不动（改名别把颜色抹掉）；传空串 = 重新自动配色；传色值 = 用它。
    color: str | None = None
    if "color" in body.model_fields_set:
        color = _norm_tag_color(body.color) or suggest_color(repo_project_tags.colors_in_use())
    try:
        updated = repo_project_tags.update_tag(tid, name=name, color=color)
    except ValueError as exc:      # 改名撞到别的标签 → 400 + 人话
        raise InvalidRequest(str(exc)) from None
    if name is not None:
        repo_audit.record("project_tag_rename", target=name, detail=f"原「{t.name}」→「{name}」")
    if color is not None:
        repo_audit.record("project_tag_recolor", target=t.name, detail=f"「{t.name}」配色 {color}")
    assert updated is not None
    return ok({"tag": _ptag_view(updated)})


@router.delete("/api/project-tags/{tid}")
async def delete_project_tag(request: Request, tid: str) -> dict[str, Any]:
    t = repo_project_tags.get_tag(tid)
    if t is None:
        raise ProjectNotFound(f"标签不存在：{tid}")
    n = repo_project_tags.delete_tag(tid)
    repo_audit.record("project_tag_delete", target=t.name, detail=f"解除 {n} 个工程的关联")
    return ok({"deleted": tid, "name": t.name, "unlinked": n})

def _utt_line(u: repo_utterances.UttRow) -> dict[str, Any]:
    return {
        "id": u.id, "seq": u.seq, "start_ms": u.start_ms, "end_ms": u.end_ms,
        "text": u.text, "words": u.words, "speaker_raw": u.speaker_raw,
        "speaker_id": u.speaker_id, "match_state": u.match_state,
        "confidence": u.confidence, "candidates": u.candidates,
        "seg_dur_ms": u.seg_dur_ms, "quality": u.quality,
        "enrollable": u.enrollable, "corrected": u.corrected,
        "embedding_b64": base64.b64encode(u.embedding).decode() if u.embedding else None,
    }


def _spk_line(s: repo_speakers.SpeakerRow) -> dict[str, Any]:
    return {
        "id": s.id, "name": s.name, "note": s.note, "color": s.color,
        "center_b64": base64.b64encode(repo_speakers.emb_to_blob(s.center)).decode(),
        "center_version": s.center_version, "total_dur_ms": s.total_dur_ms,
        "model_version": s.model_version,
        # S10 新增：属性与标签随包走。老包没有这些键 → 下面 _restore_speakers 走默认值。
        # 标签存**名字列表**而不是 id：id 是本库自增语义，换一台机器就指错了人。
        "gender": s.gender, "birthday": s.birthday, "hobbies": s.hobbies,
        "tags": [t.name for t in repo_speakers.tags_of_speaker(s.id)],
    }


def _audio_entry_name(audio: Any) -> str | None:
    """导出包里音频成员名：统一叫 audio.<ext>（导入时还原成 source.<ext>）。"""

    if audio is None or not Path(str(audio)).exists():
        return None
    return f"audio.{Path(str(audio)).suffix.lstrip('.').lower()}"


def _pick_audio_entry(names: set[str]) -> str | None:
    """从 zip 成员里挑音频：新版 audio.* 优先，兼容旧包的 audio_16k.wav。"""

    new = sorted(n for n in names if n.startswith("audio.") and not n.startswith("audio_16k"))
    if new:
        return new[0]
    return "audio_16k.wav" if "audio_16k.wav" in names else None


def _jsonl_lines(zf: zipfile.ZipFile, name: str) -> list[str]:
    """读一个 jsonl 成员并切成非空行；成员缺失返回空（老包可能没有）。"""

    if name not in zf.namelist():
        return []
    raw = _read_zip_member_limited(zf, name, MAX_IMPORT_UNCOMPRESSED_BYTES)
    return [ln for ln in raw.decode("utf-8").splitlines() if ln.strip()]


def _restore_gender(raw: Any) -> str:
    """导入时的性别兜底：不在白名单里的一律当「未填」。

    导入的是别人发来的包，里面可能有手改过的字段；为一个脏值让整包失败不划算，
    但也不能把脏值写进库 —— 画像 prompt 会读它，脏值会污染分析结论。"""

    v = str(raw or "").strip().lower()
    return v if v in ("male", "female", "other") else ""


def _restore_speakers(
    zf: zipfile.ZipFile,
    pid: str,
    model_version: str,
    created: list[str],
) -> dict[str, str]:
    """还原声纹，返回「包内 id → 本库 id」映射。

    TC-065：同名档案按 name 复用现有 id（不覆盖、不重复建档），只有库里没有的名字
    才新建 —— 导入同事的会议包不该把你的声纹库改名或换人。新建的 id 记进 created，
    失败时有人负责清理（见 _rollback_import）。
    """

    name_to_id: dict[str, str] = {}
    for lineno, line in enumerate(_jsonl_lines(zf, "speakers.jsonl"), 1):
        try:
            s = json.loads(line)
        except json.JSONDecodeError as exc:
            raise AudioUnsupported(
                f"speakers.jsonl 第 {lineno} 行不是合法 JSON（{exc.msg}）"
            ) from None
        nm = str(s["name"])
        existing = repo_speakers.get_speaker_by_name(nm)
        if existing is not None:
            if existing.model_version != str(s.get("model_version") or model_version):
                raise AudioUnsupported(
                    f"声纹档案「{nm}」的模型版本与当前库不一致，"
                    "请改名后导入或先重算声纹库"
                )
            name_to_id[str(s["id"])] = existing.id
            continue
        center = repo_speakers.blob_to_emb(base64.b64decode(s["center_b64"]))
        if center is None:
            continue
        sid = new_id()
        repo_speakers.create_speaker(
            # color 兜底走自动配色：写死 #3B82F6 会让多个包的默认档全撞成一个颜色。
            sid=sid, name=nm, center=center,
            color=str(s.get("color") or "") or suggest_color(repo_speakers.colors_in_use()),
            model_version=str(s.get("model_version") or model_version),
            note=str(s.get("note") or ""), total_dur_ms=int(s.get("total_dur_ms") or 0),
            first_seen_project=pid, last_seen_project=pid,
            # 老包缺这三个键 → 空串，等于「未填」，不阻断导入（与 _do_new 同口径）。
            gender=_restore_gender(s.get("gender")), birthday=str(s.get("birthday") or ""),
            hobbies=str(s.get("hobbies") or ""),
        )
        created.append(sid)
        # 先收齐再整组写：set_speaker_tags 是「整组覆盖」语义，逐个调用会把前面的覆盖掉。
        tag_ids: list[str] = []
        for tname in s.get("tags") or []:
            try:
                tag = repo_speakers.create_tag(str(tname))
            except ValueError:
                continue  # 空名标签：跳过，不因为一个坏标签让整包导入失败
            tag_ids.append(tag.id)
        if tag_ids:
            repo_speakers.set_speaker_tags(sid, tag_ids)
        name_to_id[str(s["id"])] = sid
    return name_to_id


def _restore_utterances(
    zf: zipfile.ZipFile, pid: str, name_to_id: dict[str, str],
) -> list[repo_utterances.UttRow]:
    """还原逐字稿行；包内 speaker_id 映射成本库 id，映不到就置空（宁可待确认也别错认）。"""

    rows: list[repo_utterances.UttRow] = []
    for lineno, line in enumerate(_jsonl_lines(zf, "utterances.jsonl"), 1):
        try:
            u = json.loads(line)
        except json.JSONDecodeError as exc:
            raise AudioUnsupported(
                f"utterances.jsonl 第 {lineno} 行不是合法 JSON（{exc.msg}）"
            ) from None
        emb = base64.b64decode(u["embedding_b64"]) if u.get("embedding_b64") else None
        sid = u.get("speaker_id")
        rows.append(repo_utterances.UttRow(
            id=new_id(), project_id=pid, seq=int(u["seq"]),
            start_ms=int(u["start_ms"]), end_ms=int(u["end_ms"]), text=str(u.get("text") or ""),
            words=list(u.get("words") or []), speaker_raw=int(u["speaker_raw"]),
            speaker_id=name_to_id.get(str(sid)) if sid else None,
            match_state=str(u.get("match_state") or "new"), confidence=u.get("confidence"),
            candidates=list(u.get("candidates") or []), seg_path=None,
            seg_dur_ms=u.get("seg_dur_ms"), quality=u.get("quality"),
            enrollable=bool(u.get("enrollable")), corrected=bool(u.get("corrected")),
            embedding=emb,
        ))
    return rows


def _rollback_import(pid: str, pf: files_mod.ProjectFiles, created_speakers: list[str]) -> None:
    """导入中途失败的回滚：删目录 + 删刚建的声纹 + 删工程行（顺序无关，各自幂等）。"""

    with contextlib.suppress(Exception):
        pf.destroy()
    for sid in created_speakers:
        with contextlib.suppress(Exception):
            repo_speakers.delete_speaker(sid)
    with contextlib.suppress(Exception):
        repo_projects.delete_project(pid, hard=True)
    log.warning("导入失败已回滚 project=%s 清理声纹=%d", pid, len(created_speakers))


def _export_zip(pid: str, pf: files_mod.ProjectFiles) -> Path:
    """打包自包含 zip：manifest + meta + transcript + audio + asr_raw + 两张 jsonl。"""

    proj = _proj(pid)
    utts = repo_utterances.all_by_project(pid)
    spk_ids = sorted({u.speaker_id for u in utts if u.speaker_id})
    out = pf.export_path
    audio = pf.play_audio()
    audio_entry = _audio_entry_name(audio)
    names = ([audio_entry] if audio_entry else []) + [
        "meta.json", "transcript.json", "asr_raw.json",
        "utterances.jsonl", "speakers.jsonl",
    ]

    manifest = {
        "schema_version": 1,
        "kind": "voicescribe-project",
        "project_id": pid,
        "name": proj.name,
        "utterance_count": len(utts),
        "speaker_count": len(spk_ids),
        # S11：工程标签随包走。同样存**名字**不存 id（id 是本库语义，换机器就指错了）；
        # 老包没有这个键 → 导入端按空列表处理，不阻断。
        "tags": [t.name for t in repo_project_tags.tags_of_project(pid)],
        # v0.16.0：术语表是全系统一套（repo_glossary）。导出时把**当前这一份**随包带走，
        # 换台机器导入后热词不丢（导入端做的是「补进去」而不是「覆盖」，见 add_terms）。
        # 老包没有这个键 → 导入端按空列表处理，不阻断。
        "glossary": repo_glossary.list_terms(),
        "files": names,
    }

    meta = pf.read_json(pf.meta) or {"project": _project_view(proj, with_stats=True)}
    transcript = pf.read_json(pf.transcript)

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        z.writestr("meta.json", json.dumps(meta, ensure_ascii=False))
        if transcript is not None:
            z.writestr("transcript.json", json.dumps(transcript, ensure_ascii=False))
        if audio_entry and audio is not None:
            z.write(audio, audio_entry)
        if pf.asr_raw.exists():
            z.write(pf.asr_raw, "asr_raw.json")
        z.writestr(
            "utterances.jsonl",
            "\n".join(json.dumps(_utt_line(u), ensure_ascii=False) for u in utts),
        )
        speakers = [repo_speakers.get_speaker(sid) for sid in spk_ids]
        z.writestr(
            "speakers.jsonl",
            "\n".join(
                json.dumps(_spk_line(s), ensure_ascii=False) for s in speakers if s is not None
            ),
        )
    return out


@router.post("/api/projects/{pid}/export")
async def export_project(request: Request, pid: str) -> Any:
    st = vs(request)
    pf = files_mod.ProjectFiles(st.settings.projects_dir, pid)
    if not pf.exists():
        raise ProjectNotFound(f"工程目录不存在：{pid}")
    out = _export_zip(pid, pf)
    proj = repo_projects.get_project(pid)
    base = (proj.name if proj else pid)
    safe = "".join(c for c in base if c not in _SAFE_NAME_CHARS)[:60] or pid
    filename = f"{safe}.vsproj"
    log.info("导出工程 project=%s → %s (%.1fKB)", pid, filename, out.stat().st_size / 1024)
    # 导出包落在 data/tmp（不在工程目录内），发送完即删：否则每导出一次工程就翻倍。
    return FileResponse(
        str(out),
        filename=filename,
        media_type="application/zip",
        background=BackgroundTask(_unlink_quietly, out),
    )


def _unlink_quietly(path: Path) -> None:
    """发送完成后清掉临时导出包；失败只记日志，不影响已经发出的响应。"""

    try:
        path.unlink(missing_ok=True)
    except OSError as exc:  # 极端情况（权限/占用）不该让用户看到 500
        log.warning("临时导出包清理失败 path=%s err=%s", path, exc)


@router.post("/api/projects/import")
async def import_project(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    """导入 .vsproj：新工程 id，逐字稿/标注全量还原；speakers 按 name 匹配现有库，
    未命中则作为新人员建档（TC-065：同名档案按 name 匹配不覆盖）。
    """

    st = vs(request)
    raw = await _read_upload_bytes(file, MAX_UPLOAD_BYTES)
    if not raw:
        raise AudioUnsupported("导入文件为空")
    try:
        zf = _open_import_zip(raw)
        names = set(zf.namelist())
        manifest = json.loads(
            _read_zip_member_limited(zf, "manifest.json", MAX_IMPORT_UNCOMPRESSED_BYTES)
        )
        if manifest.get("kind") != "voicescribe-project":
            raise ValueError("不是 VoiceScribe 工程包")
    except (KeyError, ValueError, json.JSONDecodeError) as exc:
        raise AudioUnsupported(f"无法解析 .vsproj：{exc}") from None

    pid = new_id()
    pf = files_mod.ProjectFiles(st.settings.projects_dir, pid)
    pf.ensure()
    # 导入是「多步写」：目录 + 新声纹档案 + 工程行 + 逐字稿。中途任何一步失败都要
    # 整体回滚 —— 半成品比报错更坏（工程列表里多一个没逐字稿的空壳，用户无从判断）。
    created_speakers: list[str] = []
    try:
        audio_entry = _pick_audio_entry(names)
        restored: Path | None = None
        if audio_entry:
            # 一律还原成 source.<ext>：mp3/wav/m4a 会被 ingest 判定为「原件直用」
            restored = pf.source_path(audio_entry.rsplit(".", 1)[-1])
            _copy_zip_member_limited(
                zf, audio_entry, restored, MAX_IMPORT_UNCOMPRESSED_BYTES
            )
        if "asr_raw.json" in names:
            pf.asr_raw.write_bytes(
                _read_zip_member_limited(zf, "asr_raw.json", MAX_IMPORT_UNCOMPRESSED_BYTES)
            )
        if "transcript.json" in names:
            pf.write_json(
                pf.transcript,
                json.loads(
                    _read_zip_member_limited(
                        zf, "transcript.json", MAX_IMPORT_UNCOMPRESSED_BYTES
                    )
                ),
            )
        if "meta.json" in names:
            pf.write_json(
                pf.meta,
                json.loads(
                    _read_zip_member_limited(zf, "meta.json", MAX_IMPORT_UNCOMPRESSED_BYTES)
                ),
            )

        name_to_id = _restore_speakers(zf, pid, st.settings.model_version, created_speakers)

        proj_name = str(manifest.get("name") or pid)
        # source_path/source_ext 记录「真正的那个音频」：S0 起导入也还原成 source.<ext>，
        # 再写 imported.vsproj 会让 UI 显示一个不存在的扩展名。
        if restored is not None:
            src_path, src_ext = f"{pid}/{restored.name}", restored.suffix.lstrip(".").lower()
        else:
            src_path, src_ext = f"{pid}/imported.vsproj", "vsproj"
        repo_projects.create_project(
            pid=pid, name=proj_name, source_path=src_path,
            source_kind="audio", source_ext=src_ext,
        )
        new_rows = _restore_utterances(zf, pid, name_to_id)
        repo_utterances.bulk_upsert(new_rows)
        # S11：工程标签按名字还原（老包无该键 → 空列表）。零成本、不阻断导入：
        # 导入者看到工程时能一眼认出「这是哪个客户的会」。
        restored_tag_ids: list[str] = []
        for tname in manifest.get("tags") or []:
            try:
                restored_tag_ids.append(repo_project_tags.create_tag(str(tname)).id)
            except ValueError:
                continue  # 空名标签：跳过，不因为一个坏标签让整包导入失败
        if restored_tag_ids:
            repo_project_tags.set_project_tags(pid, restored_tag_ids)
        # v0.16.0：术语表随包带过来时**合并进全局表**（add_terms 只补不删、不覆盖：
        # 导入别人的工程不该把本机已有的术语抹掉）。缺这个键的老包直接跳过。
        pkg_terms = manifest.get("glossary")
        if isinstance(pkg_terms, list) and pkg_terms:
            repo_glossary.add_terms([str(t) for t in pkg_terms])
        play_path = pf.play_audio()
        if play_path is not None and play_path.exists():
            info = await ffmpeg.probe(play_path)
            repo_projects.update_project(
                pid, duration_ms=info.duration_ms,
                sample_rate=info.sample_rate, channels=info.channels,
            )
        counts = repo_utterances.match_state_counts(pid)
        pending = counts.get("candidate", 0) + counts.get("new", 0)
        repo_projects.set_status(
            pid, "completed_need_review" if pending else "completed_named"
        )
    except Exception:
        _rollback_import(pid, pf, created_speakers)
        raise
    log.info("导入工程 project=%s 句数=%d 声纹=%d", pid, len(new_rows), len(name_to_id))
    return ok({
        "project": _project_view(_proj(pid), with_stats=True),
        "imported_speakers": len(name_to_id),
    })
