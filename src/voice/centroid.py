"""时长加权中心 + 增量平均（T-036，§3.5，M2 决策的全部实现）。

实测依据（《01》§11.4-4）：加权中心留一法 Top-1 = 91.25%，优于取 max 的 89.17%，
且认错分数 0.696 远低于 max 方案的 0.741 —— 因此 H4 规定比对只用 center_embedding。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import numpy as np

from src.constants import EMBED_DIM
from src.pipeline.errors import NoEnrollableSegment

if TYPE_CHECKING:  # 避免运行时循环导入（repo → db → logging → config）
    from src.storage.repo_speakers import SampleRow

_EPS: Final[float] = 1e-12


def l2_normalize(v: np.ndarray) -> np.ndarray:
    """→ 单位向量。零向量原样返回（避免 0/0）。"""

    arr = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(arr))
    if n < _EPS:
        return arr
    return arr / n


def weighted_centroid(
    embs: np.ndarray, durations_ms: np.ndarray, qualities: np.ndarray
) -> np.ndarray:
    """首次建档：w = duration_ms × quality；c = normalize((embs × w).sum(0) / w.sum())。

    空输入或 w.sum()==0 → 抛 NoEnrollableSegment（TC-036）。
    """

    e = np.asarray(embs, dtype=np.float32)
    if e.ndim == 1:
        e = e.reshape(1, -1)
    if e.size == 0 or e.shape[0] == 0:
        raise NoEnrollableSegment("本录音没有足够长的片段建立声纹，已保留逐字稿")
    if e.shape[1] != EMBED_DIM:
        raise ValueError(f"embedding 维度应为 {EMBED_DIM}，实为 {e.shape[1]}")
    d = np.asarray(durations_ms, dtype=np.float32).reshape(-1)
    q = np.asarray(qualities, dtype=np.float32).reshape(-1)
    if d.size != e.shape[0] or q.size != e.shape[0]:
        raise ValueError("durations_ms / qualities 与 embs 行数不一致")
    w = np.maximum(d, 1.0) * np.maximum(q, 1e-3)
    total = float(w.sum())
    if total <= _EPS:
        raise NoEnrollableSegment("全部片段权重为 0，无法建立声纹")
    return l2_normalize((e * w[:, None]).sum(axis=0) / total)


def incremental_update(old: np.ndarray, new: np.ndarray, w: float = 0.2) -> np.ndarray:
    """增量平均（《01》§2.5-3）：normalize((1-w)*old + w*new)。

    ⚠️ 断言 0 < w < 1；结果 L2 范数 = 1±1e-6（TC-049）。
    ⚠️ 仅用于「用户确认/纠正」；误判方不得调用（§6.3 误判保护）。
    w 由调用方从 Settings.emb_update_w 传入（H5：此处不写裸 0.2）。
    """

    if not (0.0 < float(w) < 1.0):
        raise ValueError(f"增量权重需在 (0,1) 内，实为 {w}")
    o = l2_normalize(np.asarray(old, dtype=np.float32).reshape(-1))
    n = l2_normalize(np.asarray(new, dtype=np.float32).reshape(-1))
    if o.shape[0] != n.shape[0]:
        raise ValueError("old/new 维度不一致")
    return l2_normalize((1.0 - float(w)) * o + float(w) * n)


def rebuild_centroid(samples: list[Any]) -> np.ndarray:
    """从 speaker_samples 全量重算（只有 revoked=0 的才该传进来）。

    用于：人员合并、中心漂移修复、model_version 变更（DR3）。
    """

    rows: list[SampleRow] = [s for s in samples if not getattr(s, "revoked", False)]
    if not rows:
        raise NoEnrollableSegment("该人员没有可用样本，无法重算中心")
    embs = np.stack([np.asarray(s.embedding, dtype=np.float32).reshape(-1) for s in rows])
    durs = np.array([max(1, int(s.duration_ms)) for s in rows], dtype=np.float32)
    quals = np.array([float(s.quality) if s.quality else 1.0 for s in rows], dtype=np.float32)
    return weighted_centroid(embs, durs, quals)


def cos(a: np.ndarray, b: np.ndarray) -> float:
    """余弦（两侧各自归一化，故对未归一化输入也安全）。"""

    x = l2_normalize(np.asarray(a, dtype=np.float32).reshape(-1))
    y = l2_normalize(np.asarray(b, dtype=np.float32).reshape(-1))
    return float(np.dot(x, y))


def group_centroid(rows: list[Any]) -> np.ndarray | None:
    """一批 utterance 行的「时长×质量」加权中心（认名 / 复核 / 拆分共用的唯一口径）。

    只有 enrollable=1 且带嵌入的片段参与；一个都没有 → None（调用方决定怎么处理）。
    此前这个函数在 stage_match 与 routes_speakers 各有一份私有副本，S2 归并到这里。
    """

    from src.storage.repo_speakers import blob_to_emb

    embs: list[np.ndarray] = []
    durs: list[float] = []
    quals: list[float] = []
    for r in rows:
        if not bool(r.enrollable) or not r.embedding:
            continue
        vec = blob_to_emb(r.embedding)
        if vec is None:
            continue
        embs.append(vec)
        durs.append(max(1.0, float(r.seg_dur_ms or (r.end_ms - r.start_ms))))
        quals.append(float(r.quality) if r.quality else 1.0)
    if not embs:
        return None
    return weighted_centroid(
        np.stack(embs), np.array(durs, dtype=np.float32), np.array(quals, dtype=np.float32)
    )
