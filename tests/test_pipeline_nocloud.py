"""TC-030/031/032/034/053/059/064（离线部分）：no-cloud 全流水线产物验收。

依赖会话级 golden fixture（构建一次 ~10s）：真实归档 asr_raw.json 走
PARSE→TRANSCRIBE(归档复用)→SEGMENT→EMBED→MATCH→CLEANUP，全程零云端调用。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from src.constants import EMBED_DIM, Stage
from src.storage import db, repo_projects, repo_speakers, repo_utterances


def _files(golden: dict[str, Any]) -> Path:
    return golden["settings"].projects_dir / golden["pid"]


def test_all_stage_files_ok(golden_db: dict[str, Any]) -> None:
    """stage_3..8.json 全部存在且 ok=true（断点续跑凭证，TC-064 的基础）。"""

    d = _files(golden_db)
    for stage in (Stage.TRANSCRIBE, Stage.PARSE, Stage.SEGMENT, Stage.EMBED,
                  Stage.MATCH, Stage.CLEANUP):
        f = d / f"stage_{int(stage)}.json"
        assert f.exists(), f"缺 {f.name}"
        j = json.loads(f.read_text(encoding="utf-8"))
        assert j.get("ok") is True, f"{f.name}: {j}"
    # ①② 未跑（from_stage=3 + no_cloud）：不应有凭证文件
    assert not (d / "stage_1.json").exists()
    assert not (d / "stage_2.json").exists()


def test_asr_calls_exactly_one_reused_zero_cost(golden_db: dict[str, Any]) -> None:
    """省钱铁律（P-2）：归档复用只记 1 行 asr_calls，reused_archive=1，cost=0。"""

    pid = golden_db["pid"]
    rows = db.query("SELECT * FROM asr_calls WHERE project_id=?", (pid,))
    assert len(rows) == 1
    assert int(rows[0]["reused_archive"]) == 1
    assert float(rows[0]["cost_yuan"]) == 0.0
    assert rows[0]["status_code"] == "20000000"
    proj = repo_projects.get_project(pid)
    assert proj is not None and proj.cost_yuan == 0.0


def test_project_status_and_match_states(golden_db: dict[str, Any]) -> None:
    """空声纹库首跑：6 组全 NEW（240 长片段）+ 112 short_follow → completed_need_review。"""

    pid = golden_db["pid"]
    proj = repo_projects.get_project(pid)
    assert proj is not None
    assert proj.status == "completed_need_review"
    counts = repo_utterances.match_state_counts(pid)
    assert counts == {"auto": 0, "candidate": 0, "new": 240, "manual": 0,
                      "short_follow": 112, "no_need": 0}
    task = repo_projects.latest_task(pid)
    assert task is not None and task.status == "succeeded"
    assert float(task.progress) == 1.0


def test_enrollable_rows_have_embedding_and_segment(golden_db: dict[str, Any]) -> None:
    """TC-031/032：240 条可建库行 → 192 维 embedding(768B) + quality∈(0,1]。

    S0：不再落盘切片 —— seg_path 恒为 None，试听一律走 /segment 即时切片。
    """

    pid = golden_db["pid"]
    d = _files(golden_db)
    rows = repo_utterances.enrollable_rows(pid)
    assert len(rows) == 240
    n_seg = 0
    for r in rows:
        assert r.embedding is not None and len(r.embedding) == 192 * 4
        vec = np.frombuffer(r.embedding, dtype=np.float32)
        assert abs(float(np.linalg.norm(vec)) - 1.0) < 1e-3  # L2 归一化入库
        assert r.seg_path is None
        assert r.quality is not None and 0.0 < float(r.quality) <= 1.0
        assert (r.end_ms - r.start_ms) >= 1500
        n_seg += 1
    assert n_seg == 240
    assert not (d / "segments").exists(), "S0：不得再产出逐句切片目录"


def test_short_rows_not_enrollable(golden_db: dict[str, Any]) -> None:
    """TC-053：112 条 <1.5s 短片段 enrollable=0、无切片、状态 short_follow。"""

    pid = golden_db["pid"]
    rows = [r for r in repo_utterances.all_by_project(pid) if not r.enrollable]
    assert len(rows) == 112
    for r in rows:
        assert (r.end_ms - r.start_ms) < 1500
        assert r.seg_path is None
        assert r.match_state == "short_follow"


def test_transcript_json_matches_db(golden_db: dict[str, Any]) -> None:
    """transcript.json 与 utterances 表同源一致（TC-030）。"""

    pid = golden_db["pid"]
    d = _files(golden_db)
    tj = json.loads((d / "transcript.json").read_text(encoding="utf-8"))
    st = tj["stats"]
    assert st["utterance_count"] == 352
    assert st["word_count"] == 8201
    assert st["speaker_count"] == 6
    assert len(tj["utterances"]) == 352
    dbn = repo_utterances.count_by_project(pid)
    assert dbn == 352
    proj = repo_projects.get_project(pid)
    assert proj is not None
    assert proj.duration_ms == st["audio_duration_ms"] > 0


def test_no_merge_hints_on_golden_project(golden_db: dict[str, Any]) -> None:
    """TC-046/059：黄金样本 6 中心互不像 → merge_hints 0 条。"""

    pid = golden_db["pid"]
    hints = repo_projects.list_merge_hints(pid, only_open=False)
    assert hints == []


def test_no_speakers_created_without_annotation(golden_db: dict[str, Any]) -> None:
    """candidate/new 阶段绝不建档（《01》§6.3：建档只由用户标注触发）。"""

    assert repo_speakers.count_speakers(include_archived=True) == 0


def test_tos_cleaned_flag(golden_db: dict[str, Any]) -> None:
    """no_cloud → 无云端副本可删，tos_cleaned 直接置 True（R8 口径）。"""

    proj = repo_projects.get_project(golden_db["pid"])
    assert proj is not None and bool(proj.tos_cleaned)


def test_project_dir_holds_no_derived_audio(golden_db: dict[str, Any]) -> None:
    """S0 瘦身：工程目录只留源文件，音频占用 ≈ 源文件本身（无切片、无 16k wav 副本）。"""

    d = _files(golden_db)
    audios = [p for p in d.iterdir() if p.suffix.lower() in {".wav", ".mp3", ".m4a"}]
    assert len(audios) == 1 and audios[0].name == "source.wav"
    assert not (d / "audio_16k.wav").exists()
    assert not (d / "segments").exists()


def test_idempotent_resume_from_stage3(golden_db: dict[str, Any]) -> None:
    """TC-064：同工程再跑一次（from_stage=3, no_cloud）→ 行数不翻倍、终态一致、零付费。

    注意：PARSE 是「先清后写」，utterance id 会重建，embedding 也随之重提（~8s）；
    幂等性体现在数量与结论不变，而不是行 id 不变。
    """

    import asyncio

    from src.pipeline.events import EventBus
    from src.pipeline.orchestrator import TaskOrchestrator
    from src.state import AppState

    golden = golden_db
    pid = golden["pid"]
    n_before = repo_utterances.count_by_project(pid)

    async def _run() -> None:
        state = AppState(settings=golden["settings"])
        orch = TaskOrchestrator(golden["settings"], EventBus(), state)
        tid = await orch.enqueue(pid, from_stage=3, no_cloud=True)
        await orch.run_one(tid)
        row = repo_projects.get_task(tid)
        assert row is not None and row.status == "succeeded"

    asyncio.run(_run())
    db.close_thread_connection()
    db.init_db(golden["db_path"])
    after_rows = repo_utterances.enrollable_rows(pid)
    assert len(after_rows) == 240
    # utterances 先清后写 → id 会变；但 asr_calls 只多 1 行复用记录、cost 仍 0
    costs = repo_projects.costs_summary()
    assert costs["total_cost_yuan"] == 0.0
    assert costs["paid_calls"] == 0
    counts = repo_utterances.match_state_counts(pid)
    assert counts["new"] == 240 and counts["short_follow"] == 112
    assert all(r.embedding is not None for r in after_rows)
    assert repo_utterances.count_by_project(pid) == n_before == 352
    proj = repo_projects.get_project(pid)
    assert proj is not None and proj.status == "completed_need_review"


def test_resume_carries_asr_credentials(golden_db: dict[str, Any]) -> None:
    """续跑必须把「不重复付费」凭证水合进 ctx。

    回归背景（真金白银）：早期 `_execute` 只补 duration_ms，没补 asr_task_id/tos_key，
    于是 ③ 的续查（query 免费）读到 None 直接放弃 → 重新 submit → 同一段 75.7 分钟
    音频又付了一次 ¥1.0097。这里把「凭证必须带进去」钉成断言。
    """

    from types import SimpleNamespace

    from src.pipeline.events import EventBus
    from src.pipeline.orchestrator import TaskContext, hydrate_resume_ctx
    from src.storage.files import ProjectFiles

    golden = golden_db
    pid = golden["pid"]
    settings = golden["settings"]
    pf = ProjectFiles(settings.projects_dir, pid)
    ctx = TaskContext(
        project_id=pid, task_id="resume-probe", settings=settings, files=pf, bus=EventBus(),
    )
    proj = repo_projects.get_project(pid)
    assert proj is not None

    hydrate_resume_ctx(
        ctx,
        SimpleNamespace(asr_task_id="prev-request-id", tos_key="transit/prev.wav"),
        proj,
    )

    assert ctx.asr_task_id == "prev-request-id"
    assert ctx.tos_key == "transit/prev.wav"
    # 时间轴基准音频也要接回来，否则 ④⑤ 切片会没有源可切
    assert ctx.audio_path is not None and ctx.audio_path.exists()


def test_resume_hydrates_audio_meta(golden_db: dict[str, Any]) -> None:
    """S0 补水：from_stage>1 时把 ① 已探测的 duration_ms 从 stage_1.json 补回 ctx。

    不补的后果：est_cost_yuan(0)=0 → 真花了钱却记 ¥0；transcribe_progress 的 ETA
    退化成「1 秒跑完」，进度条瞬间封顶 0.95。断言方式选「归档 asr_calls 里的
    audio_dur_ms」——它是 ctx.duration_ms 直接落库的可见结果。
    """

    import asyncio

    from src.pipeline.events import EventBus
    from src.pipeline.orchestrator import TaskOrchestrator, est_cost_yuan
    from src.state import AppState
    from src.storage.files import ProjectFiles

    golden = golden_db
    pid = golden["pid"]
    dur_ms = 4_543_488  # 75.7min：真实 b7149e17 的 ① 产物
    pf = ProjectFiles(golden["settings"].projects_dir, pid)
    stage1 = pf.stage_file(Stage.INGEST)
    stage3 = pf.stage_file(Stage.TRANSCRIBE)
    bak1 = stage1.read_bytes() if stage1.exists() else None
    bak3 = stage3.read_bytes() if stage3.exists() else None
    # ③ 必须真的跑一遍才能观察到 ctx.duration_ms：stage_3.json 在的话会被
    # 「零付费续跑」直接跳到 ④，记录不到 asr_calls 行。asr_raw.json 保留 → 走归档复用，仍零付费。
    stage3.unlink(missing_ok=True)
    pf.write_stage(Stage.INGEST, ok=True, detail={
        "duration_ms": dur_ms, "sample_rate": 16000, "channels": 1,
    })
    try:
        async def _run() -> None:
            state = AppState(settings=golden["settings"])
            orch = TaskOrchestrator(golden["settings"], EventBus(), state)
            tid = await orch.enqueue(pid, from_stage=3, no_cloud=True)
            await orch.run_one(tid)
            assert repo_projects.get_task(tid).status == "succeeded"  # type: ignore[union-attr]

        asyncio.run(_run())
        db.close_thread_connection()
        db.init_db(golden["db_path"])
        recent = repo_projects.costs_summary()["recent"]
        # 不依赖排序：补水失败则所有行都是 0，没有任何一行能命中 dur_ms
        assert any(r["audio_dur_ms"] == dur_ms for r in recent), recent
        assert est_cost_yuan(dur_ms) == 1.0097  # 与线上日志口径一致
    finally:
        for path, bak in ((stage1, bak1), (stage3, bak3)):
            if bak is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(bak)


def _flat_speaker(name: str, model_version: str) -> str:
    """建一个「均匀方向」的声纹档案：与任何真实嵌入的余弦都远低于阈值 → 组员判 NEW。

    中心必须 L2 归一化（active_centers 的契约）+ model_version 与设置一致，
    否则 match_one 的 _check_versions 会抛 ModelVersionMismatch。
    """

    from src.util.ids import new_id

    sid = new_id()
    center = np.ones(EMBED_DIM, dtype=np.float32) / np.sqrt(EMBED_DIM)
    repo_speakers.create_speaker(
        sid=sid, name=name, center=center, color="#3B82F6", model_version=model_version,
    )
    return sid


def test_match_rerun_never_clobbers_manual_correction(
    pristine_golden: dict[str, Any]
) -> None:
    """T-200 回归：重跑第⑦阶段（MATCH）不得覆盖用户手动改判（corrected=1）的句子。

    现场背景（用户原话「经常把莫名其妙的人帮我先安排上去」「一重跑，认错的人又回来了」）：
    工程重试/续跑会重跑第⑦阶段。⑦ 是「按说话人组整组写回」，旧实现漏传 skip_corrected，
    于是用户逐句校准的句子被机器口径整组抹平。这里从第⑦阶段重跑（**不经 PARSE**，
    utterances 与 corrected 标记都保留），同时守着两个方向：
      * corrected=1 的句子 —— 机器绝不碰（用户的劳动成果必须留住）；
      * corrected=0 的句子 —— 仍被机器按本组结论重写（证明 ⑦ 确实跑过，不是整个阶段空转）。
    """

    import asyncio

    from src.pipeline.events import EventBus
    from src.pipeline.orchestrator import TaskOrchestrator
    from src.state import AppState

    cfg = pristine_golden
    pid = cfg["pid"]
    sid = _flat_speaker("被误认的人", cfg["settings"].model_version)

    rows = repo_utterances.all_by_project(pid)
    groups: dict[int, list[Any]] = {}
    for r in rows:
        groups.setdefault(int(r.speaker_raw), []).append(r)
    raw, group = next(
        (k, v) for k, v in sorted(groups.items())
        if sum(1 for r in v if bool(r.enrollable) and r.embedding) >= 2
    )
    assert all(int(r.speaker_raw) == raw for r in group)
    longs = [r for r in group if bool(r.enrollable) and r.embedding]
    protected, victim = longs[0], longs[1]

    # 用户手动改判 protected（corrected=1）；victim 是同组一条「机器判的」句子，
    # 先同样挂上 sid 但 corrected=0 —— 重跑后它必须被打回机器结论。
    repo_utterances.update_utt(
        protected.id, speaker_id=sid, match_state="manual", corrected=True
    )
    repo_utterances.update_utt(
        victim.id, speaker_id=sid, match_state="manual", corrected=False
    )

    async def _run() -> None:
        state = AppState(settings=cfg["settings"])
        orch = TaskOrchestrator(cfg["settings"], EventBus(), state)
        tid = await orch.enqueue(pid, from_stage=int(Stage.MATCH), no_cloud=True)
        await orch.run_one(tid)
        task = repo_projects.get_task(tid)
        assert task is not None and task.status == "succeeded"

    asyncio.run(_run())
    db.close_thread_connection()
    db.init_db(cfg["settings"].db_path)

    after = {r.id: r for r in repo_utterances.all_by_project(pid)}
    kept = after[protected.id]
    assert kept.speaker_id == sid, "用户手动改判的句子被 ⑦ MATCH 整组覆盖了（T-200 根因复现）"
    assert kept.match_state == "manual" and bool(kept.corrected) is True

    redone = after[victim.id]
    assert not (redone.speaker_id == sid and redone.match_state == "manual"), (
        "同组未校准的句子应被机器重写 —— 否则说明第⑦阶段根本没跑，用例失去意义"
    )
    assert redone.speaker_id is None and redone.match_state == "new"
