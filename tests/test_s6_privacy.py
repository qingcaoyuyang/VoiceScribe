"""S6 数据安全与合规（《05》§7）：T-161 ~ T-165 的后端契约。

TC-181 库内无明文向量 / TC-182 加解密往返一致 / TC-183 密钥缺失明确报错 /
TC-184 未同意不可建档 / TC-185 同意留痕可查 / TC-186~187 一键抹除无残留 /
TC-188 审计日志覆盖关键动作 / T-161 老库补加密 + 验收脚本 0 命中。

集成层在黄金样本的隔离副本上走 TestClient；加密层用合成向量，不碰云端、零花费。
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy
import pytest
from fastapi.testclient import TestClient

from src.constants import EMBED_DIM
from src.storage import db, repo_speakers, repo_utterances
from src.util import crypto
from src.util.crypto import CryptoError

REPO_ROOT = Path(__file__).resolve().parents[1]
S: dict[str, Any] = {}


@pytest.fixture
def client(golden_copy: dict[str, Any]) -> Iterator[TestClient]:
    from src.api.app import create_app

    db.close_thread_connection()
    db.init_db(golden_copy["settings"].db_path)
    with TestClient(create_app(golden_copy["settings"])) as c:
        yield c
    db.close_thread_connection()


@pytest.fixture
def pid(client: TestClient, golden_copy: dict[str, Any]) -> str:
    return str(golden_copy["pid"])


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, f"{resp.status_code} {resp.text[:400]}"
    body = resp.json()
    assert body["ok"] is True
    return body["data"]


def _err(resp: Any) -> dict[str, Any]:
    body = resp.json()
    assert body["ok"] is False
    return body


def _raw(db_path: Path, sql: str) -> list[tuple[Any, ...]]:
    """绕过应用层直接看落库字节 —— 「没有明文」这件事只能在库里验。"""

    con = sqlite3.connect(db_path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _verify() -> Any:
    """加载验收脚本本体（交付物与 TC 必须验同一份代码）。"""

    path = REPO_ROOT / "scripts" / "verify_no_plaintext_embedding.py"
    spec = importlib.util.spec_from_file_location("vs_verify_embedding", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_script(mod: Any, db_path: Path) -> int:
    keep = sys.argv
    sys.argv = ["verify_no_plaintext_embedding.py", str(db_path)]
    try:
        return int(mod.main())
    finally:
        sys.argv = keep


def _unit_vec(i: int = 0) -> numpy.ndarray:
    v = numpy.zeros(EMBED_DIM, dtype=numpy.float32)
    v[i] = 1.0
    return v


def _resolve(client: TestClient, pid: str, raw: int, **body: Any) -> Any:
    return client.post(f"/api/projects/{pid}/speakers/{raw}/resolve", json=body)


def test_t184_consent_required(client: TestClient, pid: str) -> None:
    """未勾选同意 → 400 CONSENT_REQUIRED，且库里一个档案都不许冒出来。"""

    r = _resolve(client, pid, 1, action="new", name="无同意甲")
    assert r.status_code == 400 and _err(r)["error_code"] == "CONSENT_REQUIRED"
    r = _resolve(client, pid, 1, action="confirm", speaker_id="whatever")
    assert r.status_code == 400 and _err(r)["error_code"] == "CONSENT_REQUIRED"
    assert _data(client.get("/api/speakers"))["total"] == 0  # 关卡必须真的挡住
    # 撤销认名不动声纹库，不需要同意
    assert _resolve(client, pid, 1, action="unassign").status_code == 200


def test_t182_crypto_roundtrip(tmp_path: Path) -> None:
    box = crypto.SecretBox(tmp_path)
    raw = b"\x00\x01\x02" * 100
    ct = box.encrypt_bytes(raw)
    assert ct != raw and box.decrypt_bytes(ct) == raw
    assert box.encrypt_bytes(raw) != ct  # nonce 随机
    other = crypto.SecretBox(tmp_path / "other")  # 换密钥 → 明确报错，不是静默错值
    with pytest.raises(CryptoError):
        other.decrypt_bytes(ct)


def test_t181_185_enroll_encrypts_and_records_consent(
    client: TestClient, pid: str, golden_copy: dict[str, Any]
) -> None:
    d = _data(_resolve(client, pid, 1, action="new", name="加密测试甲", consent=True))
    sid = str(d["speaker_id"])
    S["sid"] = sid
    assert d["applied"] > 0 and d["samples"] > 0

    db_path = Path(golden_copy["settings"].db_path)
    verify = _verify()
    assert verify.scan(db_path) == []  # 中心 + 样本都不许有明文

    centers = _raw(db_path, "SELECT center_embedding FROM speakers")
    assert centers and all(bytes(c[0])[:4] == b"VSE1" for c in centers)
    samples = _raw(db_path, "SELECT embedding FROM speaker_samples")
    assert samples and all(bytes(s[0])[:4] == b"VSE1" for s in samples)

    # 读回来仍是单位向量（往返无损）
    sp = repo_speakers.get_speaker(sid)
    assert sp is not None and abs(float(numpy.linalg.norm(sp.center)) - 1.0) < 1e-5

    # TC-185：同意留痕
    det = _data(client.get(f"/api/speakers/{sid}"))
    assert len(det["consents"]) == 1
    assert det["consents"][0]["kind"] == "enroll" and det["consents"][0]["method"] == "ui"


def test_t183_missing_key_explicit_error(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    sid = S["sid"]
    data_dir = Path(golden_copy["settings"].data_dir)
    repo_speakers.set_secret_box(None)  # 钥匙串与 .keyfile 全丢
    try:
        with pytest.raises(CryptoError, match="主密钥不可用"):
            repo_speakers.get_speaker(sid)
        r = client.get(f"/api/speakers/{sid}")
        assert r.status_code == 500
        assert _err(r)["error_code"] == "CRYPTO_UNAVAILABLE"
        assert "主密钥" in _err(r)["message"]  # 不能只回「服务内部错误」
    finally:
        repo_speakers.set_secret_box(crypto.get_box(data_dir))
    assert repo_speakers.get_speaker(sid) is not None  # 密钥回来后还能读


def test_t186_188_audit_and_erase(client: TestClient, pid: str, golden_copy: dict[str, Any]) -> None:
    sid = S["sid"]
    db_path = Path(golden_copy["settings"].db_path)
    groups = _data(client.get(f"/api/projects/{pid}/separation-report"))["groups"]
    raws = [int(g["speaker_raw"]) for g in groups]
    split_target = max(groups, key=lambda g: g["utt_count"])["speaker_raw"]
    a, b = raws[0], raws[-1]

    _data(_resolve(client, pid, a, action="confirm", speaker_id=sid, consent=True))
    take = [u.id for u in repo_utterances.rows_by_speaker_raw(pid, b)[:2]]
    _data(client.post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": take, "action": "assign", "speaker_id": sid},
    ))
    _data(client.post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": take[:1], "action": "unassign"},
    ))
    if len(raws) >= 2:
        _data(client.post(f"/api/speakers/groups/{pid}/merge", json={"a": a, "b": b}))
    _data(client.post(
        f"/api/speakers/groups/{pid}/{split_target}/split",
        json={"uids": [u.id for u in repo_utterances.rows_by_speaker_raw(pid, split_target)][:1]},
    ))
    assert client.get(f"/api/projects/{pid}/export/transcript.txt").status_code == 200

    marked = [u for u in repo_utterances.all_by_project(pid) if u.speaker_id == sid]
    assert marked, "抹除前必须真有标了这个人的片段"

    d = _data(client.post(f"/api/speakers/{sid}/erase", json={}))
    assert d["reset_utterances"] == len(marked)
    assert d["deleted_consents"] >= 1  # 单跑本用例时只有 confirm 那一条
    assert d["deleted_samples"] > 0

    # TC-186：库里没残留
    assert repo_speakers.get_speaker(sid) is None
    assert repo_speakers.sample_count(sid) == 0
    assert repo_speakers.list_consents(sid) == []
    assert _raw(db_path, f"SELECT count(*) FROM speaker_samples WHERE speaker_id='{sid}'")[0][0] == 0
    assert _raw(db_path, f"SELECT count(*) FROM consents WHERE speaker_id='{sid}'")[0][0] == 0

    # TC-187：工程内回「未标识」
    assert all(u.speaker_id != sid for u in repo_utterances.all_by_project(pid))
    assert _data(client.get("/api/speakers"))["total"] == 0

    # speaker_merge / speaker_archive 也要落进审计
    x = _data(_resolve(client, pid, a, action="new", name="合并源乙", consent=True))["speaker_id"]
    y = _data(_resolve(client, pid, b, action="new", name="合并目标丙", consent=True))["speaker_id"]
    _data(client.post("/api/speakers/merge", json={"source_id": x, "target_id": y}))
    _data(client.delete(f"/api/speakers/{y}"))

    items = _data(client.get("/api/audit-log?limit=200"))["items"]
    actions = {it["action"] for it in items}
    assert {
        "speaker_create", "speaker_confirm", "speaker_unassign", "utterance_reassign",
        "speaker_group_merge", "speaker_split", "speaker_purge", "speaker_merge",
        "speaker_archive", "export",
    } <= actions, f"审计缺动作：{actions}"

    # 审计日志不记逐字稿原文（可随手转发的前提）
    first_text = repo_utterances.all_by_project(pid)[0].text
    assert first_text and all(first_text not in (it["detail"] or "") for it in items)


def test_t161_legacy_backfill_and_verify_script(tmp_path: Path) -> None:
    """存量明文行（老库）→ encrypt_legacy() 补加密 → 验收脚本 0 命中；幂等。"""

    db_path = tmp_path / "voicescribe.db"
    db.close_thread_connection()
    db.init_db(db_path)
    verify = _verify()
    try:
        # 模拟「老库 + 当时还没有加密」。生产启动会传 required=True，
        # 测试要单独降级，不能为了测试放宽生产的安全边界。
        repo_speakers.set_secret_box(None, required=False)
        sid = "legacy00000000000000000000000001"
        repo_speakers.create_speaker(
            sid=sid, name="老库甲", center=_unit_vec(0), color="#3B82F6", model_version="v4"
        )
        repo_speakers.add_sample(
            sample_id="legacy-sample-1", speaker_id=sid, embedding=_unit_vec(1), duration_ms=3000
        )
        assert len(verify.scan(db_path)) == 2  # 补加密前脚本必须抓出明文
        assert _run_script(verify, db_path) == 1

        repo_speakers.set_secret_box(crypto.get_box(tmp_path))
        assert repo_speakers.encrypt_legacy() == 2
        assert verify.scan(db_path) == []
        assert _run_script(verify, db_path) == 0
        assert repo_speakers.encrypt_legacy() == 0  # 幂等
        sp = repo_speakers.get_speaker(sid)  # 迁移不丢数据
        assert sp is not None and float(sp.center[0]) == pytest.approx(1.0)
    finally:
        repo_speakers.set_secret_box(None, required=False)
        db.close_thread_connection()


def test_t161_production_mode_refuses_plaintext_embedding(tmp_path: Path) -> None:
    """生产启动密钥不可用时，必须拒绝写声纹，而不是静默降级成明文。"""

    db_path = tmp_path / "voicescribe.db"
    db.close_thread_connection()
    db.init_db(db_path)
    try:
        repo_speakers.set_secret_box(None, required=True)
        with pytest.raises(crypto.CryptoError, match="主密钥不可用"):
            repo_speakers.create_speaker(
                sid="blocked000000000000000000000001",
                name="禁止明文",
                center=_unit_vec(0),
                color="#3B82F6",
                model_version="v4",
            )
    finally:
        repo_speakers.set_secret_box(None, required=False)
        db.close_thread_connection()


def test_t165_privacy_statement_served(client: TestClient) -> None:
    r = client.get("/privacy")
    assert r.status_code == 200
    for word in ("录了什么", "存哪", "存多久", "怎么删"):
        assert word in r.text, f"隐私声明必须回答「{word}」"
