"""TC-006 及配置校验：缺凭据只报键名与获取路径；阈值合法性；DB 覆盖白名单。"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.config import (
    REQUIRED_KEYS,
    ConfigError,
    Settings,
    apply_db_overrides,
    load_settings,
)

_CRED_ENV = (
    "VS_SPEECH_API_KEY",
    "VS_VOLC_SPEECH_API_KEY",
    "VS_TOS_AK",
    "VS_TOS_SK",
    "VS_TOS_BUCKET",
)


def test_missing_credentials_error_lists_keys_and_urls_never_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TC-006：错误消息含全部缺失键名与获取 URL，绝不含任何凭据值。"""

    for k in _CRED_ENV:
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(ConfigError) as ei:
        load_settings(env_path=tmp_path / "nonexistent.env", strict=True)
    msg = str(ei.value)
    for key, url in REQUIRED_KEYS.items():
        assert key in msg
        assert url in msg
    # 不打印值：错误里不应出现任何看起来像凭据的串
    assert "AKLT" not in msg


def test_alias_env_key_accepted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """VS_VOLC_SPEECH_API_KEY 是 VS_SPEECH_API_KEY 的兼容别名。"""

    monkeypatch.setenv("VS_VOLC_SPEECH_API_KEY", " alias-key-value ")
    monkeypatch.setenv("VS_TOS_AK", "AKLTxxxx")
    monkeypatch.setenv("VS_TOS_SK", "sk")
    monkeypatch.setenv("VS_TOS_BUCKET", "b")
    s = load_settings(env_path=tmp_path / "nope.env", strict=True)
    assert s.speech_api_key == "alias-key-value"  # 去首尾空白


def _full_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VS_SPEECH_API_KEY", "k")
    monkeypatch.setenv("VS_TOS_AK", "a")
    monkeypatch.setenv("VS_TOS_SK", "s")
    monkeypatch.setenv("VS_TOS_BUCKET", "b")


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"threshold_low": 0.9, "threshold_high": 0.8}, "low >= high"),
        ({"threshold_low": 0.0}, "low = 0"),
        ({"threshold_high": 1.5}, "high > 1"),
        ({"emb_update_w": 1.2}, "w >= 1"),
        ({"emb_update_w": 0.0}, "w = 0"),
        ({"min_seg_sec": 0.0}, "min_seg <= 0"),
        ({"topk": 0}, "topk < 1"),
        ({"softmax_t": -1.0}, "T <= 0"),
        ({"port": 0}, "port < 1"),
        ({"port": 70000}, "port > 65535"),
        ({"min_pct_show": 0.7}, "min_pct_show >= auto_confirm_pct"),
    ],
)
def test_validate_rejects_bad_combos(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kwargs: dict[str, float], why: str
) -> None:
    _full_env(monkeypatch)
    for k, v in kwargs.items():
        monkeypatch.setenv(f"VS_{k.upper()}", str(v))
    with pytest.raises(ConfigError, match=r"非法|需"):
        load_settings(env_path=tmp_path / "nope.env", strict=True)


def test_apply_db_overrides_whitelist_and_revalidation() -> None:
    base = Settings(threshold_high=0.8, threshold_low=0.62)
    # 合法覆盖
    s2 = apply_db_overrides(base, {"threshold_high": "0.85", "topk": "5"})
    assert s2.threshold_high == 0.85 and s2.topk == 5
    # 未知键 / 非 TUNABLE 键被忽略
    s3 = apply_db_overrides(base, {"speech_api_key": "hacked", "no_such_key": "1", "port": "9999"})
    assert s3.speech_api_key == "" and s3.port == base.port
    # 非法组合（low > high）→ ConfigError，不落库
    with pytest.raises(ConfigError):
        apply_db_overrides(base, {"threshold_low": "0.95"})
    # 类型转换失败 → 保留原值
    s4 = apply_db_overrides(base, {"topk": "abc"})
    assert s4.topk == base.topk


def test_safe_summary_masks_credentials() -> None:
    s = Settings(
        speech_api_key="1111aaaa-2222-bbbb-3333-cccc4444dddd",
        tos_ak="AKLTaaaa1111bbbb2222cccc3333dddd4444eeee",
        tos_sk="supersecretvalue",
        tos_bucket="mybucket",
    )
    summ = s.safe_summary()
    assert summ["speech_api_key"] == "1111***"
    assert summ["tos_ak"].startswith("AKLT") and summ["tos_ak"].endswith("***")
    assert summ["tos_sk"] == "已配置"
    joined = str(summ)
    assert "supersecretvalue" not in joined
    assert "cccc4444" not in joined
