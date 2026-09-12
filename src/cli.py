"""CLI（《03》§3.11）：开发与验收的主要入口。

子命令：
  selftest                  P0 环境自检（ffmpeg/模型/依赖/DB/.env）
  run <audio> [--name X] [--no-cloud]   P1 真实端到端
  import-sample <dir>       P2 从归档 JSON 零付费建工程（黄金样本）
  replay <project_id>       P1 从 asr_raw.json 重跑 ④~⑦，零付费
  resume <project_id>       P6 断点续跑
  embed-only <project_id>   P4 只跑 ⑤⑥⑦（声纹迭代用，零付费）
  recalibrate <project_id>  阈值复校
  costs                     付费审计
  diag [--out DIR]          一键诊断包（脱敏 zip，S5 T-154）
  serve                     起服务（单端口 8787，H7）

P-2 原则落地：--no-cloud / replay / embed-only / import-sample 绝不触碰付费接口。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from src import __version__
from src.config import REQUIRED_KEYS, ConfigError, Settings, load_settings
from src.constants import Stage
from src.logging_setup import get_logger, setup_logging
from src.util.timefmt import fmt_duration_cn

log = get_logger("cli")


def _settings(*, strict: bool = True) -> Settings:
    try:
        return load_settings(strict=strict)
    except ConfigError as exc:
        print(f"[配置错误] {exc}", file=sys.stderr)
        sys.exit(2)


def _init_db(s: Settings) -> None:
    from src.storage import db

    db.init_db(s.db_path)


def _print_progress_line(ev: Any, last: dict[str, float]) -> None:
    pct = round(float(ev.progress) * 100, 1)
    if pct == last.get("pct") and not ev.detail.get("failed"):
        return
    last["pct"] = pct
    eta = ev.detail.get("eta_sec")
    extra = ""
    if eta is not None and ev.detail.get("polling"):
        extra = f"（已等 {float(ev.detail.get('elapsed_sec', 0)):.0f}s，预计剩 {float(eta):.0f}s）"
    print(f"  [{ev.stage_label}] {pct:.0f}%{extra}", flush=True)
    if ev.detail.get("failed"):
        print(
            f"[失败] {ev.detail.get('error_code')} {ev.detail.get('message')}",
            file=sys.stderr,
        )


# ==================== selftest ====================


def cmd_selftest(_args: argparse.Namespace) -> int:
    """P0：逐项打印环境状态（TC-001~TC-006 的手工版）。"""

    import platform
    import shutil as _sh
    import sqlite3

    print(f"VoiceScribe selftest  v{__version__}  python {platform.python_version()}")
    ok_all = True

    def line(name: str, ok: bool, detail: str) -> None:
        nonlocal ok_all
        ok_all = ok_all and ok
        print(f"  [{'OK' if ok else 'NG'}] {name:<14} {detail}")

    import os

    missing = [k for k in REQUIRED_KEYS if not os.environ.get(k, "").strip()]
    # .env 可能还没进 os.environ：load_settings(strict=False) 会 load_dotenv
    try:
        s = load_settings(strict=False)
        missing = [k for k in REQUIRED_KEYS if not _has_key(k, s)]
    except ConfigError as exc:
        line(".env", False, str(exc).splitlines()[0])
        return 1
    line(".env", not missing, "必需键已配置" if not missing else f"缺少 {missing}（只报键名）")

    ff = _sh.which("ffmpeg")
    line("ffmpeg", bool(ff), ff or "未找到（brew install ffmpeg）")

    try:
        import numpy
        import sherpa_onnx

        line("sherpa-onnx", True, str(sherpa_onnx.version))
        line("numpy", True, numpy.__version__)
    except ImportError as exc:
        line("依赖", False, str(exc))
        return 1

    for banned in ("torch", "modelscope", "tensorflow"):
        try:
            __import__(banned)
            line(f"无{banned}", False, f"{banned} 不应出现（G1）")
            ok_all = False
        except ImportError:
            pass

    t0 = time.perf_counter()
    try:
        from src.voice.extractor import EmbeddingExtractor

        ex = EmbeddingExtractor(s.model_path)
        line("声纹模型", True, f"加载 {time.perf_counter() - t0:.2f}s dim={ex.dim}")
    except Exception as exc:
        line("声纹模型", False, str(exc))
        return 1

    try:
        _init_db(s)
        from src.storage import db

        tables = db.check_tables()
        line("数据库", all(tables.values()), f"{s.db_path} 表 {sum(tables.values())}/{len(tables)}")
        line("sqlite", True, sqlite3.sqlite_version)
    except Exception as exc:
        line("数据库", False, str(exc))
        return 1

    print(f"\n结论：{'全部通过' if ok_all else '存在问题，请检查上面 NG 项'}")
    return 0 if ok_all else 1


def _has_key(key: str, s: Settings) -> bool:
    mapping = {
        "VS_SPEECH_API_KEY": s.speech_api_key,
        "VS_TOS_AK": s.tos_ak,
        "VS_TOS_SK": s.tos_sk,
        "VS_TOS_BUCKET": s.tos_bucket,
    }
    return bool(mapping.get(key, ""))


# ==================== run ====================


def cmd_run(args: argparse.Namespace) -> int:
    """P1：真实端到端。音频 → 工程 → 8 阶段。--no-cloud 要求已有归档。"""

    audio = Path(args.audio).expanduser().resolve()
    if not audio.exists():
        print(f"[错误] 音频文件不存在：{audio}", file=sys.stderr)
        return 2
    s = _settings()
    setup_logging(s)
    _init_db(s)
    return asyncio.run(_run_async(s, audio, name=args.name, no_cloud=args.no_cloud))


async def _run_async(s: Settings, audio: Path, *, name: str | None, no_cloud: bool) -> int:
    from src.pipeline.events import EventBus
    from src.pipeline.orchestrator import TaskOrchestrator, est_cost_yuan
    from src.state import AppState
    from src.storage import files as files_mod
    from src.storage import repo_projects
    from src.util import ffmpeg
    from src.util.ids import new_id

    ext = audio.suffix.lstrip(".").lower()
    if not ffmpeg.is_supported_ext(ext):
        print(f"[错误] 不支持的格式：.{ext}", file=sys.stderr)
        return 2

    pid = new_id()
    files = files_mod.ProjectFiles(s.projects_dir, pid)
    files.ensure()
    dst = files.source_path(ext)
    shutil.copyfile(audio, dst)
    kind = "video" if ext in ffmpeg.VIDEO_EXTS else "audio"
    row = repo_projects.create_project(
        pid=pid,
        name=name or audio.stem,
        source_path=f"{pid}/source.{ext}",
        source_kind=kind,
        source_ext=ext,
        size_bytes=dst.stat().st_size,
    )
    print(f"[工程] id={pid} name={row.name}")
    if not no_cloud:
        try:
            info = await ffmpeg.probe(dst)
            print(
                f"[预估] 音频 {fmt_duration_cn(info.duration_ms)}，"
                f"预计费用 ≈{est_cost_yuan(info.duration_ms):.2f} 元"
            )
        except Exception:
            pass

    bus = EventBus()
    app_state = AppState(settings=s)
    orch = TaskOrchestrator(s, bus, app_state)
    tid = await orch.enqueue(pid, no_cloud=no_cloud)

    last: dict[str, float] = {}

    async def _watch() -> None:
        async for ev in bus.subscribe(pid):
            _print_progress_line(ev, last)
            if ev.detail.get("failed"):
                return
            if (
                ev.stage == int(Stage.CLEANUP)
                and (
                    ev.detail.get("done")
                    or ev.detail.get("finished")
                    or ev.detail.get("cleaned") is not None
                )
            ):
                return

    watcher = asyncio.create_task(_watch())
    try:
        await orch.run_one(tid)
    finally:
        watcher.cancel()

    task = repo_projects.get_task(tid)
    proj = repo_projects.get_project(pid)
    if task and task.status == "succeeded":
        from src.storage import repo_utterances

        stats = repo_utterances.project_stats(pid)
        counts = repo_utterances.match_state_counts(pid)
        print(
            f"\n[完成] 工程状态={proj.status if proj else '?'} "
            f"句数={stats['utterance_count']} 说话人={stats['speaker_count']} "
            f"短片段={stats['short_seg_count']} 认名分布={counts} "
            f"费用={proj.cost_yuan if proj else 0:.2f}元"
        )
        print(f"[提示] 打开 http://{s.host}:{s.port}/project.html?id={pid} 查看")
        return 0
    print(
        f"\n[未成功] task={task.status if task else '?'} "
        f"error={task.error if task else '?'}",
        file=sys.stderr,
    )
    return 1


# ==================== import-sample ====================


def cmd_import_sample(args: argparse.Namespace) -> int:
    """P2：从归档 JSON 零付费建工程（黄金样本 data/e2e-sample）。"""

    src_dir = Path(args.dir).expanduser().resolve()
    asr = src_dir / "asr_result_raw.json"
    if not asr.exists():
        alt = src_dir / "asr_raw.json"
        if alt.exists():
            asr = alt
        else:
            print(f"[错误] 未找到 {asr}", file=sys.stderr)
            return 2
    s = _settings(strict=False)
    setup_logging(s)
    _init_db(s)
    wav = src_dir / "meeting_16k.wav"
    return asyncio.run(_import_sample_async(s, src_dir, asr, wav, name=args.name))


async def _import_sample_async(
    s: Settings, src_dir: Path, asr: Path, wav: Path, *, name: str | None
) -> int:
    """把归档 asr_result_raw.json 当作云端结果，零付费跑 ④~⑦。"""

    from src.pipeline.events import EventBus
    from src.pipeline.orchestrator import TaskOrchestrator
    from src.state import AppState
    from src.storage import files as files_mod
    from src.storage import repo_projects
    from src.util import ffmpeg
    from src.util.ids import new_id

    pid = new_id()
    files = files_mod.ProjectFiles(s.projects_dir, pid)
    files.ensure()
    payload = json.loads(asr.read_text(encoding="utf-8"))
    files.write_json(files.asr_raw, payload)

    dur_ms: int | None = None
    size: int | None = None
    source_rel = ""
    if wav.exists():
        dst = files.source_path("wav")
        shutil.copyfile(wav, dst)
        source_rel = f"{pid}/source.wav"
        info = await ffmpeg.probe(dst)
        dur_ms = info.duration_ms
        size = info.size_bytes
    repo_projects.create_project(
        pid=pid,
        name=name or src_dir.name,
        source_path=source_rel,
        source_kind="audio",
        source_ext="wav",
        size_bytes=size,
        duration_ms=dur_ms,
    )

    bus = EventBus()
    app_state = AppState(settings=s)
    orch = TaskOrchestrator(s, bus, app_state)
    # 从阶段④（PARSE）开始：asr_raw.json 已就位，绝不付费（P-2）
    tid = await orch.enqueue(pid, from_stage=int(Stage.PARSE), no_cloud=True)
    await orch.run_one(tid)
    task = repo_projects.get_task(tid)
    from src.storage import repo_utterances

    stats = repo_utterances.project_stats(pid)
    proj = repo_projects.get_project(pid)
    print(
        f"[导入完成] project={pid} task={task.status if task else '?'} "
        f"句数={stats['utterance_count']} 词={stats['word_count']} 字={stats['char_count']} "
        f"说话人={stats['speaker_count']} 短片段={stats['short_seg_count']} "
        f"工程状态={proj.status if proj else '?'}"
    )
    if not wav.exists():
        print("[提示] 目录中无 meeting_16k.wav，仅导入逐字稿（无声纹/播放）")
    return 0 if task and task.status == "succeeded" else 1


# ==================== replay / resume / embed-only ====================


async def _rerun_async(s: Settings, pid: str, from_stage: int, no_cloud: bool) -> int:
    from src.pipeline.events import EventBus
    from src.pipeline.orchestrator import TaskOrchestrator
    from src.state import AppState
    from src.storage import repo_projects

    proj = repo_projects.get_project(pid)
    if proj is None:
        print(f"[错误] 工程不存在：{pid}", file=sys.stderr)
        return 2
    bus = EventBus()
    app_state = AppState(settings=s)
    orch = TaskOrchestrator(s, bus, app_state)
    tid = await orch.enqueue(pid, from_stage=from_stage, no_cloud=no_cloud)
    last: dict[str, float] = {}

    async def _watch() -> None:
        async for ev in bus.subscribe(pid):
            _print_progress_line(ev, last)
            if ev.detail.get("failed") or ev.detail.get("done"):
                return

    watcher = asyncio.create_task(_watch())
    try:
        await orch.run_one(tid)
    finally:
        watcher.cancel()
    task = repo_projects.get_task(tid)
    from src.storage import repo_utterances

    stats = repo_utterances.project_stats(pid)
    counts = repo_utterances.match_state_counts(pid)
    print(
        f"[重跑完成] from_stage={from_stage} task={task.status if task else '?'} "
        f"句数={stats['utterance_count']} 说话人={stats['speaker_count']} 认名分布={counts}"
    )
    return 0 if task and task.status == "succeeded" else 1


def cmd_replay(args: argparse.Namespace) -> int:
    """P1：从 asr_raw.json 重跑 ④~⑦，零付费。"""

    s = _settings(strict=False)
    setup_logging(s)
    _init_db(s)
    return asyncio.run(_rerun_async(s, args.project_id, int(Stage.PARSE), True))


def cmd_resume(args: argparse.Namespace) -> int:
    """P6：断点续跑（从上次完成的下一阶段继续；有归档则零付费）。"""

    s = _settings()
    setup_logging(s)
    _init_db(s)
    from src.storage import files as files_mod

    files = files_mod.ProjectFiles(s.projects_dir, args.project_id)
    done = files.completed_stages()
    start = (max(done) + 1) if done else int(Stage.INGEST)
    start = min(start, int(Stage.CLEANUP))
    print(f"[断点续跑] 已完成阶段 {done or '无'} → 从阶段 {start} 继续")
    return asyncio.run(_rerun_async(s, args.project_id, start, False))


def cmd_embed_only(args: argparse.Namespace) -> int:
    """P4：只跑 ⑤⑥⑦（声纹迭代用，零付费）。"""

    s = _settings(strict=False)
    setup_logging(s)
    _init_db(s)
    return asyncio.run(_rerun_async(s, args.project_id, int(Stage.SEGMENT), True))


# ==================== recalibrate / costs ====================


def cmd_recalibrate(args: argparse.Namespace) -> int:
    """阈值复校：对工程内已提取的 embedding 重算同人/不同人分布，打印建议阈值。"""

    s = _settings(strict=False)
    setup_logging(s)
    _init_db(s)
    import numpy as np

    from src.storage import repo_utterances
    from src.storage.repo_speakers import blob_to_emb

    rows = [r for r in repo_utterances.enrollable_rows(args.project_id) if r.embedding]
    if len(rows) < 2:
        print("[提示] 该工程可建库片段不足，无法复校（先跑 embed-only）")
        return 1
    vecs = [blob_to_emb(r.embedding) for r in rows]
    embs = np.stack([v for v in vecs if v is not None])
    spk = np.array([int(r.speaker_raw) for r in rows if r.embedding])
    sim = embs @ embs.T
    iu = np.triu_indices(len(rows), k=1)
    pair = sim[iu]
    same = spk[iu[0]] == spk[iu[1]]
    pos, neg = pair[same], pair[~same]
    print(f"[复校] 片段 {len(rows)} 对 {len(pair)}（同人 {len(pos)} / 不同人 {len(neg)}）")
    print(f"  同人   均值={pos.mean():.4f} std={pos.std():.4f}")
    print(f"  不同人 均值={neg.mean():.4f} std={neg.std():.4f}")
    for t in (0.55, 0.60, 0.62, 0.65, 0.70, 0.75, 0.80, 0.85):
        far = float((neg >= t).mean()) * 100
        frr = float((pos < t).mean()) * 100
        print(f"  阈值 {t:.2f}  FAR={far:5.2f}%  FRR={frr:5.2f}%")
    print(f"  当前配置 high={s.threshold_high} low={s.threshold_low} merge={s.merge_hint_cos}")
    return 0


def cmd_costs(_args: argparse.Namespace) -> int:
    """付费审计：asr_calls 汇总。"""

    s = _settings(strict=False)
    setup_logging(s)
    _init_db(s)
    from src.storage import repo_projects
    from src.util.timefmt import ms_to_clock

    summ = repo_projects.costs_summary()
    print(
        f"[付费审计] 总费用 {summ['total_cost_yuan']:.4f} 元  "
        f"付费调用 {summ['paid_calls']} 次  复用归档 {summ['reused_archive_calls']} 次"
    )
    for r in summ["recent"][:20]:
        dur = fmt_duration_cn(int(r.get("audio_dur_ms") or 0))
        reused = "复用" if r.get("reused_archive") else "付费"
        created = ms_to_clock(int(r.get("created_at") or 0) * 1000)
        print(
            f"  {created} project={str(r.get('project_id'))[:8]} {dur} {reused} "
            f"{float(r.get('cost_yuan') or 0):.4f}元 code={r.get('status_code')}"
        )
    return 0


# ==================== diag ====================


def cmd_diag(args: argparse.Namespace) -> int:
    """S5 T-154：一键诊断包。配置读不出来也要出包 —— 那正是最需要诊断的时刻。"""

    from src.diag import members, write_zip

    try:
        s = load_settings(strict=False)
    except ConfigError as exc:
        print(f"[警告] 配置读取异常，诊断包只含环境与库信息：{str(exc).splitlines()[0]}",
              file=sys.stderr)
        s = Settings()
    setup_logging(s)

    health: str | None = None
    if args.health:
        hp = Path(args.health)
        if hp.is_file():
            health = hp.read_text(encoding="utf-8", errors="replace")

    out = write_zip(s, Path(args.out), health=health)
    print(f"[诊断包] {out}")
    print(f"[内容] {' / '.join(members(out))}")
    print("[提示] 包内不含明文凭据、音频、逐字稿与声纹向量，可安全转发。")
    return 0


# ==================== serve ====================


def cmd_serve(_args: argparse.Namespace) -> int:
    """起服务（单端口 8787，H7）。供 start.sh / uvicorn 调用。"""

    import uvicorn

    s = _settings()
    setup_logging(s)
    print(f"[服务] http://{s.host}:{s.port}  （Ctrl+C 停止）", flush=True)
    uvicorn.run("src.api.app:create_app", factory=True, host=s.host, port=s.port,
                log_level="warning")
    return 0


# ==================== argparse ====================


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="voicescribe", description="VoiceScribe CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("selftest", help="P0 环境自检").set_defaults(func=cmd_selftest)

    pr = sub.add_parser("run", help="P1 真实端到端")
    pr.add_argument("audio")
    pr.add_argument("--name", default=None)
    pr.add_argument("--no-cloud", action="store_true", help="跳过 ②③，要求已有归档")
    pr.set_defaults(func=cmd_run)

    pi = sub.add_parser("import-sample", help="P2 从归档 JSON 零付费建工程")
    pi.add_argument("dir")
    pi.add_argument("--name", default=None)
    pi.set_defaults(func=cmd_import_sample)

    pp = sub.add_parser("replay", help="P1 从 asr_raw.json 重跑 ④~⑦（零付费）")
    pp.add_argument("project_id")
    pp.set_defaults(func=cmd_replay)

    pres = sub.add_parser("resume", help="P6 断点续跑")
    pres.add_argument("project_id")
    pres.set_defaults(func=cmd_resume)

    pe = sub.add_parser("embed-only", help="P4 只跑 ⑤⑥⑦（零付费）")
    pe.add_argument("project_id")
    pe.set_defaults(func=cmd_embed_only)

    pc = sub.add_parser("recalibrate", help="阈值复校")
    pc.add_argument("project_id")
    pc.set_defaults(func=cmd_recalibrate)

    sub.add_parser("costs", help="付费审计").set_defaults(func=cmd_costs)

    pdiag = sub.add_parser("diag", help="一键诊断包（脱敏 zip）")
    pdiag.add_argument("--out", default="logs", help="输出目录（默认 logs/）")
    pdiag.add_argument("--health", default=None, help="运行中服务的 /api/health 快照文件")
    pdiag.set_defaults(func=cmd_diag)

    sub.add_parser("serve", help="起服务（单端口 8787）").set_defaults(func=cmd_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
