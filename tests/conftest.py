"""pytest 共享夹具（《03》§5 前置）。

核心设计：
  * tmp_db：每个用例一个干净临时库（db 路径是全局的，用前必须 close_thread_connection）
  * golden：会话级「黄金工程」—— 用真实归档 asr_raw.json 走 no-cloud 全流水线
    （PARSE → TRANSCRIBE-归档复用 → SEGMENT → EMBED → MATCH → CLEANUP），
    产出 352 句 / 6 speaker_raw / 240 可建库片段的完整工程。构建一次（约 30–90s），
    全部离线，绝不触发云端付费调用。
  * test_settings：假凭据 Settings（frozen dataclass 直接构造，不走 load_settings）
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MODEL_PATH = REPO_ROOT / "data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
GOLDEN_ASR = REPO_ROOT / "data/e2e-sample/asr_result_raw.json"
GOLDEN_WAV = REPO_ROOT / "data/e2e-sample/meeting_16k.wav"
GOLDEN_NPZ = REPO_ROOT / "data/e2e-sample/v4_embeddings.npz"
GOLDEN_PID = "golden0001000100010001000000000001"


def _settings_for(data_dir: Path) -> Any:
    from src.config import Settings

    return Settings(
        data_dir=data_dir,
        model_path=MODEL_PATH,
        speech_api_key="test-key-123456",
        tos_ak="AKLTtest123456",
        tos_sk="test-sk-123456",
        tos_bucket="test-bucket",
    )


@pytest.fixture
def test_settings(tmp_path: Path) -> Any:
    return _settings_for(tmp_path)


@pytest.fixture(autouse=True)
def _no_keychain(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """测试一律不走 macOS 钥匙串：主密钥落到临时目录的 .keyfile。

    不这么做的话，一次 `pytest` 就会在开发机的真实钥匙串里建一条
    VoiceScribe/master-key（还可能弹权限框）—— 测试不该改用户环境。
    产品的密钥来源优先级不变，只是把「本机是 macOS」这个探测结果在测试期改写。
    """

    from src.util import crypto

    monkeypatch.setattr(crypto, "_keychain_available", lambda: False)
    crypto.reset_cache()
    yield
    crypto.reset_cache()


@pytest.fixture
def tmp_db(tmp_path: Path) -> Iterator[Path]:
    """干净的临时数据库；用完关闭线程连接（db 模块是全局路径）。"""

    from src.storage import db

    db.close_thread_connection()
    path = tmp_path / "voicescribe.db"
    db.init_db(path)
    yield path
    db.close_thread_connection()


def _build_golden(root: Path) -> None:
    """同步构建黄金工程（在会话夹具里用 asyncio.run 跑，避开 pytest-asyncio 循环域问题）。"""

    from src.storage import db, repo_projects
    from src.storage.files import ProjectFiles

    settings = _settings_for(root)
    db.close_thread_connection()
    db.init_db(settings.db_path)

    pf = ProjectFiles(settings.projects_dir, GOLDEN_PID)
    pf.ensure()
    shutil.copyfile(GOLDEN_ASR, pf.asr_raw)
    shutil.copyfile(GOLDEN_WAV, pf.source_path("wav"))

    repo_projects.create_project(
        pid=GOLDEN_PID,
        name="黄金样本-月会",
        source_path=f"{GOLDEN_PID}/source.wav",
        source_kind="audio",
        source_ext="wav",
        size_bytes=pf.source_path("wav").stat().st_size,
    )

    async def _run() -> str:
        from src.pipeline.events import EventBus
        from src.pipeline.orchestrator import TaskOrchestrator
        from src.state import AppState

        state = AppState(settings=settings)
        orch = TaskOrchestrator(settings, EventBus(), state)
        tid = await orch.enqueue(GOLDEN_PID, from_stage=3, no_cloud=True)
        await orch.run_one(tid)
        return tid

    tid = asyncio.run(_run())
    task = repo_projects.get_task(tid)
    proj = repo_projects.get_project(GOLDEN_PID)
    assert task is not None and task.status == "succeeded", f"黄金工程构建失败: {task}"
    assert proj is not None and proj.status == "completed_need_review", f"终态异常: {proj}"
    db.close_thread_connection()


@pytest.fixture(scope="session")
def golden() -> Iterator[dict[str, Any]]:
    """会话级黄金工程。返回 {data_dir, pid, settings}；所有依赖它的用例先 init_db。"""

    if not (MODEL_PATH.exists() and GOLDEN_ASR.exists() and GOLDEN_WAV.exists()):
        pytest.skip("缺少黄金样本/模型文件，无法构建 golden fixture")
    root = Path(tempfile.mkdtemp(prefix="vs-golden-"))
    _build_golden(root)
    yield {
        "data_dir": root,
        "pid": GOLDEN_PID,
        "settings": _settings_for(root),
        "db_path": root / "voicescribe.db",
    }


def _copy_golden_tree(golden: dict[str, Any], suffix: str) -> dict[str, Any]:
    """把 session 级 golden 复制成一份独立副本，并把全局 db 指过去。

    复制前先 WAL checkpoint(TRUNCATE) 落盘，再只拷主库文件（不拷 -wal/-shm），
    避免副本带着旧 WAL 出现「库与日志不一致」。
    """

    src_dir = Path(golden["data_dir"])
    from src.storage import db

    work = src_dir.parent / (src_dir.name + "-" + suffix)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    con = sqlite3.connect(src_dir / "voicescribe.db")
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()

    shutil.copytree(src_dir / "projects", work / "projects")
    shutil.copyfile(src_dir / "voicescribe.db", work / "voicescribe.db")

    settings = _settings_for(work)
    db.close_thread_connection()
    db.init_db(settings.db_path)
    return {"pid": GOLDEN_PID, "settings": settings, "data_dir": work}


def _drop_golden_copy(cfg: dict[str, Any]) -> None:
    from src.storage import db

    db.close_thread_connection()
    shutil.rmtree(Path(cfg["data_dir"]), ignore_errors=True)


@pytest.fixture(scope="module")
def golden_copy(golden: dict[str, Any], request: pytest.FixtureRequest) -> Iterator[dict[str, Any]]:
    """golden 的**隔离副本**（每个测试模块一份，互不污染 session 级 golden）。

    会真实改库的用例（标注 / 改名 / 合并 / 撤销）必须用它，而不是直接用 golden_db。
    注意：同一模块内的用例共用这一份副本 —— 一旦有用例改了库，后面的用例看到的就是
    被改过的形态。需要「刚跑完流水线」的初始形态时，用 pristine_golden（每个用例一份）。
    """

    cfg = _copy_golden_tree(golden, request.module.__name__.rsplit(".", 1)[-1])
    yield cfg
    _drop_golden_copy(cfg)


@pytest.fixture
def pristine_golden(golden: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """**用例级**的 pristine 副本：保证用例看到的是「刚跑完流水线」的初始形态。

    模块级 golden_copy 会被同模块里先跑的用例改脏（例如 resolve apply_all 把整组认名），
    于是「组里还有一批句子没认名」这类初始形态就消失了 —— 需要它的用例得自己拿一份新的。
    """

    cfg = _copy_golden_tree(golden, "pristine-" + uuid.uuid4().hex[:8])
    yield cfg
    _drop_golden_copy(cfg)


@pytest.fixture
def golden_db(golden: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """把全局 db 指向黄金库（用例前后都 close_thread_connection，避免串库）。"""

    from src.storage import db

    db.close_thread_connection()
    db.init_db(golden["db_path"])
    yield golden
    db.close_thread_connection()
