"""片段质量评分（T-035，§3.5）。

⚠️ 只用于降权，不做硬过滤：硬过滤会丢样本（《01》§6.1 与 DR 风险表已论证）。
quality ∈ (0,1]，由 RMS 与简易 SNR 归一化得到。
"""

from __future__ import annotations

from typing import Final

import numpy as np

from src.constants import SAMPLE_RATE

# 经验常数：把 dB 映射到 (0,1]。不是声纹阈值，故不受 H5 约束（H5 管的是认名阈值）。
_RMS_FLOOR: Final[float] = 1e-4      # ≈ -80 dBFS
_SNR_MIN_DB: Final[float] = 0.0
_SNR_MAX_DB: Final[float] = 25.0


def score_quality(pcm: np.ndarray, sr: int = SAMPLE_RATE) -> tuple[float, float]:
    """→ (quality, snr_db)。

    SNR 估算：帧能量分布法 —— 取 20ms 帧的 RMS，最安静的 10% 帧当噪声底，
    有声帧（能量 > 噪声底 × 3）的中位能量当信号，两者比值取 dB。
    笔记本现场录音没有真正的静音参考，这是零依赖下的稳妥近似。
    """

    arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return 1e-3, 0.0

    frame = max(1, int(sr * 0.02))
    n = arr.size // frame
    if n < 4:
        rms = float(np.sqrt(np.mean(arr**2)))
        snr = 10.0 if rms > _RMS_FLOOR else 0.0
        return _clamp(_to_quality(rms, snr)), round(snr, 2)

    frames = arr[: n * frame].reshape(n, frame)
    rms_frames = np.sqrt(np.mean(frames**2, axis=1))
    noise = float(np.percentile(rms_frames, 10)) or _RMS_FLOOR
    voiced = rms_frames[rms_frames > noise * 3.0]
    signal = float(np.median(voiced)) if voiced.size else float(np.median(rms_frames))
    snr_db = 0.0 if signal <= noise or noise <= 0 else float(20.0 * np.log10(signal / noise))
    rms_all = float(np.sqrt(np.mean(arr**2)))
    return _clamp(_to_quality(rms_all, snr_db)), round(snr_db, 2)


def _to_quality(rms: float, snr_db: float) -> float:
    """RMS 项（响度足够）× SNR 项（干净程度），两者各占一半权重。"""

    rms_term = min(1.0, np.log10(max(rms, _RMS_FLOOR) / _RMS_FLOOR) / 2.0)
    snr_term = (min(max(snr_db, _SNR_MIN_DB), _SNR_MAX_DB) - _SNR_MIN_DB) / (_SNR_MAX_DB - _SNR_MIN_DB)
    return float(0.5 * max(0.05, rms_term) + 0.5 * max(0.05, snr_term))


def _clamp(q: float) -> float:
    """quality ∈ (0,1]：绝不给 0（0 会让加权中心的权重整体归零）。"""

    return float(min(1.0, max(1e-3, q)))
