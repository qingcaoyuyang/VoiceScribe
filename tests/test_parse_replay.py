"""TC-019..TC-026：黄金样本解析 + transcript.json 往返 + 容错。

全部离线：直接读 data/e2e-sample/asr_result_raw.json 调 parse_asr_payload。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from src.pipeline.errors import ParseFailed
from src.pipeline.stage_parse import (
    parse_asr_payload,
    transcript_from_json,
    transcript_to_json,
)

GOLDEN_ASR = Path(__file__).resolve().parents[1] / "data/e2e-sample/asr_result_raw.json"


@pytest.fixture(scope="module")
def payload() -> dict[str, Any]:
    # 干净克隆（data/ 被 gitignore）下这些大样本不存在：跳过而不是 error。
    # 与 test_voice_regression.py / conftest.py 的 golden fixture 口径一致。
    if not GOLDEN_ASR.exists():
        pytest.skip(f"缺少黄金样本 {GOLDEN_ASR}")
    return json.loads(GOLDEN_ASR.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def parsed(payload: dict[str, Any]):  # type: ignore[no-untyped-def]
    return parse_asr_payload(payload, min_seg_sec=1.5)


def test_tc019_golden_counts(parsed: Any) -> None:
    """TC-019：352 句 / 8201 词 / 9241 字 / 6 说话人 / 112 短片段。"""

    st = parsed.stats
    assert st["utterance_count"] == 352
    assert st["word_count"] == 8201
    assert st["char_count"] == 9241
    assert st["speaker_count"] == 6
    assert st["short_seg_count"] == 112


def test_tc020_speaker_raw_is_int_and_ordered(parsed: Any) -> None:
    """TC-020 / H1：speaker_raw 全部 int，distinct 有序覆盖 1..6。"""

    raws = [u.speaker_raw for u in parsed.utterances]
    assert all(isinstance(r, int) for r in raws)
    distinct = sorted(set(raws))
    assert distinct == list(range(1, 7))


def test_tc022_no_confidence_key_anywhere(parsed: Any) -> None:
    """TC-022 / H3：words / utterance JSON 里绝不出现 confidence 键。"""

    blob = json.dumps(transcript_to_json(parsed), ensure_ascii=False)
    assert "confidence" not in blob
    for u in parsed.utterances:
        assert not hasattr(u, "confidence")
        for w in u.words:
            assert set(w.to_json()) == {"w", "s", "e"}


def test_tc023_tolerant_of_missing_additions(payload: dict[str, Any]) -> None:
    """TC-023 / H2：缺 additions.speaker 不崩溃，仍解析 352 句（speaker=0）。"""

    p = copy.deepcopy(payload)
    for u in p["result"]["utterances"]:
        u.pop("additions", None)
    t = parse_asr_payload(p, min_seg_sec=1.5)
    assert len(t.utterances) == 352
    assert all(u.speaker_raw == 0 for u in t.utterances)


def test_tc024_time_ordering(parsed: Any) -> None:
    """TC-024：每句 start < end；排序后 start 单调不减。"""

    starts = []
    for u in parsed.utterances:
        assert u.start_ms <= u.end_ms, f"句 {u.seq} 时间倒挂"
        starts.append(u.start_ms)
    assert starts == sorted(starts)


def test_tc025_seq_is_a_permutation(parsed: Any) -> None:
    """TC-025：seq 保留云端原始索引，是 0..351 的一个排列（排序键含 seq）。"""

    seqs = {u.seq for u in parsed.utterances}
    assert seqs == set(range(352))


def test_tc026_word_times_within_utterance_bounds(parsed: Any) -> None:
    """TC-026：每个词 s >= 句 start；e <= 句 end + 50ms 容差（-1 钳位后仍成立）。"""

    for u in parsed.utterances:
        for w in u.words:
            assert w.s >= u.start_ms, f"词 {w.w!r} 起点越界 seq={u.seq}"
            assert w.e <= u.end_ms + 50, f"词 {w.w!r} 终点越界 seq={u.seq}"
            assert w.s <= w.e


def test_transcript_json_roundtrip(parsed: Any) -> None:
    """transcript.json 序列化 → 反序列化 保持一致（.vsproj 导入/回放依赖）。"""

    tj = transcript_to_json(parsed)
    back = transcript_from_json(tj)
    assert len(back.utterances) == len(parsed.utterances)
    assert back.audio_duration_ms == parsed.audio_duration_ms
    for a, b in zip(parsed.utterances, back.utterances, strict=True):
        assert (a.seq, a.start_ms, a.end_ms, a.speaker_raw, a.text) == (
            b.seq,
            b.start_ms,
            b.end_ms,
            b.speaker_raw,
            b.text,
        )
        assert [w.to_json() for w in a.words] == [w.to_json() for w in b.words]
    assert back.stats == parsed.stats


def test_blank_word_times_clamped(payload: dict[str, Any]) -> None:
    """黄金样本含 40 个空白填充词 start/end=-1，钳到句界后无负时间。"""

    t = parse_asr_payload(payload, min_seg_sec=1.5)
    neg = sum(1 for u in t.utterances for w in u.words if w.s < 0 or w.e < 0)
    assert neg == 0


@pytest.mark.parametrize(
    "bad",
    [
        "not-a-dict",
        {"no_result": 1},
        {"result": {"utterances": []}},
        {"result": {"utterances": "notalist"}},
    ],
)
def test_parse_failed_on_bad_payload(bad: Any) -> None:
    """非 dict / 缺 result / 0 句 / utterances 非数组 → ParseFailed（H8 有错误码）。"""

    with pytest.raises(ParseFailed):
        parse_asr_payload(bad, min_seg_sec=1.5)
