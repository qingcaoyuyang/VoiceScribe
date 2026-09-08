"""④ Parse：云端 JSON → 规范化记录（T-016，§3.4）。

三条硬约定全在这里落地（违反即返工）：
  H1  speaker 字段只在此处做 int() 转换，此后全链路视为 int
      （云端返回字符串 "1"/"2"…，10 人会议若按字符串排序会出现 1,10,2）
  H2  云端返回的任何字段一律 .get(key, default)（blank_duration/definite 时有时无）
  H3  永不引用 words[].confidence（实测恒为 0，用它排序会全乱）
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Final

from src.constants import SCHEMA_VERSION
from src.logging_setup import get_logger
from src.pipeline.errors import ParseFailed

if TYPE_CHECKING:  # 运行时不导入 orchestrator：避免循环依赖
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)


@dataclass
class Word:
    """词级时间戳（无 confidence，H3 已弃用）。"""

    w: str
    s: int
    e: int

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Word:
        return cls(w=str(d.get("w", "")), s=int(d.get("s", 0)), e=int(d.get("e", 0)))


@dataclass
class Utterance:
    seq: int
    start_ms: int
    end_ms: int
    text: str
    speaker_raw: int  # ⚠️ 已由字符串转 int（H1，全链路唯一转换点）
    words: list[Word] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.text,
            "speaker_raw": self.speaker_raw,
            "words": [w.to_json() for w in self.words],
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Utterance:
        return cls(
            seq=int(d.get("seq", 0)),
            start_ms=int(d.get("start_ms", 0)),
            end_ms=int(d.get("end_ms", 0)),
            text=str(d.get("text", "")),
            speaker_raw=int(d.get("speaker_raw", 0)),
            words=[Word.from_json(w) for w in (d.get("words") or [])],
        )


@dataclass
class Transcript:
    audio_duration_ms: int
    full_text: str
    utterances: list[Utterance]  # 按 (start_ms, seq) 升序
    stats: dict[str, Any] = field(default_factory=dict)


def _safe_int(v: Any, default: int = 0) -> int:
    """云端字段偶发字符串/None/浮点（H2：全部走容错转换）。"""

    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return default


def parse_asr_payload(payload: dict[str, Any], *, min_seg_sec: float) -> Transcript:
    """④ 核心解析。黄金样本预期：352 句 / 8201 词 / 9241 字 / 6 speaker / 112 短片段。"""

    if not isinstance(payload, dict):
        raise ParseFailed("云端返回不是 JSON 对象，原始结果已归档，可联系排查")
    result = payload.get("result") or {}
    if not isinstance(result, dict):
        raise ParseFailed("云端返回缺少 result 字段，原始结果已归档")
    raw_utts = result.get("utterances") or []
    if not isinstance(raw_utts, list):
        raise ParseFailed("result.utterances 不是数组，原始结果已归档")

    utterances: list[Utterance] = []
    for idx, u in enumerate(raw_utts):
        if not isinstance(u, dict):
            continue  # H2：脏数据跳过而非崩溃
        additions = u.get("additions") or {}
        # H1：字符串 → int，全链路唯一转换点；缺失时给 0（未知说话人）
        speaker_raw = _safe_int(additions.get("speaker"), 0)
        start_ms = _safe_int(u.get("start_time"), 0)
        end_ms = _safe_int(u.get("end_time"), start_ms)
        text = str(u.get("text") or "")
        words: list[Word] = []
        for w in u.get("words") or []:
            if not isinstance(w, dict):
                continue
            ws = _safe_int(w.get("start_time"), 0)
            we = _safe_int(w.get("end_time"), ws)
            if ws < 0 or we < 0:
                # 实测云端对空白填充词返回 start/end = -1（黄金样本中 40 个 ' '）。
                # 钳到句界：卡拉OK 高亮不受影响，且 TC-026 词级落界断言对全部词成立。
                ws = max(0, start_ms)
                we = max(ws, min(end_ms, ws + 1))
            words.append(Word(w=str(w.get("text") or ""), s=ws, e=we))
        utterances.append(
            Utterance(seq=idx, start_ms=start_ms, end_ms=end_ms, text=text,
                      speaker_raw=speaker_raw, words=words)
        )

    # 排序键 (start_ms, seq)：稳定，seq 保留云端原始顺序作 tie-break
    utterances.sort(key=lambda x: (x.start_ms, x.seq))

    audio_info = payload.get("audio_info") or {}
    duration_ms = _safe_int(audio_info.get("duration"), 0)
    if duration_ms <= 0:
        duration_ms = _safe_int((result.get("additions") or {}).get("duration"), 0)
    if duration_ms <= 0 and utterances:
        duration_ms = max(u.end_ms for u in utterances)

    min_ms = int(min_seg_sec * 1000)
    speakers = {u.speaker_raw for u in utterances}
    stats: Final[dict[str, Any]] = {
        "utterance_count": len(utterances),
        "word_count": sum(len(u.words) for u in utterances),
        "char_count": sum(len(u.text) for u in utterances),
        "speaker_count": len(speakers),
        "short_seg_count": sum(1 for u in utterances if (u.end_ms - u.start_ms) < min_ms),
        "audio_duration_ms": duration_ms,
    }
    if not utterances:
        raise ParseFailed("云端返回 0 句 utterance，无法生成逐字稿")
    log.info(
        "解析完成 %s", {k: stats[k] for k in ("utterance_count", "word_count",
                                             "speaker_count", "short_seg_count")}
    )
    return Transcript(
        audio_duration_ms=duration_ms,
        full_text=str(result.get("text") or ""),
        utterances=utterances,
        stats=stats,
    )


def transcript_to_json(t: Transcript) -> dict[str, Any]:
    """§2.4 transcript.json 格式（不含 confidence，speaker_raw 已是 int）。"""

    return {
        "schema_version": SCHEMA_VERSION,
        "audio_duration_ms": t.audio_duration_ms,
        "full_text": t.full_text,
        "utterances": [u.to_json() for u in t.utterances],
        "stats": t.stats,
    }


def transcript_from_json(d: dict[str, Any]) -> Transcript:
    return Transcript(
        audio_duration_ms=int(d.get("audio_duration_ms", 0)),
        full_text=str(d.get("full_text", "")),
        utterances=[Utterance.from_json(u) for u in (d.get("utterances") or [])],
        stats=dict(d.get("stats") or {}),
    )


# ==================== 阶段入口（④）====================


async def run(ctx: TaskContext) -> dict[str, Any]:
    """云端 payload → transcript.json + utterances 表（幂等：先按工程清后写，TC-029）。

    数据来源优先级：ctx.payload（③ 刚跑完）> asr_raw.json（归档复用）> transcript.json（回放）。
    ⚠️ 本阶段零成本，任何时候重跑都不会产生云端调用（P-2）。
    """

    files = ctx.files
    payload: dict[str, Any] | None = ctx.payload
    if payload is None:
        raw = files.read_json(files.asr_raw)
        if isinstance(raw, dict):
            payload = raw
    if payload is None:
        # 只有 transcript.json（.vsproj 导入或人工回放）也能建库
        tj = files.read_json(files.transcript)
        if isinstance(tj, dict):
            t = transcript_from_json(tj)
            ctx.transcript = t
            ctx.utterance_rows = _persist(ctx, t)
            _update_project(ctx, t)
            return dict(t.stats)
        raise ParseFailed("既无云端结果归档也无逐字稿，无法解析（可先跑阶段③或导入 .vsproj）")

    t = parse_asr_payload(payload, min_seg_sec=float(ctx.settings.min_seg_sec))
    files.write_json(files.transcript, transcript_to_json(t))
    ctx.transcript = t
    ctx.utterance_rows = _persist(ctx, t)
    _update_project(ctx, t)
    return dict(t.stats)


def _persist(ctx: TaskContext, t: Transcript) -> list[Any]:
    """写 utterances 表：先清后写（TC-029 幂等），批量走事务（DR1 性能）。"""

    from src.storage import repo_utterances
    from src.storage.repo_utterances import UttRow
    from src.util.ids import new_id

    min_ms = int(float(ctx.settings.min_seg_sec) * 1000)
    rows: list[UttRow] = []
    for u in t.utterances:
        dur = max(0, int(u.end_ms) - int(u.start_ms))
        rows.append(
            UttRow(
                id=new_id(),
                project_id=ctx.project_id,
                seq=int(u.seq),
                start_ms=int(u.start_ms),
                end_ms=int(u.end_ms),
                text=u.text,
                words=[w.to_json() for w in u.words],
                speaker_raw=int(u.speaker_raw),  # H1：此处已是 int，不再转换
                speaker_id=None,
                match_state="new",
                confidence=None,
                candidates=[],
                seg_path=None,
                seg_dur_ms=dur,
                quality=None,
                enrollable=dur >= min_ms,
                corrected=False,
                embedding=None,
            )
        )
    repo_utterances.clear_project(ctx.project_id)
    repo_utterances.bulk_upsert(rows)
    log.info("逐字稿入库 %d 句（先清后写，幂等）project=%s", len(rows), ctx.project_id)
    return rows


def _update_project(ctx: TaskContext, t: Transcript) -> None:
    """把解析得到的时长/说话人数回写工程（列表页展示用）。"""

    from src.storage import repo_projects

    fields: dict[str, Any] = {}
    if t.audio_duration_ms > 0:
        fields["duration_ms"] = int(t.audio_duration_ms)
    if fields:
        repo_projects.update_project(ctx.project_id, **fields)
