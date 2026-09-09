#!/usr/bin/env python3
"""P4 声纹性能门禁（TC-034/TC-035，架构 §7 验收线）：

  * 模型加载 ≤ 0.5s
  * 240 段黄金样本批量提取 RTF ≤ 0.01（即 28 分钟音频 ≤ 17s 提完）

离线、零付费：直接用 data/e2e-sample/v4_embeddings.npz 里的 starts/ends
从 meeting_16k.wav 切段。任何机器上跑出来的数字应与研究期一致（±机器性能）。

用法：uv run python scripts/p4_perf.py
退出码：0 = 达标；1 = 超标（CI/门禁可直接当断言用）。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

WAV = REPO / "data/e2e-sample/meeting_16k.wav"
NPZ = REPO / "data/e2e-sample/v4_embeddings.npz"
MODEL = REPO / "data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"

LOAD_BUDGET_SEC = 0.5
RTF_BUDGET = 0.01


def main() -> int:
    from src.voice.extractor import EmbeddingExtractor, read_wav_pcm

    for p in (WAV, NPZ, MODEL):
        if not p.exists():
            print(f"缺少 {p.name}，无法测（先跑 tests 或下载模型）")
            return 2

    ex = EmbeddingExtractor(MODEL)
    load_sec = ex.load_sec

    d = np.load(NPZ)
    starts, ends = d["starts"], d["ends"]
    pcm = read_wav_pcm(WAV)
    total_audio_sec = float((ends - starts).sum() / 1000.0)

    t1 = time.perf_counter()
    n = 0
    for s_ms, e_ms in zip(starts, ends, strict=True):
        v = ex.embed_slice(pcm, int(s_ms), int(e_ms))
        assert v.shape == (192,), f"维度异常 {v.shape}"
        assert abs(float(np.linalg.norm(v)) - 1.0) < 1e-4, "未 L2 归一化"
        n += 1
    embed_sec = time.perf_counter() - t1
    rtf = embed_sec / total_audio_sec if total_audio_sec else float("inf")

    print(f"模型加载   : {load_sec:.3f}s  门禁 ≤{LOAD_BUDGET_SEC}s")
    print(f"批量提取   : {n} 段 / 音频 {total_audio_sec:.1f}s / 耗时 {embed_sec:.2f}s")
    print(f"RTF        : {rtf:.4f}  门禁 ≤{RTF_BUDGET}")
    ok = load_sec <= LOAD_BUDGET_SEC and rtf <= RTF_BUDGET
    print("PASS 达标" if ok else "FAIL 超标")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
