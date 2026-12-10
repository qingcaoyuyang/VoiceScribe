"""API 冒烟与契约测试（《03》§5：TC-030 / 033 / 036 / 037 / 049 / 056 / 057 / 058 / 059 / 060 / 063 / 064 / 065）。

设计要点（重要）：
  * **模块级隔离副本**：API 测试会真实改库（标注、改名、合并、导入），
    所以在 module 夹具里把 golden 工程整体复制到一个临时目录，
    全局 db 指向副本；session 级 golden 不被污染，其它测试文件不受影响。
  * **每个用例自建 TestClient**：lifespan 在自己用例的事件循环里起停 worker
    （TestClient 是 portal 实现，跨用例复用会绑定已关闭的循环）。
  * **绝不上传真实音频**：POST /api/projects 会自动入队 → 触发付费云端调用。
    只用一个 300 字节的静音 wav 验证上传路径本身（队列里不排到它，模块结束即销毁）。
  * 用例有状态先后（先认名再合并再导出导入），因此集中在本文件按书写顺序执行。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
import sqlite3
import struct
import subprocess
import time
import wave
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote

import numpy as np
import pytest
from fastapi.testclient import TestClient

from src.config import TUNABLE_KEYS, Settings
from src.constants import TaskStatus
from src.storage import db, repo_projects, repo_speakers, repo_utterances
from src.util.ids import new_id
from src.voice.centroid import cos, rebuild_centroid

REPO_ROOT = Path(__file__).resolve().parents[1]
MODEL_PATH = REPO_ROOT / "data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"

# 黄金样本的黄金数字（《03》§5.4 TC-019 ~ TC-026 同源）
UTTERANCES = 352
WORDS = 8201
CHARS = 9241
SPEAKER_GROUPS = 6
SHORT_SEGS = 112
ENROLLABLE = 240

# 假凭据：形状与真实值一致（UUID / AKLT 前缀），但绝不等于 .env 里的任何值
FAKE_KEY = "1111aaaa-2222-bbbb-3333-cccc4444dddd"
FAKE_AK = "AKLTaaaa1111bbbb2222cccc3333dddd4444eeee"
FAKE_SK = "fake-secret-access-key-value-000000"


def _settings(data_dir: Path) -> Settings:
    return Settings(
        data_dir=data_dir,
        model_path=MODEL_PATH,
        speech_api_key=FAKE_KEY,
        tos_ak=FAKE_AK,
        tos_sk=FAKE_SK,
        tos_bucket="test-bucket",
    )


def _silent_wav(seconds: float = 0.2) -> bytes:
    """极小的合法 16k/mono/s16 静音 wav（上传路径验证用，300 字节级别）。"""

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(struct.pack("<" + "h" * int(16000 * seconds), *([0] * int(16000 * seconds))))
    return buf.getvalue()


def _vsproj_bytes(
    *,
    name: str,
    speakers: list[dict[str, Any] | str] | None = None,
    utterances: list[dict[str, Any] | str] | None = None,
    audio: bytes | None = None,
) -> bytes:
    """构造最小 .vsproj；坏行用例可把字符串和 JSON 对象混在列表里。"""

    def _jsonl(items: list[dict[str, Any] | str]) -> str:
        return "\n".join(
            item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            for item in items
        )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({
            "schema_version": 1,
            "kind": "voicescribe-project",
            "name": name,
            "files": [],
        }, ensure_ascii=False))
        if speakers is not None:
            zf.writestr("speakers.jsonl", _jsonl(speakers))
        if utterances is not None:
            zf.writestr("utterances.jsonl", _jsonl(utterances))
        if audio is not None:
            zf.writestr("audio.wav", audio)
    return buf.getvalue()


def _speaker_line(name: str, *, model_version: str = "campplus-v1") -> dict[str, Any]:
    center = np.zeros(192, dtype=np.float32)
    center[0] = 1.0
    return {
        "id": "pkg-speaker-" + name,
        "name": name,
        "center_b64": base64.b64encode(repo_speakers.emb_to_blob(center)).decode(),
        "model_version": model_version,
        "total_dur_ms": 3000,
    }


def _utterance_line(seq: int, state: str) -> dict[str, Any]:
    return {
        "seq": seq,
        "start_ms": seq * 1000,
        "end_ms": seq * 1000 + 800,
        "text": "测试句 " + str(seq),
        "speaker_raw": 1,
        "match_state": state,
        "enrollable": False,
        "embedding_b64": None,
    }


# ---------------- 模块级隔离副本 ----------------

@pytest.fixture(scope="module")
def env(golden: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """golden 的隔离副本 + 专用 Settings。

    复制策略：WAL 先 checkpoint(TRUNCATE) 落盘，再只拷主库文件（不拷 -wal/-shm），
    避免副本带着旧 WAL 出现「库与日志不一致」。
    """

    from tests.conftest import GOLDEN_PID

    src_dir = Path(golden["data_dir"])
    work = src_dir.parent / (src_dir.name + "-api")
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    con = sqlite3.connect(src_dir / "voicescribe.db")
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()

    shutil.copytree(src_dir / "projects", work / "projects")
    shutil.copyfile(src_dir / "voicescribe.db", work / "voicescribe.db")

    settings = _settings(work)
    db.close_thread_connection()
    db.init_db(settings.db_path)

    yield {"pid": GOLDEN_PID, "settings": settings, "data_dir": work}

    db.close_thread_connection()
    shutil.rmtree(work, ignore_errors=True)


@pytest.fixture
def client(env: dict[str, Any]) -> Iterator[TestClient]:
    """每个用例一个 TestClient（lifespan 在本用例的事件循环内起停）。"""

    from src.api.app import create_app

    db.close_thread_connection()
    db.init_db(env["settings"].db_path)
    with TestClient(create_app(env["settings"])) as c:
        yield c
    db.close_thread_connection()


@pytest.fixture
def pid(env: dict[str, Any]) -> str:
    return str(env["pid"])


def _data(resp: Any) -> Any:
    """统一信封解包（《03》§6：{"ok": true, "data": ...}）。"""

    assert resp.status_code == 200, f"{resp.status_code} {resp.text[:400]}"
    body = resp.json()
    assert body["ok"] is True
    return body["data"]


def _err(resp: Any) -> dict[str, Any]:
    """统一错误信封解包（H8）。"""

    body = resp.json()
    assert body["ok"] is False
    assert "error_code" in body and "message" in body
    return body


# ================= P0/P2：健康检查与工程 CRUD =================

def test_health_all_green(client: TestClient) -> None:
    """TC-003：db/model/ffmpeg/依赖全 true，版本号齐全，凭据只给 bool。"""

    d = client.get("/api/health").json()
    assert d["status"] == "ok"
    assert d["db"] is True and d["model"] is True
    assert d["ffmpeg"], "ffmpeg 缺失"
    assert d["port"] == 8787, "H7/N6：只占 8787 一个端口"
    for k in ("version", "model_version", "python", "sherpa_onnx", "numpy", "sqlite", "platform"):
        assert d[k], f"健康检查缺 {k}"
    # R-1：界面右上角靠这个字段显示「v0.3.0 · 397059b」，缺了它就只能退化成只显示版本号。
    # 值本身允许为 None（源码被打包拷走 / 没装 git 时要能优雅退化），但字段必须在。
    assert "git_rev" in d, "健康检查缺 git_rev（界面右上角无法对齐 GitHub 上的那一版）"
    assert d["git_rev"] is None or isinstance(d["git_rev"], str)
    assert isinstance(d["credentials_configured"], bool)
    assert d["queue"]["queue_size"] == 0
    # H6：健康检查绝不回凭据明文
    blob = json.dumps(d, ensure_ascii=False)
    assert FAKE_KEY not in blob and FAKE_AK not in blob and FAKE_SK not in blob


def test_health_checks_tables_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """健康检查只做一次表完整性查询，避免每次探针都重复扫表。"""

    calls = 0
    real = db.check_tables

    def _count() -> dict[str, bool]:
        nonlocal calls
        calls += 1
        return real()

    monkeypatch.setattr(db, "check_tables", _count)
    d = client.get("/api/health").json()
    assert d["status"] == "ok" and calls == 1


def test_health_never_leaks_credentials(client: TestClient, env: dict[str, Any]) -> None:
    """H6：任何 API 响应里都不出现 Settings 中的凭据明文。"""

    for path in ("/api/health", "/api/settings", "/api/projects", "/api/speakers"):
        blob = client.get(path).text
        assert FAKE_KEY not in blob, path
        assert FAKE_SK not in blob, path
        assert FAKE_AK not in blob, path


def test_project_list_and_detail(client: TestClient, pid: str) -> None:
    """工程列表不带 stats（避免 N+1），详情带 stats/match_states/last_task。"""

    d = _data(client.get("/api/projects"))
    assert d["total"] == 1
    item = d["items"][0]
    assert item["id"] == pid
    assert item["name"] == "黄金样本-月会"
    assert "stats" not in item, "列表页不应带 stats"
    assert item["status"] == "completed_need_review"

    full = _data(client.get(f"/api/projects/{pid}"))
    assert full["stats"]["utterance_count"] == UTTERANCES
    assert full["stats"]["word_count"] == WORDS
    assert full["stats"]["char_count"] == CHARS
    assert full["stats"]["speaker_count"] == SPEAKER_GROUPS
    assert full["stats"]["short_seg_count"] == SHORT_SEGS
    assert full["match_states"]["new"] == ENROLLABLE
    assert full["match_states"]["short_follow"] == SHORT_SEGS
    assert full["last_task"] is not None and full["last_task"]["status"] == "succeeded"
    assert full["last_task"]["stage"] == 8
    # T-142：详情页带各阶段耗时（面板据此汇总），数据来自 stage_<n>.json
    assert [s["stage"] for s in full["stages"]] == [3, 4, 5, 6, 7, 8]
    assert all(isinstance(s["elapsed_ms"], int) for s in full["stages"])


def test_project_detail_unknown_is_404(client: TestClient) -> None:
    r = client.get("/api/projects/does-not-exist")
    assert r.status_code == 404
    assert _err(r)["error_code"] == "PROJECT_NOT_FOUND"


def test_project_rename_and_empty_name_rejected(client: TestClient, pid: str) -> None:
    """改名只开放 name 字段；空名 → 400 INVALID_REQUEST（用户可纠正）。"""

    d = _data(client.patch(f"/api/projects/{pid}", json={"name": "九月月会（测试改名）"}))
    assert d["name"] == "九月月会（测试改名）"

    r = client.patch(f"/api/projects/{pid}", json={"name": "   "})
    assert r.status_code == 400
    assert _err(r)["error_code"] == "INVALID_REQUEST"

    # 超长名裁剪到 120，不报错
    long = _data(client.patch(f"/api/projects/{pid}", json={"name": "长" * 300}))
    assert len(long["name"]) == 120

    _data(client.patch(f"/api/projects/{pid}", json={"name": "黄金样本-月会"}))


def test_project_rename_does_not_touch_other_fields(client: TestClient, pid: str) -> None:
    """只允许改 name：传 status/cost_yuan 等敏感字段一律被忽略。"""

    before = _data(client.get(f"/api/projects/{pid}"))
    _data(client.patch(f"/api/projects/{pid}",
                       json={"name": "x", "status": "finalized", "cost_yuan": 999}))
    after = _data(client.get(f"/api/projects/{pid}"))
    assert after["name"] == "x"
    assert after["status"] == before["status"], "status 不可经 PATCH 篡改"
    assert after["cost_yuan"] == before["cost_yuan"], "成本不可经 PATCH 篡改"
    _data(client.patch(f"/api/projects/{pid}", json={"name": before["name"]}))


def test_upload_rejects_unsupported_extension(client: TestClient) -> None:
    """TC-039：坏文件在本地被拦，绝不产生云端调用（也不产生一分钱花费）。

    两道关卡：
      1) 扩展名不在白名单（.txt）→ 上传接口直接 400 AUDIO_UNSUPPORTED，连工程都不建；
      2) 扩展名合法但内容不是音频（伪 mp3）→ 接口 200 建工程，阶段① ffprobe 拦下，
         工程标记 failed + AUDIO_UNSUPPORTED，云端调用为 0。
    """

    r = client.post("/api/projects", files={"file": ("x.txt", b"hello", "text/plain")})
    assert r.status_code == 400
    assert _err(r)["error_code"] == "AUDIO_UNSUPPORTED"

    d = _data(client.post("/api/projects",
                          files={"file": ("fake.mp3", b"not-audio" * 100, "audio/mpeg")}))
    pid2 = d["project"]["id"]
    try:
        # 阶段① 是纯本地 ffprobe，等 worker 把它跑完（最多 20s）
        proj: dict[str, Any] = {}
        for _ in range(40):
            proj = _data(client.get(f"/api/projects/{pid2}"))
            if proj["status"] == "failed":
                break
            time.sleep(0.5)
        assert proj["status"] == "failed", f"伪 mp3 应被判失败，实得 {proj['status']}"
        assert "AUDIO_UNSUPPORTED" in (proj.get("error") or "") or "格式" in (proj.get("error") or "")
        lt = proj.get("last_task") or {}
        assert lt.get("error_code") == "AUDIO_UNSUPPORTED", f"任务错误码异常：{lt}"
        assert lt.get("stage") == 1, "应在阶段① 就被拦下，绝不进②③付费阶段"
    finally:
        client.delete(f"/api/projects/{pid2}")

    costs = _data(client.get("/api/settings/costs"))
    assert costs["total_cost_yuan"] == 0.0, "损坏文件不得产生任何云端花费"
    assert costs["paid_calls"] == 0


def test_upload_accepts_chinese_filename_with_spaces(client: TestClient, env: dict[str, Any]) -> None:
    """TC-038：中文文件名 + 空格 + 括号 → 建工程成功、不阻塞（<1s 返回）。

    ⚠️ 上传只落盘 + 入队即返回，后台 worker 才会真正处理。为了让本用例**绝不触网**
    （真实入队会让 worker 跑到阶段② TOS 上传），这里把 orchestrator.enqueue 替换成
    记录型桩函数：既验证「接口确实入了队、带回了 task_id」，又不产生任何云端调用。
    """

    calls: list[str] = []
    st = client.app.state.vs
    real_enqueue = st.orchestrator.enqueue

    async def _stub_enqueue(project_id: str, **kw: Any) -> str:
        calls.append(project_id)
        return "stub-task-id"

    st.orchestrator.enqueue = _stub_enqueue  # type: ignore[method-assign]
    name = "会议 录音(最终版).wav"
    try:
        t0 = time.monotonic()
        d = _data(client.post("/api/projects",
                              files={"file": (name, _silent_wav(0.3), "audio/wav")}))
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"上传接口应立刻返回，实测 {elapsed:.2f}s"

        proj = d["project"]
        assert proj["name"] == "会议 录音(最终版)", "中文名去扩展名后应原样保留"
        assert proj["source_kind"] == "audio" and proj["source_ext"] == "wav"
        assert d["task_id"] == "stub-task-id"
        assert calls == [proj["id"]], "上传成功后应自动入队（TC-038：不需用户再点一次）"

        new_dir = env["data_dir"] / "projects" / proj["id"]
        assert (new_dir / "source.wav").exists(), "中文/空格文件名应被安全转义为 source.wav"
        assert new_dir.stat().st_size > 0

        r = client.delete(f"/api/projects/{proj['id']}")
        assert r.status_code == 200
        assert not new_dir.exists(), "hard=True 应物理删除工程目录"
    finally:
        st.orchestrator.enqueue = real_enqueue  # type: ignore[method-assign]


def test_upload_rolls_back_db_and_directory_when_enqueue_fails(
    client: TestClient, env: dict[str, Any]
) -> None:
    """建工程后入队失败：DB 行和工程目录都不能留下。"""

    st = client.app.state.vs
    real_enqueue = st.orchestrator.enqueue
    before = {p["id"] for p in _data(client.get("/api/projects?limit=500"))["items"]}

    async def _fail_enqueue(project_id: str, **kw: Any) -> str:
        raise RuntimeError("queue unavailable")

    st.orchestrator.enqueue = _fail_enqueue  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="queue unavailable"):
            client.post(
                "/api/projects",
                files={"file": ("rollback.wav", _silent_wav(0.3), "audio/wav")},
            )
    finally:
        st.orchestrator.enqueue = real_enqueue  # type: ignore[method-assign]

    after = {p["id"] for p in _data(client.get("/api/projects?limit=500"))["items"]}
    assert after == before
    new_dirs = [
        p for p in (Path(env["data_dir"]) / "projects").iterdir()
        if p.is_dir() and p.name not in before
    ]
    assert new_dirs == [], f"入队失败后遗留工程目录：{new_dirs}"


def test_project_soft_delete_marks_archived(client: TestClient, pid: str) -> None:
    """TC-027/TC-060：hard=false 只改状态，逐字稿与声纹关联全部保留。"""

    d = _data(client.get(f"/api/projects/{pid}"))
    assert d["stats"]["utterance_count"] == UTTERANCES

    client.delete(f"/api/projects/{pid}?hard=false")
    db.close_thread_connection()
    db.init_db(client.app.state.vs.settings.db_path)
    row = repo_projects.get_project(pid)
    assert row is not None and row.status == "archived", "软删只改状态"
    assert repo_utterances.project_stats(pid)["utterance_count"] == UTTERANCES

    # 默认列表仍能看到（不做隐式过滤，避免用户以为数据丢了），但可按 status 精确筛
    assert _data(client.get("/api/projects"))["total"] == 1
    assert _data(client.get("/api/projects"))["items"][0]["status"] == "archived"
    assert _data(client.get("/api/projects?status=archived"))["total"] == 1
    assert _data(client.get("/api/projects?status=completed_need_review"))["total"] == 0

    # 复原，供后续用例使用
    repo_projects.set_status(pid, "completed_need_review")
    db.close_thread_connection()
    db.init_db(client.app.state.vs.settings.db_path)
    assert _data(client.get("/api/projects"))["total"] == 1
    assert _data(client.get(f"/api/projects/{pid}"))["status"] == "completed_need_review"


# ================= P2：逐字稿读取 =================

def test_transcript_full_and_karaoke(client: TestClient, pid: str) -> None:
    """TC-030 同源：一次拉全量 352 句 + 词级时间戳 + speaker 汇总。"""

    import time

    t0 = time.monotonic()
    d = _data(client.get(f"/api/projects/{pid}/transcript"))
    elapsed = time.monotonic() - t0
    assert len(d["utterances"]) == UTTERANCES
    assert elapsed < 1.5, f"TC-030：全量逐字稿应 <1.5s，实测 {elapsed:.2f}s"
    assert d["karaoke"] is True
    assert d["project"]["id"] == pid
    assert d["stats"]["word_count"] == WORDS
    assert d["speaker_index"] == {}, "尚未认名 → 无 speaker 索引"

    first = d["utterances"][0]
    assert first["seq"] == 0
    assert first["words"], "词级时间戳缺失"
    w = first["words"][0]
    # 《03》§3.4 契约：紧凑词结构 {"w":字,"s":起,"e":止}（省字段的目的是让 352 句
    # 一次拉全也 <1.5s；前端 transcript.js 直接读 w.w / w.s）
    assert {"w", "s", "e"} == set(w), f"词结构应为 w/s/e，实得 {sorted(w)}"
    assert isinstance(w["w"], str) and w["w"], "词文本为空"
    assert 0 <= w["s"] <= w["e"] <= first["end_ms"] + 50, f"词时间越界：{w}"
    # 句内词时间线单调不回跳（卡拉OK跟随高亮的前提）
    ws = first["words"]
    assert [x["s"] for x in ws] == sorted(x["s"] for x in ws)
    assert first["text"].startswith(ws[0]["w"]) or ws[0]["w"] in first["text"], +        "词与句文本应同源"
    # seq 严格递增（H1：不出现字典序 1,10,2）
    seqs = [u["seq"] for u in d["utterances"]]
    assert seqs == sorted(seqs) and len(set(seqs)) == UTTERANCES
    # 时间线单调（同一 speaker 内不回跳）
    starts = [u["start_ms"] for u in d["utterances"]]
    assert starts == sorted(starts), "逐字稿必须按音频时间线排序"


def test_transcript_degrades_instead_of_failing_when_over_full_limit(
    client: TestClient, pid: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """超过整页上限时只返回前 N 句并明确标注，不让工程详情整体失败。"""

    from src.api import routes_transcript

    monkeypatch.setattr(routes_transcript, "MAX_FULL_TRANSCRIPT", 10)
    r = client.get(f"/api/projects/{pid}/transcript")
    assert r.status_code == 200, r.text
    d = _data(r)
    assert d["degraded"] is True
    assert d["total"] == UTTERANCES
    assert d["loaded"] == 10 and len(d["utterances"]) == 10
    assert d["limit"] == 10
    assert d["utterances"][0]["seq"] == 0


def test_transcript_without_words(client: TestClient, pid: str) -> None:
    """关卡拉OK（words=false）→ 不带词级时间戳，响应更小。"""

    d = _data(client.get(f"/api/projects/{pid}/transcript?words=false"))
    assert d["karaoke"] is False
    assert len(d["utterances"]) == UTTERANCES
    assert "words" not in d["utterances"][0]


def test_utterance_pagination_and_filters(client: TestClient, pid: str) -> None:
    """分页 + speaker_raw / match_state / q 三类筛选；limit 裁剪到 1..1000。"""

    d = _data(client.get(f"/api/projects/{pid}/utterances?offset=10&limit=5"))
    assert len(d["items"]) == 5
    assert d["items"][0]["seq"] == 10
    assert d["limit"] == 5 and d["offset"] == 10
    assert d["total"] == UTTERANCES

    # limit 越界裁剪
    assert _data(client.get(f"/api/projects/{pid}/utterances?limit=0"))["limit"] == 1
    assert _data(client.get(f"/api/projects/{pid}/utterances?limit=99999"))["limit"] == 1000
    assert _data(client.get(f"/api/projects/{pid}/utterances?offset=-5"))["offset"] == 0

    # 按 speaker_raw 筛（数值序，不是字典序）
    g1 = _data(client.get(f"/api/projects/{pid}/utterances?speaker_raw=1&limit=1000"))
    assert g1["items"] and all(u["speaker_raw"] == 1 for u in g1["items"])
    assert len(g1["items"]) == 146

    # 按 match_state 筛
    short = _data(client.get(f"/api/projects/{pid}/utterances?match_state=short_follow&limit=1000"))
    assert len(short["items"]) == SHORT_SEGS
    assert all(u["match_state"] == "short_follow" for u in short["items"])
    assert short["total"] == SHORT_SEGS

    # 全文搜索
    q = _data(client.get(f"/api/projects/{pid}/utterances?q=月会&limit=1000"))
    assert q["items"], "黄金样本必然含「月会」"
    assert all("月会" in u["text"] for u in q["items"])
    assert _data(client.get(f"/api/projects/{pid}/utterances?q=绝不存在的词xyz"))["items"] == []


def test_utterance_view_has_no_embedding(client: TestClient, pid: str) -> None:
    """声纹向量不得随逐字稿出网（体积 + 隐私）：只给 has_segment 标记。"""

    d = _data(client.get(f"/api/projects/{pid}/utterances?limit=3"))
    for u in d["items"]:
        assert "embedding" not in u and "embedding_blob" not in u
        assert isinstance(u["has_segment"], bool)
    blob = client.get(f"/api/projects/{pid}/transcript").text
    assert "embedding_b64" not in blob


# ================= P3：音频 Range / 波形 / 切片 =================

def test_audio_full_stream(client: TestClient, pid: str) -> None:
    """无 Range → 200 全量，Accept-Ranges 恒声明（浏览器 seek 依赖它）。"""

    r = client.get(f"/api/projects/{pid}/audio")
    assert r.status_code == 200
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["content-type"] == "audio/wav"
    assert int(r.headers["content-length"]) > 1024 * 1024
    assert r.content[:4] == b"RIFF" and r.content[8:12] == b"WAVE"


def test_audio_range_requests(client: TestClient, pid: str) -> None:
    """TC-033：Range → 206 + 正确 Content-Range；拖动进度条不断流。"""

    audio_path = Path(str(client.app.state.vs.settings.projects_dir)) / pid / "source.wav"
    disk = audio_path.read_bytes()
    assert len(disk) == 53932110, f"黄金样本音频体积异常：{len(disk)}"

    r0 = client.get(f"/api/projects/{pid}/audio", headers={"Range": "bytes=0-1023"})
    assert r0.status_code == 206
    assert len(r0.content) == 1024
    cr = r0.headers["content-range"]
    assert cr == f"bytes 0-1023/{len(disk)}"
    size = int(cr.split("/")[1])
    assert r0.headers["content-length"] == "1024"
    assert r0.content[:4] == b"RIFF"
    assert r0.content == disk[:1024], "Range 字节必须与磁盘文件逐字节一致"

    # 中段 Range：与全量对应字节完全一致（拖动进度条不断流的前提）
    mid = client.get(f"/api/projects/{pid}/audio", headers={"Range": "bytes=44-4043"})
    assert mid.status_code == 206
    assert mid.headers["content-range"] == f"bytes 44-4043/{size}"
    assert len(mid.content) == 4000
    assert mid.content == disk[44:4044]

    # 开放式 Range：bytes=100- → 到文件末尾
    tail_open = client.get(f"/api/projects/{pid}/audio", headers={"Range": f"bytes={size - 50}-"})
    assert tail_open.status_code == 206
    assert len(tail_open.content) == 50
    assert tail_open.headers["content-range"] == f"bytes {size - 50}-{size - 1}/{size}"
    assert tail_open.content == disk[-50:]

    # 后缀 Range：bytes=-100 → 最后 100 字节
    suffix = client.get(f"/api/projects/{pid}/audio", headers={"Range": "bytes=-100"})
    assert suffix.status_code == 206
    assert suffix.headers["content-range"] == f"bytes {size - 100}-{size - 1}/{size}"
    assert len(suffix.content) == 100
    assert suffix.content == disk[-100:], "后缀区间应等于文件尾部"
    assert suffix.content.endswith(tail_open.content), "两种尾部写法结果必须一致"


def test_audio_range_out_of_bounds_is_416(client: TestClient, pid: str) -> None:
    """越界/畸形 Range → 416 + Content-Range: bytes */size（RFC 7233）。"""

    size = int(client.get(f"/api/projects/{pid}/audio", headers={"Range": "bytes=0-0"})
               .headers["content-range"].split("/")[1])

    for rng in (f"bytes={size}-{size+10}", f"bytes={size+1}-", "bytes=100-50", "bytes=-", "bytes=abc"):
        r = client.get(f"/api/projects/{pid}/audio", headers={"Range": rng})
        assert r.status_code == 416, f"{rng} 应为 416，实得 {r.status_code}"
        assert r.headers["content-range"] == f"bytes */{size}", rng


def test_audio_missing_for_unknown_project(client: TestClient) -> None:
    r = client.get("/api/projects/nope/audio")
    assert r.status_code == 404
    assert _err(r)["error_code"] == "PROJECT_NOT_FOUND"


def test_peaks_clamped_and_cached(client: TestClient, pid: str, env: dict[str, Any]) -> None:
    """TC-037：≤4000 点；下限 64；二次请求命中 peaks.json 缓存文件。"""

    import time

    cache = env["data_dir"] / "projects" / pid / "peaks.json"
    if cache.exists():
        cache.unlink()

    t0 = time.monotonic()
    d = _data(client.get(f"/api/projects/{pid}/peaks"))
    first = time.monotonic() - t0
    assert d["samples"] == 4000
    assert len(d["peaks"]) == 4000
    assert all(0.0 <= p <= 1.0 for p in d["peaks"])
    assert d["duration_ms"] == 1685376
    assert cache.exists(), "首次请求应写缓存文件"

    t1 = time.monotonic()
    d2 = _data(client.get(f"/api/projects/{pid}/peaks"))
    second = time.monotonic() - t1
    assert d2["peaks"] == d["peaks"]
    assert second <= first + 0.2, f"二次请求应走缓存（{first:.3f}s → {second:.3f}s）"

    # 裁剪到 [64, 4000]
    assert _data(client.get(f"/api/projects/{pid}/peaks?samples=1"))["samples"] == 64
    assert _data(client.get(f"/api/projects/{pid}/peaks?samples=10"))["samples"] == 64
    assert _data(client.get(f"/api/projects/{pid}/peaks?samples=99999"))["samples"] == 4000
    assert len(_data(client.get(f"/api/projects/{pid}/peaks?samples=128"))["peaks"]) == 128


def test_segment_slice_fast_and_validated(client: TestClient, pid: str) -> None:
    """TC-036：即时切片首次 <300ms 出声；区间非法 → 400 INVALID_REQUEST。"""

    import time

    t0 = time.monotonic()
    r = client.get(f"/api/projects/{pid}/segment?start=60000&end=63000")
    first = time.monotonic() - t0
    assert r.status_code == 200
    assert r.headers["content-type"] == "audio/wav"
    assert r.content[:4] == b"RIFF"
    # 3s @16k/mono/s16 ≈ 96KB（含 44 字节头）
    assert 90_000 < len(r.content) < 110_000, f"切片长度异常：{len(r.content)}"
    assert first < 0.5, f"TC-036：首次切片应 <300ms（含 HTTP 往返放宽到 500ms），实测 {first:.3f}s"

    t1 = time.monotonic()
    client.get(f"/api/projects/{pid}/segment?start=60000&end=63000")
    assert time.monotonic() - t1 < 1.0

    bad = client.get(f"/api/projects/{pid}/segment?start=5000&end=5000")
    assert bad.status_code == 400
    assert _err(bad)["error_code"] == "INVALID_REQUEST"
    rev = client.get(f"/api/projects/{pid}/segment?start=9000&end=1000")
    assert rev.status_code == 400
    neg = client.get(f"/api/projects/{pid}/segment?start=-1&end=1000")
    assert neg.status_code == 400
    long = client.get(f"/api/projects/{pid}/segment?start=0&end=200000")
    assert long.status_code == 400
    assert "120" in _err(long)["message"]


def test_segment_matches_transcript_timeline(client: TestClient, pid: str) -> None:
    """TC-034 的后端侧：按第 N 句的 start/end 切片，长度与该句时长一致（±100ms）。"""

    d = _data(client.get(f"/api/projects/{pid}/utterances?offset=200&limit=1"))
    u = d["items"][0]
    dur_ms = u["end_ms"] - u["start_ms"]
    r = client.get(f"/api/projects/{pid}/segment", params={"start": u["start_ms"], "end": u["end_ms"]})
    assert r.status_code == 200
    pcm_bytes = len(r.content) - 44
    got_ms = pcm_bytes / (16000 * 2) * 1000
    assert abs(got_ms - dur_ms) < 120, f"切片时长 {got_ms:.0f}ms 与逐字稿 {dur_ms}ms 偏差过大"


def test_events_endpoint_is_sse(client: TestClient, pid: str) -> None:
    """TC-061/TC-063：SSE 端点 MIME 正确、首帧带 retry、Last-Event-ID 能补发缓冲事件。

    做法：先往事件总线塞两条事件（第二条带 done=True），再以 Last-Event-ID: 0 打开流。
    路由会先补发缓冲事件，遇到 done 后主动收尾关流 —— 这样断言是**确定性终止**的
    （否则空流会一直挂着等新事件）。
    """

    from src.constants import Stage
    from src.pipeline.events import make_event

    st = client.app.state.vs
    st.bus.clear(pid)
    st.bus.publish(make_event(pid, "task-sse", Stage.SEGMENT, 0.5, {"note": "补发帧"}))
    st.bus.publish(make_event(pid, "task-sse", Stage.CLEANUP, 1.0, {"done": True}))

    with client.stream(
        "GET", f"/api/projects/{pid}/events", headers={"Last-Event-ID": "0"}
    ) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers.get("cache-control") == "no-cache"
        body = "".join(r.iter_text())

    assert body.startswith("retry:"), f"首帧应为 retry 提示，实得 {body[:60]!r}"
    assert "event: progress" in body
    assert '"seq": 1' in body and '"seq": 2' in body, "两条缓冲事件都应被补发"
    assert '"stage": 5' in body and '"stage": 8' in body
    assert '"done": true' in body
    assert body.rstrip().endswith(": stream-end"), "终态后应发收尾帧让前端关连接"
    # 进度值必须落在该阶段的 STAGE_PROGRESS 区间内（TC-061 的口径一致性）
    for line in body.splitlines():
        if line.startswith("data: "):
            payload = json.loads(line[6:])
            assert 0.0 <= payload["progress"] <= 1.0
            assert payload["stage_label"], "阶段中文名缺失"

    # 只补发比 Last-Event-ID 更新的：给 1 → 只剩 seq=2
    st.bus.clear(pid)
    st.bus.publish(make_event(pid, "task-sse2", Stage.MATCH, 0.0, {}))
    st.bus.publish(make_event(pid, "task-sse2", Stage.CLEANUP, 1.0, {"done": True}))
    with client.stream(
        "GET", f"/api/projects/{pid}/events", headers={"Last-Event-ID": "1"}
    ) as r2:
        body2 = "".join(r2.iter_text())
    assert '"seq": 1' not in body2 and '"seq": 2' in body2, "Last-Event-ID 续传应跳过旧事件"

    assert client.get("/api/projects/nope/events").status_code == 404


# ================= P4/P5：说话人卡片与标注认名 =================

# 本文件的用例是**有状态顺序**的（先认名 → 再改派 → 再合并 → 最后导出导入），
# 因此用一个模块级字典在用例间传递 speaker_id，避免每个用例重复建档。
STATE: dict[str, Any] = {}


def _cards(client: TestClient, pid: str) -> dict[str, Any]:
    return _data(client.get(f"/api/projects/{pid}/speakers"))


def _card(client: TestClient, pid: str, raw: int) -> dict[str, Any]:
    got = [c for c in _cards(client, pid)["cards"] if c["speaker_raw"] == raw]
    assert got, f"卡片里没有 speaker_raw={raw}"
    return got[0]


def test_speaker_cards_are_three_state(client: TestClient, pid: str) -> None:
    """TC-051/TC-042 后端侧：6 张卡片，空库时全部 new；代表片段 ≤3 且带试听标记。"""

    d = _cards(client, pid)
    assert d["project_id"] == pid
    assert len(d["cards"]) == SPEAKER_GROUPS
    assert d["pending_count"] == ENROLLABLE, "空库首跑：240 个可建库片段全部待标注"
    assert d["match_states"]["new"] == ENROLLABLE
    assert d["match_states"]["short_follow"] == SHORT_SEGS
    assert d["match_states"]["auto"] == 0 and d["match_states"]["candidate"] == 0

    per_raw = {c["speaker_raw"]: c for c in d["cards"]}
    assert sorted(per_raw) == [1, 2, 3, 4, 5, 6], "speaker_raw 必须数值序"
    # 黄金样本的分组规模（与 TC-019~TC-026 同源）
    assert [(r, per_raw[r]["utterance_count"], per_raw[r]["enrollable_count"])
            for r in sorted(per_raw)] == [
        (1, 146, 105), (2, 46, 26), (3, 7, 7), (4, 115, 72), (5, 7, 6), (6, 31, 24),
    ]

    for c in d["cards"]:
        assert c["match_state"] == "new", "空库时不该出现 auto/candidate"
        assert c["speaker_id"] is None and c["name"] is None
        assert c["candidates"] == [] and c["confidence"] is None
        assert c["color"].startswith("#") and len(c["color"]) == 7
        assert 0 < len(c["representatives"]) <= 3, "代表片段最多 3 条（T-043）"
        assert c["duration_ms"] > 0 and c["first_ms"] < c["last_ms"]
        for rep in c["representatives"]:
            assert {"utterance_id", "start_ms", "end_ms", "duration_ms", "text",
                    "has_segment"} <= set(rep)


def test_resolve_rejects_bad_input(client: TestClient, pid: str) -> None:
    """标注接口的入参关卡：缺 name / 缺 speaker_id / 未知编号 / 单句缺 uid → 400。"""

    url = f"/api/projects/{pid}/speakers/1/resolve"
    r = client.post(url, json={"action": "new", "consent": True})
    assert r.status_code == 400 and _err(r)["error_code"] == "INVALID_REQUEST"
    assert "name" in _err(r)["message"]

    r = client.post(url, json={"action": "new", "name": "   ", "consent": True})
    assert r.status_code == 400, "全空白姓名等同缺 name"

    r = client.post(url, json={"action": "confirm", "consent": True})
    assert r.status_code == 400 and "speaker_id" in _err(r)["message"]

    r = client.post(url, json={"action": "new", "name": "谁", "apply_all": False, "consent": True})
    assert r.status_code == 400 and "utterance_id" in _err(r)["message"]

    r = client.post(f"/api/projects/{pid}/speakers/99/resolve",
                    json={"action": "new", "name": "谁", "consent": True})
    assert r.status_code == 400 and "99" in _err(r)["message"]

    r = client.post(url, json={"action": "随便"})
    assert r.status_code == 400, "action 白名单外的值必须被拒"

    # 关卡必须真的挡住：一个人都没建出来
    assert _data(client.get("/api/speakers"))["total"] == 0


def test_resolve_rejects_utterance_from_another_speaker_group(
    client: TestClient, pid: str
) -> None:
    """单句 resolve 的 URL raw 与 body uid 必须属于同一组，否则会改错人的句子。"""

    other = repo_utterances.rows_by_speaker_raw(pid, 2)[0]
    before = repo_utterances.get(other.id)
    assert before is not None

    r = client.post(
        f"/api/projects/{pid}/speakers/1/resolve",
        json={
            "action": "unassign",
            "apply_all": False,
            "utterance_id": other.id,
        },
    )
    assert r.status_code == 400, r.text
    err = _err(r)
    assert err["error_code"] == "INVALID_REQUEST"
    assert "不属于说话人 1" in err["message"]
    assert "实际为 2" in err["message"]

    after = repo_utterances.get(other.id)
    assert after is not None
    assert (
        after.speaker_id,
        after.match_state,
        bool(after.corrected),
        after.speaker_raw,
    ) == (
        before.speaker_id,
        before.match_state,
        bool(before.corrected),
        before.speaker_raw,
    ), "校验失败时不得改动任何句子"


def test_resolve_new_enrolls_and_rejects_duplicate_name(client: TestClient, pid: str) -> None:
    """T-045 + TC-056：建档 → center_version=1、样本 ≤12、整组 146 句同步；同名 409。"""

    d = _data(client.post(f"/api/projects/{pid}/speakers/1/resolve",
                          json={"action": "new", "name": "张三月会", "note": "月会主讲",
                                "consent": True}))
    sid = d["speaker_id"]
    STATE["zhang"] = sid
    assert d["action"] == "new" and d["name"] == "张三月会"
    assert d["applied"] == 146, "整组应用（TC-057：N 段同步更新）"
    assert d["samples"] == 12, "建库样本封顶 12 段（防止声纹库线性膨胀）"

    sp = _data(client.get(f"/api/speakers/{sid}"))
    assert sp["center_version"] == 1 and sp["sample_count"] == 12
    assert sp["total_dur_ms"] > 0 and sp["archived"] is False
    assert sp["note"] == "月会主讲"
    assert sp["first_seen_project"] == pid and sp["last_seen_project"] == pid
    assert len(sp["samples"]) == 12
    assert all(s["source"] == "user_created" for s in sp["samples"])

    # 组内结论已落库
    card = _card(client, pid, 1)
    assert card["match_state"] == "auto" and card["speaker_id"] == sid
    assert card["named_count"] == 146

    # TC-056：同名活跃档案唯一
    r = client.post(f"/api/projects/{pid}/speakers/4/resolve",
                    json={"action": "new", "name": "张三月会", "consent": True})
    assert r.status_code == 409
    e = _err(r)
    assert e["error_code"] == "DUPLICATE_SPEAKER_NAME"
    assert "张三月会" in e["message"] and "合并" in e["message"]
    assert _data(client.get("/api/speakers"))["total"] == 1, "重复建档不得产生第二条"


def test_confirm_writes_back_center_incrementally(client: TestClient, pid: str) -> None:
    """TC-049 + v0.32 确认闸门：确认候选 → 增量写回中心。

    ⚠️ v0.32 起这条的语义变了。旧实现把 raw=3 的 7 句**无条件**写进张三的中心
    （样本 12 → 19），下一条 test_resolve_unassign_revokes_samples 正是拿这 7 句当
    「误判样本」验证撤销能救回来 —— 旧契约实际上把「污染写进中心」当成了正确行为。

    实测黄金样本里 raw=3 与 raw=1 是**两个不同的人**：组中心余弦 0.461、逐句对 raw=1
    中心只有 0.317~0.443。闸门（与本人中心余弦 < outlier_cos=0.50 不入库）现在把它们
    全部拦在库外 —— 这正是用户诉求：「听了几句没问题就整组确认，后段混了别人我可能没听到」。
    认名结论照写（句子仍归属他），只是不再污染声纹库。
    """

    sid = str(STATE["zhang"])
    old = repo_speakers.get_speaker(sid)
    assert old is not None
    old_center, old_ver, old_dur = old.center.copy(), old.center_version, old.total_dur_ms
    old_samples = old.sample_count

    d = _data(client.post(f"/api/projects/{pid}/speakers/3/resolve",
                          json={"action": "confirm", "speaker_id": sid, "consent": True}))
    assert d["action"] == "confirm" and d["speaker_id"] == sid and d["name"] == "张三月会"
    assert d["applied"] == 7 and d["match_state"] == "auto"
    # 认名照写：闸门只管声纹库，不改句子归属
    card = _card(client, pid, 3)
    assert card["match_state"] == "auto" and card["speaker_id"] == sid
    assert card["named_count"] == 7

    # 闸门：raw=3 不是张三的声音，7 句全部拦下，且明细给得出来
    assert len(d["gate_blocked"]) == 7, "raw=3 与 raw=1 是两个人，必须全部拦下"
    assert d["enrolled_samples"] == 0
    assert all(0.0 <= b["own_cos"] < d["gate_cos"] for b in d["gate_blocked"])
    assert d["gate_cos"] == 0.50

    db.close_thread_connection()
    db.init_db(client.app.state.vs.settings.db_path)
    new = repo_speakers.get_speaker(sid)
    assert new is not None
    # 一句都没通过闸门 → 没有可信中心可写，中心与样本都不变（这正是「拦住污染」的结果）
    assert new.center_version == old_ver, "全被拦下时不该动中心"
    assert new.sample_count == old_samples, "全被拦下时不该入库任何样本"
    assert new.total_dur_ms == old_dur
    assert bool((old_center == new.center).all()), "中心不该被污染"
    norm = float(np.linalg.norm(new.center))
    assert abs(norm - 1.0) < 1e-6, f"中心必须是单位向量，实得模长 {norm}"
    STATE["confirm_dur"] = new.total_dur_ms


def test_resolve_unassign_revokes_samples(client: TestClient, pid: str) -> None:
    """TC-050 误判保护：撤销认名 → 组回到 new，误入库样本 revoked，中心重算恢复。"""

    sid = str(STATE["zhang"])
    before = repo_speakers.get_speaker(sid)
    assert before is not None
    assert before.sample_count == 12, "v0.32 闸门把 raw=3 全拦下了，没有误入库的样本"

    d = _data(client.post(f"/api/projects/{pid}/speakers/3/resolve",
                          json={"action": "unassign"}))
    assert d["action"] == "unassign" and d["speaker_raw"] == 3
    # 闸门从源头拦住了污染，所以这里没有样本要撤 —— 撤销路径本身仍必须把组放回 new
    assert d["revoked_samples"] == 0

    db.close_thread_connection()
    db.init_db(client.app.state.vs.settings.db_path)
    after = repo_speakers.get_speaker(sid)
    assert after is not None
    assert after.sample_count == 12, "重算只统计 revoked=0"
    assert abs(float(np.linalg.norm(after.center)) - 1.0) < 1e-6

    card = _card(client, pid, 3)
    assert card["match_state"] == "new" and card["speaker_id"] is None
    assert card["named_count"] == 0
    states = _cards(client, pid)["match_states"]
    # bulk_update 覆盖整组（含短片段）：raw1 全部 146 句转 auto 后，
    # new = 240 - 105(raw1 可建库) = 135；raw3 撤销回来仍是这 135（confirm 前后对称）
    assert states["auto"] == 146 and states["new"] == 135
    assert _cards(client, pid)["pending_count"] == 135


def test_second_speaker_and_single_utterance_reassign(client: TestClient, pid: str) -> None:
    """TC-057：建第二个人 + 单句改派 → manual/corrected，原主样本 revoked 且中心重算。"""

    d = _data(client.post(f"/api/projects/{pid}/speakers/2/resolve",
                          json={"action": "new", "name": "李四", "color": "#10B981",
                                "consent": True}))
    li = d["speaker_id"]
    STATE["li"] = li
    assert d["applied"] == 46 and d["samples"] == 12
    sp = _data(client.get(f"/api/speakers/{li}"))
    assert sp["color"] == "#10B981", "建档时可指定配色（跨工程一致）"

    zhang = str(STATE["zhang"])
    zsp = _data(client.get(f"/api/speakers/{zhang}"))
    victim = zsp["samples"][0]["utterance_id"]  # 这条曾被自动入库为张三的样本
    zver = zsp["center_version"]

    u = _data(client.patch(f"/api/projects/{pid}/utterances/{victim}",
                           json={"speaker_id": li}))
    assert u["id"] == victim and u["speaker_id"] == li
    assert u["match_state"] == "manual" and u["corrected"] is True

    db.close_thread_connection()
    db.init_db(client.app.state.vs.settings.db_path)
    zrow = repo_speakers.get_speaker(zhang)
    assert zrow is not None
    assert zrow.sample_count == 11, "被改走的句子对应的样本必须 revoked"
    assert zrow.center_version == zver + 1, "剔除后整体重算中心（不做逆向减法）"
    assert repo_speakers.revoke_by_utterance(victim) == 0, "同一条不会重复 revoke"

    # 关卡：未知 uid / 空 body / 归档人员
    r = client.patch(f"/api/projects/{pid}/utterances/nope", json={"speaker_id": li})
    assert r.status_code == 400 and _err(r)["error_code"] == "INVALID_REQUEST"
    r = client.patch(f"/api/projects/{pid}/utterances/{victim}", json={})
    assert r.status_code == 400 and "字段" in _err(r)["message"]
    r = client.patch(f"/api/projects/{pid}/utterances/{victim}", json={"speaker_id": "gone"})
    assert r.status_code == 404 and _err(r)["error_code"] == "SPEAKER_NOT_FOUND"

    # 只改文字：不动 match_state（校对场景）
    u2 = _data(client.patch(f"/api/projects/{pid}/utterances/{victim}",
                            json={"text": "  改过的文字  "}))
    assert u2["text"] == "改过的文字"
    assert u2["match_state"] == "manual"


def test_rebuild_speaker_center(client: TestClient, pid: str) -> None:
    """DR3 漂移修复：从有效样本全量重算，cos(old,new) ≈ 1 且 center_version +1。"""

    zhang = str(STATE["zhang"])
    before = repo_speakers.get_speaker(zhang)
    assert before is not None
    d = _data(client.post(f"/api/speakers/{zhang}/rebuild"))
    assert d["speaker_id"] == zhang and d["samples"] == 11
    assert d["center_version"] == before.center_version + 1
    assert d["cos_old_new"] >= 0.999, "连续两次重算结果应当一致"

    db.close_thread_connection()
    db.init_db(client.app.state.vs.settings.db_path)
    after = repo_speakers.get_speaker(zhang)
    assert after is not None
    assert cos(before.center, after.center) >= 0.999
    assert abs(float(np.linalg.norm(after.center)) - 1.0) < 1e-6

    r = client.post("/api/speakers/nope/rebuild")
    assert r.status_code == 404 and _err(r)["error_code"] == "SPEAKER_NOT_FOUND"


def test_merge_speakers_moves_samples_and_reassigns(client: TestClient, pid: str) -> None:
    """TC-058 人员合并（R9）：样本迁移 → 整体重算中心 → 全局重指向 → 被并方归档。"""

    zhang, li = str(STATE["zhang"]), str(STATE["li"])
    db.close_thread_connection()
    db.init_db(client.app.state.vs.settings.db_path)
    expect_moved = repo_speakers.sample_count(li)
    expect_utts = repo_utterances.count_by_project(pid, speaker_id=li)
    li_center = rebuild_centroid(repo_speakers.list_samples(li))
    zhang_samples_before = repo_speakers.list_samples(zhang)
    li_samples_before = repo_speakers.list_samples(li)

    r = client.post("/api/speakers/merge", json={"source_id": li, "target_id": zhang})
    assert r.status_code == 200, r.text
    d = _data(r)
    assert d["source_id"] == li and d["target_id"] == zhang
    assert d["moved_samples"] == expect_moved > 0
    assert d["reassigned_utterances"] == expect_utts
    assert d["target"]["archived"] is False

    db.close_thread_connection()
    db.init_db(client.app.state.vs.settings.db_path)
    # 被并方：归档但保留历史关联（软删除，F6）
    src = repo_speakers.get_speaker(li)
    assert src is not None and src.archived is True
    assert repo_speakers.list_samples(li) == [], "样本已全部迁走"
    assert repo_utterances.count_by_project(pid, speaker_id=li) == 0

    # 目标方：合并后的中心 ≈ 直接用全样本算的结果（TC-058 的 cos ≥ 0.999）
    dst = repo_speakers.get_speaker(zhang)
    assert dst is not None
    all_samples = zhang_samples_before + li_samples_before
    assert len(all_samples) == dst.sample_count
    assert cos(dst.center, rebuild_centroid(all_samples)) >= 0.999
    assert abs(float(np.linalg.norm(dst.center)) - 1.0) < 1e-6
    # 李四的中心也应被吸收进来（同人合并 → 中心不该跳远）
    assert cos(dst.center, li_center) > 0.5

    # 关卡：自并自 / 不存在的人
    r = client.post("/api/speakers/merge", json={"source_id": zhang, "target_id": zhang})
    assert r.status_code == 400 and "自己" in _err(r)["message"]
    r = client.post("/api/speakers/merge", json={"source_id": zhang, "target_id": "gone"})
    assert r.status_code == 404


def test_patch_speaker_and_archive_listing(client: TestClient, pid: str) -> None:
    """T-049 + TC-056：改名/备注/配色；归档后默认列表不显示，include_archived 可见。"""

    zhang, li = str(STATE["zhang"]), str(STATE["li"])
    d = _data(client.patch(f"/api/speakers/{zhang}",
                           json={"name": "张三", "note": "总经理", "color": "#F59E0B"}))
    assert d["name"] == "张三" and d["note"] == "总经理" and d["color"] == "#F59E0B"
    assert d["id"] == zhang

    # 同名唯一约束只覆盖「活跃」档案（《01》§6.5）：李四已在合并时归档，
    # 其名字可以被复用；对活跃档案的 409 已在 resolve-new 用例中验证
    d2 = _data(client.patch(f"/api/speakers/{zhang}", json={"name": "李四"}))
    assert d2["name"] == "李四", "归档档案的名字允许被复用"
    _data(client.patch(f"/api/speakers/{zhang}", json={"name": "张三"}))
    r = client.patch(f"/api/speakers/{zhang}", json={"name": "  "})
    assert r.status_code == 400 and "姓名" in _err(r)["message"]
    r = client.patch("/api/speakers/nope", json={"name": "谁"})
    assert r.status_code == 404

    # 归档（李四已在合并时归档，这里验证 DELETE 幂等 + 列表口径）
    d = _data(client.delete(f"/api/speakers/{li}"))
    assert d["archived"] == li
    active = _data(client.get("/api/speakers"))
    assert active["total"] == 1 and active["items"][0]["id"] == zhang
    assert all(not i["archived"] for i in active["items"])
    everything = _data(client.get("/api/speakers?include_archived=true"))
    assert everything["total"] == 2
    assert {i["name"] for i in everything["items"]} == {"张三", "李四"}
    r = client.get("/api/speakers/nope")
    assert r.status_code == 404


def test_sample_audio_is_playable_wav(client: TestClient, pid: str) -> None:
    """T-044 试听对比：样本音频从来源工程即时切片，返回合法 wav。"""

    zhang = str(STATE["zhang"])
    sp = _data(client.get(f"/api/speakers/{zhang}"))
    assert sp["samples"], "建档后必须有样本"
    sample = sp["samples"][0]
    r = client.get(f"/api/speakers/{zhang}/samples/{sample['id']}/audio")
    assert r.status_code == 200, r.text[:200]
    assert r.headers["content-type"].startswith("audio/wav")
    assert r.content[:4] == b"RIFF" and r.content[8:12] == b"WAVE"
    # 时长与样本登记时长一致（±150ms，ffmpeg 切片按帧对齐）
    pcm = len(r.content) - 44
    got_ms = pcm / (16000 * 2) * 1000
    assert abs(got_ms - sample["duration_ms"]) < 150, f"{got_ms:.0f} vs {sample['duration_ms']}"

    r = client.get(f"/api/speakers/{zhang}/samples/nope/audio")
    assert r.status_code == 404


def test_merge_hints_not_false_positive(client: TestClient, pid: str) -> None:
    """TC-059 / TC-046：黄金样本 6 个中心两两 cos ≈0.659 < 0.85 → 合并提示数为 0。"""

    d = _data(client.get(f"/api/projects/{pid}/merge-hints"))
    assert d["project_id"] == pid and d["count"] == 0 and d["hints"] == []
    r = client.get("/api/projects/nope/merge-hints")
    assert r.status_code == 404 and _err(r)["error_code"] == "PROJECT_NOT_FOUND"


def test_project_status_transitions_to_finalized(client: TestClient, pid: str) -> None:
    """TC-060：标注完（无 candidate/new）→ finalized；改标注后可回到待复核。"""

    assert _data(client.get(f"/api/projects/{pid}"))["status"] == "completed_need_review"
    # 先把早前用例里被撤销的 raw3 认回张三，再处理剩下三组
    _data(client.post(f"/api/projects/{pid}/speakers/3/resolve",
                      json={"action": "confirm", "speaker_id": str(STATE["zhang"]),
                            "consent": True}))
    for raw, name in ((4, "王五"), (5, "赵六"), (6, "钱七")):
        d = _data(client.post(f"/api/projects/{pid}/speakers/{raw}/resolve",
                              json={"action": "new", "name": name, "consent": True}))
        assert d["applied"] > 0 and d["samples"] > 0
        STATE[name] = d["speaker_id"]

    cards = _cards(client, pid)
    assert cards["pending_count"] == 0, f"仍有待标注：{cards['match_states']}"
    assert _data(client.get(f"/api/projects/{pid}"))["status"] == "finalized"
    assert _data(client.get("/api/projects?status=finalized"))["total"] == 1
    assert len(_data(client.get("/api/speakers"))["items"]) == 4

    # 撤销一组 → 回到待复核（状态可来回流转，不是单向门）
    _data(client.post(f"/api/projects/{pid}/speakers/6/resolve", json={"action": "unassign"}))
    assert _cards(client, pid)["pending_count"] > 0
    assert _data(client.get(f"/api/projects/{pid}"))["status"] == "completed_need_review"
    # 再认回来 → 重新 finalized
    _data(client.post(f"/api/projects/{pid}/speakers/6/resolve",
                      json={"action": "confirm", "speaker_id": str(STATE["钱七"]),
                            "consent": True}))
    assert _data(client.get(f"/api/projects/{pid}"))["status"] == "finalized"


# ================= P5：任务进度 / 重试 / 取消 =================

def test_progress_snapshot_shape(client: TestClient, pid: str) -> None:
    """TC-063：进度快照 = 工程状态 + 最近任务 + 最后事件 + 队列长度（重连首屏）。"""

    snap = _data(client.get(f"/api/projects/{pid}/progress"))
    assert snap["project_id"] == pid
    assert snap["project_status"] == "finalized"
    assert {"task", "last_event", "queue_size"} <= set(snap)
    assert "jobs" in snap and "pipeline" in snap["jobs"]
    assert snap["queue_size"] == 0
    task = snap["task"]
    assert task is not None and task["status"] == "succeeded"
    assert {"id", "stage", "stage_label", "progress", "status", "error_code",
            "error", "poll_count", "started_at", "kind", "project_id",
            "execution_state"} <= set(task)
    by_id = _data(client.get(f"/api/tasks/{task['id']}"))
    assert by_id["id"] == task["id"] and by_id["kind"] == "pipeline"

    r = client.get("/api/projects/nope/progress")
    assert r.status_code == 404 and _err(r)["error_code"] == "PROJECT_NOT_FOUND"


def test_retry_reuses_archive_and_never_repays(client: TestClient, pid: str) -> None:
    """TC-064 省钱规则：stage_3.json + asr_raw.json 都在 → 重试直接从阶段④开始。

    用打桩替换 orchestrator._execute：worker 会立刻消费重试任务，
    桩保证绝不真跑流水线（真跑会重算 match，污染后续用例的既定状态）。
    """

    st = client.app.state.vs
    task = _data(client.get(f"/api/projects/{pid}/progress"))["task"]
    assert task is not None

    executed: list[str] = []
    orig = st.orchestrator._execute

    async def stub(task_id: str) -> None:
        executed.append(task_id)

    st.orchestrator._execute = stub  # type: ignore[method-assign]
    try:
        d = _data(client.post(f"/api/tasks/{task['id']}/retry"))
        assert d["old_task_id"] == task["id"]
        assert d["project_id"] == pid
        assert d["task_id"] and d["task_id"] != task["id"]
        assert d["stage"] == 4, "云端结果已归档 → 跳过 ①②③（P-2：绝不重复付费）"
        # worker 在 portal 线程的事件循环里消费打桩任务；稍等即可确认被桩吃掉
        deadline = time.time() + 3.0
        while not executed and time.time() < deadline:
            time.sleep(0.05)
        assert executed == [d["task_id"]], "重试任务必须被桩消费，而非真跑流水线"
    finally:
        st.orchestrator._execute = orig  # type: ignore[method-assign]

    # 桩替掉了 _execute，这条任务行会一直停在 running。后续用例的启动恢复（S5 T-151）
    # 会把它当真事续跑 —— 那会重算 match，污染之后用例的既定状态。这里按真跑同口径收尾。
    db.close_thread_connection()
    db.init_db(st.settings.db_path)
    repo_projects.finish_task(d["task_id"], TaskStatus.SUCCEEDED)

    r = client.post("/api/tasks/nope/retry")
    assert r.status_code == 404 and _err(r)["error_code"] == "TASK_NOT_FOUND"


def test_cancel_task_marks_cancelled(client: TestClient, pid: str) -> None:
    """T-064：取消运行中任务 → cancelled；未知任务 → 404。"""

    st = client.app.state.vs
    db.close_thread_connection()
    db.init_db(st.settings.db_path)
    row = repo_projects.create_task(tid=new_id(), project_id=pid, stage=5)

    d = _data(client.post(f"/api/tasks/{row.id}/cancel"))
    assert d["task_id"] == row.id and d["cancelled"] is True

    db.close_thread_connection()
    db.init_db(st.settings.db_path)
    after = repo_projects.get_task(row.id)
    assert after is not None and after.status == "cancelled"

    r = client.post("/api/tasks/nope/cancel")
    assert r.status_code == 404 and _err(r)["error_code"] == "TASK_NOT_FOUND"


def test_startup_reconcile_marks_orphan_running_task_interrupted(
    client: TestClient, pid: str
) -> None:
    """启动对账（S5 T-151/TC-171/172）：遗留 running → **interrupted**（不是 failed），
    工程留在 processing 等续跑；succeeded 不受影响；二次调用归零。

    背景：任务只活在进程内队列里，进程异常退出后 tasks 会永远停在 running、
    工程卡在 processing，前端进度页转圈且重试按钮不出现。用户没做错事、
    也不是运行的错，所以标「中断」并由 AppState 自动续跑（有归档则零付费）。
    返回的 rows 就是续跑所需的凭证，调用方直接拿去重新入队。
    """

    st = client.app.state.vs
    db.close_thread_connection()
    db.init_db(st.settings.db_path)
    before_status = repo_projects.get_project(pid)
    assert before_status is not None
    restore_status = before_status.status
    orphan = repo_projects.create_task(tid=new_id(), project_id=pid, stage=6)
    repo_projects.set_status(pid, "processing")
    done = repo_projects.create_task(tid=new_id(), project_id=pid, stage=8)
    repo_projects.finish_task(done.id, TaskStatus.SUCCEEDED)

    recon = repo_projects.reconcile_interrupted()
    assert recon["tasks"] == 1 and recon["projects"] == 1
    assert [r["id"] for r in recon["rows"]] == [orphan.id], "rows 要带够续跑信息"
    row = recon["rows"][0]
    assert row["project_id"] == pid and row["stage"] == 6
    assert {"kind", "ref_id", "asr_task_id", "tos_key"} <= set(row), "断点续跑靠这几个字段"

    db.close_thread_connection()
    db.init_db(st.settings.db_path)
    after = repo_projects.get_task(orphan.id)
    assert after is not None and after.status == "interrupted"
    assert after.error_code == "INTERRUPTED" and after.finished_at
    untouched = repo_projects.get_task(done.id)
    assert untouched is not None and untouched.status == "succeeded"
    proj = repo_projects.get_project(pid)
    assert proj is not None and proj.status == "processing", "中断不是失败：工程等续跑"
    assert proj.error is None, "被中断的工程不该挂着一句吓人的错误"

    again = repo_projects.reconcile_interrupted()
    assert again == {"tasks": 0, "projects": 0, "rows": []}

    # 还原工程状态（保持进入时的值），供后续用例继续使用
    repo_projects.set_status(pid, restore_status)


# ============ P5：优化点 —— 逐字稿导出 / 重新认名 / 声纹物理删除 ============

def test_export_transcript_txt_and_pdf(client: TestClient, pid: str, tmp_path: Path) -> None:
    """优化点2：全篇逐字稿导出 txt/pdf，文件名 = 工程名，中文可被提取。

    PDF 走纯标准库写出器（非嵌入 STSong-Light）：这里除字节头外还用
    pdftotext 验一次「中文真的能被读出来」—— ToUnicode CMap 漏写的话
    文件照样合法，但复制/搜索全是空白，属于最难发现的哑故障。
    """

    r = client.get(f"/api/projects/{pid}/export/transcript.txt")
    assert r.status_code == 200, r.text[:300]
    assert r.headers["content-type"].startswith("text/plain")
    disposition = unquote(r.headers["content-disposition"])
    # 中文文件名走 RFC 6266 的 filename*=UTF-8''（不是带引号的 filename=）
    assert disposition.startswith("attachment; filename*=UTF-8''"), disposition
    assert "黄金样本-月会.txt" in disposition, disposition
    body = r.content.decode("utf-8")
    assert body.startswith("黄金样本-月会\n\n")
    # 行格式：「说话人 [起 → 止] 文本」，且含用户校准过的那句
    assert "改过的文字" in body
    lines = [x for x in body.splitlines() if x.strip()][1:]
    assert len(lines) == UTTERANCES, "逐字稿导出必须是全篇，不分页不截断"
    assert "→" in lines[0] and "[" in lines[0], lines[0]

    r2 = client.get(f"/api/projects/{pid}/export/transcript.pdf")
    assert r2.status_code == 200, r2.text[:300]
    assert r2.headers["content-type"] == "application/pdf"
    assert "黄金样本-月会" in unquote(r2.headers["content-disposition"])
    assert r2.content.startswith(b"%PDF") and b"%%EOF" in r2.content[-32:]

    pdftotext = shutil.which("pdftotext")
    if not pdftotext:
        pytest.skip("未安装 pdftotext，跳过 PDF 文本提取校验")
    pdf_path = tmp_path / "out.pdf"
    pdf_path.write_bytes(r2.content)
    got = subprocess.run([pdftotext, str(pdf_path), "-"],
                         capture_output=True, check=True).stdout.decode("utf-8")
    assert "张三" in got and "改过的文字" in got, got[:400]
    assert "黄金样本-月会" in got, "标题页眉必须可提取"

    r3 = client.get("/api/projects/nope/export/transcript.txt")
    assert r3.status_code == 404 and _err(r3)["error_code"] == "PROJECT_NOT_FOUND"


def test_rematch_is_noop_when_every_group_named(client: TestClient, pid: str) -> None:
    """优化点3 的守门语义：所有组都已认名时，重新认名不得改动任何东西。

    这是「重载」而不是「重跑」—— 用户已经确认过的结果一旦被机器翻盘，
    finalized 的工程会退回待复核，等于把人做过的活推翻，比不做更糟。
    """

    zhang = str(STATE["zhang"])
    victim = _data(client.get(f"/api/projects/{pid}/utterances?match_state=manual&limit=10"))
    assert victim["total"] == 1, f"此刻应只有 1 句手动改派：{victim['items']}"
    v = victim["items"][0]
    before = _cards(client, pid)["match_states"]
    assert before["new"] == 0 and before["candidate"] == 0

    d = _data(client.post(f"/api/projects/{pid}/rematch"))
    assert d["groups"] == SPEAKER_GROUPS and d["library_size"] == 4
    assert d["open_groups"] == 0, "6 组全部有主，不该重认任何一组"
    assert d["skipped_groups"] == SPEAKER_GROUPS
    assert d["auto_named_groups"] == 0
    assert d["states"] == before, "状态分布必须一字不变"

    after = _data(client.get(f"/api/projects/{pid}/utterances?match_state=manual&limit=10"))
    a = after["items"][0]
    assert a["id"] == v["id"] and a["text"] == "改过的文字" == v["text"]
    assert a["corrected"] is True and a["speaker_id"] == zhang
    assert _data(client.get(f"/api/projects/{pid}"))["status"] == "finalized"

    r = client.post("/api/projects/nope/rematch")
    assert r.status_code == 404 and _err(r)["error_code"] == "PROJECT_NOT_FOUND"


def test_purge_speaker_resets_utterances_then_rematch_and_restore(
    client: TestClient, pid: str
) -> None:
    """优化点4 + 优化点3 联动：物理删除 → 引用清零 → 重新认名 → 恢复原状。

    删除是**物理**的（连样本一起没），所以外键 RESTRICT 会挡住直接 DELETE，
    必须先把全部工程里指向它的句子退回「未标识」（utterances.speaker_id 的外键
    没有 ON DELETE 动作）。这一步的连带影响是：
    工程会多出 new 而退回 completed_need_review —— 用户必须能看见。
    """

    sid = str(STATE["赵六"])
    card5 = _card(client, pid, 5)
    sp = _data(client.get(f"/api/speakers/{sid}"))
    expect_samples = len(sp["samples"])
    assert expect_samples > 0, "建档的人必须有样本，否则删不出东西"
    zhang = str(STATE["zhang"])

    d = _data(client.delete(f"/api/speakers/{sid}?purge=true"))
    assert d["purged"] == sid and d["name"] == "赵六"
    assert d["reset_utterances"] == card5["utterance_count"] == 7
    assert d["affected_projects"] == [pid]
    assert d["deleted_samples"] == expect_samples

    # 档案彻底没了：查不到，连 include_archived 也不该出现（那才是归档）
    assert client.get(f"/api/speakers/{sid}").status_code == 404
    everything = _data(client.get("/api/speakers?include_archived=true"))
    assert sid not in {i["id"] for i in everything["items"]}
    assert _data(client.get("/api/speakers"))["total"] == 3

    # 引用清零：raw5 整组回到 new，工程退回待复核
    c5 = _card(client, pid, 5)
    assert c5["match_state"] == "new" and c5["speaker_id"] is None and c5["name"] is None
    states = _cards(client, pid)["match_states"]
    assert states["new"] == 7
    assert (states["auto"] + states["manual"] + states["short_follow"]
            == UTTERANCES - 7), states
    assert _data(client.get(f"/api/projects/{pid}"))["status"] == "completed_need_review"
    # 别人的卡片一根汗毛都不该动
    c1 = _card(client, pid, 1)
    assert c1["speaker_id"] == zhang and c1["name"] == "张三"

    # 现在 raw5 是唯一的「未认名组」→ 重新认名只认它，且库里已没有赵六
    d2 = _data(client.post(f"/api/projects/{pid}/rematch"))
    assert d2["library_size"] == 3 and d2["open_groups"] == 1 and d2["skipped_groups"] == 5
    # raw5 那 7 句此刻不在库里的人身上：可能认成张三/王五/钱七，也可能仍判 new。
    # 唯一必须成立的是「已经认名的 345 句一句都不许少」。
    settled = d2["states"]["auto"] + d2["states"]["manual"] + d2["states"]["short_follow"]
    assert settled >= UTTERANCES - 7, f"已认名的句子被改少了：{d2['states']}"
    assert _card(client, pid, 1)["speaker_id"] == zhang, "重认不得动已认名的组"

    # 恢复：重新建档赵六，工程回到 finalized、库里回到 4 人
    # （后续 test_export_then_import_roundtrip 依赖 {张三,王五,赵六,钱七} 与工程数 1）
    r = _data(client.post(f"/api/projects/{pid}/speakers/5/resolve",
                          json={"action": "new", "name": "赵六", "consent": True}))
    assert r["applied"] == 7 and r["samples"] == expect_samples
    STATE["赵六"] = r["speaker_id"]
    assert r["speaker_id"] != sid, "重建必须是全新档案，不能复活已删的 id"
    assert _data(client.get(f"/api/projects/{pid}"))["status"] == "finalized"
    assert _data(client.get("/api/speakers"))["total"] == 4

    # 关卡：不存在的人 / 不带 purge 仍是归档语义（老用例依赖）
    r404 = client.delete("/api/speakers/nope?purge=true")
    assert r404.status_code == 404 and _err(r404)["error_code"] == "SPEAKER_NOT_FOUND"


# ================= P5：设置 / 成本审计 =================

def test_settings_get_masks_credentials(client: TestClient) -> None:
    """H6/T-066：GET 只回打码摘要，明文绝不出现在响应里。"""

    d = _data(client.get("/api/settings"))
    assert set(d["tunable_keys"]) == set(TUNABLE_KEYS)
    assert d["tunable"]["threshold_high"] == pytest.approx(0.80)
    assert d["tunable"]["threshold_low"] == pytest.approx(0.62)
    cfg = d["config"]
    assert cfg["speech_api_key"] == "1111***" and cfg["tos_ak"] == "AKLT***"
    assert cfg["tos_sk"] == "已配置"
    body_text = json.dumps(d, ensure_ascii=False)
    assert FAKE_KEY not in body_text and FAKE_AK not in body_text and FAKE_SK not in body_text


def test_note_cost_estimate_is_read_only_and_uses_selected_provider(
    client: TestClient, pid: str
) -> None:
    """BUG-14：纪要必须先能免费预检，再决定是否创建并产生 LLM 费用。

    预检是纯读操作：不能创建 note、不能入队、不能写 llm_calls。金额只是
    可预期的保守区间，真正账单仍以调用记录为准。
    """

    from src.storage import repo_llm

    provider = repo_llm.create_provider(
        name="纪要估价测试", protocol="openai_compatible",
        base_url="https://example.invalid/v1", model="estimate-only",
        price_in=2.0, price_out=8.0,
    )
    notes_before = repo_llm.list_notes(pid)
    calls_before = repo_llm.list_calls(limit=500)

    r = client.get(
        f"/api/projects/{pid}/notes/estimate",
        params={"provider_id": provider.id},
    )
    d = _data(r)
    assert d["project_id"] == pid
    assert d["provider"]["id"] == provider.id
    assert d["provider"]["name"] == provider.name
    assert d["provider"]["model"] == provider.model
    # 本模块前面的编辑用例会改一句正文，因此这里以当前库内文本为准；
    # 预检必须与真正生成纪要保持完全相同的字符口径，而不是永远等于初始黄金值。
    expected_chars = sum(len(row.text) for row in repo_utterances.all_by_project(pid))
    assert d["chars"] == expected_chars
    est = d["cost_estimate"]
    assert est["priced"] is True
    assert 0 < est["min_yuan"] <= est["max_yuan"]
    assert est["min_calls"] <= est["max_calls"]
    assert "估算" in est["basis"]

    assert repo_llm.list_notes(pid) == notes_before, "预检不得偷偷创建纪要"
    assert repo_llm.list_calls(limit=500) == calls_before, "预检不得调用 LLM"

    bad = client.get(
        "/api/projects/nope/notes/estimate",
        params={"provider_id": provider.id},
    )
    assert bad.status_code == 404
    assert _err(bad)["error_code"] == "PROJECT_NOT_FOUND"


def test_settings_put_validates_and_persists(client: TestClient) -> None:
    """H5/T-066：改阈值 → 校验+落 settings 表+立即生效；非法值拒绝且不落库。"""

    st = client.app.state.vs
    d = _data(client.put("/api/settings", json={"values": {"threshold_high": 0.85}}))
    assert d["validated"]["threshold_high"] == pytest.approx(0.85)
    assert d["tunable"]["threshold_high"] == pytest.approx(0.85)
    assert d["overrides"]["threshold_high"] == "0.85"
    assert st.settings.threshold_high == pytest.approx(0.85), "reload_settings 应即时生效"

    db.close_thread_connection()
    db.init_db(st.settings.db_path)
    row = db.query_one("SELECT value FROM settings WHERE key='threshold_high'")
    assert row is not None and float(row["value"]) == pytest.approx(0.85)

    # 语义冲突：high < low → 400，且不落库（原值保留）
    r = client.put("/api/settings", json={"values": {"threshold_high": 0.5}})
    assert r.status_code == 400 and _err(r)["error_code"] == "INVALID_REQUEST"
    assert "未保存" in _err(r)["message"]
    db.close_thread_connection()
    db.init_db(st.settings.db_path)
    row = db.query_one("SELECT value FROM settings WHERE key='threshold_high'")
    assert row is not None and float(row["value"]) == pytest.approx(0.85)

    # 白名单外的键（含凭据键）→ 400 + detail.rejected（H5：阈值只此一处可改）
    r = client.put("/api/settings", json={"values": {"speech_api_key": "x"}})
    assert r.status_code == 400
    assert _err(r)["detail"]["rejected"] == ["speech_api_key"]
    assert st.settings.speech_api_key == FAKE_KEY, "凭据绝不可经 settings 接口改写"

    # 一个可更新键都没有 → 400
    r = client.put("/api/settings", json={"nope": 1})
    assert r.status_code == 400 and _err(r)["error_code"] == "INVALID_REQUEST"

    # Pydantic 契约破坏 → 同样走 400 INVALID_REQUEST（H8：不允许裸 422）
    r = client.put("/api/settings", json={"values": "不是字典"})
    assert r.status_code == 400 and _err(r)["error_code"] == "INVALID_REQUEST"
    assert _err(r)["detail"]["invalid_fields"]

    # 恢复默认，避免影响后续用例
    d = _data(client.put("/api/settings", json={"values": {"threshold_high": 0.8}}))
    assert d["tunable"]["threshold_high"] == pytest.approx(0.80)


def test_costs_summary_counts_reuse_not_payment(client: TestClient) -> None:
    """成本审计：黄金工程 no-cloud 构建 → 付费 0 次、归档复用 ≥1 次。"""

    d = _data(client.get("/api/settings/costs"))
    assert d["total_cost_yuan"] == 0.0
    assert d["paid_calls"] == 0
    assert d["reused_archive_calls"] >= 1
    assert isinstance(d["recent"], list)
    # T-143 成本看板：ASR 累计（上）+ AI 本月（下），预算默认 0 = 不限
    assert d["calls"] == d["paid_calls"] and d["reused"] == d["reused_archive_calls"]
    assert d["month_total_yuan"] == 0.0 and d["month_llm_calls"] == 0
    assert d["monthly_budget_yuan"] == 0.0 and d["over_budget"] is False


def test_tos_cleanup_walks_all_project_pages(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TOS 清理必须翻完所有工程，不能只处理第一页。"""

    from src.api import routes_settings
    from src.cloud import tos_client

    calls: list[int] = []

    def _list_projects(*args: Any, **kw: Any) -> list[Any]:
        offset = int(kw.get("offset", args[1] if len(args) > 1 else 0))
        calls.append(offset)
        limit = int(kw.get("limit", 500))
        if offset >= limit:
            return [SimpleNamespace(id=f"p{offset}", tos_cleaned=False)]
        return [
            SimpleNamespace(id=f"p{offset + i}", tos_cleaned=False)
            for i in range(limit)
        ]

    class _Tos:
        def __init__(self, *args: Any, **kw: Any) -> None:
            pass

        async def delete(self, key: str) -> bool:
            return True

    monkeypatch.setattr(routes_settings.repo_projects, "list_projects", _list_projects)
    monkeypatch.setattr(routes_settings.repo_projects, "latest_task", lambda pid: None)
    monkeypatch.setattr(routes_settings.repo_projects, "update_project", lambda *a, **k: None)
    monkeypatch.setattr(tos_client, "TosClient", _Tos)
    r = client.post("/api/settings/tos-cleanup")
    assert r.status_code == 200
    assert calls == [0, 500]


# ================= P5：导出 / 导入（放最后：会新建工程）=================

def test_export_then_import_roundtrip(
    client: TestClient, pid: str, env: dict[str, Any]
) -> None:
    """T-055/TC-065：导出 .vsproj → 导入还原 352 句 + 4 个按 name 命中的声纹档案。"""

    golden_proj = _data(client.get(f"/api/projects/{pid}"))
    r = client.post(f"/api/projects/{pid}/export")
    assert r.status_code == 200, r.text[:300]
    assert r.headers["content-type"] == "application/zip"
    assert ".vsproj" in r.headers.get("content-disposition", "")
    blob = r.content

    # S0 附带修复：导出包大小 ≈ 整个工程，绝不能留在工程目录内 ——
    # 否则用户每导出一次，工程体积就翻一倍（旧版写的是 <工程>/export.vsproj）。
    proj_dir = Path(env["data_dir"]) / "projects" / pid
    assert not (proj_dir / "export.vsproj").exists(), "导出包不得落在工程目录内"
    assert not list(proj_dir.glob("*.vsproj")), "工程目录内不应有任何导出残留"

    zf = zipfile.ZipFile(io.BytesIO(blob))
    names = set(zf.namelist())
    assert {"manifest.json", "meta.json", "utterances.jsonl",
            "speakers.jsonl", "asr_raw.json"} <= names
    assert [n for n in names if n.startswith("audio.")], f"导出包缺少音频：{sorted(names)}"
    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["kind"] == "voicescribe-project"
    assert manifest["utterance_count"] == UTTERANCES
    assert manifest["speaker_count"] == 4
    speakers = [json.loads(x) for x in
                zf.read("speakers.jsonl").decode("utf-8").splitlines() if x.strip()]
    assert {s["name"] for s in speakers} == {"张三", "王五", "赵六", "钱七"}
    assert all(s["center_b64"] for s in speakers)

    # 导入：全新工程 id，逐字稿全量还原，声纹按 name 命中现有档案（不重复建档）
    r2 = client.post("/api/projects/import",
                     files={"file": ("月会导出.vsproj", blob, "application/zip")})
    d = _data(r2)
    proj = d["project"]
    assert proj["id"] != pid
    # S0：导入也还原成 source.<ext>，元信息必须指向真实音频而不是 imported.vsproj
    assert proj["source_ext"] == "wav", proj
    assert proj["name"] == golden_proj["name"]
    assert proj["status"] == "completed_named"
    assert proj["stats"]["utterance_count"] == UTTERANCES
    assert proj["duration_ms"] == golden_proj["duration_ms"], "导入后应重新 probe 音频时长"
    assert d["imported_speakers"] == 4, "4 个档案全部按 name 命中现有活跃档案"
    assert _data(client.get("/api/speakers"))["total"] == 4, "导入不得重复建档"

    # 关卡：坏包 / 空文件 → 400 AUDIO_UNSUPPORTED
    r3 = client.post("/api/projects/import",
                     files={"file": ("bad.vsproj", b"not a zip", "application/zip")})
    assert r3.status_code == 400 and _err(r3)["error_code"] == "AUDIO_UNSUPPORTED"
    r4 = client.post("/api/projects/import",
                     files={"file": ("empty.vsproj", b"", "application/zip")})
    assert r4.status_code == 400 and _err(r4)["error_code"] == "AUDIO_UNSUPPORTED"

    # 清理：硬删导入工程，模块内工程计数还原
    _data(client.delete(f"/api/projects/{proj['id']}"))
    assert _data(client.get("/api/projects"))["total"] == 1


# ================= P6：优化点新增端点（放最末：replace-text 会改 golden 副本数据）=================

def test_status_help_lists_all_states(client: TestClient) -> None:
    """优化点2：/api/meta/status-help 覆盖全部七态，前端 ❓ 弹窗的单一事实源。"""

    d = _data(client.get("/api/meta/status-help"))
    items = d["items"]
    keys = {it["key"] for it in items}
    assert keys == {
        "created", "processing", "completed_named", "completed_need_review",
        "finalized", "failed", "archived", "empty",
    }
    for it in items:
        assert it["label"] and it["condition"]


def test_open_folder_returns_path(client: TestClient, pid: str) -> None:
    """优化点5：返回工程目录绝对路径；不传 reveal 不唤起 Finder（测试环境安全）。"""

    d = _data(client.post(f"/api/projects/{pid}/open-folder"))
    assert Path(d["path"]).is_dir()
    assert d["revealed"] is False
    r = client.post("/api/projects/nope/open-folder")
    assert r.status_code == 404 and _err(r)["error_code"] == "PROJECT_NOT_FOUND"


def test_replace_text_all_and_scoped(client: TestClient, pid: str) -> None:
    """优化点3：批量替换（全工程 / 单说话人组），被改句清空词级时间戳。"""

    tr = _data(client.get(f"/api/projects/{pid}/transcript"))
    utts = tr["utterances"]
    before_wc = tr["stats"]["word_count"]
    before_cc = tr["stats"]["char_count"]
    counts: dict[str, int] = {}
    for u in utts:
        counts[u["text"]] = counts.get(u["text"], 0) + 1

    def pick_unique(exclude: str | None) -> dict[str, Any]:
        return next(
            u for u in utts
            if u.get("words") and len(u["text"]) >= 6
            and counts[u["text"]] == 1 and u["id"] != exclude
        )

    # ① 全工程替换：find 唯一 → replaced=1；char +1；该句 words 清空 → word -N
    t1 = pick_unique(None)
    find1, n1 = t1["text"], len(t1["words"])
    d1 = _data(client.post(
        f"/api/projects/{pid}/utterances/replace-text",
        json={"find": find1, "replace": find1 + "校", "scope": "all"},
    ))
    assert d1["replaced"] == 1 and d1["utterances"] == 1
    after = _data(client.get(f"/api/projects/{pid}/transcript"))
    got = next(u for u in after["utterances"] if u["id"] == t1["id"])
    assert got["text"] == find1 + "校"
    assert got["words"] == []
    assert after["stats"]["char_count"] == before_cc + 1
    assert after["stats"]["word_count"] == before_wc - n1

    # ② 单说话人组替换：scope=speaker_raw:N，find 全工程唯一 → 组内也唯一
    t2 = pick_unique(t1["id"])
    raw2 = t2["speaker_raw"]
    scope2 = f"speaker_raw:{raw2}"
    d2 = _data(client.post(
        f"/api/projects/{pid}/utterances/replace-text",
        json={"find": t2["text"], "replace": t2["text"] + "验", "scope": scope2},
    ))
    assert d2["replaced"] == 1 and d2["scope"] == scope2

    # ③ 关卡：空 find / 未命中 / find==replace / 工程不存在
    base = f"/api/projects/{pid}/utterances/replace-text"
    assert client.post(base, json={"find": "  ", "replace": "x"}).status_code == 400
    assert client.post(base, json={"find": "zz不存在zz", "replace": "y"}).status_code == 400
    assert client.post(base, json={"find": "同", "replace": "同"}).status_code == 400
    r = client.post("/api/projects/nope/utterances/replace-text",
                    json={"find": "x", "replace": "y"})
    assert r.status_code == 404 and _err(r)["error_code"] == "PROJECT_NOT_FOUND"


def test_upload_over_limit_is_rejected_early(
    client: TestClient, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """TC-016 / H3：超限上传在**落盘阶段**就被拦下（400 AUDIO_TOO_LARGE），且不留孤儿目录。

    真实上限是 512MB（src/constants.py），测试把它临时调小，免得真上传半个 GB。
    回归点：这里曾按 600MB 判、解析阶段按 512MB 判 → 512~600MB 的文件
    「上传成功、转写阶段才失败」，用户白等一场，还留下一个工程目录。
    """

    from src.api import routes_projects

    monkeypatch.setattr(routes_projects, "MAX_UPLOAD_BYTES", 200)
    projects_dir = Path(env["data_dir"]) / "projects"
    before = {p.name for p in projects_dir.iterdir()}

    r = client.post("/api/projects", files={"file": ("big.wav", _silent_wav(0.5), "audio/wav")})
    assert r.status_code == 400, r.text[:200]
    err = _err(r)
    assert err["error_code"] == "AUDIO_TOO_LARGE"
    assert "云端上限" in err["message"] and err["retryable"] is False

    assert {p.name for p in projects_dir.iterdir()} == before, "超限的工程目录必须回滚干净"
    costs = _data(client.get("/api/settings/costs"))
    assert costs["paid_calls"] == 0, "本地就该拦下，绝不产生云端调用"


def test_empty_project_import_audio_keeps_project_on_failure(
    client: TestClient, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """S8a T-171/T-172 + H3：空工程导入音频 —— 超限时工程留着、半截音频删掉。

    与上传建工程的区别在回滚粒度：建工程失败连目录一起销毁，
    导入失败只能删文件（工程是用户刚建的，必须还在）。
    """

    from src.api import routes_projects

    d = _data(client.post("/api/projects/empty", json={"name": "空工程-限额测试"}))
    proj = d["project"]
    pid2 = proj["id"]
    assert proj["status"] == "empty" and proj["source_kind"] == "empty"
    assert d["task_id"] is None, "空工程没有音频可转写，绝不该入队"

    pdir = Path(env["data_dir"]) / "projects" / pid2
    assert pdir.is_dir()
    try:
        # ① 超限 → 400；工程仍在 empty 态，且不留任何 source.*
        monkeypatch.setattr(routes_projects, "MAX_UPLOAD_BYTES", 200)
        r = client.post(f"/api/projects/{pid2}/import-audio",
                        files={"file": ("big.wav", _silent_wav(0.5), "audio/wav")})
        assert r.status_code == 400
        assert _err(r)["error_code"] == "AUDIO_TOO_LARGE"

        after = _data(client.get(f"/api/projects/{pid2}"))   # 详情视图就是顶层
        assert after["status"] == "empty" and after["source_kind"] == "empty"
        assert not list(pdir.glob("source.*")), "半截音频残留会让下次导入行为不可预测"

        # ② 合法文件 → 转 created 并入队（入队打桩，绝不触发 TOS/ASR 付费调用）
        monkeypatch.setattr(routes_projects, "MAX_UPLOAD_BYTES", 512 * 1024**2)
        st = client.app.state.vs
        real_enqueue = st.orchestrator.enqueue
        calls: list[str] = []

        async def _stub_enqueue(project_id: str, **kw: Any) -> str:
            calls.append(project_id)
            return "stub-task-id"

        st.orchestrator.enqueue = _stub_enqueue  # type: ignore[method-assign]
        try:
            d2 = _data(client.post(f"/api/projects/{pid2}/import-audio",
                                   files={"file": ("small.wav", _silent_wav(0.3), "audio/wav")}))
            assert d2["task_id"] == "stub-task-id" and calls == [pid2]
            assert d2["project"]["status"] == "created"
            assert d2["project"]["source_kind"] == "audio"
            assert d2["project"]["source_ext"] == "wav"
            assert (pdir / "source.wav").exists()
        finally:
            st.orchestrator.enqueue = real_enqueue  # type: ignore[method-assign]

        # ③ 已经有音频的空工程不能再塞第二个音频（时间轴会错位）
        r3 = client.post(f"/api/projects/{pid2}/import-audio",
                         files={"file": ("again.wav", _silent_wav(0.3), "audio/wav")})
        assert r3.status_code == 400 and _err(r3)["error_code"] == "INVALID_REQUEST"
    finally:
        client.delete(f"/api/projects/{pid2}")


@pytest.mark.parametrize("bitrate", [32, 64, 96, 128])
def test_empty_project_import_audio_can_store_mp3(
    client: TestClient,
    env: dict[str, Any],
    bitrate: int,
) -> None:
    from src.util import ffmpeg

    created = _data(client.post("/api/projects/empty", json={"name": f"MP3-{bitrate}"}))
    pid2 = created["project"]["id"]
    st = client.app.state.vs
    real_enqueue = st.orchestrator.enqueue
    calls: list[str] = []

    async def _stub_enqueue(project_id: str, **kw: Any) -> str:
        calls.append(project_id)
        return "stub-task-id"

    st.orchestrator.enqueue = _stub_enqueue  # type: ignore[method-assign]
    try:
        d = _data(client.post(
            f"/api/projects/{pid2}/import-audio",
            data={"storage_format": "mp3", "mp3_bitrate_kbps": str(bitrate)},
            files={"file": ("recorded.wav", _silent_wav(1.0), "audio/wav")},
        ))
        assert d["task_id"] == "stub-task-id" and calls == [pid2]
        assert d["project"]["source_kind"] == "audio"
        assert d["project"]["source_ext"] == "mp3"
        row = repo_projects.get_project(pid2)
        assert row is not None and row.source_path == f"{pid2}/source.mp3"
        pdir = Path(env["data_dir"]) / "projects" / pid2
        target = pdir / "source.mp3"
        assert target.exists() and not (pdir / "source.wav").exists()
        info = asyncio.run(ffmpeg.probe(target))
        assert info.sample_rate == 16000 and info.channels == 1
        assert info.codec == "mp3"
        assert info.size_bytes == target.stat().st_size
    finally:
        st.orchestrator.enqueue = real_enqueue  # type: ignore[method-assign]
        client.delete(f"/api/projects/{pid2}")


def test_empty_project_import_audio_rejects_bad_storage_options(
    client: TestClient,
) -> None:
    created = _data(client.post("/api/projects/empty", json={"name": "非法格式"}))
    pid2 = created["project"]["id"]
    try:
        bad_format = client.post(
            f"/api/projects/{pid2}/import-audio",
            data={"storage_format": "ogg"},
            files={"file": ("recorded.wav", _silent_wav(0.3), "audio/wav")},
        )
        assert bad_format.status_code == 400
        assert _err(bad_format)["error_code"] == "INVALID_REQUEST"

        bad_rate = client.post(
            f"/api/projects/{pid2}/import-audio",
            data={"storage_format": "mp3", "mp3_bitrate_kbps": "48"},
            files={"file": ("recorded.wav", _silent_wav(0.3), "audio/wav")},
        )
        assert bad_rate.status_code == 400
        assert _err(bad_rate)["error_code"] == "INVALID_REQUEST"
    finally:
        client.delete(f"/api/projects/{pid2}")


def test_empty_project_mp3_transcode_failure_keeps_empty_project_retryable(
    client: TestClient,
) -> None:
    created = _data(client.post("/api/projects/empty", json={"name": "MP3 失败回滚"}))
    pid2 = created["project"]["id"]
    pdir = client.app.state.vs.settings.projects_dir / pid2
    try:
        bad = client.post(
            f"/api/projects/{pid2}/import-audio",
            data={"storage_format": "mp3", "mp3_bitrate_kbps": "64"},
            files={"file": ("broken.wav", b"not a wave file", "audio/wav")},
        )
        assert bad.status_code == 400
        assert _err(bad)["error_code"] == "AUDIO_UNSUPPORTED"
        after = _data(client.get(f"/api/projects/{pid2}"))
        assert after["status"] == "empty" and after["source_kind"] == "empty"
        assert not list(pdir.glob("source.*"))
        assert not list(pdir.glob("transcode.*"))
        assert not list(pdir.glob("upload.*"))

        st = client.app.state.vs
        real_enqueue = st.orchestrator.enqueue

        async def _stub_enqueue(project_id: str, **kw: Any) -> str:
            assert project_id == pid2
            return "retry-task-id"

        st.orchestrator.enqueue = _stub_enqueue  # type: ignore[method-assign]
        try:
            retry = _data(client.post(
                f"/api/projects/{pid2}/import-audio",
                data={"storage_format": "mp3", "mp3_bitrate_kbps": "64"},
                files={"file": ("recorded.wav", _silent_wav(0.3), "audio/wav")},
            ))
            assert retry["project"]["id"] == pid2
            assert retry["project"]["source_ext"] == "mp3"
            assert (pdir / "source.mp3").exists()
        finally:
            st.orchestrator.enqueue = real_enqueue  # type: ignore[method-assign]
    finally:
        client.delete(f"/api/projects/{pid2}")


def test_mp3_bitrate_setting_roundtrip_and_validation(client: TestClient) -> None:
    try:
        initial = _data(client.get("/api/settings"))
        assert initial["defaults"]["mp3_bitrate_kbps"] == 64
        assert initial["tunable"]["mp3_bitrate_kbps"] in {32, 64, 96, 128}
        d = _data(client.put("/api/settings", json={"values": {"mp3_bitrate_kbps": 96}}))
        assert d["tunable"]["mp3_bitrate_kbps"] == 96
        bad = client.put("/api/settings", json={"values": {"mp3_bitrate_kbps": 48}})
        assert bad.status_code == 400
        assert _err(bad)["error_code"] == "INVALID_REQUEST"
    finally:
        _data(client.put("/api/settings", json={"values": {"mp3_bitrate_kbps": 64}}))


def test_cancel_finished_task_reports_not_cancelled(client: TestClient, pid: str) -> None:
    """M4：已终态的任务回 cancelled=false（前端据此把文案说准），状态不被改写。"""

    st = client.app.state.vs
    db.close_thread_connection()
    db.init_db(st.settings.db_path)
    row = repo_projects.create_task(tid=new_id(), project_id=pid, stage=5)
    repo_projects.finish_task(row.id, TaskStatus.SUCCEEDED)

    d = _data(client.post(f"/api/tasks/{row.id}/cancel"))
    assert d["task_id"] == row.id and d["cancelled"] is False

    db.close_thread_connection()
    db.init_db(st.settings.db_path)
    after = repo_projects.get_task(row.id)
    assert after is not None and after.status == "succeeded", "终态任务不得被取消改写"


def test_static_assets_force_revalidation(client: TestClient) -> None:
    """静态文件必须带 Cache-Control: no-cache —— 改完前端不该被浏览器旧缓存挡住。

    真实故障：服务端发的确实是新 JS，页面还是老样子。根因是没有 Cache-Control 时，
    浏览器按 Last-Modified 做启发式缓存，压根不回源。
    带 no-cache 后每次都校验：没变回 304，变了拿新内容 —— 所以 200 与 304
    两条分支都得带这个头，漏一条浏览器下次就没得比了。
    """

    r = client.get("/js/speakers.js")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-cache"
    etag = r.headers["etag"]

    # 拿同一个 ETag 再要一次：命中 304，且仍然带校验头（否则下次又失去依据）
    again = client.get("/js/speakers.js", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.headers["cache-control"] == "no-cache"

    # 首页 HTML 同理：它是每次打开页面的第一跳，缓存住就等于整个界面都旧了
    html = client.get("/speakers.html")
    assert html.status_code == 200
    assert html.headers["cache-control"] == "no-cache"


# ================= T-199：全库匹配排行 + 全工程匹配分析（只读看板）=================

def test_speaker_matches_rank_all_members_of_library(client: TestClient, pid: str) -> None:
    """单个说话人 vs 声纹库**每个人**：降序、库里一个都不能少、阈值随行下发、状态零改动。

    用户原话：「点开说话人的时候可以看到在声纹库里跟每一个人匹配的百分比」。
    这里的要害是**每个人都在**（分数很低的也在）—— 只有看得见「确实不是他」，
    用户才敢去新建档，而不是被 Top-K 蒙着硬认一个。
    """

    card = next(c for c in _cards(client, pid)["cards"] if c["enrollable_count"] > 0)
    raw = int(card["speaker_raw"])
    before = _cards(client, pid)["match_states"]

    d = _data(client.get(f"/api/projects/{pid}/speakers/{raw}/matches"))
    assert d["speaker_raw"] == raw
    assert d["library_size"] >= 1
    assert len(d["items"]) == d["library_size"], "库里每个人都要出现，不能只给 Top-K"
    scores = [it["score"] for it in d["items"]]
    assert scores == sorted(scores, reverse=True), "必须降序：高的在上，低的也留着"
    assert d["enrollable_ms"] > 0
    # T-201：默认 auto_confirm_pct 0.60 → 0.65（自动认名更难达标，更多句子落到待确认）
    assert d["thresholds"] == {"high": 0.80, "low": 0.62, "auto_confirm_pct": 0.65}
    for it in d["items"]:
        assert it["speaker_id"] and it["name"] and it["color"], it
        assert 0.0 <= it["pct"] <= 1.0, it

    # 建议只能落在榜首；没有建议时必须给一句人话理由（前端原样显示这句话）
    if d["suggestion"] is not None:
        assert d["suggestion"]["speaker_id"] == d["items"][0]["speaker_id"]
        assert d["suggestion"]["score"] >= d["thresholds"]["high"]
        assert d["suggestion"]["pct"] >= d["thresholds"]["auto_confirm_pct"]
    else:
        assert d["reason"]

    assert _cards(client, pid)["match_states"] == before, "只读接口：不得改动任何认名状态"


def test_speaker_matches_unknown_group_or_project(client: TestClient, pid: str) -> None:
    """编号不存在 → 400（入参错），工程不存在 → 404（资源错）。"""

    r = client.get(f"/api/projects/{pid}/speakers/9999/matches")
    assert r.status_code == 400 and _err(r)["error_code"] == "INVALID_REQUEST"

    r = client.get("/api/projects/nope/speakers/1/matches")
    assert r.status_code == 404 and _err(r)["error_code"] == "PROJECT_NOT_FOUND"


def test_match_analysis_covers_every_group_and_is_readonly(client: TestClient, pid: str) -> None:
    """「重新认名」弹窗的数据源：每个说话人一行降序排行，只读、不写库。"""

    before = _cards(client, pid)["match_states"]
    d = _data(client.get(f"/api/projects/{pid}/match-analysis"))
    assert d["project_id"] == pid
    groups = d["groups"]
    assert len(groups) == SPEAKER_GROUPS, "工程里每个说话人编号都要有一行"
    raws = [int(g["speaker_raw"]) for g in groups]
    assert raws == sorted(raws), "按说话人编号升序，用户才找得到「说话人 2」"
    assert d["suggested_count"] == sum(1 for g in groups if g["suggestion"])

    for g in groups:
        assert g["library_size"] == d["library_size"]
        assert len(g["items"]) == d["library_size"]
        assert g["utterance_count"] > 0 and g["duration_ms"] > 0
        gs = [it["score"] for it in g["items"]]
        assert gs == sorted(gs, reverse=True)
        if g["suggestion"] is not None:
            assert g["suggestion"]["speaker_id"] == g["items"][0]["speaker_id"]

    # 已认名的组要能回填「是谁」（弹窗标题直接显示名字，而不是「说话人 3」）
    assert any(g["speaker_id"] for g in groups)
    assert any(g["name"] for g in groups)
    assert _cards(client, pid)["match_states"] == before, "只读接口：不得改动任何认名状态"


def test_match_analysis_requires_transcript_and_project(client: TestClient) -> None:
    """还没有逐字稿的空工程 → 400（没东西可比，别给一个空弹窗）；工程不存在 → 404。"""

    d = _data(client.post("/api/projects/empty", json={"name": "空工程-匹配分析"}))
    pid2 = d["project"]["id"]
    try:
        r = client.get(f"/api/projects/{pid2}/match-analysis")
        assert r.status_code == 400 and _err(r)["error_code"] == "INVALID_REQUEST"
    finally:
        client.delete(f"/api/projects/{pid2}")

    r = client.get("/api/projects/nope/match-analysis")
    assert r.status_code == 404 and _err(r)["error_code"] == "PROJECT_NOT_FOUND"


# ================= A1：长列表与导入事务回归 =================

def test_project_list_paginates_without_duplicates(client: TestClient) -> None:
    """BUG-08：工程超过 100 个后必须能逐页取完，total 与各页 offset 可对账。"""

    created: list[str] = []
    try:
        for i in range(105):
            p = new_id()
            repo_projects.create_project(
                pid=p,
                name=f"分页回归-{i:03d}",
                source_path=f"{p}/pending",
                source_kind="empty",
                source_ext="",
            )
            repo_projects.set_status(p, "empty")
            created.append(p)

        expected_total = int(_data(client.get("/api/projects?limit=1"))["total"])
        assert expected_total >= len(created)

        seen: list[str] = []
        offset = 0
        while True:
            page = _data(client.get(f"/api/projects?limit=100&offset={offset}"))
            assert page["total"] == expected_total
            assert page["limit"] == 100 and page["offset"] == offset
            items = page["items"]
            assert len(items) <= 100
            seen.extend(item["id"] for item in items)
            offset += len(items)
            if not items or offset >= expected_total:
                break

        assert len(seen) == expected_total
        assert len(set(seen)) == expected_total, "分页不得重复返回同一工程"
        assert set(created) <= set(seen)
    finally:
        for p in created:
            repo_projects.delete_project(p, hard=True)


def test_import_recomputes_status_from_match_states(client: TestClient) -> None:
    """BUG-09：包里有 candidate/new 时，导入后必须是 completed_need_review。"""

    blob = _vsproj_bytes(
        name="导入状态回归",
        speakers=[],
        utterances=[_utterance_line(1, "candidate"), _utterance_line(2, "new")],
    )
    d = _data(client.post(
        "/api/projects/import",
        files={"file": ("status.vsproj", blob, "application/zip")},
    ))
    imported = d["project"]
    try:
        assert imported["status"] == "completed_need_review"
        full = _data(client.get(f"/api/projects/{imported['id']}"))
        assert full["match_states"]["candidate"] == 1
        assert full["match_states"]["new"] == 1
    finally:
        client.delete(f"/api/projects/{imported['id']}")


@pytest.mark.parametrize("member", ["speakers.jsonl", "utterances.jsonl"])
def test_import_bad_jsonl_reports_exact_line_and_rolls_back(
    client: TestClient, member: str
) -> None:
    """BUG-28：坏行报「第 2 行」，且已经创建的行/目录/工程全部回滚。"""

    before_ids = {
        item["id"] for item in _data(client.get("/api/projects?limit=1000"))["items"]
    }
    before_speakers = {s.id for s in repo_speakers.list_speakers(include_archived=True)}
    unique_name = "坏行回滚-" + member
    speakers = None
    utterances = None
    if member == "speakers.jsonl":
        speakers = [_speaker_line(unique_name), "{坏掉的第二行"]
    else:
        utterances = [_utterance_line(1, "new"), "{坏掉的第二行"]

    blob = _vsproj_bytes(name="坏行导入", speakers=speakers, utterances=utterances)
    r = client.post(
        "/api/projects/import",
        files={"file": ("bad-line.vsproj", blob, "application/zip")},
    )
    assert r.status_code == 400, r.text
    error = _err(r)
    assert error["error_code"] == "AUDIO_UNSUPPORTED"
    assert "第 2 行" in error["message"], error

    after_ids = {
        item["id"] for item in _data(client.get("/api/projects?limit=1000"))["items"]
    }
    after_speakers = {s.id for s in repo_speakers.list_speakers(include_archived=True)}
    assert after_ids == before_ids, "导入失败不得留下半成品工程"
    assert after_speakers == before_speakers, "先建后失败的声纹也必须回滚"
    assert repo_speakers.get_speaker_by_name(unique_name) is None


def test_import_rejects_same_name_speaker_with_other_model_version(
    client: TestClient,
) -> None:
    """BUG-29：同名档案不只看名字，还必须确认声纹模型版本兼容。"""

    settings = client.app.state.vs.settings
    existing_name = "跨模型版本回归档案"
    center = np.zeros(192, dtype=np.float32)
    center[0] = 1.0
    existing = repo_speakers.create_speaker(
        sid=new_id(),
        name=existing_name,
        center=center,
        color="#3B82F6",
        model_version=settings.model_version,
    )
    before_ids = {
        item["id"] for item in _data(client.get("/api/projects?limit=1000"))["items"]
    }
    before_speakers = {s.id for s in repo_speakers.list_speakers(include_archived=True)}
    try:
        blob = _vsproj_bytes(
            name="跨模型声纹导入",
            speakers=[_speaker_line(existing.name, model_version="a-different-model")],
        )
        r = client.post(
            "/api/projects/import",
            files={"file": ("cross-model.vsproj", blob, "application/zip")},
        )
        assert r.status_code == 400, r.text
        error = _err(r)
        assert error["error_code"] == "AUDIO_UNSUPPORTED"
        assert "模型版本" in error["message"]

        after_ids = {
            item["id"] for item in _data(client.get("/api/projects?limit=1000"))["items"]
        }
        after_speakers = {s.id for s in repo_speakers.list_speakers(include_archived=True)}
        assert after_ids == before_ids
        assert after_speakers == before_speakers
    finally:
        repo_speakers.delete_speaker(existing.id)


def test_import_probe_failure_rolls_back_everything(
    client: TestClient,
    env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-30：最后一步 probe 失败也必须删工程行、目录与本次新建声纹。"""

    from src.api import routes_projects

    projects_dir = Path(env["data_dir"]) / "projects"
    before_ids = {
        item["id"] for item in _data(client.get("/api/projects?limit=1000"))["items"]
    }
    before_dirs = {p.name for p in projects_dir.iterdir() if p.is_dir()}
    before_speakers = {s.id for s in repo_speakers.list_speakers(include_archived=True)}
    unique_name = "probe 回滚声纹"

    async def _boom(_: Path) -> Any:
        raise RuntimeError("probe failed for rollback test")

    monkeypatch.setattr(routes_projects.ffmpeg, "probe", _boom)
    blob = _vsproj_bytes(
        name="probe 失败导入",
        speakers=[_speaker_line(unique_name)],
        audio=_silent_wav(0.2),
    )
    with pytest.raises(RuntimeError, match="probe failed"):
        client.post(
            "/api/projects/import",
            files={"file": ("probe-fail.vsproj", blob, "application/zip")},
        )

    after_ids = {
        item["id"] for item in _data(client.get("/api/projects?limit=1000"))["items"]
    }
    after_dirs = {p.name for p in projects_dir.iterdir() if p.is_dir()}
    after_speakers = {s.id for s in repo_speakers.list_speakers(include_archived=True)}
    assert after_ids == before_ids
    assert after_dirs == before_dirs
    assert after_speakers == before_speakers
    assert repo_speakers.get_speaker_by_name(unique_name) is None


def test_empty_project_import_audio_enqueue_failure_restores_empty(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-31：写文件与改状态后若入队失败，工程必须回 empty 且不留 source.*。"""

    created = _data(client.post("/api/projects/empty", json={"name": "入队失败回归"}))
    pid2 = created["project"]["id"]
    try:
        async def _boom(*args: Any, **kwargs: Any) -> str:
            raise RuntimeError("enqueue failed for rollback test")

        monkeypatch.setattr(client.app.state.vs.orchestrator, "enqueue", _boom)
        with pytest.raises(RuntimeError, match="enqueue failed"):
            client.post(
                f"/api/projects/{pid2}/import-audio",
                files={"file": ("small.wav", _silent_wav(0.3), "audio/wav")},
            )

        after = _data(client.get(f"/api/projects/{pid2}"))
        assert after["status"] == "empty"
        assert after["source_kind"] == "empty"
        row = repo_projects.get_project(pid2)
        assert row is not None and row.source_path.endswith("/pending")
        pdir = Path(client.app.state.vs.settings.projects_dir) / pid2
        assert not list(pdir.glob("source.*")), "失败后半截音频必须删除"
    finally:
        client.delete(f"/api/projects/{pid2}")
