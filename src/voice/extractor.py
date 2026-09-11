"""CAM++ 声纹提取器封装（T-034，§3.5）。

sherpa-onnx SpeakerEmbeddingExtractor：fbank 80 维 → 192 维 embedding。
实测：模型加载 0.21s（门禁 ≤0.5s）；240 段 8.3s，RTF=0.0058（门禁 ≤0.01）。
⚠️ 提取口径必须与 research/v4/v4_calib.py 完全一致（校准数字才可复现）：
   pcm float32 / 32768 → create_stream → accept_waveform(16000, slice)
   → input_finished → compute → L2 归一化
"""

from __future__ import annotations

import asyncio
import time
import wave
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Final

import numpy as np

from src.constants import EMBED_DIM, SAMPLE_RATE
from src.logging_setup import get_logger
from src.pipeline.errors import ModelMissing

log = get_logger(__name__)

ProgressCb = Callable[[int, int], Awaitable[None] | None] | None

_EPS: Final[float] = 1e-12


def l2_normalize(v: np.ndarray) -> np.ndarray:
    return np.asarray(v / (np.linalg.norm(v) + _EPS), dtype=np.float32)


def read_wav_pcm(path: Path) -> np.ndarray:
    """16k mono s16 wav → float32 / 32768（与 v4_calib 同源）。"""

    with wave.open(str(path), "rb") as w:
        if w.getframerate() != SAMPLE_RATE or w.getnchannels() != 1:
            raise ValueError(f"期望 {SAMPLE_RATE}Hz/mono，实为 {w.getframerate()}Hz/{w.getnchannels()}ch")
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


class EmbeddingExtractor:
    """单例复用（模型加载实测 0.21s，但没必要每段重载）。"""

    def __init__(self, model_path: Path) -> None:
        if not Path(model_path).exists():
            raise ModelMissing(model_path)
        import sherpa_onnx  # 局部导入：门禁 G1 只扫 src 顶层重型依赖

        t0 = time.perf_counter()
        self._ex = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(model_path))
        )
        self._load_sec = time.perf_counter() - t0
        if int(self._ex.dim) != EMBED_DIM:
            from src.pipeline.errors import ModelVersionMismatch

            raise ModelVersionMismatch(f"dim={EMBED_DIM}", f"dim={self._ex.dim}")
        log.info("声纹模型加载 %.2fs dim=%d", self._load_sec, self._ex.dim)

    @property
    def dim(self) -> int:
        return int(self._ex.dim)

    @property
    def load_sec(self) -> float:
        return self._load_sec

    def embed_pcm(self, pcm: np.ndarray) -> np.ndarray:
        """float32 PCM（已 /32768）→ (192,) L2 归一化。"""

        stream = self._ex.create_stream()
        stream.accept_waveform(SAMPLE_RATE, np.ascontiguousarray(pcm, dtype=np.float32))
        stream.input_finished()
        return l2_normalize(np.asarray(self._ex.compute(stream), dtype=np.float32))

    def embed_wav(self, path: Path) -> np.ndarray:
        """→ shape (192,) float32，已 L2 归一化（‖v‖=1±1e-5）。"""

        return self.embed_pcm(read_wav_pcm(Path(path)))

    def embed_slice(self, full_pcm: np.ndarray, start_ms: int, end_ms: int) -> np.ndarray:
        """从整段 PCM 里按 ms 切片提取（⑤⑥ 阶段免落盘路径）。

        full_pcm 允许是 int16（S0：整段解码后按需转 float）或 float32。
        只在切片后转 float32 —— 不为几秒的片段把整段 1h 音频复制成 float32。
        """

        int16_in = full_pcm.dtype == np.int16
        s0 = max(0, int(start_ms / 1000.0 * SAMPLE_RATE))
        s1 = min(len(full_pcm), int(end_ms / 1000.0 * SAMPLE_RATE))
        if s1 - s0 < SAMPLE_RATE // 10:  # <100ms 无法提取
            raise ValueError(f"片段过短 {start_ms}-{end_ms}ms")
        seg = full_pcm[s0:s1]
        pcm = seg.astype(np.float32) / 32768.0 if int16_in else seg
        return self.embed_pcm(pcm)

    def embed_batch(self, paths: list[Path], *, on_progress: ProgressCb = None) -> np.ndarray:
        """→ shape (N,192)。同步版（供 executor 调用）。"""

        out = np.zeros((len(paths), EMBED_DIM), dtype=np.float32)
        for i, p in enumerate(paths):
            out[i] = self.embed_wav(p)
            if on_progress is not None:
                res = on_progress(i + 1, len(paths))
                if asyncio.iscoroutine(res):
                    # 同步上下文里不能 await：忽略（executor 路径用 async 版）
                    res.close()
        return out

    async def embed_batch_async(
        self, paths: list[Path], *, on_progress: ProgressCb = None, chunk: int = 20
    ) -> np.ndarray:
        """异步批量：分块丢 executor，每块回一次进度（避免长时间占住事件循环）。"""

        if not paths:
            return np.zeros((0, EMBED_DIM), dtype=np.float32)
        loop = asyncio.get_running_loop()
        out = np.zeros((len(paths), EMBED_DIM), dtype=np.float32)
        done = 0
        for i in range(0, len(paths), chunk):
            part = paths[i : i + chunk]
            res = await loop.run_in_executor(None, self.embed_batch, part)
            out[i : i + len(part)] = res
            done += len(part)
            if on_progress is not None:
                cb = on_progress(done, len(paths))
                if asyncio.iscoroutine(cb):
                    await cb
        return out

    async def embed_pcm_async(self, pcm: np.ndarray) -> np.ndarray:
        return await asyncio.get_running_loop().run_in_executor(None, self.embed_pcm, pcm)
