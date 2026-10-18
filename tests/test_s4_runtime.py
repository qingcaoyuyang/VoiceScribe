"""S4 运行时可调项的契约（《05》§5）：T-141 并发上限、T-144 极速通道预留。

TC-161/162：上限内多 worker 并行消费；超上限只排队，不失败。
复核作业（kind=recheck）纯本地，用它压并发是零花费的。
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.storage import db, repo_projects


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, f"{resp.status_code} {resp.text[:400]}"
    body = resp.json()
    assert body["ok"] is True
    return body["data"]


@pytest.fixture
def two_worker_client(golden_copy: dict[str, Any]) -> Iterator[TestClient]:
    """先把并发调到 2 再起应用 —— worker 数量在启动时定，运行中改不生效。"""

    from src.api.app import create_app

    db.close_thread_connection()
    db.init_db(golden_copy["settings"].db_path)
    db.execute(
        "INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES('max_concurrent_tasks','2',0)"
    )
    with TestClient(create_app(golden_copy["settings"])) as c:
        yield c
    db.close_thread_connection()


def test_max_concurrent_tasks_bounded(two_worker_client: TestClient) -> None:
    """TC-162 前半：越界值被拒，不是默默截断。"""

    for bad in (0, 4):
        r = two_worker_client.put("/api/settings", json={"values": {"max_concurrent_tasks": bad}})
        assert r.status_code == 400, f"{bad} 应被拒：{r.status_code} {r.text[:200]}"


def test_two_workers_started(two_worker_client: TestClient) -> None:
    """TC-161：配置 2 就真有 2 个消费协程。"""

    app: Any = two_worker_client.app  # TestClient.app 的类型标注丢了 state 属性
    state = app.state.vs
    assert sorted(t.get_name() for t in state._tasks) == ["vs-worker-0", "vs-worker-1"]


def test_over_capacity_tasks_queue_not_fail(
    two_worker_client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """TC-162 后半：3 个任务进 2 个 worker，全部成功（超出的排队）。"""

    pid = golden_copy["pid"]
    tids = [
        _data(two_worker_client.post(f"/api/projects/{pid}/recheck", json={}))["task_id"]
        for _ in range(3)
    ]
    deadline = time.time() + 180
    rows: list[Any] = []
    while time.time() < deadline:
        rows = [repo_projects.get_task(t) for t in tids]
        if all(r is not None and r.status in ("succeeded", "failed") for r in rows):
            break
        time.sleep(0.5)
    assert [r.status if r else None for r in rows] == ["succeeded"] * 3


def test_fast_channel_rejected(two_worker_client: TestClient) -> None:
    """T-144 / TC-166：极速通道本期未接入 —— 该键不再进可调白名单，改它直接被拒。

    早期实现是「键在白名单里但值只允许 standard」，用户能在设置页看到一个
    配了也没用的开关（哑开关）。现在 asr_channel 从 TUNABLE_KEYS 摘除：
    设置页不再出现它，PUT 时因无任何合法键而整体被拒，语义更干净。
    """

    r = two_worker_client.put("/api/settings", json={"values": {"asr_channel": "fast"}})
    assert r.status_code == 400
    body = r.json()
    assert "asr_channel" in body["detail"]["rejected"]
