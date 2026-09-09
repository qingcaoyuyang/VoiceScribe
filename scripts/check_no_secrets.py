#!/usr/bin/env python3
"""仓库凭据扫描（门禁 G2 / H6）：运行时读取 .env 的真实值，全仓扫描明文泄漏。

设计要点：
  * 仓库内**不写死任何凭据片段**——连前 8 位都不写，脚本从 .env 现取现扫；
  * 覆盖工作区文本文件 + git 全部历史（git log -p），命中即为泄漏；
  * 只输出「哪个文件第几行命中哪个键名」，绝不输出命中的值本身。

用法：
    uv run python scripts/check_no_secrets.py            # 扫工作区 + git 历史
    uv run python scripts/check_no_secrets.py --workdir   # 只扫工作区（CI 快路径）
"""

from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENV_PATH = REPO / ".env"

# 需要扫描的凭据键（值太短的跳过，避免误伤普通词）
SECRET_KEYS = ("VS_SPEECH_API_KEY", "VS_TOS_AK", "VS_TOS_SK")
MIN_LEN = 8

# 跳过的目录与二进制后缀
SKIP_PARTS = {".git", ".venv", "venv", "__pycache__", "node_modules",
              ".mypy_cache", ".ruff_cache", ".pytest_cache", "data"}
BINARY_EXT = {".wav", ".mp3", ".mp4", ".mov", ".m4a", ".flac", ".onnx",
              ".npz", ".db", ".sqlite", ".sqlite3", ".zip", ".vsproj",
              ".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2", ".pdf"}
TEXT_EXT = {".py", ".md", ".txt", ".json", ".sh", ".js", ".html", ".css",
            ".toml", ".yml", ".yaml", ".example", ".cfg", ".ini", ".ts", ".env"}


def load_secrets() -> dict[str, str]:
    """从 .env 现取真实值。缺失 .env 时返回空（本机无凭据 → 无从泄漏）。"""

    if not ENV_PATH.exists():
        return {}
    out: dict[str, str] = {}
    for line in ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Z0-9_]+)\s*=\s*(.*)$", line)
        if not m:
            continue
        key, raw = m.group(1), m.group(2).strip().strip('"').strip("'")
        if key in SECRET_KEYS and len(raw) >= MIN_LEN:
            out[key] = raw
    return out


def iter_text_files() -> list[Path]:
    files: list[Path] = []
    for p in REPO.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = set(p.relative_to(REPO).parts[:-1])
        if rel_parts & SKIP_PARTS:
            continue
        if p.name == ".env":  # 真值只应存在于 .env 本体
            continue
        if p.suffix.lower() in BINARY_EXT:
            continue
        if p.suffix.lower() not in TEXT_EXT:
            continue
        files.append(p)
    return files


def scan_workdir(secrets: dict[str, str]) -> list[str]:
    hits: list[str] = []
    for p in iter_text_files():
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for key, val in secrets.items():
                if val in line:
                    rel = p.relative_to(REPO)
                    hits.append(f"{rel}:{lineno} 命中 {key}")
    return hits


def scan_git_history(secrets: dict[str, str]) -> list[str]:
    """git log -p 全历史扫描（提交信息 + 全部 diff 行）。"""

    try:
        proc = subprocess.run(
            ["git", "log", "--all", "-p", "--no-color", "-U0"],
            cwd=REPO, capture_output=True, text=True, timeout=600, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ["git log 执行失败/超时，无法扫描历史"]
    if proc.returncode != 0:
        return [f"git log 返回码 {proc.returncode}"]
    blob = proc.stdout
    hits: list[str] = []
    for key, val in secrets.items():
        n = blob.count(val)
        if n:
            hits.append(f"git 历史中出现 {key} 共 {n} 处（需 filter-repo 清理或轮换凭据）")
    return hits


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", action="store_true", help="只扫工作区，跳过 git 历史")
    args = ap.parse_args()

    secrets = load_secrets()
    if not secrets:
        print("⚠ 未找到 .env 或其中无可扫描凭据，跳过（本机无凭据即无泄漏风险）")
        return 0

    print(f"扫描 {len(secrets)} 个凭据键：{', '.join(sorted(secrets))}")
    print(f"工作区文本文件：{len(iter_text_files())} 个")

    hits = scan_workdir(secrets)
    if not args.workdir:
        hits += scan_git_history(secrets)

    if hits:
        print("\n✗ 发现明文凭据泄漏：")
        for h in hits:
            print("  -", h)
        return 1
    print("✓ 未发现任何凭据明文泄漏（工作区" + ("）" if args.workdir else " + git 历史）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

