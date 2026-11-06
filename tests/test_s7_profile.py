"""S7-new 人物画像契约测试（T-182~T-189）。

四层覆盖：
  * 纯函数（src/profile/stats.py、金句累积 merge_quotes）：零网络、确定性；
  * 本地强制（MBTI 字母本地推、金句防幻觉、越界引用丢弃）；
  * 作业（src/profile/runner.py）：语料不足短路**不花钱**、成功落库 + md 资产、金句跨版本累积；
  * 路由（src/api/routes_profiles.py）：查询 / 入队 / 纠正 / 下载四条路径。

全部离线：HTTP 层用 httpx.MockTransport 顶掉，不打云端、不花钱。
黄金工程（pristine_golden）跑完流水线时**还没有任何认名**，所以用例自己建声纹 + 整组认名：
把「说话人1」（146 句 / 669 秒）挂到画像主人名下，才过得去本地语料门槛（180 秒 / 20 句）。
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import numpy
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config import Settings
from src.constants import EMBED_DIM, STAGE_PROFILE, MatchState, TaskKind
from src.llm import client as llm_client
from src.llm import registry
from src.pipeline.events import EventBus
from src.pipeline.orchestrator import TaskContext
from src.profile import prompts, stats
from src.profile import runner as profile_runner
from src.storage import (
    db,
    repo_audit,
    repo_llm,
    repo_profiles,
    repo_projects,
    repo_speakers,
    repo_utterances,
)
from src.storage.files import ProjectFiles, profile_md
from src.util.ids import new_id

API_KEY_PLAINTEXT = "sk-ark-0123456789abcdef"
RAW_MAIN = 1      # 黄金样本里发言最多的「说话人1」：146 句 / 669 秒 → 过得了语料门槛
RAW_TINY = 3      # 只有 7 句 / 51 秒 → 语料不足，用来验证「短路不调模型」


# ---------------- 小工具 ----------------


class _FakeRow:
    """stats 只读这几个属性；用它就能零 DB 地测纯函数。"""

    def __init__(
        self, *, pid: str, seq: int, start_ms: int, end_ms: int, text: str,
        sid: str | None, raw: int = 1,
    ) -> None:
        self.project_id = pid
        self.seq = seq
        self.start_ms = start_ms
        self.end_ms = end_ms
        self.text = text
        self.speaker_id = sid
        self.speaker_raw = raw


def _chat_body(text: str, *, p: int = 900, c: int = 200) -> dict[str, Any]:
    """OpenAI 兼容协议的响应体（方舟 / DeepSeek 都是这个形状）。"""

    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c},
    }


def _provider(settings: Settings, **over: Any) -> repo_llm.ProviderRow:
    base: dict[str, Any] = {
        "name": "画像-DeepSeek", "protocol": "openai_compatible",
        "base_url": "http://127.0.0.1:9/v1", "model": "deepseek-chat",
        "api_key_enc": registry.encrypt_key(settings, API_KEY_PLAINTEXT),
        "price_in": 1.0, "price_out": 2.0, "is_default": 1,
    }
    base.update(over)
    return repo_llm.create_provider(**base)


def _profile_json(quote: str, *, cite: int = 1, model_type: str = "ISFP") -> dict[str, Any]:
    """模型侧的一份合格画像。type 刻意报一个错误的字母组合 —— 用来验证字母是**本地推**的。"""

    return {
        "mbti": {"EI": {"E": 60, "I": 40}, "SN": {"S": 45, "N": 55},
                 "TF": {"T": 65, "F": 35}, "JP": {"J": 52, "P": 48},
                 "type": model_type, "confidence": "high", "basis": "按发言文本推断"},
        "jung_functions": {
            key: {"score": score, "confidence": "medium"}
            for key, score in {"Te": 100, "Ni": 100, "Se": 100, "Fi": 0,
                               "Ti": 0, "Ne": 0, "Fe": 0, "Si": 0}.items()
        },
        "style": {"summary": "表达务实，先给结论再补细节。", "sentence": "短句多",
                  "humor": "偶尔自嘲", "directness": "直接", "tone": "平稳"},
        "values": [{"text": "反复强调产能与交付", "cites": [cite]}],
        "quotes": [{"text": quote, "why": "把原则说得最清楚的一句", "cites": [cite]}],
        "consistency": [{"text": "排产节奏",
                         "points": [{"text": "9 月切新产线", "cites": [cite]}]}],
        "insufficient": False, "insufficient_reason": "",
    }


def _attribution(cfg: dict[str, Any], *, name: str, raw: int) -> str:
    """新建一个声纹，并把黄金样本里 speaker_raw 那一组整组认名到它名下。"""

    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid, name=name, center=numpy.zeros(EMBED_DIM, dtype=numpy.float32),
        color="#3b82f6", model_version="test",
    )
    n = repo_utterances.bulk_update_match(
        cfg["pid"], raw, speaker_id=sid, match_state=MatchState.AUTO)
    assert n > 0, "黄金样本里应该有这一组说话人"
    return sid


def _lines_of(cfg: dict[str, Any], sid: str, want: int) -> list[tuple[str, int]]:
    """按 build_corpus 的取行顺序，取前 want 句「够长的」原话（返回 text 与 seq）。

    gid=1 一定落在第一句上，所以 lines[0] 就是 gid=1 的那句。
    """

    out: list[tuple[str, int]] = []
    for r in repo_utterances.all_by_project(cfg["pid"]):
        if str(r.speaker_id or "") != sid:
            continue
        text = str(r.text).strip()
        if len(prompts.norm_text(text)) >= prompts.QUOTE_MIN_CHARS:
            out.append((text, int(r.seq)))
        if len(out) >= want:
            break
    assert len(out) >= want, "黄金样本里应该能取到这么多够长的原话"
    return out


def _profile_ctx(settings: Settings, pid: str, sid: str) -> TaskContext:
    """组装一次画像作业环境（与编排器同构：tasks 行 + TaskContext）。"""

    tid = new_id()
    repo_projects.create_task(
        tid=tid, project_id=pid, stage=STAGE_PROFILE,
        kind=TaskKind.PROFILE.value, ref_id=sid,
    )
    return TaskContext(
        project_id=pid, task_id=tid, settings=settings,
        files=ProjectFiles(settings.projects_dir, pid), bus=EventBus(),
    )


def _ok_transport(body: dict[str, Any]) -> Callable[[Any], httpx.Response]:
    text = json.dumps(body, ensure_ascii=False)
    return lambda req: httpx.Response(200, json=_chat_body(text))


# ---------------- 夹具 ----------------


@pytest.fixture
def s7_env(pristine_golden: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """用例级 pristine 副本 + 全局 db 指向它（用例会真实改库：建声纹、认名、落画像）。"""

    db.close_thread_connection()
    db.init_db(pristine_golden["settings"].db_path)
    repo_projects.set_status(pristine_golden["pid"], "finalized")
    _provider(pristine_golden["settings"])      # 画像作业要先有 Provider（默认这一个）
    yield pristine_golden
    db.close_thread_connection()


@pytest.fixture
def llm_transport() -> Iterator[Callable[[Any], None]]:
    """把 LLM 客户端的 HTTP 层换成 mock：代码路径（含落库）完全不变，只是不发真网络。"""

    def use(handler: Any) -> None:
        llm_client.set_transport(httpx.MockTransport(handler))

    yield use
    llm_client.set_transport(None)


@pytest.fixture
def api(s7_env: dict[str, Any]) -> Iterator[TestClient]:
    with TestClient(create_app(s7_env["settings"])) as c:
        yield c


# ---------------- 一、纯函数：本地统计与语料 ----------------


def test_local_stats_marks_insufficient_below_threshold() -> None:
    """R7-9：< 180 秒或 < 20 句就标 insufficient —— runner 据此短路，不调模型。"""

    rows = [
        _FakeRow(pid="p1", seq=i, start_ms=i * 10_000, end_ms=i * 10_000 + 10_000,
                 text="这次我们先看排产", sid="sp")
        for i in range(20)
    ]
    local = stats.local_stats("sp", {"p1": rows}, {"sp": "甲"})
    assert local["stats"]["utterances"] == 20
    assert local["stats"]["seconds"] == 200
    assert local["insufficient"] is False

    thin = stats.local_stats("sp", {"p1": rows[:5]}, {"sp": "甲"})
    assert thin["insufficient"] is True and thin["stats"]["seconds"] == 50


def test_local_stats_counts_fillers_and_relations() -> None:
    """口头禅只看句首 2/3 字、出现 >= 3 次才收；对话邻接只认「前后紧邻的另一个人」。"""

    rows = [
        _FakeRow(pid="p1", seq=i, start_ms=i * 5000, end_ms=i * 5000 + 4000,
                 text=("那个那个我们看一下" if i % 2 == 0 else "这个这个我来跟进"),
                 sid="sp" if i % 2 == 0 else None, raw=1 if i % 2 == 0 else 2)
        for i in range(6)
    ]
    local = stats.local_stats("sp", {"p1": rows}, {"sp": "甲"})
    assert {f["text"] for f in local["fillers"]} >= {"那个", "那个那"}
    assert local["relations"] and local["relations"][0]["name"] == "说话人2"


def test_build_corpus_reindexes_across_projects() -> None:
    """跨工程聚合时 seq 会重复 → 重新编号成全局 gid，并保留 project_id/seq 供回听。"""

    a = [_FakeRow(pid="pa", seq=i, start_ms=i * 1000, end_ms=i * 1000 + 900,
                  text="甲" + str(i), sid="sp") for i in range(3)]
    b = [_FakeRow(pid="pb", seq=i, start_ms=5000 + i * 1000, end_ms=5000 + i * 1000 + 900,
                  text="乙" + str(i), sid="sp") for i in range(2)]
    corpus = stats.build_corpus({"pb": b, "pa": a}, "sp", {"sp": "甲"})
    assert [c["gid"] for c in corpus] == [1, 2, 3, 4, 5]
    assert [c["project_id"] for c in corpus] == ["pa"] * 3 + ["pb"] * 2
    assert [c["seq"] for c in corpus] == [0, 1, 2, 0, 1]
    assert corpus[0]["who"] == "甲" and corpus[0]["clock"]


# ---------------- 二、纯函数：金句累积 ----------------


def _corpus_item(gid: int, seq: int, text: str, pid: str = "p1") -> dict[str, Any]:
    return {"gid": gid, "project_id": pid, "seq": seq, "start_ms": gid * 1000,
            "end_ms": gid * 1000 + 500, "clock": "00:0" + str(gid), "text": text,
            "who": "甲"}


def test_merge_quotes_accumulates_and_dedups_by_text() -> None:
    """重算不该把上次沉淀的金句冲掉：本轮在前、库里在后，同一句（标点差异也算同一句）只留一条。"""

    corpus = [_corpus_item(1, 7, "先看排产再定交付"), _corpus_item(2, 9, "交付不能拖")]
    ref7 = {"project_id": "p1", "seq": 7, "start_ms": 1000, "end_ms": 2000,
            "clock": "00:01"}
    new = [{"text": "交付不能拖", "why": "原则", "cites": [2]}]
    old = [{"text": "先看排产再定交付", "refs": [ref7], "gen": 1},
           {"text": "先看排产再定交付。", "refs": [ref7]}]        # 标点差异 → 同一句

    merged = prompts.merge_quotes(old, new, 2, corpus)
    assert [q["text"] for q in merged] == ["交付不能拖", "先看排产再定交付"]
    assert merged[0]["gen"] == 2 and merged[0]["refs"][0]["seq"] == 9
    assert merged[1]["gen"] == 1 and merged[1]["refs"][0]["seq"] == 7


def test_merge_quotes_drops_legacy_entry_whose_source_cannot_be_found() -> None:
    """旧条目没有 refs 时用本文回查；查不到**不保留** —— 宁可少一条，也不给点不开的出处。"""

    corpus = [_corpus_item(1, 3, "先把排产的顺序定下来")]
    old = [{"text": "先把排产的顺序定下来", "cites": [1], "gen": 1},
           {"text": "这句话现在的语料里已经没有了", "cites": [2], "gen": 1}]
    merged = prompts.merge_quotes(old, [], 2, corpus)
    assert [q["text"] for q in merged] == ["先把排产的顺序定下来"]
    assert merged[0]["refs"][0]["seq"] == 3 and "cites" not in merged[0]


def test_merge_quotes_evicts_oldest_when_library_is_full() -> None:
    """金句库有总量上限：超了淘汰最旧的（新的永远在最前）。"""

    limit = prompts.MAX_QUOTE_LIBRARY
    corpus = [_corpus_item(1, 1, "新抽到的一句")]
    old = [
        {"text": "旧句" + str(i), "gen": 1,
         "refs": [{"project_id": "p1", "seq": i, "start_ms": i * 1000,
                   "end_ms": i * 1000 + 500, "clock": "00:0"}]}
        for i in range(1, limit + 2)          # 已经有一满库 + 1 条
    ]
    merged = prompts.merge_quotes(old, [{"text": "新抽到的一句", "cites": [1]}], 2, corpus)
    assert len(merged) == limit
    assert merged[0]["text"] == "新抽到的一句"
    texts = [q["text"] for q in merged]
    assert "旧句1" in texts and "旧句" + str(limit + 1) not in texts


# ---------------- 三、本地强制：MBTI 与防幻觉 ----------------


def test_mbti_letters_are_derived_locally_and_bad_confidence_downgraded() -> None:
    """模型只给百分比：字母本地推（不给的轴/打平记 ?），置信度不在白名单降 low。"""

    warns: list[str] = []
    mbti = prompts._mbti({"EI": {"E": 0, "I": 0}, "SN": {"S": 10, "N": 90},
                          "TF": {"T": 50, "F": 50}, "JP": {"J": 80, "P": 20},
                          "type": "ENFP", "confidence": "极高"}, warns)
    assert mbti is not None
    assert mbti["type"] == "?N?J"          # 零和轴略过、打平记 ?、字母不采信模型
    assert mbti["confidence"] == "low"
    assert any("置信度" in w for w in warns)
    assert prompts._mbti({"EI": "不是字典"}, warns) is None


def test_mbti_normalises_percentages_to_hundred() -> None:
    """模型给 6:4 还是 30:20 都要归一成合计 100 —— 界面上的柱子才自洽。"""

    warns: list[str] = []
    mbti = prompts._mbti({"EI": {"E": 30, "I": 20}}, warns)
    assert mbti is not None and mbti["EI"] == {"E": 60, "I": 40}


def test_validate_drops_fabricated_quote_and_out_of_range_cites() -> None:
    """防幻觉三规则：越界引用丢、金句对不上原文丢（改写一律不算）。"""

    data = {
        "mbti": {"EI": {"E": 70, "I": 30}},
        "values": [{"text": "编出来的价值观", "cites": [999]}],
        "quotes": [{"text": "这段话是我编的", "cites": [1]},
                   {"text": "先看排产再定交付", "cites": [1]}],
        "consistency": [{"text": "议题", "points": [{"text": "越界", "cites": [42]}]}],
    }
    corpus = [{"gid": 1, "text": "我们要先看排产再定交付的节奏"}]
    content, warns = prompts.validate(data, corpus)
    assert content["values"] == []
    assert [q["text"] for q in content["quotes"]] == ["先看排产再定交付"]
    assert content["consistency"] == []
    assert any("防幻觉规则3" in w for w in warns)


def test_markdown_labels_quotes_by_generation_not_stale_gid() -> None:
    """金句出处标「第几版收录 + 时间」：累积保留的旧金句 gid 属于当年语料，标 gid 会误导。"""

    content = {
        "quotes": [{"text": "交付不能拖", "why": "原则", "gen": 2,
                    "refs": [{"project_id": "p1", "seq": 9, "start_ms": 65_000,
                              "end_ms": 66_000, "clock": "01:05"}]},
                   {"text": "没有出处的旧句"}],
    }
    md = prompts.to_markdown(content, "甲")
    assert "第 2 版收录 · 01:05" in md
    assert md.count("第 2 版收录") == 1


# ---------------- 四、作业：runner ----------------


def test_profile_short_circuits_without_calling_model(
    s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """语料不足 → 只回本地统计 + 明说原因，**一次模型都不调**（省钱、也不编）。"""

    sid = _attribution(s7_env, name="语料不足的人", raw=RAW_TINY)
    calls: list[Any] = []
    llm_transport(lambda req: calls.append(req) or httpx.Response(500))

    ctx = _profile_ctx(s7_env["settings"], s7_env["pid"], sid)
    out = asyncio.run(profile_runner.run(ctx))

    assert calls == [], "语料不足时不该发任何请求"
    assert out["insufficient"] is True and out["calls"] == 0 and out["cost_yuan"] == 0.0
    row = repo_profiles.get_profile(sid)
    assert row is not None and row.status == "ok" and row.generation == 1
    content = row.content()
    assert content["insufficient"] is True and "语料不足" in content["insufficient_reason"]
    assert content["stats"]["utterances"] == 7
    text = profile_md(s7_env["settings"].projects_dir, sid, create=False).read_text(
        encoding="utf-8")
    assert "## 数据不足" in text and "低于 180 秒" in text
    assert "## 金句沉淀" not in text


def test_profile_runner_ok_writes_profile_asset_and_call(
    s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """成功路径：内容 + 本地统计落库、md 资产落盘、那一次调用可回查、审计留痕。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    quote, seq = _lines_of(s7_env, sid, 1)[0]
    llm_transport(_ok_transport(_profile_json(quote)))

    ctx = _profile_ctx(s7_env["settings"], s7_env["pid"], sid)
    out = asyncio.run(profile_runner.run(ctx))

    assert out["calls"] == (1 if out["chunks"] == 1 else out["chunks"] + 1)
    row = repo_profiles.get_profile(sid)
    assert row is not None and row.status == "ok" and row.generation == 1
    assert row.cost_yuan > 0 and row.llm_call_id
    assert repo_llm.get_call(row.llm_call_id) is not None
    assert row.evidence()["model"] == "deepseek-chat"
    assert row.evidence()["basis_note"] == profile_runner.BASIS_NOTE

    content = row.content()
    assert content["mbti"]["type"] == "ENTJ"        # 模型报的是 ISFP：字母是本地推的
    assert content["mbti"]["confidence"] == "high"
    assert content["stats"]["utterances"] == 146
    assert content["fillers"] and content["relations"]
    q = content["quotes"][0]
    assert q["text"] == quote and q["gen"] == 1
    assert q["refs"][0]["project_id"] == s7_env["pid"] and q["refs"][0]["seq"] == seq

    text = profile_md(s7_env["settings"].projects_dir, sid, create=False).read_text(
        encoding="utf-8")
    assert "## 金句沉淀" in text and "第 1 版收录" in text
    assert any(a["action"] == "profile_generate" for a in repo_audit.list_recent(limit=50))


def test_profile_runner_drops_rewritten_quote(
    s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """金句必须逐字摘录：改写过的当场丢掉，并在 evidence 里告警（可审计）。"""

    sid = _attribution(s7_env, name="乙", raw=RAW_MAIN)
    quote, _ = _lines_of(s7_env, sid, 1)[0]
    body = _profile_json(quote)
    body["quotes"] = [
        {"text": quote, "why": "原话", "cites": [1]},
        {"text": "这句话是我自己编的，原话里根本没有", "why": "编的", "cites": [1]},
    ]
    llm_transport(_ok_transport(body))

    asyncio.run(profile_runner.run(
        _profile_ctx(s7_env["settings"], s7_env["pid"], sid)))

    row = repo_profiles.get_profile(sid)
    assert row is not None
    assert [q["text"] for q in row.content()["quotes"]] == [quote]
    assert any("防幻觉规则3" in w for w in row.evidence()["warnings"])


def test_profile_quotes_accumulate_across_runs(
    s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """金句沉淀：连跑两次各抽一句 → 两句都在、各自记版本；抽到同一句不重复收。"""

    sid = _attribution(s7_env, name="丙", raw=RAW_MAIN)
    first, seq1 = _lines_of(s7_env, sid, 1)[0]
    second, seq2 = _lines_of(s7_env, sid, 6)[5]
    state = {"quote": first}
    llm_transport(lambda req: httpx.Response(200, json=_chat_body(
        json.dumps(_profile_json(state["quote"]), ensure_ascii=False))))
    settings, pid = s7_env["settings"], s7_env["pid"]

    asyncio.run(profile_runner.run(_profile_ctx(settings, pid, sid)))
    state["quote"] = second
    asyncio.run(profile_runner.run(_profile_ctx(settings, pid, sid)))

    row = repo_profiles.get_profile(sid)
    assert row is not None and row.generation == 2
    quotes = row.content()["quotes"]
    assert [q["text"] for q in quotes] == [second, first]
    assert [q["gen"] for q in quotes] == [2, 1]
    assert quotes[1]["refs"][0]["seq"] == seq1      # 旧金句的出处仍然点得开
    assert quotes[0]["refs"][0]["seq"] == seq2

    # 第三次又抽到「第一句」：去重不重复沉淀，但版本号刷新到最新
    state["quote"] = first
    asyncio.run(profile_runner.run(_profile_ctx(settings, pid, sid)))
    row2 = repo_profiles.get_profile(sid)
    assert row2 is not None
    quotes2 = row2.content()["quotes"]
    assert [q["text"] for q in quotes2] == [first, second]
    assert [q["gen"] for q in quotes2] == [3, 2]


def test_profile_short_circuit_keeps_accumulated_quotes(
    s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """一次「语料不足」不该把已经沉淀的金句抹掉（重跑画像不该丢资产）。"""

    sid = _attribution(s7_env, name="丁", raw=RAW_MAIN)
    quote, _ = _lines_of(s7_env, sid, 1)[0]
    llm_transport(_ok_transport(_profile_json(quote)))
    settings, pid = s7_env["settings"], s7_env["pid"]
    asyncio.run(profile_runner.run(_profile_ctx(settings, pid, sid)))

    repo_utterances.bulk_update_match(
        pid, RAW_MAIN, speaker_id=None, match_state=MatchState.NEW)   # 认名被撤销 → 语料归零
    out = asyncio.run(profile_runner.run(_profile_ctx(settings, pid, sid)))

    assert out["insufficient"] is True
    row = repo_profiles.get_profile(sid)
    assert row is not None and row.generation == 2
    assert [q["text"] for q in row.content()["quotes"]] == [quote]


def test_profile_long_corpus_goes_map_reduce(
    s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """超长语料走 map → reduce，每次调用都落 llm_calls（费用透明、可逐条回看）。"""

    sid = _attribution(s7_env, name="戊", raw=RAW_MAIN)
    quote, _ = _lines_of(s7_env, sid, 1)[0]
    llm_transport(_ok_transport(_profile_json(quote)))
    settings = dataclasses.replace(s7_env["settings"], notes_chunk_chars=1000)

    out = asyncio.run(profile_runner.run(_profile_ctx(settings, s7_env["pid"], sid)))

    assert out["chunks"] >= 2 and out["calls"] == out["chunks"] + 1
    purposes = [c.purpose for c in repo_llm.list_calls(limit=300)]
    assert purposes.count("profile_map") == out["chunks"]
    assert purposes.count("profile_reduce") == 1


def test_profile_runner_fails_fast_when_speaker_is_gone(
    s7_env: dict[str, Any]
) -> None:
    """任务引用的声纹没了（被抹除）→ 明确失败，不留下半张画像。"""

    from src.pipeline.errors import ProfileFailed

    ctx = _profile_ctx(s7_env["settings"], s7_env["pid"], "nope-" + new_id())
    with pytest.raises(ProfileFailed, match="声纹"):
        asyncio.run(profile_runner.run(ctx))


# ---------------- 五、路由 ----------------


def test_get_profile_before_generation_is_200_with_exists_false(
    api: TestClient, s7_env: dict[str, Any]
) -> None:
    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    r = api.get("/api/speakers/" + sid + "/profile")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["exists"] is False and data["status"] == "none"
    assert data["generation"] == 0 and data["call_ids"] == []
    assert data["has_md_file"] is False and "content" not in data
    assert api.get("/api/speakers/" + "x" * 8 + "/profile").status_code == 404


def test_post_profile_rejects_speaker_without_corpus(
    api: TestClient, s7_env: dict[str, Any]
) -> None:
    """没有已认名的发言就不排队（否则排队也是白跑一趟）。"""

    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid, name="还没认名的人", center=numpy.zeros(EMBED_DIM, dtype=numpy.float32),
        color="#888888", model_version="test",
    )
    r = api.post("/api/speakers/" + sid + "/profile", json={})
    assert r.status_code == 400
    assert "认名" in r.json()["message"]


def test_post_profile_enqueues_a_profile_task(
    api: TestClient, s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """生成画像是作业（kind=profile + ref_id=speaker_id），不是同步请求。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    p = _provider(s7_env["settings"])
    llm_transport(_ok_transport(_profile_json("先看排产再定交付")))

    r = api.post("/api/speakers/" + sid + "/profile", json={"provider_id": p.id})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["project_id"] == s7_env["pid"] and data["provider_name"] == p.name
    task = repo_projects.get_task(data["task_id"])
    assert task is not None and task.kind == "profile" and task.ref_id == sid
    assert api.post("/api/speakers/" + "y" * 8 + "/profile", json={}).status_code == 404
    row = repo_profiles.get_profile(sid)
    assert row is not None
    ev = row.evidence()      # 后台可能已经跑完并覆写 evidence：两种形态都算通过
    assert ev.get("requested_provider_id") == p.id or ev.get("provider_id") == p.id


def test_patch_profile_overrides_survive_rerun(
    api: TestClient, s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """用户纠正写进 overrides：视图里盖过 AI 结论，重跑画像**不覆盖**（X2 边界）。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    assert api.patch("/api/speakers/" + sid + "/profile",
                     json={"summary": "先这样"}).status_code == 400      # 还没画像

    quote, _ = _lines_of(s7_env, sid, 1)[0]
    llm_transport(_ok_transport(_profile_json(quote)))
    settings, pid = s7_env["settings"], s7_env["pid"]
    asyncio.run(profile_runner.run(_profile_ctx(settings, pid, sid)))

    r = api.patch("/api/speakers/" + sid + "/profile", json={
        "mbti": {"EI": {"E": 80, "I": 20}, "type": "ENFJ"},
        "summary": "我自己觉得更像 ENFJ",
    })
    assert r.status_code == 200, r.text
    view = r.json()["data"]
    assert view["content"]["mbti"]["EI"] == {"E": 80, "I": 20}
    assert view["content"]["mbti"]["type"] == "ENFJ"
    assert view["content"]["mbti"]["overridden"] is True
    assert view["content"]["style"]["summary"] == "我自己觉得更像 ENFJ"
    assert view["overrides"]["summary"] == "我自己觉得更像 ENFJ"
    assert any(a["action"] == "profile_correct" for a in repo_audit.list_recent(limit=50))

    # 重跑：AI 的新结论进 content_json，用户的纠正仍在视图里（且版本号 +1）
    asyncio.run(profile_runner.run(_profile_ctx(settings, pid, sid)))
    got = api.get("/api/speakers/" + sid + "/profile").json()["data"]
    assert got["generation"] == 2
    assert got["content"]["style"]["summary"] == "我自己觉得更像 ENFJ"
    assert got["content"]["mbti"]["type"] == "ENFJ"
    row = repo_profiles.get_profile(sid)
    assert row is not None and row.overrides()["summary"] == "我自己觉得更像 ENFJ"


def test_patch_profile_reset_restores_ai_output(
    api: TestClient, s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """「恢复 AI 原值」：清空 overrides，视图回到模型产出；AI 原稿从未被改写（X2 边界）。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    quote, _ = _lines_of(s7_env, sid, 1)[0]
    llm_transport(_ok_transport(_profile_json(quote)))
    asyncio.run(profile_runner.run(
        _profile_ctx(s7_env["settings"], s7_env["pid"], sid)))

    r = api.patch("/api/speakers/" + sid + "/profile", json={
        "mbti": {"EI": {"E": 80, "I": 20}, "type": "ENFJ"},
        "summary": "我自己觉得更像 ENFJ",
    })
    assert r.status_code == 200, r.text
    assert r.json()["data"]["content"]["mbti"]["type"] == "ENFJ"

    got = api.patch("/api/speakers/" + sid + "/profile",
                    json={"reset": True}).json()["data"]
    assert got["overrides"] == {}
    assert got["content"]["mbti"]["type"] == "ENTJ"          # 回到本地推的字母
    assert "overridden" not in got["content"]["mbti"]
    assert got["content"]["style"].get("summary_overridden") is None
    assert got["content"]["style"]["summary"] != "我自己觉得更像 ENFJ"
    row = repo_profiles.get_profile(sid)
    assert row is not None and row.overrides() == {}
    assert row.content()["mbti"]["type"] == "ENTJ"            # AI 原稿一直没动


def test_profile_markdown_route_renders_when_file_missing(
    api: TestClient, s7_env: dict[str, Any]
) -> None:
    """下载 md：文件不在就现渲染一份（永远不让用户拿不到东西），且不留半截文件。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    assert api.get("/api/speakers/" + sid + "/profile/markdown").status_code == 400

    content = _profile_json("先看排产再定交付")
    content["quotes"] = [{"text": "先看排产再定交付", "why": "原则", "gen": 1,
                          "refs": [{"project_id": s7_env["pid"], "seq": 0,
                                    "start_ms": 65_000, "end_ms": 66_000, "clock": "01:05"}]}]
    repo_profiles.upsert_profile(
        sid, content_json=content, status="ok", generation=1,
        evidence_json={"provider_name": "画像-DeepSeek", "model": "deepseek-chat"},
    )

    r = api.get("/api/speakers/" + sid + "/profile/markdown")
    assert r.status_code == 200, r.text
    assert "text/markdown" in r.headers["content-type"]
    body = r.content.decode("utf-8")
    assert "人物画像" in body and "## 金句沉淀" in body and "第 1 版收录" in body
    assert "attachment" in r.headers["content-disposition"]


def test_profile_routes_404_for_unknown_speaker(
    api: TestClient,
) -> None:
    unknown = "s" + "z" * 9
    assert api.get("/api/speakers/" + unknown + "/profile").status_code == 404
    assert api.post("/api/speakers/" + unknown + "/profile", json={}).status_code == 404
    assert api.patch("/api/speakers/" + unknown + "/profile",
                     json={"summary": "x"}).status_code == 404
    assert api.get("/api/speakers/" + unknown + "/profile/markdown").status_code == 404
