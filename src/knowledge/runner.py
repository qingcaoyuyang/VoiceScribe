"""把稳定会议逐字稿同步到 Viking 知识库。

设计边界：
  * 一会议一 Markdown 文档，先上传 TOS 临时对象，再让 Viking 从预签名 URL 拉取；
  * 每句都带 `[U:<utterance_id>]` 与时间戳，语义命中后可回链本地原录音；
  * 新版本处理成功后才切换活动文档，失败不破坏旧索引；
  * 只同步 completed_named / finalized，禁止在后台上传处理中或待确认会议。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from datetime import datetime
from typing import Any

from src.cloud import viking_client
from src.cloud.tos_client import TosClient
from src.constants import (
    STAGE_KNOWLEDGE_INDEX,
    ProjectStatus,
)
from src.logging_setup import get_logger
from src.pipeline.errors import (
    KnowledgeNotConfigured,
    KnowledgeUnavailable,
)
from src.pipeline.orchestrator import TaskContext
from src.storage import (
    repo_chapters,
    repo_knowledge_config,
    repo_knowledge_index,
    repo_projects,
    repo_speakers,
    repo_utterances,
)
from src.util.crypto import CryptoError, get_box

log = get_logger(__name__)

STABLE_STATUSES = {
    ProjectStatus.COMPLETED_NAMED.value,
    ProjectStatus.FINALIZED.value,
}
DOC_POLL_INTERVAL_SEC = 2.0
DOC_POLL_MAX_SEC = 600.0
MAX_MARKDOWN_CHARS = 4_000_000


def _clock(ms: int) -> str:
    total = max(0, int(ms)) // 1000
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _speaker_names() -> dict[str, str]:
    return {
        speaker.id: speaker.name
        for speaker in repo_speakers.list_speakers(include_archived=True)
    }


def _project_date(project: Any) -> str:
    try:
        return datetime.fromtimestamp(int(project.created_at)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return ""


def _content_hash_for(
    project: Any,
    rows: list[repo_utterances.UttRow],
    chapters: list[repo_chapters.ChapterRow],
) -> str:
    canonical = {
        "project": {"id": project.id, "name": project.name, "status": project.status},
        "chapters": [
            {
                "idx": chapter.idx,
                "title": chapter.title,
                "summary": chapter.summary,
                "points": chapter.points,
                "start_seq": chapter.start_seq,
                "end_seq": chapter.end_seq,
            }
            for chapter in chapters
        ],
        "utterances": [
            {
                "id": row.id,
                "seq": row.seq,
                "start_ms": row.start_ms,
                "end_ms": row.end_ms,
                "speaker_id": row.speaker_id,
                "speaker_raw": row.speaker_raw,
                "text": row.text,
            }
            for row in rows
        ],
    }
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def build_markdown(project_id: str) -> tuple[str, str]:
    """返回 (Markdown, content_hash)。正文不包含音频，只包含逐字稿派生内容。"""

    project = repo_projects.get_project(project_id)
    if project is None:
        raise KnowledgeUnavailable(f"工程不存在：{project_id}")
    if project.status not in STABLE_STATUSES:
        raise KnowledgeUnavailable(
            "只有已完成说话人确认或已定稿的会议才能同步到语义索引；"
            "请先处理待确认项，避免把未定稿内容写入知识库"
        )
    rows = repo_utterances.all_by_project(project_id)
    if not rows:
        raise KnowledgeUnavailable("该工程还没有逐字稿，不能同步到语义索引")
    speakers = _speaker_names()
    chapters = repo_chapters.list_chapters(project_id)
    chapter_by_seq: dict[int, repo_chapters.ChapterRow] = {}
    for chapter_row in chapters:
        for seq in range(chapter_row.start_seq, chapter_row.end_seq + 1):
            chapter_by_seq[seq] = chapter_row

    lines = [
        f"# {project.name}",
        "",
        f"- VoiceScribe 工程 ID：{project.id}",
        f"- 会议创建时间：{_project_date(project)}",
        f"- 状态：{'已定稿' if project.status == ProjectStatus.FINALIZED.value else '已完成说话人确认'}",
        "- 使用说明：每个 `[U:<id>]` 标记对应 VoiceScribe 本地逐字稿原句，可用于回链；不要改写或删除该标记。",
        "",
    ]
    emitted_chapters: set[str] = set()
    for row in rows:
        chapter = chapter_by_seq.get(row.seq)
        if chapter is not None and chapter.id not in emitted_chapters:
            emitted_chapters.add(chapter.id)
            lines.extend([
                f"## {chapter.idx + 1:02d} · {chapter.title}",
                "",
                f"时间：{_clock(chapter.start_ms)}–{_clock(chapter.end_ms)}",
                "",
            ])
            if chapter.summary:
                lines.extend([chapter.summary, ""])
            if chapter.points:
                lines.extend(f"- {point}" for point in chapter.points)
                lines.append("")
        speaker = speakers.get(str(row.speaker_id or ""))
        if not speaker:
            speaker = f"说话人{int(row.speaker_raw or 1)}"
        text = " ".join(str(row.text).split())
        lines.append(
            f"[U:{row.id}][{_clock(row.start_ms)}-{_clock(row.end_ms)}][{speaker}] {text}"
        )
    # 防止未来超大工程的内存/上游限制问题；当前转写上限是 5 小时，正常远低于此值。
    body = "\n".join(lines).strip() + "\n"
    if len(body) > MAX_MARKDOWN_CHARS:
        raise KnowledgeUnavailable(
            f"该会议索引文本 {len(body):,} 字，超过单文档安全上限 "
            f"{MAX_MARKDOWN_CHARS:,} 字。请先拆分会议或联系维护者扩展分卷索引"
        )
    # 只取当前逐字稿与章节作为语义指纹，避免时间戳类字段导致无意义重传。
    return body, _content_hash_for(project, rows, chapters)


def fingerprint(project_id: str) -> str:
    """状态页用轻量指纹；只读逐字稿与章节，不生成大段 Markdown。"""

    project = repo_projects.get_project(project_id)
    if project is None:
        return ""
    return _content_hash_for(
        project,
        repo_utterances.all_by_project(project_id),
        repo_chapters.list_chapters(project_id),
    )


def doc_id_for(collection_name: str, project_id: str, generation: int, content_hash: str) -> str:
    collection_key = hashlib.sha256(collection_name.encode()).hexdigest()[:10]
    project_key = hashlib.sha256(project_id.encode()).hexdigest()[:16]
    content_key = content_hash[:8]
    return f"vs_{collection_key}_{project_key}_g{generation}_{content_key}"


def stable_projects(*, status: str = "all", limit: int = 500) -> list[repo_projects.ProjectRow]:
    allowed = STABLE_STATUSES
    rows = repo_projects.list_projects(limit=max(1, min(limit, 1000)))
    return [project for project in rows if project.status in allowed]


def prepare_sync(
    project_id: str,
    *,
    collection_name: str,
    force: bool = False,
) -> dict[str, Any]:
    """本地准备一次索引版本；真正的云端上传由后台任务执行。"""

    markdown, content_hash = build_markdown(project_id)
    state = repo_knowledge_index.get_state(project_id)
    if (
        not force
        and state is not None
        and state.collection_name == collection_name
        and state.status == "indexed"
        and state.content_hash == content_hash
        and state.active_doc_id
    ):
        return {
            "project_id": project_id,
            "skipped": True,
            "reason": "already_indexed",
            "chars": len(markdown),
            "content_hash": content_hash,
            "generation": state.generation,
            "doc_id": state.active_doc_id,
        }
    generation = repo_knowledge_index.next_generation(project_id, collection_name)
    doc_id = doc_id_for(collection_name, project_id, generation, content_hash)
    row = repo_knowledge_index.begin_attempt(
        project_id=project_id,
        collection_name=collection_name,
        content_hash=content_hash,
        doc_id=doc_id,
        generation=generation,
    )
    return {
        "project_id": project_id,
        "skipped": False,
        "chars": len(markdown),
        "content_hash": content_hash,
        "generation": generation,
        "doc_id": row.doc_id,
    }


def _config(settings: Any) -> tuple[repo_knowledge_config.KnowledgeConfigRow, str]:
    row = repo_knowledge_config.get_config()
    if row is None or not row.api_key_enc or not row.collection_name:
        raise KnowledgeNotConfigured(
            "请先在设置中配置 Viking 知识库 API Key 与知识库名称，再同步逐字稿"
        )
    try:
        api_key = get_box(settings.data_dir).decrypt(row.api_key_enc)
    except CryptoError as exc:
        raise KnowledgeNotConfigured(
            "Viking API Key 无法解密，请重新保存知识库连接"
        ) from exc
    return row, api_key


def _tos_key(collection_name: str, project_id: str, doc_id: str) -> str:
    collection_key = hashlib.sha256(collection_name.encode()).hexdigest()[:12]
    project_key = hashlib.sha256(project_id.encode()).hexdigest()[:16]
    return f"knowledge/{collection_key}/{project_key}/{doc_id}.md"


def _extract_utterance_ids(content: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"\[U:([A-Za-z0-9_-]+)\]", content)))


async def run(ctx: TaskContext) -> dict[str, Any]:
    project = repo_projects.get_project(ctx.project_id)
    if project is None:
        raise KnowledgeUnavailable(f"工程不存在：{ctx.project_id}")
    if project.status not in STABLE_STATUSES:
        raise KnowledgeUnavailable(
            "工程尚未完成说话人确认或定稿，不能同步到云端语义索引"
        )
    cfg, api_key = _config(ctx.settings)
    docs = repo_knowledge_index.list_docs(ctx.project_id, limit=10)
    active_attempt = next(
        (doc for doc in docs if doc.status in {"queued", "uploading", "processing"}),
        None,
    )
    if active_attempt is None:
        raise KnowledgeUnavailable(
            "没有找到待执行的索引版本，请回到图谱检索页重新发起同步"
        )
    doc = active_attempt
    if doc.collection_name != cfg.collection_name:
        raise KnowledgeNotConfigured("知识库配置已变更，请重新发起本次索引")
    old = repo_knowledge_index.get_state(ctx.project_id)
    old_doc_id = old.active_doc_id if old is not None and old.status == "indexed" else ""

    markdown, content_hash = build_markdown(ctx.project_id)
    if content_hash != doc.content_hash:
        repo_knowledge_index.mark_failed(
            ctx.project_id, doc.doc_id,
            "逐字稿在索引排队后发生变化，请重新同步以生成与当前内容一致的版本",
        )
        raise KnowledgeUnavailable(
            "逐字稿在同步排队后发生变化，本次已停止；请重新发起同步"
        )
    ctx.report(STAGE_KNOWLEDGE_INDEX, 0.03, {
        "phase": "prepare",
        "sentences": len(repo_utterances.all_by_project(ctx.project_id)),
        "chars": len(markdown),
        "doc_id": doc.doc_id,
    })

    tos_key = _tos_key(cfg.collection_name, ctx.project_id, doc.doc_id)
    repo_knowledge_index.update_doc(
        doc.doc_id, status="uploading", tos_key=tos_key, progress=0.05
    )
    repo_knowledge_index.update_state(
        ctx.project_id, status="processing", progress=0.05, error=""
    )
    local = ctx.files.knowledge_markdown(doc.doc_id)
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(markdown, encoding="utf-8")
    tos = TosClient(ctx.settings)
    await tos.upload(local, tos_key)
    local.unlink(missing_ok=True)
    ctx.report(STAGE_KNOWLEDGE_INDEX, 0.12, {
        "phase": "uploaded", "doc_id": doc.doc_id, "chars": len(markdown),
    })
    url = await tos.presign_async(tos_key, ttl_sec=max(600, int(ctx.settings.presign_ttl_sec)))
    await viking_client.add_document(
        api_key=api_key,
        collection_name=cfg.collection_name,
        doc_id=doc.doc_id,
        doc_name=project.name,
        url=url,
        endpoint=cfg.endpoint,
        project=cfg.project,
    )
    repo_knowledge_index.update_doc(doc.doc_id, status="processing", progress=0.18)
    repo_knowledge_index.update_state(
        ctx.project_id, status="processing", progress=0.18, error=""
    )
    ctx.report(STAGE_KNOWLEDGE_INDEX, 0.18, {
        "phase": "submitted",
        "doc_id": doc.doc_id,
        "cloud_status": "submitted",
    })

    started = time.monotonic()
    interval = max(0.0, float(DOC_POLL_INTERVAL_SEC))
    while True:
        status = await viking_client.get_document_info(
            api_key=api_key,
            collection_name=cfg.collection_name,
            doc_id=doc.doc_id,
            endpoint=cfg.endpoint,
            project=cfg.project,
        )
        elapsed = time.monotonic() - started
        if status.succeeded:
            progress = 0.94
            break
        if status.failed:
            message = status.status_text or "Viking 文档处理失败"
            repo_knowledge_index.update_doc(
                doc.doc_id,
                status="failed",
                cloud_status=status.process_status,
                error=message[:1000],
            )
            repo_knowledge_index.update_state(
                ctx.project_id, status="failed", error=message[:1000],
            )
            await _cleanup_tos(tos, doc.doc_id, tos_key)
            raise KnowledgeUnavailable(
                f"Viking 文档处理失败：{message}。旧索引版本仍保留，可修正后重新同步"
            )
        # 云端只暴露排队/处理中，不暴露真实百分比；这里显示的百分比是任务阶段估计，
        # 前端 detail 会同时展示 cloud_status，绝不伪装成上游真实处理比例。
        progress = min(0.9, 0.2 + 0.7 * min(1.0, elapsed / max(1.0, DOC_POLL_MAX_SEC)))
        repo_knowledge_index.update_doc(
            doc.doc_id,
            status="processing",
            cloud_status=status.process_status,
            progress=progress,
        )
        repo_knowledge_index.update_state(
            ctx.project_id, status="processing", progress=progress,
        )
        ctx.report(STAGE_KNOWLEDGE_INDEX, progress, {
            "phase": "cloud_processing",
            "doc_id": doc.doc_id,
            "cloud_status": status.process_status,
        })
        if elapsed >= DOC_POLL_MAX_SEC:
            message = (
                f"Viking 文档处理超过 {int(DOC_POLL_MAX_SEC)} 秒仍未完成；"
                "旧索引仍可用，请稍后重新同步"
            )
            repo_knowledge_index.mark_failed(ctx.project_id, doc.doc_id, message)
            await _cleanup_tos(tos, doc.doc_id, tos_key)
            raise KnowledgeUnavailable(message)
        await asyncio.sleep(interval)

    repo_knowledge_index.activate(
        project_id=ctx.project_id,
        collection_name=cfg.collection_name,
        doc_id=doc.doc_id,
        generation=doc.generation,
        content_hash=content_hash,
    )
    repo_knowledge_index.update_doc(
        doc.doc_id, status="active", progress=1.0, cloud_status=0, error=""
    )
    ctx.report(STAGE_KNOWLEDGE_INDEX, 0.96, {
        "phase": "activated",
        "doc_id": doc.doc_id,
        "old_doc_id": old_doc_id,
    })
    await _cleanup_tos(tos, doc.doc_id, tos_key)
    if old_doc_id and old_doc_id != doc.doc_id:
        try:
            await viking_client.delete_document(
                api_key=api_key,
                collection_name=cfg.collection_name,
                doc_id=old_doc_id,
                endpoint=cfg.endpoint,
                project=cfg.project,
            )
            repo_knowledge_index.mark_superseded(old_doc_id)
        except viking_client.VikingError as exc:
            log.warning(
                "旧知识索引文档删除失败 doc=%s code=%s request_id=%s",
                old_doc_id, exc.code, exc.request_id,
            )
            repo_knowledge_index.update_doc(
                old_doc_id, cleanup_status="cloud_delete_failed"
            )
    return {
        "project_id": ctx.project_id,
        "collection_name": cfg.collection_name,
        "doc_id": doc.doc_id,
        "generation": doc.generation,
        "chars": len(markdown),
        "sentences": len(repo_utterances.all_by_project(ctx.project_id)),
        "process_status": status.process_status,
        "request_id": status.request_id,
    }


async def _cleanup_tos(tos: TosClient, doc_id: str, key: str) -> None:
    try:
        await tos.delete(key)
        repo_knowledge_index.update_doc(
            doc_id, cleanup_status="deleted", tos_key=""
        )
    except Exception as exc:
        log.warning("知识索引 TOS 临时对象清理失败 doc=%s：%s", doc_id, exc)
        repo_knowledge_index.update_doc(doc_id, cleanup_status="failed")


async def delete_cloud_index(project_id: str) -> dict[str, Any]:
    from src.state import current

    app_state = current()
    if app_state is None:
        raise KnowledgeNotConfigured("应用尚未启动，无法删除云端索引")
    cfg, api_key = _config(app_state.settings)
    index_state = repo_knowledge_index.get_state(project_id)
    if index_state is None or not index_state.active_doc_id:
        repo_knowledge_index.clear_project(project_id)
        return {"deleted": False, "reason": "not_indexed"}
    doc_id = index_state.active_doc_id
    await viking_client.delete_document(
        api_key=api_key,
        collection_name=cfg.collection_name,
        doc_id=doc_id,
        endpoint=cfg.endpoint,
        project=cfg.project,
    )
    repo_knowledge_index.update_doc(doc_id, status="deleted")
    repo_knowledge_index.update_state(
        project_id,
        active_doc_id="",
        content_hash="",
        status="not_indexed",
        progress=0.0,
        error="",
        last_synced_at=None,
    )
    return {"deleted": True, "doc_id": doc_id}
