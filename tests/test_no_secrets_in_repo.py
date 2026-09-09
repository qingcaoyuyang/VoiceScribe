"""凭据防泄漏门禁（G2/H6，TC-006/TC-007 同源）。

与 scripts/check_no_secrets.py 同一套逻辑，但以 pytest 形式纳入回归：
  * .env / data/ / logs/ 必须被 git 忽略（凭据与媒体永不入库）；
  * 工作区所有文本文件不得含 .env 里的真实凭据值；
  * .env.example 只允许占位符；
  * 代码与日志配置里凭据必须打码（mask 行为 + safe_summary 不含明文）。
git 历史扫描不在这里做（git log -p 全量扫描太慢，不适合每次回归都跑）；
历史侧由 scripts/check_no_secrets.py 承担，交付前已用 git-filter-repo 把
误入 doctest 的语音 API Key 从全部历史中替换为占位符，扫描现为全绿。
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from src.util.secret import mask

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = REPO_ROOT / ".env"
SECRET_KEYS = ("VS_SPEECH_API_KEY", "VS_TOS_AK", "VS_TOS_SK")
SKIP_PARTS = {".git", ".venv", "venv", "__pycache__", "node_modules",
              ".mypy_cache", ".ruff_cache", ".pytest_cache", "data", "logs"}
TEXT_EXT = {".py", ".md", ".txt", ".json", ".sh", ".js", ".html", ".css",
            ".toml", ".yml", ".yaml", ".example", ".cfg", ".ini", ".ts"}


def _load_secrets() -> dict[str, str]:
    if not ENV_PATH.exists():
        return {}
    out: dict[str, str] = {}
    for line in ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Z0-9_]+)\s*=\s*(.*)$", line)
        if not m:
            continue
        key, raw = m.group(1), m.group(2).strip().strip('"').strip("'")
        if key in SECRET_KEYS and len(raw) >= 8:
            out[key] = raw
    return out


def test_gitignore_covers_env_and_runtime_data() -> None:
    """git check-ignore：.env / data/ / logs/ 全部命中忽略规则。"""

    for target in (".env", "data/", "logs/"):
        r = subprocess.run(["git", "check-ignore", target], cwd=REPO_ROOT,
                           capture_output=True, text=True)
        assert r.returncode == 0, f"{target} 未被 .gitignore 覆盖"


def test_workdir_has_no_plaintext_credentials() -> None:
    """工作区文本文件扫描：真实凭据值出现在任何入库文件里即为失败。"""

    secrets = _load_secrets()
    if not secrets:
        return  # 本机无凭据 → 无从泄漏
    hits: list[str] = []
    for p in REPO_ROOT.rglob("*"):
        if not p.is_file():
            continue
        if set(p.relative_to(REPO_ROOT).parts[:-1]) & SKIP_PARTS:
            continue
        if p.name == ".env" or p.suffix.lower() not in TEXT_EXT:
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            for key, val in secrets.items():
                if val in line:
                    hits.append(f"{p.relative_to(REPO_ROOT)}:{lineno} 命中 {key}")
    assert hits == [], f"发现明文凭据：{hits}"


def test_env_example_only_placeholders() -> None:
    """.env.example 是模板：三个凭据键只允许空值或占位符，不许带真值形状。"""

    example = REPO_ROOT / ".env.example"
    assert example.is_file(), "缺少 .env.example 模板"
    secrets = _load_secrets()
    for line in example.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*([A-Z0-9_]+)\s*=\s*(.*)$", line)
        if not m or m.group(1) not in SECRET_KEYS:
            continue
        val = m.group(2).strip().strip('"').strip("'")
        assert val == "" or "你的" in val or "your" in val.lower() or "xxx" in val.lower() \
            or val.startswith("<"), f".env.example 的 {m.group(1)} 不像占位符"
        for real in secrets.values():
            assert val != real, ".env.example 含真实凭据"


def test_mask_never_reveals_full_value() -> None:
    """mask 只留前 4 位：对任何长度的凭据都不回明文（TC-006）。"""

    assert mask("1111aaaa-2222-bbbb-3333-cccc4444dddd") == "1111***"
    assert mask("AKLTaaaa1111bbbb2222") == "AKLT***"
    assert mask("") == ""
    for val in _load_secrets().values():
        m = mask(val)
        assert m.endswith("***") and val not in m and len(m) <= 8


def test_safe_summary_contains_no_plaintext(tmp_path: Path) -> None:
    """Settings.safe_summary（健康检查/设置页数据源）不含任何明文凭据。"""

    from src.config import Settings

    s = Settings(
        data_dir=tmp_path,
        model_path=tmp_path / "m.onnx",
        speech_api_key="1111aaaa-2222-bbbb-3333-cccc4444dddd",
        tos_ak="AKLTaaaa1111bbbb2222cccc3333dddd4444eeee",
        tos_sk="fake-secret-access-key-value-000000",
        tos_bucket="test-bucket",
    )
    summary = s.safe_summary()
    blob = repr(summary)
    assert "1111aaaa-2222" not in blob and "fake-secret" not in blob
    assert summary["speech_api_key"] == "1111***"
    assert summary["tos_ak"] == "AKLT***"
    assert summary["tos_sk"] == "已配置"
