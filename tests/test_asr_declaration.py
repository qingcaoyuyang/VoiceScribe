"""S0 回归：上传源文件后，云端的 format 声明必须跟着真实容器走。

背景：旧版上传的恒是被归一化成 16k/mono/s16 的 wav，于是 body 里的
format=wav / codec=raw / rate=16000 / bits=16 / channel=1 写死是对的（TC-018 曾据此断言）。
S0 起上传的就是用户原文件（mp3/m4a/wav）。若仍写死 wav/raw，云端会拿 wav 解析器
去读 mp3 —— 这种错不会报错码，只会静默产出垃圾逐字稿，所以必须有断言守住。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.cloud.asr_client import AsrClient
from src.util import ffmpeg


def _client(settings: Any) -> AsrClient:
    """只测纯函数 body 构造：绕开 __init__，不建 httpx 客户端（零网络、零泄漏）。"""

    c = AsrClient.__new__(AsrClient)
    c._s = settings
    return c


def test_asr_format_follows_real_container(tmp_path: Path) -> None:
    """容器 → 声明；未知容器（已被 ① 阶段派生）一律按 mp3。"""

    cases = {
        "a.mp3": "mp3",
        "a.wav": "wav",
        "a.m4a": "m4a",
        "a.MP3": "mp3",
        "a.flac": "mp3",
        "noextension": "mp3",
    }
    for name, want in cases.items():
        assert ffmpeg.asr_format_for(tmp_path / name) == want, name


def test_mp3_body_omits_raw_pcm_params(test_settings: Any) -> None:
    """压缩容器只声明 format；对 mp3 声索 16k/raw 会让云端解析失败。"""

    body = _client(test_settings).build_body(
        "https://example.invalid/a.mp3", [], fmt="mp3", rate=None, bits=None, channel=None
    )
    audio = body["audio"]
    assert audio == {"url": "https://example.invalid/a.mp3", "format": "mp3"}
    assert "codec" not in audio and "rate" not in audio
    assert body["request"]["enable_speaker_info"] is True
    assert "language" not in body["request"]  # TC-018：与热词冲突，恒不下发


def test_wav_body_declares_actual_pcm_params(test_settings: Any) -> None:
    """wav 才给 raw PCM 参数，且用真实探测值（源 wav 未必是 16k/mono）。"""

    body = _client(test_settings).build_body(
        "https://example.invalid/a.wav", [], fmt="wav", rate=44100, bits=16, channel=2
    )
    audio = body["audio"]
    assert audio["format"] == "wav" and audio["codec"] == "raw"
    assert (audio["rate"], audio["bits"], audio["channel"]) == (44100, 16, 2)


def test_default_body_unchanged_for_legacy_callers(test_settings: Any) -> None:
    """不传 decl 时退回旧口径（16k/mono/s16 wav），保证老调用方行为不变。"""

    audio = _client(test_settings).build_body("https://example.invalid/a.wav", [])["audio"]
    assert audio["format"] == "wav" and audio["codec"] == "raw"
    assert (audio["rate"], audio["bits"], audio["channel"]) == (16000, 16, 1)
