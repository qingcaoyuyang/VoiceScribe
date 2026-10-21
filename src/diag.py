"""诊断包（S5 T-154）：把「出事时需要看的东西」一次性收集成 zip，且包内不得有明文凭据。

为什么生成逻辑在 Python 而不是全写在 diagnose.sh 里：脱敏必须是**子串级**的 ——
API Key 是一个普通 UUID，正则认不出来，只有把本机真实凭据值登记进 Redactor 做替换才可靠
（TC-013 同源思路）。shell 里做不到这件事。

包里只放状态与计数：版本 / 配置（脱敏）/ DB 统计 / 磁盘 / 日志尾巴 / 失败任务 /
可选的服务健康快照。**不放**音频、逐字稿、声纹向量、.env。
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

from src import __version__
from src.config import Settings
from src.logging_setup import get_logger
from src.util.secret import Redactor

log = get_logger(__name__)

LOG_TAIL_LINES = 400
FAILED_TASK_LIMIT = 20

_README = """VoiceScribe 诊断包

内容（全部为状态与计数，凭据一律经 Redactor 子串脱敏）：
  version.txt      版本 / Python / 平台 / ffmpeg / 声纹模型
  config.txt       配置摘要（凭据打码）与主密钥来源（不含密钥内容）
  database.txt     表清单、各表行数、任务分布、最近失败任务
  disk.txt         数据目录 / 工程目录 / 日志 / 备份占用与磁盘余量
  logs_tail.txt    最近 {lines} 行应用日志（已脱敏）
  failed_tasks.txt 最近 {failed} 条失败任务
  health.json      采集时服务若在运行，附 /api/health 快照

不含：.env、音频、逐字稿、声纹向量、主密钥内容。
"""


def _cmd(args: list[str], *, timeout: int = 20) -> str:
    """跑一条外部命令并返回输出（失败返回空串，绝不抛 —— 诊断本身不能因为缺工具就断）。"""

    # 这里只跑一次性短命令：ffmpeg -version、git rev-parse（"security" 走 crypto 自己那处，
    # 且不在本函数里）。绝不起常驻进程、绝不监听端口（H7 单端口）。
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (r.stdout or r.stderr).strip()


def _human(n: float) -> str:
    if n >= 1024**3:
        return f"{n / 1024**3:.1f}G"
    if n >= 1024**2:
        return f"{n / 1024**2:.1f}M"
    if n >= 1024:
        return f"{n / 1024:.0f}K"
    return f"{int(n)}B"


def _du(path: Path, *, limit: int = 200_000) -> str:
    """目录占用（人读）。纯 Python 遍历 —— 诊断不该因为本机缺 du 就少一块信息。

    limit 是防御性的：真被指到超大目录上时，宁可给出「部分统计」也不要挂住整条诊断。
    """

    if not path.exists():
        return "(不存在)"
    total = 0
    seen = 0
    for root, _dirs, files in os.walk(path, onerror=lambda _e: None):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                continue
            seen += 1
            if seen >= limit:
                return f"{_human(total)}（仅统计前 {limit} 个文件）"
    return _human(total)


def _version_text(settings: Settings) -> str:
    import numpy

    try:
        import sherpa_onnx

        sherpa = str(sherpa_onnx.version)
    except Exception:  # 依赖坏了正是要看的东西
        sherpa = "(不可用)"
    ff_lines = _cmd(["ffmpeg", "-version"]).splitlines()
    lines = [
        f"VoiceScribe {__version__}",
        f"python      {platform.python_version()}",
        f"platform    {platform.platform()}",
        f"ffmpeg      {ff_lines[0] if ff_lines else '(未找到)'}",
        f"sherpa-onnx {sherpa}",
        f"numpy       {numpy.__version__}",
        f"git commit  {_cmd(['git', 'rev-parse', '--short', 'HEAD']) or '(非 git 工作区)'}",
        f"模型文件    {settings.model_path}"
        f"（{'存在' if settings.model_path.exists() else '缺失'}）",
    ]
    return "\n".join(lines) + "\n"


def _key_status(settings: Settings) -> str:
    """主密钥来源（不生成、不读取内容）。缺密钥时声纹库读不出来，这是首要排查项。"""

    from src.util.crypto import key_status

    got = key_status(settings.data_dir)
    return {
        "keychain": "macOS 钥匙串（备份包不含它，换机需先在钥匙串恢复）",
        "file": "data/.keyfile（权限 600；备份/恢复请与该文件成对）",
        "missing": "**缺失** —— 已加密的声纹库将无法读取（新库首次落库时会自动生成）",
    }.get(got, got)


def _config_text(settings: Settings) -> str:
    lines = ["# 配置摘要（凭据已打码）", ""]
    for k, v in settings.safe_summary().items():
        lines.append(f"{k:24} {v}")
    lines += ["", f"# 主密钥来源：{_key_status(settings)}"]
    return "\n".join(lines) + "\n"


def _database_text(settings: Settings) -> str:
    lines: list[str] = []
    # 诊断只读：库不存在就如实说，别顺手 init_db 造一个空库出来（那会让「路径存在」失真）
    if not settings.db_path.exists():
        return f"# 库文件不存在：{settings.db_path}（服务还没启动过？）\n"
    try:
        # 诊断只读：不跑迁移、不建表、不生成 .bak。
        # 直接用只读连接回答「表是否齐全 / 行数 / 失败任务」。
        import sqlite3

        from src.storage import db

        con = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        have = {
            str(r["name"])
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        tables = {t: t in have for t in db.EXPECTED_TABLES}
        lines.append(f"# 库文件：{settings.db_path}")
        lines.append(f"路径存在：{settings.db_path.exists()}")
        missing = [t for t, ok in tables.items() if ok is False]
        lines.append(f"表齐全：{not missing}（期望 {len(tables)} 张，缺 {missing or '无'}）")
        lines.append("")
        lines.append("# 各表行数")
        for name in sorted(getattr(db, "EXPECTED_TABLES", ())):
            try:
                n = con.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            except Exception:
                n = -1
            lines.append(f"{name:24} {n}")
        lines.append("")
        lines.append("# 任务分布（status → 条数）")
        for r in con.execute("SELECT status, count(*) AS n FROM tasks GROUP BY status"):
            lines.append(f"  {r['status']:12} {r['n']}")
        lines.append("")
        lines.append(f"# 最近 {FAILED_TASK_LIMIT} 条失败任务")
        rows = con.execute(
            "SELECT id, project_id, kind, stage, error_code, started_at "
            "FROM tasks WHERE status='failed' ORDER BY started_at DESC LIMIT ?",
            (FAILED_TASK_LIMIT,),
        ).fetchall()
        for r in rows:
            lines.append(
                f"  {r['id']} project={r['project_id']} kind={r['kind']} "
                f"stage={r['stage']} code={r['error_code']} at={r['started_at']}"
            )
        if not rows:
            lines.append("  （无）")
        con.close()
    except Exception as exc:
        lines.append(f"# 读取数据库失败：{type(exc).__name__}: {exc}")
    return "\n".join(lines) + "\n"


def _disk_text(settings: Settings) -> str:
    lines = [
        f"数据目录   {settings.data_dir}  {_du(settings.data_dir)}",
        f"工程目录   {settings.projects_dir}  {_du(settings.projects_dir)}",
        f"日志目录   {settings.log_dir}  {_du(settings.log_dir)}",
        f"备份目录   {settings.data_dir.parent / 'backups'}  "
        f"{_du(settings.data_dir.parent / 'backups')}",
    ]
    try:
        free = shutil.disk_usage(settings.data_dir.parent)
        lines.append(
            f"磁盘余量   总 {free.total / 1e9:.1f}G / 已用 {free.used / 1e9:.1f}G / "
            f"可用 {free.free / 1e9:.1f}G"
        )
    except OSError as exc:
        lines.append(f"磁盘余量   读取失败：{exc}")
    lines.append(f"磁盘告警线 {settings.disk_warn_gb}G")
    return "\n".join(lines) + "\n"


def _logs_text(settings: Settings) -> str:
    path = settings.log_dir / "voicescribe.log"
    if not path.is_file():
        return f"# 日志文件不存在：{path}\n"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"# 读取日志失败：{exc}\n"
    tail = lines[-LOG_TAIL_LINES:]
    head = f"# {path}（共 {len(lines)} 行，取末尾 {len(tail)} 行）"
    return "\n".join([head, *tail]) + "\n"


def build_files(settings: Settings, *, health: str | None = None) -> dict[str, str]:
    """产出包内全部文本成员（名 → 内容）。全部内容在返回前统一过 Redactor。"""

    redactor = Redactor(settings.secret_values())
    files: dict[str, str] = {
        "README.txt": _README.format(lines=LOG_TAIL_LINES, failed=FAILED_TASK_LIMIT),
        "version.txt": _version_text(settings),
        "config.txt": _config_text(settings),
        "database.txt": _database_text(settings),
        "disk.txt": _disk_text(settings),
        "logs_tail.txt": _logs_text(settings),
    }
    if health:
        files["health.json"] = health if health.endswith("\n") else health + "\n"
    # 失败的诊断：把失败任务单独成文件，用户转发时不用翻 database.txt
    db_text = files["database.txt"]
    marker = "# 最近"
    files["failed_tasks.txt"] = (
        db_text[db_text.index(marker):] if marker in db_text else "（未能读取任务表）\n"
    )
    return {name: redactor.scrub(text) for name, text in files.items()}


def write_zip(settings: Settings, out_dir: Path, *, health: str | None = None) -> Path:
    """写出 logs/diag-<时间戳>.zip，返回产物路径。"""

    out_dir = Path(out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"diag-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    files = build_files(settings, health=health)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(files):
            z.writestr(name, files[name])
    log.info("诊断包已生成：%s（%d 个成员）", out, len(files))
    return out


def members(path: Path) -> list[str]:
    """只读列成员名（CLI 打印用）。"""

    with zipfile.ZipFile(path) as z:
        return z.namelist()
