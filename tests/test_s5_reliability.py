"""S5 可靠性（《05》§6）T-152：阶段层退避的边界，以及「配额错绝不重试」。

退避本身不该被计时：用例把 STAGE_RETRY_DELAYS 压成 0 秒，只验次数与取舍。
（本仓没有 pytest-asyncio —— 协程一律用 asyncio.run 驱动，与 conftest 口径一致。）
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from src.config import Settings
from src.pipeline import orchestrator as orch_mod
from src.pipeline.errors import (
    CloudError,
    CloudQuotaExceeded,
    InvalidRequest,
    PresignedUrlExpired,
    cloud_error,
    is_quota_error,
)
from src.pipeline.events import EventBus
from src.pipeline.orchestrator import TaskContext, TaskOrchestrator
from src.storage.files import ProjectFiles


def _settings(root: Path) -> Settings:
    return Settings(
        data_dir=root,
        model_path=root / "m.onnx",
        speech_api_key="k",
        tos_ak="a",
        tos_sk="s",
        tos_bucket="b",
    )


def _rig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[TaskOrchestrator, TaskContext, list[float]]:
    """最小装置：真编排器 + 假阶段函数 + 零延时退避 + 记录进度事件。"""

    monkeypatch.setattr(orch_mod, "STAGE_RETRY_DELAYS", (0.0, 0.0, 0.0))
    orch = TaskOrchestrator(_settings(tmp_path), EventBus(), None)
    events: list[float] = []
    monkeypatch.setattr(orch, "_emit", lambda ctx, stage, ratio, detail: events.append(ratio))
    ctx = TaskContext(
        project_id="p1",
        task_id="t1",
        settings=_settings(tmp_path),
        files=ProjectFiles(tmp_path / "projects", "p1"),
        bus=EventBus(),
    )
    return orch, ctx, events


def _stage_that_fails(
    times: int, exc_factory: Any, calls: list[int], ok_value: Any = None
) -> Any:
    """前 times 次抛 exc_factory(i)，之后成功。"""

    async def _run(ctx: TaskContext) -> Any:
        calls.append(1)
        i = len(calls)
        if i <= times:
            raise exc_factory(i)
        return ok_value

    return _run


def test_job_progress_report_is_monotonic_across_retries(tmp_path: Path) -> None:
    """自动重试重新进入 prepare/map 时，落库百分比不能倒退。"""

    seen: list[float] = []
    ctx = TaskContext(
        project_id="p1",
        task_id="t1",
        settings=_settings(tmp_path),
        files=ProjectFiles(tmp_path / "projects", "p1"),
        bus=EventBus(),
        on_progress=lambda stage, ratio, detail: seen.append(ratio),
    )

    ctx.report(103, 0.4, {"stage": "map"})
    ctx.report(103, 0.2, {"stage": "retry"})
    ctx.report(103, 0.7, {"stage": "reduce"})

    assert seen == [0.4, 0.4, 0.7]


def test_retryable_stage_succeeds_after_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TC-173：两次网络类失败后退避到第三次成功 —— 阶段不因抖动判死。"""

    orch, ctx, _ = _rig(tmp_path, monkeypatch)
    calls: list[int] = []
    monkeypatch.setitem(
        orch_mod.STAGE_FUNCS, 5,
        _stage_that_fails(2, lambda i: CloudError("00000000", f"抖动{i}"), calls, {"v": 1}),
    )
    out = asyncio.run(orch._run_stage_with_retry(ctx, 5))
    assert out.detail == {"v": 1} and len(calls) == 3


def test_retryable_stage_exhausts_and_raises_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重试次数用尽：抛最后一个错误（不是第一个），总调用 1+3。"""

    orch, ctx, events = _rig(tmp_path, monkeypatch)
    calls: list[int] = []
    monkeypatch.setitem(
        orch_mod.STAGE_FUNCS, 5,
        _stage_that_fails(99, lambda i: CloudError("00000000", f"抖动{i}"), calls),
    )
    with pytest.raises(CloudError) as ei:
        asyncio.run(orch._run_stage_with_retry(ctx, 5))
    assert len(calls) == 4
    assert "抖动4" in ei.value.message
    assert len(events) == 3                   # 三次重试各推一条事件


def test_quota_error_is_never_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TC-174：配额/限流一次都不重试 —— 重试只是继续撞墙，还可能烧钱。"""

    orch, ctx, events = _rig(tmp_path, monkeypatch)
    calls: list[int] = []
    monkeypatch.setitem(
        orch_mod.STAGE_FUNCS, 3,
        _stage_that_fails(99, lambda i: CloudQuotaExceeded("42900001", "quota exceeded"), calls),
    )
    with pytest.raises(CloudQuotaExceeded):
        asyncio.run(orch._run_stage_with_retry(ctx, 3))
    assert len(calls) == 1 and events == []


def test_non_retryable_business_error_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """入参类错误（retryable=False）同样只跑一次。"""

    orch, ctx, _ = _rig(tmp_path, monkeypatch)
    calls: list[int] = []
    monkeypatch.setitem(
        orch_mod.STAGE_FUNCS, 3,
        _stage_that_fails(99, lambda i: InvalidRequest("音频坏了"), calls),
    )
    with pytest.raises(InvalidRequest):
        asyncio.run(orch._run_stage_with_retry(ctx, 3))
    assert len(calls) == 1


def test_presign_expired_handled_by_caller_not_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预签名过期由 _execute 专职重签：在这里退避没有意义，立即上抛。"""

    orch, ctx, _ = _rig(tmp_path, monkeypatch)
    calls: list[int] = []
    monkeypatch.setitem(
        orch_mod.STAGE_FUNCS, 3,
        _stage_that_fails(99, lambda i: PresignedUrlExpired("过期了"), calls),
    )
    with pytest.raises(PresignedUrlExpired):
        asyncio.run(orch._run_stage_with_retry(ctx, 3))
    assert len(calls) == 1


def test_quota_detection() -> None:
    """状态码 429 前缀或文案含配额/限流字样 → 归为配额类，且 retryable=False。"""

    assert is_quota_error("42900001", "")
    assert is_quota_error("", "Rate Limit exceeded")
    assert is_quota_error("45000007", "当前并发超出配额")
    assert not is_quota_error("45000007", "服务端处理失败")
    assert isinstance(cloud_error("42900001", ""), CloudQuotaExceeded)
    assert isinstance(cloud_error("45000007", "服务端处理失败"), CloudError)
    assert cloud_error("42900001", "").retryable is False
    # 未知/参数类云端状态按永久错误处理：只有网络抖动与 5xx 才值得退避。
    assert CloudError("45000007").retryable is False
    assert CloudError("55000001").retryable is True


# ---------------- T-154 诊断包（TC-177） ----------------


def test_diag_pack_has_no_plaintext_secret_and_reports_key_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TC-177：诊断包任何成员都不得出现明文凭据，且必须交代主密钥来源。

    这是**子串级**验证：把凭据值原样埋进日志尾巴与配置里，断言包里再也找不到它。
    正则抓不住 UUID 形状的 API Key，只有「登记真实值做替换」这一条路成立。
    """

    import zipfile

    from src.diag import write_zip

    secret = "definitely-a-secret-api-key-0001"
    data_dir = tmp_path / "data"
    s = Settings(
        data_dir=data_dir,
        model_path=tmp_path / "m.onnx",
        speech_api_key=secret,
        tos_ak="AKLTfakeak0000000000",
        tos_sk="fake-secret-key-0002",
        tos_bucket="fake-bucket",
    )
    # 日志里埋三处「真实凭据泄漏」的样子，验证尾巴也被洗过，而不只是配置段
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "voicescribe.log").write_text(
        "\n".join([
            f"INFO 启动 speech_api_key={secret}",
            "INFO Authorization: Bearer fake-secret-key-0002",
            "INFO 正常一行，不该被改动",
        ]) + "\n",
        encoding="utf-8",
    )
    from src.storage import db

    db.close_thread_connection()
    db.init_db(s.db_path)

    out = write_zip(s, tmp_path / "packs", health='{"status":"ok"}')
    assert out.is_file() and out.name.startswith("diag-")

    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
        blob = "\n".join(z.read(n).decode("utf-8", "replace") for n in sorted(names))
    for required in ("README.txt", "version.txt", "config.txt", "database.txt",
                     "disk.txt", "logs_tail.txt", "failed_tasks.txt", "health.json"):
        assert required in names, f"诊断包缺少 {required}：{sorted(names)}"

    assert secret not in blob, "诊断包里出现明文 API Key"
    assert "fake-secret-key-0002" not in blob, "诊断包里出现明文 SK"
    assert "AKLTfakeak0000000000" not in blob, "诊断包里出现明文 AK"
    assert "defi***" in blob, "凭据应以打码形式保留可读性（mask 前 4 位）"
    assert "正常一行，不该被改动" in blob, "脱敏不该改动无关文本"
    assert "主密钥来源" in blob, "必须报告主密钥来源（只报来源，不报内容）"
    assert "speakers" in blob and "表齐全" in blob, "库统计要落到包里"
    db.close_thread_connection()


def test_diag_pack_survives_missing_database(tmp_path: Path) -> None:
    """库还没建 / 读坏了，诊断包也必须出得来 —— 那正是最需要它的时刻。"""

    import zipfile

    from src.diag import write_zip

    s = Settings(data_dir=tmp_path / "empty", model_path=tmp_path / "m.onnx")
    out = write_zip(s, tmp_path / "packs")
    with zipfile.ZipFile(out) as z:
        db_text = z.read("database.txt").decode("utf-8")
    assert "库文件不存在" in db_text, "库不存在要如实报告，而不是悄悄造一个空库"
