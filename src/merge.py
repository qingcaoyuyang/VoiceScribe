"""工程合并（T-212）：把 N 个已完成转写的工程按顺序拼成一个新工程。

用户原话：「合并语音、逐字稿，携带之前已经识别和确定的句子。合并后就变成一个工程，
一条整体的语音，以及按顺序的逐字稿。会议纪要可以重新生成。合并的工程名称默认使用
最上面一条的工程名称。」

设计取舍（每条都有理由）：
  * **新工程，不动源工程** —— 合并是可重做的（不满意删掉重来），源数据必须原封不动；
  * 音频用 ffmpeg concat 解码重拼成一条 16k/mono wav —— 源容器可能是 mp3/m4a/wav 混合，
    直接字节拼接会产出坏文件；统一解码最稳妥，且时间轴 = 各源首尾相接，与偏移计算一致；
  * 时间偏移以**每个源工程第一句的 start_ms 为零点**，段长取「最后一句 end_ms − 零点」：
    转写前的静音不搬进新时间轴（波形上那段本来也没有句子）；
  * speaker_raw 按工程重排（每工程内部保持相对分组），跨工程不复用编号 ——
    两个工程里的「说话人1」几乎必然不是同一个人，编号撞上会把卡片与改派全搅混；
  * 声纹样本**拷贝但立刻标记 revoked**：新工程里的句子指向同一个人（认名结论保留），
    但中心向量绝不因合并而漂移（同一批声音重复入库会把中心反复推偏，见 add_sample 的
    幂等注释）。想真正补样本，走 ✎ 弹窗的重新入库路径；
  * 纪要不搬 —— 用户明确「会议纪要可以重新生成」，新工程从空纪要开始；
  * peaks.json 不预生成 —— 首次打开波形时 GET /peaks 自动计算落盘。

H9：本模块零云端调用、零费用；H10：DB 只经 repo_*。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.constants import MAX_AUDIO_MS, PLAY_EXTS, SCHEMA_VERSION
from src.logging_setup import get_logger
from src.pipeline.errors import AudioUnsupported, InvalidRequest, ProjectNotFound
from src.storage import db, repo_audit, repo_projects, repo_speakers, repo_utterances
from src.storage import files as files_mod
from src.util import ffmpeg
from src.util.ids import new_id, now_sec

if TYPE_CHECKING:
    from src.config import Settings

log = get_logger(__name__)

MAX_MERGE_PROJECTS = 20   # 一次合并的工程数上限：ffmpeg 输入口与 UI 都该有个闸


@dataclass
class MergeSource:
    """一个源工程的合并输入（校验阶段一次性收齐）。"""

    row: repo_projects.ProjectRow
    audio: Any            # Path：真正参与拼接的音频文件（play_audio 判定结果）
    utts: list[repo_utterances.UttRow]


def _validate(project_ids: list[str], projects_dir: Any) -> list[MergeSource]:
    """入参与每个源工程的硬校验。任何一条不过就整体失败（一个都不合）。"""

    if len(project_ids) < 2:
        raise InvalidRequest("至少选择 2 个工程才能合并")
    if len(project_ids) > MAX_MERGE_PROJECTS:
        raise InvalidRequest(f"一次最多合并 {MAX_MERGE_PROJECTS} 个工程")
    if len(set(project_ids)) != len(project_ids):
        raise InvalidRequest("同一个工程不能重复出现在合并清单里")

    out: list[MergeSource] = []
    total_ms = 0
    for pid in project_ids:
        row = repo_projects.get_project(pid)
        if row is None:
            raise ProjectNotFound(f"工程不存在：{pid}")
        if row.source_kind == "empty":
            raise InvalidRequest(f"「{row.name}」还没有音频，不能参与合并")
        if row.status in ("processing", "created"):
            raise InvalidRequest(f"「{row.name}」还在处理中，等它跑完再合并")
        pf = files_mod.ProjectFiles(projects_dir, pid)
        audio = pf.play_audio()
        if audio is None or not audio.exists():
            raise AudioUnsupported(f"「{row.name}」的音频文件缺失，无法合并")
        if audio.suffix.lstrip(".").lower() not in PLAY_EXTS:
            raise AudioUnsupported(
                f"「{row.name}」的音频容器（{audio.suffix}）暂不支持合并，"
                "请先在工程里重新导入 mp3/wav/m4a"
            )
        utts = repo_utterances.all_by_project(pid)
        if not utts:
            raise InvalidRequest(f"「{row.name}」没有逐字稿，无法合并")
        total_ms += max(u.end_ms for u in utts) - min(u.start_ms for u in utts)
        out.append(MergeSource(row=row, audio=audio, utts=utts))
    if total_ms > MAX_AUDIO_MS:
        raise InvalidRequest(
            f"合并后音频约 {total_ms // 60000} 分钟，超过 5 小时上限，请分两次合并"
        )
    return out


def _shift_words(words: list[dict[str, Any]], delta_ms: int) -> list[dict[str, Any]]:
    return [
        {**w, "s": int(w.get("s", 0)) + delta_ms, "e": int(w.get("e", 0)) + delta_ms}
        for w in words
    ]


def _remap_recheck(flag: str | None, raw_map: dict[int, int]) -> str | None:
    """复核标记（疑似更适合的 speaker_raw）随组号一起重排；映射不到就丢弃标记。

    标记指向的组在新工程里换了号（跨工程重排），沿用旧号会指错人；指不到（该组
    没有句子被搬过来）就干脆清掉，比留一个错号更安全。非数字的标记（历史脏数据）
    同样清掉 —— recheck_flag 的语义就是「另一个组号」。
    """

    if flag is None:
        return None
    try:
        mapped = raw_map.get(int(flag))
    except (TypeError, ValueError):
        return None
    return None if mapped is None else str(mapped)


async def merge_projects(settings: Settings, project_ids: list[str]) -> dict[str, Any]:
    """按 project_ids 顺序合并成一个新工程，返回详情视图所需的载荷。

    失败即回滚：新工程目录整体删除、DB 行删掉（utterances 级联），源工程毫发无损。
    """

    srcs = _validate(list(project_ids), settings.projects_dir)
    first = srcs[0].row

    pid = new_id()
    pf = files_mod.ProjectFiles(settings.projects_dir, pid)
    pf.ensure()
    try:
        # ---------- 1) 音频：一条整体 wav ----------
        dst = pf.source_path("wav")
        info = await ffmpeg.concat_to_wav([s.audio for s in srcs], dst)

        # ---------- 2) 工程行（必须先于逐字稿入库：utterances.project_id 有外键） ----------
        # v0.16.0：术语表已升级为「全系统一套」（repo_glossary），转写时读的是全局表，
        # 所以这里不再把第一个工程的 hotwords 抄进新工程 —— 抄了也不会被读到，只会在库里
        # 留下一条无人消费的旧字段（历史遗留已由迁移 M-22c 并入全局表）。
        repo_projects.create_project(
            pid=pid, name=first.name, source_path=f"{pid}/source.wav",
            source_kind="audio", source_ext="wav", size_bytes=info.size_bytes,
            duration_ms=info.duration_ms, sample_rate=info.sample_rate,
            channels=info.channels, language_hint=first.language_hint,
        )

        # ---------- 3) 逐字稿：时间平移 + 全局重编号 + speaker_raw 重排 ----------
        new_rows: list[repo_utterances.UttRow] = []
        offset_ms = 0          # 当前工程在新时间轴上的零点
        next_raw = 1           # speaker_raw 全局重排（每工程从 next_raw 起，互不撞号）
        total_cost = 0.0
        merged_from: list[dict[str, Any]] = []
        uid_map: dict[str, str] = {}   # 旧句 id → 新句 id（样本拷贝时同步重指向）
        seq = 0
        for s in srcs:
            origin = min(u.start_ms for u in s.utts)
            # 先扫一遍建齐 raw_map：recheck_flag 可能指向**后文才首次出现**的组，
            # 边建边映射会把这类标记误丢
            raw_map: dict[int, int] = {}
            for u in s.utts:
                if u.speaker_raw not in raw_map:
                    raw_map[u.speaker_raw] = next_raw
                    next_raw += 1
            for u in s.utts:
                # ⚠️ 必须换新 id：utterances.id 是全局主键，bulk_upsert 是 INSERT OR
                # REPLACE —— 沿用旧 id 会把源工程的行**搬**进新工程（源逐字稿被掏空）
                new_uid = new_id()
                uid_map[u.id] = new_uid
                delta = offset_ms - origin
                flag = _remap_recheck(u.recheck_flag, raw_map)
                new_rows.append(repo_utterances.UttRow(
                    id=new_uid,
                    project_id=pid,
                    seq=seq,
                    start_ms=u.start_ms + delta,
                    end_ms=u.end_ms + delta,
                    text=u.text,
                    words=_shift_words(u.words, delta),
                    speaker_raw=raw_map[u.speaker_raw],
                    speaker_id=u.speaker_id,
                    match_state=u.match_state,
                    confidence=u.confidence,
                    candidates=u.candidates,
                    seg_path=None,           # 切片早已不落盘（S0），/segment 即时切
                    seg_dur_ms=u.seg_dur_ms,
                    quality=u.quality,
                    enrollable=u.enrollable,
                    corrected=u.corrected,
                    embedding=u.embedding,
                    recheck_flag=flag,
                    recheck_delta=u.recheck_delta,
                ))
                seq += 1
            offset_ms += max(u.end_ms for u in s.utts) - origin
            total_cost += float(s.row.cost_yuan or 0.0)
            merged_from.append({
                "project_id": s.row.id, "name": s.row.name,
                "utterances": len(s.utts), "duration_ms": s.row.duration_ms,
            })
        repo_utterances.bulk_upsert(new_rows)

        # ---------- 4) 声纹样本：拷贝留档但 revoked（中心绝不因合并漂移） ----------
        touched_sids: set[str] = set()
        for s in srcs:
            uids = {u.id for u in s.utts}
            for sp in repo_speakers.list_speakers(include_archived=True):
                for sample in repo_speakers.list_samples(sp.id, include_revoked=False):
                    if sample.project_id != s.row.id or sample.utterance_id not in uids:
                        continue
                    # utterance_id 换成新句 id：add_sample 的幂等键是 (speaker_id,
                    # utterance_id)，沿用旧 id 会被当成重复入库**静默跳过**；换新 id
                    # 后试听也能从合并工程的时间轴正确切片（句子已平移，音频已拼接）
                    mapped_uid = uid_map.get(sample.utterance_id or "")
                    if mapped_uid is None:
                        continue
                    sid = new_id()
                    added = repo_speakers.add_sample(
                        sample_id=sid, speaker_id=sp.id, embedding=sample.embedding,
                        duration_ms=sample.duration_ms, project_id=pid,
                        utterance_id=mapped_uid, quality=sample.quality,
                        snr=sample.snr, source=sample.source, scene=sample.scene or "merge",
                    )
                    if added:
                        repo_speakers.revoke_sample(sid)   # 只撤本次拷贝，源工程样本不动
                        touched_sids.add(sp.id)
        for sid in sorted(touched_sids):
            repo_speakers.recount_speaker(sid)   # revoked 不计入统计：数字回到原样

        # ---------- 5) 补全工程行（费用合计 / 阶段 / 场景） ----------
        repo_projects.update_project(
            pid, cost_yuan=round(total_cost, 4), last_stage=8, scene=first.scene,
        )

        # ---------- 6) 工程目录产物 ----------
        full_text = "".join(r.text for r in new_rows)
        pf.write_json(pf.transcript, {
            "schema_version": SCHEMA_VERSION,
            "audio_duration_ms": info.duration_ms,
            "full_text": full_text,
            "utterances": [
                {
                    "seq": r.seq, "start_ms": r.start_ms, "end_ms": r.end_ms,
                    "text": r.text, "speaker_raw": r.speaker_raw,
                    "words": r.words,
                }
                for r in new_rows
            ],
            "stats": repo_utterances.project_stats(pid),
        })
        pf.write_json(pf.meta, {
            "kind": "merged-project", "merged_at": now_sec(),
            "sources": merged_from,
        })
        for stage in range(1, 9):
            pf.write_stage(stage, ok=True, detail={"merged": True})

        # ---------- 7) 终态（与 orchestrator._finalize 同口径） ----------
        counts = repo_utterances.match_state_counts(pid)
        pending = counts.get("candidate", 0) + counts.get("new", 0)
        if pending > 0 or sum(counts.values()) == 0:
            status = "completed_need_review"
        elif counts.get("auto", 0) + counts.get("manual", 0) > 0:
            status = "completed_named"
        else:
            status = "completed_need_review"
        repo_projects.set_status(pid, status)

        repo_audit.record(
            "project_merge", target=pid, project_id=pid,
            detail=f"合并 {len(srcs)} 个工程：{'、'.join(s.row.name for s in srcs)}"
                   f" → 「{first.name}」（{len(new_rows)} 句）",
        )
        log.info(
            "工程合并完成 new=%s sources=%s 句数=%d 时长=%dms",
            pid, [s.row.id for s in srcs], len(new_rows), info.duration_ms,
        )
        return {
            "project_id": pid,
            "status": status,
            "utterance_count": len(new_rows),
            "duration_ms": info.duration_ms,
            "merged_from": merged_from,
        }
    except Exception:
        # 任何失败（含 ffmpeg、DB、校验之外的意外）都走同一套回滚，绝不留下半截工程
        _rollback(pid, pf)
        raise


def _rollback(pid: str, pf: files_mod.ProjectFiles) -> None:
    """合并失败的回滚：删新工程目录 + 拷贝出的样本行 + 工程行（utterances 级联）。

    回滚自身出错只记日志 —— 不能把原始异常盖掉（用户要看到的是「为什么没合成」）。
    """

    try:
        db.execute("DELETE FROM speaker_samples WHERE project_id=?", (pid,))
        db.execute("DELETE FROM projects WHERE id=?", (pid,))
    except Exception:
        log.warning("合并回滚：DB 清理失败 pid=%s", pid, exc_info=True)
    pf.destroy()
