"""进度事件总线（SSE 基础，《03》§3.7）。

内存 pub/sub + 每工程环形缓冲（500 条）。缓冲存在的意义：
SSE 断线重连时按 Last-Event-ID 补发（TC-063），用户关掉页面再回来能看到进度接续。
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict, deque
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, field
from typing import Any

from src.constants import STAGE_LABELS, STAGE_PROGRESS
from src.util.ids import now_sec

RING_SIZE = 500


@dataclass
class ProgressEvent:
    project_id: str
    task_id: str
    stage: int
    stage_label: str
    progress: float  # 0..1（按 STAGE_PROGRESS 区间内插值）
    detail: dict[str, Any] = field(default_factory=dict)
    seq: int = 0  # 单调递增，SSE Last-Event-ID 续传用
    at: int = field(default_factory=now_sec)

    def to_sse(self) -> str:
        payload = json.dumps(asdict(self), ensure_ascii=False)
        return f"id: {self.seq}\nevent: progress\ndata: {payload}\n\n"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class EventBus:
    """每工程一条订阅链；无订阅者时事件仍进环形缓冲（重连补发用）。"""

    def __init__(self, ring_size: int = RING_SIZE) -> None:
        self._ring: dict[str, deque[ProgressEvent]] = defaultdict(lambda: deque(maxlen=ring_size))
        self._subs: dict[str, list[asyncio.Queue[ProgressEvent]]] = defaultdict(list)
        self._seq: dict[str, int] = defaultdict(int)
        self._lock = asyncio.Lock()

    def publish(self, ev: ProgressEvent) -> ProgressEvent:
        self._seq[ev.project_id] += 1
        ev.seq = self._seq[ev.project_id]
        ev.at = ev.at or now_sec()
        self._ring[ev.project_id].append(ev)
        for q in list(self._subs.get(ev.project_id, ())):
            # 订阅者慢时丢弃最旧，避免把事件循环堵住（进度事件可丢，状态由快照兜底）
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(ev)
                except Exception:
                    pass
        return ev

    async def subscribe(
        self, project_id: str, *, after_seq: int = -1
    ) -> AsyncIterator[ProgressEvent]:
        """订阅。after_seq >= 0 时先补发缓冲中更新的事件（Last-Event-ID 续传）。"""

        q: asyncio.Queue[ProgressEvent] = asyncio.Queue(maxsize=RING_SIZE)
        self._subs[project_id].append(q)
        try:
            for ev in self.replay(project_id, after_seq):
                yield ev
            while True:
                ev = await q.get()
                if after_seq >= 0 and ev.seq <= after_seq:
                    continue  # 已在补发阶段给过
                yield ev
        finally:
            subs = self._subs.get(project_id)
            if subs and q in subs:
                subs.remove(q)

    def replay(self, project_id: str, after_seq: int) -> list[ProgressEvent]:
        return [ev for ev in self._ring.get(project_id, ()) if ev.seq > after_seq]

    def last(self, project_id: str) -> ProgressEvent | None:
        ring = self._ring.get(project_id)
        return ring[-1] if ring else None

    def clear(self, project_id: str) -> None:
        self._ring.pop(project_id, None)
        self._seq.pop(project_id, None)


def stage_progress(stage: int, ratio: float = 1.0) -> float:
    """把「阶段内完成比例」映射到全局 0..1（架构 §4.1 的区间插值）。

    ratio=0 → 阶段起点；ratio=1 → 阶段终点。越界值裁剪到 [0,1]。
    """

    lo, hi = STAGE_PROGRESS.get(stage, (0.0, 1.0))
    r = min(1.0, max(0.0, float(ratio)))
    return round(lo + (hi - lo) * r, 4)


def make_event(
    project_id: str,
    task_id: str,
    stage: int,
    ratio: float = 0.0,
    detail: dict[str, Any] | None = None,
) -> ProgressEvent:
    return ProgressEvent(
        project_id=project_id,
        task_id=task_id,
        stage=int(stage),
        stage_label=STAGE_LABELS.get(int(stage), f"阶段{stage}"),
        progress=stage_progress(int(stage), ratio),
        detail=detail or {},
    )
