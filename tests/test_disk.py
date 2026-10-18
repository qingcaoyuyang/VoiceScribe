"""磁盘看板与保留策略（T-106 / TC-109 / TC-110）。

全部在 tmp 目录里造工程，真实 data/ 一个字节都不动。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.config import Settings
from src.storage import db
from src.storage.files import (
    MAX_DISK_PROJECT_ROWS,
    ProjectFiles,
    global_disk_stats,
    plan_legacy_cleanup,
    shrink_legacy_derived,
    tree_bytes,
)

MODEL_PATH = (
    Path(__file__).resolve().parents[1]
    / "data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
)
LEGACY_FREED = 4000 + 1000 + 2000 + len("[1,2,3]")  # audio_16k + 2 个切片 + peaks


def _settings(data_dir: Path, **kw: Any) -> Settings:
    """假凭据（形状像真的，值绝不等于 .env 里任何东西）。"""

    return Settings(
        data_dir=data_dir,
        model_path=MODEL_PATH,
        speech_api_key="1111aaaa-2222-bbbb-3333-cccc4444dddd",
        tos_ak="AKLTaaaa1111bbbb2222cccc3333dddd4444eeee",
        tos_sk="fake-secret-access-key-value-000000",
        tos_bucket="test-bucket",
        **kw,
    )


def _mk_project(root: Path, pid: str, n_bytes: int, *, legacy: bool = True) -> Path:
    """造一个工程目录：source.wav + transcript.json（+ 可选的老派生文件）。"""

    pdir = root / pid
    pdir.mkdir(parents=True)
    (pdir / "source.wav").write_bytes(b"s" * n_bytes)
    (pdir / "transcript.json").write_text("[]")
    if legacy:
        seg = pdir / "segments"
        seg.mkdir()
        (seg / "0001.mp3").write_bytes(b"a" * 1000)
        (seg / "0002.mp3").write_bytes(b"a" * 2000)
        (pdir / "peaks.json").write_text("[1,2,3]")
        (pdir / "audio_16k.wav").write_bytes(b"b" * 4000)
    return pdir


# ---------------- TC-109：统计值与磁盘一致 ----------------


def test_disk_projects_breakdown_is_sorted_desc(tmp_path: Path) -> None:
    """F7：光知道「工程占了多少」没用，得知道是哪个工程占的 —— 降序 + 只认目录。"""

    root = tmp_path / "data"
    projects = root / "projects"
    _mk_project(projects, "small", 100)
    _mk_project(projects, "big", 5000)
    (projects / "没声音的空目录").mkdir()   # 0 字节的目录也要列（「谁建的？」本身是信息）

    st = global_disk_stats(_settings(root))

    rows = st["projects"]
    assert [r["id"] for r in rows] == ["big", "small", "没声音的空目录"]  # 降序
    assert rows[0]["bytes"] >= rows[1]["bytes"] >= rows[2]["bytes"]
    assert st["projects_count"] == 3
    assert sum(r["bytes"] for r in rows) <= st["projects_bytes"]
    # files 层不碰数据库：只回 id，名字由接口层补
    assert "name" not in rows[0]


def test_disk_projects_breakdown_capped_at_ten(tmp_path: Path) -> None:
    """这一屏是定位大头用的，不是完整清单：只列前 10 个，别把设置页撑爆。"""

    root = tmp_path / "data"
    projects = root / "projects"
    for i in range(14):
        _mk_project(projects, f"p{i:02d}", 100 + i, legacy=False)
    st = global_disk_stats(_settings(root))
    assert len(st["projects"]) == MAX_DISK_PROJECT_ROWS == 10
    assert st["projects_count"] == 14            # 计数仍然是全部
    assert st["projects"][0]["id"] == "p13"      # 最大的排第一


def test_tree_bytes_counts_recursively(tmp_path: Path) -> None:
    p = tmp_path / "x"
    (p / "sub").mkdir(parents=True)
    (p / "a.bin").write_bytes(b"1" * 10)
    (p / "sub" / "b.bin").write_bytes(b"2" * 25)
    assert tree_bytes(p) == 35
    assert tree_bytes(tmp_path / "不存在") == 0  # 路径不存在 → 0，不抛


def test_global_disk_stats_splits_projects_and_db(tmp_path: Path) -> None:
    root = tmp_path / "data"
    projects = root / "projects"
    _mk_project(projects, "p1", 100)
    _mk_project(projects, "p2", 200)
    (root / "tmp").mkdir()
    (root / "tmp" / "x.zip").write_bytes(b"z" * 50)
    (root / "models").mkdir()
    (root / "models" / "m.onnx").write_bytes(b"m" * 500)
    (root / "voicescribe.db").write_bytes(b"d" * 30)

    st = global_disk_stats(_settings(root))

    assert st["projects_count"] == 2
    assert st["projects_bytes"] == tree_bytes(projects)
    assert st["db_bytes"] == 30
    assert st["models_bytes"] == 500
    assert st["tmp_bytes"] == 50
    assert st["total_bytes"] == tree_bytes(root)  # 总量 = 整个 data 目录
    assert st["other_bytes"] == 0                 # 分项自洽，没有归属不明的字节


def test_project_disk_stats_matches_files(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    pdir = _mk_project(projects, "p1", 300)
    st = ProjectFiles(projects, "p1").disk_stats()
    assert st["source_bytes"] == 300
    assert st["segments_bytes"] == 3000
    assert st["segment_files"] == 2
    assert st["total_bytes"] == tree_bytes(pdir)


def test_disk_warn_flag(tmp_path: Path) -> None:
    root = tmp_path / "data"
    (root / "projects").mkdir(parents=True)
    _mk_project(root / "projects", "p1", 4096)
    assert global_disk_stats(_settings(root, disk_warn_gb=0))["over_warn"] is False
    assert global_disk_stats(_settings(root, disk_warn_gb=1))["over_warn"] is False
    assert global_disk_stats(_settings(root, disk_warn_gb=1e-9))["over_warn"] is True


# ---------------- TC-110：开关关闭时不删文件 ----------------


def test_plan_only_names_legacy_files(tmp_path: Path) -> None:
    pdir = _mk_project(tmp_path, "p1", 100)
    (pdir / "keep_me.mp3").write_bytes(b"k" * 10)
    delete, rename = plan_legacy_cleanup(pdir)
    assert sorted(delete) == ["audio_16k.wav", "peaks.json", "segments"]
    assert rename == []


def test_dry_run_deletes_nothing(tmp_path: Path) -> None:
    _mk_project(tmp_path, "p1", 100)
    before = tree_bytes(tmp_path)
    report = shrink_legacy_derived(tmp_path, apply=False)
    assert report["applied"] is False
    assert report["project_count"] == 1
    assert report["file_count"] == 4
    assert report["freed_bytes"] == LEGACY_FREED
    assert tree_bytes(tmp_path) == before            # 一个字节都没动
    assert (tmp_path / "p1" / "segments").is_dir()


def test_apply_frees_space_and_keeps_source(tmp_path: Path) -> None:
    _mk_project(tmp_path, "p1", 100)
    report = shrink_legacy_derived(tmp_path, apply=True)
    pdir = tmp_path / "p1"
    assert not (pdir / "segments").exists()
    assert not (pdir / "peaks.json").exists()
    assert not (pdir / "audio_16k.wav").exists()
    assert (pdir / "source.wav").read_bytes() == b"s" * 100   # 源音频必须原样在
    assert (pdir / "transcript.json").exists()                # 逐字稿不动
    assert report["freed_bytes"] == LEGACY_FREED
    assert tree_bytes(pdir) == report["after_bytes"]


def test_never_leaves_project_without_audio(tmp_path: Path) -> None:
    """唯一音源就是老的 audio_16k.wav 时，只能改名保命，绝不能删。"""

    pdir = tmp_path / "p1"
    pdir.mkdir(parents=True)
    (pdir / "audio_16k.wav").write_bytes(b"a" * 500)
    delete, rename = plan_legacy_cleanup(pdir)
    assert delete == []
    assert rename == [("audio_16k.wav", "source.wav")]
    shrink_legacy_derived(tmp_path, apply=True)
    assert (pdir / "source.wav").stat().st_size == 500


# ---------------- 接口层：开关是唯一闸门 ----------------


@pytest.fixture
def env(tmp_path: Path) -> Iterator[dict[str, Any]]:
    from src.api.app import create_app

    root = tmp_path / "data"
    (root / "projects").mkdir(parents=True)
    settings = _settings(root)
    db.close_thread_connection()
    db.init_db(settings.db_path)
    with TestClient(create_app(settings)) as client:
        yield {"client": client, "settings": settings, "root": root}
    db.close_thread_connection()


def test_shrink_route_refuses_while_switch_is_off(env: dict[str, Any]) -> None:
    c: TestClient = env["client"]
    _mk_project(env["settings"].projects_dir, "p1", 100)
    r = c.post("/api/settings/shrink", params={"apply": "true"})
    assert r.status_code == 400
    assert r.json()["ok"] is False
    assert (env["settings"].projects_dir / "p1" / "segments").is_dir()  # 没删


def test_shrink_route_flow(env: dict[str, Any]) -> None:
    c: TestClient = env["client"]
    projects = env["settings"].projects_dir
    _mk_project(projects, "p1", 100)

    disk = c.get("/api/settings/disk").json()["data"]
    assert disk["projects_count"] == 1
    assert disk["over_warn"] is False
    assert disk["keep_minimal_slices"] is False

    pre = c.post("/api/settings/shrink", params={"apply": "false"}).json()["data"]
    assert pre["applied"] is False and pre["file_count"] == 4
    assert (projects / "p1" / "segments").is_dir()

    put = c.put("/api/settings", json={"values": {"keep_minimal_slices": True}})
    assert put.status_code == 200
    assert put.json()["data"]["tunable"]["keep_minimal_slices"] is True

    done = c.post("/api/settings/shrink", params={"apply": "true"}).json()["data"]
    assert done["applied"] is True and done["file_count"] == 4
    assert not (projects / "p1" / "segments").exists()
    assert (projects / "p1" / "source.wav").exists()
    assert done["after_bytes"] == tree_bytes(projects)


