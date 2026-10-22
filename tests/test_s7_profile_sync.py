"""S7-new2「长期积累」契约测试（T-191 八维评分 + T-195 过期判定 / 批量补跑 / 定稿自动更新）。

四层覆盖：
  * axes 纯函数：本地八维基线（¥0、确定性、可回听引用）、与模型分等权融合、越界夹取、缺项退回；
  * sync 状态机：未生成 / 已最新 / 待更新（说清为什么）/ 语料不足 / 排队中 / 失败；
  * sync 行为：批量补跑「语料不足不排队不花钱」，定稿自动更新的两道开关与「只认 finalized」；
  * 路由与资产：overview / sync 两个新接口、画像视图带上的 state + 版本轨迹、md 里的八维表。

全部离线：HTTP 层用 httpx.MockTransport 顶掉，不打云端、不花钱。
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
from src.profile import axes, prompts
from src.profile import runner as profile_runner
from src.profile import sync as profile_sync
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
RAW_MAIN = 1        # 146 句 / 669 秒 → 过得了语料门槛（180 秒 / 20 句）
RAW_OTHER = 4       # 115 句 / 351 秒 → 也过门槛（用来验证「已是最新」不被重算）
RAW_TINY = 3        # 7 句 / 51 秒 → 语料不足


# ---------------- 小工具（与 test_s7_profile 同构；刻意自足，不跨测试模块互相 import）----


def _chat_body(text: str, *, p: int = 900, c: int = 200) -> dict[str, Any]:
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


def _profile_json(quote: str, *, cite: int = 1) -> dict[str, Any]:
    """模型侧一份合格画像（含新的 portrait / axes / axes_note 三件套）。"""

    return {
        "portrait": "先看数字再拍板，很少寒暄，落地很紧。",
        "axes": {"data": 90, "structure": 40, "decision": 80, "warmth": 10,
                 "risk": 30, "pragmatic": 85, "vision": 20, "inquiry": 5},
        "axes_note": {"data": "开口就是数字", "warmth": "很少寒暄"},
        "mbti": {"EI": {"E": 60, "I": 40}, "SN": {"S": 45, "N": 55},
                 "TF": {"T": 65, "F": 35}, "JP": {"J": 52, "P": 48},
                 "type": "ISFP", "confidence": "high", "basis": "按发言文本推断"},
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
    """新建一个声纹，并把黄金样本里 raw 那一组整组认名到它名下。"""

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
    """按 build_corpus 的取行顺序，取前 want 句「够长的」原话（返回 text 与 seq）。"""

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


class _FakeOrch:
    """只记下入队参数，不真的跑作业（所以测试里费用恒为 0）。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def enqueue(self, project_id: str, **kw: Any) -> str:
        self.calls.append({"project_id": project_id, **kw})
        return "task-" + str(len(self.calls))


class _FakeState:
    """sync 只用到 settings（开关）与 orchestrator.enqueue 两样东西。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.orchestrator = _FakeOrch()


# ---------------- 夹具 ----------------


@pytest.fixture
def s7_env(pristine_golden: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """用例级 pristine 副本 + 全局 db 指向它（用例会真实改库：建声纹、认名、落画像）。"""

    db.close_thread_connection()
    db.init_db(pristine_golden["settings"].db_path)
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


# ---------------- 一、八维评分（纯函数、零费用）----------------


def test_local_axes_empty_corpus_is_all_zero_and_says_so() -> None:
    """空语料 → 八维全 0，不编造「平均分」这种没有依据的中间值。"""

    local = axes.local_axes([])
    assert len(local["items"]) == len(axes.AXIS_KEYS) == 8
    assert [i["score"] for i in local["items"]] == [0] * 8
    assert all(i["hits"] == 0 and i["refs"] == [] for i in local["items"])
    assert local["chars"] == 0 and local["questions"] == 0
    assert "本地词表基线" in local["basis"]


def test_local_axes_score_by_density_and_keep_listenable_refs() -> None:
    """分数来自可数的命中密度，且每维都能翻回具体句子（project_id + seq + 时间戳可回听）。"""

    corpus = [
        {"gid": 1, "seq": 3, "project_id": "p1", "clock": "00:10", "start_ms": 10_000,
         "end_ms": 12_000, "text": "上个月产能数据是 300 台，成本下降了两成，报表我发你。"},
        {"gid": 2, "seq": 4, "project_id": "p1", "clock": "00:20", "start_ms": 20_000,
         "end_ms": 22_000, "text": "同比增长百分之十五，效率提上来了。"},
    ]
    by = {i["key"]: i for i in axes.local_axes(corpus)["items"]}
    assert by["data"]["score"] > 0 and by["data"]["hits"] >= 4
    assert by["data"]["terms"], "命中过的词要摊开给用户看，别只给一个分数"
    ref = by["data"]["refs"][0]
    assert ref["project_id"] == "p1" and ref["seq"] == 3
    assert ref["start_ms"] == 10_000 and ref["end_ms"] == 12_000
    assert len(ref["text"]) <= 60
    assert by["warmth"]["score"] == 0, "没命中的维度就该是 0，而不是凑一个平均分"


def test_local_axes_inquiry_also_reads_question_ratio() -> None:
    """追问探索一半看词、一半看疑问句比例 —— 满口问句的人不该被判 0 分。"""

    corpus = [{"gid": i, "seq": i, "project_id": "p1", "text": "这样安排合适吗"}
              for i in range(1, 5)]
    local = axes.local_axes(corpus)
    by = {i["key"]: i for i in local["items"]}
    assert local["questions"] == 4
    assert by["inquiry"]["hits"] == 0 and by["inquiry"]["score"] >= 30


def test_merge_model_averages_clamps_and_falls_back_to_local() -> None:
    """模型分与本地分等权平均；越界夹到 0~100；缺项/非法值退回本地分（不拖垮整张雷达图）。"""

    local = axes.local_axes([{"gid": 1, "seq": 1, "project_id": "p1", "text": "数据报表" * 20}])
    base = {i["key"]: i["score"] for i in local["items"]}
    merged = axes.merge_model(
        {"data": 200, "warmth": True, "risk": 40.6, "oops": 10}, local,
        {"data": "开口就是数字", "risk": "  怕出事  "},
    )
    by = {i["key"]: i for i in merged["items"]}
    assert by["data"]["model_score"] == 100                       # 越界 → 夹取
    assert by["data"]["score"] == round((base["data"] + 100) / 2)  # 等权平均
    assert by["data"]["note"] == "开口就是数字"
    assert by["risk"]["model_score"] == 41 and by["risk"]["note"] == "怕出事"
    assert by["warmth"]["model_score"] is None                    # 布尔不算数字
    assert by["warmth"]["score"] == base["warmth"]
    assert by["structure"]["model_score"] is None
    assert by["structure"]["score"] == base["structure"]
    assert "oops" not in by, "没定义过的维度不许进画像"
    assert merged["model_used"] is True


def test_merge_model_without_scores_flags_not_used() -> None:
    """模型没给分（语料不足 / 模型漏答）时全退回本地分，并明说「没用上模型」。"""

    merged = axes.merge_model(None, axes.local_axes([]), None)
    assert merged["model_used"] is False
    assert [i["score"] for i in merged["items"]] == [0] * 8
    assert all(i["model_score"] is None for i in merged["items"])


def test_axis_scores_and_render_hint_cover_every_axis() -> None:
    """雷达图取数与提示词基线都覆盖全部八维；脏输入不炸。"""

    local = axes.local_axes([{"gid": 1, "seq": 1, "project_id": "p1", "text": "先看风险"}])
    assert set(axes.axis_scores(local)) == set(axes.AXIS_KEYS)
    assert axes.axis_scores(None) == {}
    hint = axes.render_local_axes(local)
    assert len(hint.splitlines()) == 8
    assert "（无命中）" in hint, "没命中就直说，别让模型以为缺数据"


def test_prompt_legend_shares_one_definition_with_local_scoring() -> None:
    """提示词里的维度口径从 AXIS_SPECS 生成 —— 界面、本地评分、模型提示词永远是同一把尺子。"""

    legend = prompts.axis_legend()
    assert len(legend.splitlines()) == 8
    for key in axes.AXIS_KEYS:
        assert key in legend


# ---------------- 二、状态机（谁的画像该更新、为什么）----------------


def test_profile_state_missing_then_ok_then_stale(s7_env: dict[str, Any]) -> None:
    """未生成 → 已最新 → 有新发言 / 新工程 → 待更新；每种都给出**为什么**。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    pid = s7_env["pid"]

    st0 = profile_sync.profile_state(sid)
    assert st0["state"] == "missing" and st0["enough"] is True
    assert st0["generation"] == 0 and st0["sentences"] == 146

    repo_profiles.upsert_profile(
        sid, status="ok", generation=1,
        evidence_json={"projects": [{"project_id": pid, "sentences": 146}]},
    )
    assert profile_sync.profile_state(sid)["state"] == "ok"

    # 同一批工程里只记了 10 句 → 判定「又新增了发言」
    repo_profiles.upsert_profile(
        sid, evidence_json={"projects": [{"project_id": pid, "sentences": 10}]})
    stale = profile_sync.profile_state(sid)
    assert stale["state"] == "stale" and stale["stale"] is True
    assert "新增" in stale["reason"] and stale["new_sentences"] == 136

    # 出现一个从没纳入过的新工程 → 待更新，并点名是哪个工程
    repo_profiles.upsert_profile(
        sid, evidence_json={"projects": [{"project_id": "old-project", "sentences": 146}]})
    stale2 = profile_sync.profile_state(sid)
    assert stale2["state"] == "stale"
    assert [p["project_id"] for p in stale2["new_projects"]] == [pid]
    assert stale2["new_projects"][0]["name"] == "黄金样本-月会"
    assert "1 个新工程" in stale2["reason"]

    # 没有语料来源记录 → 也建议重算一次（宁可多花一次，也别拿旧画像冒充新结论）
    repo_profiles.upsert_profile(sid, evidence_json={})
    assert profile_sync.profile_state(sid)["state"] == "stale"


def test_profile_state_uses_effective_corpus_not_just_sentence_count(
    s7_env: dict[str, Any],
) -> None:
    """同一批工程里语音时长或文本量增长 20% 才算过期，不再被大量短句误导。"""

    sid = _attribution(s7_env, name="语料口径", raw=RAW_MAIN)
    pid = s7_env["pid"]
    cov = profile_sync.coverage(sid)
    # 句数很多但每条只有 1 秒/2 字：旧口径会因句子数翻倍判 stale。
    repo_profiles.upsert_profile(
        sid, status="ok", generation=1,
        evidence_json={"projects": [{
            "project_id": pid, "sentences": max(1, cov["sentences"] // 2),
            "corpus_ms": cov["corpus_ms"], "chars": cov["chars"],
        }]},
    )
    assert profile_sync.profile_state(sid)["state"] == "ok"

    # 有效语音时长明显增加 → stale，即使句子数没变。
    repo_profiles.upsert_profile(
        sid, evidence_json={"projects": [{
            "project_id": pid, "sentences": cov["sentences"],
            "corpus_ms": max(1, int(cov["corpus_ms"] * 0.7)), "chars": cov["chars"],
        }]},
    )
    state = profile_sync.profile_state(sid)
    assert state["state"] == "stale" and "语音" in state["reason"]
    assert state["corpus_ms"] == cov["corpus_ms"] and state["chars"] == cov["chars"]

    # 文本量明显增加也触发 stale。
    repo_profiles.upsert_profile(
        sid, evidence_json={"projects": [{
            "project_id": pid, "sentences": cov["sentences"],
            "corpus_ms": cov["corpus_ms"], "chars": max(1, int(cov["chars"] * 0.7)),
        }]},
    )
    assert profile_sync.profile_state(sid)["state"] == "stale"


def test_profile_state_legacy_evidence_falls_back_to_sentences(
    s7_env: dict[str, Any],
) -> None:
    """老画像只有句数证据时仍按句数判断，不因缺字段永远显示「已是最新」。"""

    sid = _attribution(s7_env, name="旧证据", raw=RAW_MAIN)
    pid = s7_env["pid"]
    repo_profiles.upsert_profile(
        sid, status="ok", generation=1,
        evidence_json={"projects": [{"project_id": pid, "sentences": 10}]},
    )
    state = profile_sync.profile_state(sid)
    assert state["state"] == "stale"
    assert "新增" in state["reason"] and state["new_sentences"] > 0


def test_profile_state_insufficient_is_honest_and_free(s7_env: dict[str, Any]) -> None:
    """语料不足：明说不足、说清门槛，且**不排任何作业**（不花钱）。"""

    sid = _attribution(s7_env, name="语料不足的人", raw=RAW_TINY)
    st = profile_sync.profile_state(sid)
    assert st["state"] == "missing" and st["enough"] is False
    assert st["sentences"] == 7 and st["seconds"] < 180
    assert "不足" in st["reason"] and "180" in st["reason"]


def test_profile_state_marks_legacy_profile_for_jung_upgrade(s7_env: dict[str, Any]) -> None:
    """旧版画像不能继续冒充最新：必须纳入一次荣格八功能补跑。"""

    sid = _attribution(s7_env, name="旧版画像", raw=RAW_MAIN)
    pid = s7_env["pid"]
    repo_profiles.upsert_profile(
        sid, status="ok", generation=2,
        content_json={"mbti": {"type": "ISFP"}},
        evidence_json={"projects": [{"project_id": pid, "sentences": 146}]},
    )
    state = profile_sync.profile_state(sid)
    assert state["state"] == "stale"
    assert state["schema_upgrade"] is True
    assert "荣格八功能" in state["reason"]


def test_profile_state_pending_wins_over_generation_zero(s7_env: dict[str, Any]) -> None:
    """首次生成时 generation 还是 0，但作业已经在跑 → 必须显示「排队中/生成中」。

    否则列表说「未生成」、点下去却报「已有作业在跑」，界面自相矛盾。
    """

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    repo_profiles.upsert_profile(sid, status="pending")
    assert profile_sync.profile_state(sid)["state"] == "pending"
    repo_profiles.upsert_profile(sid, status="running")
    assert profile_sync.profile_state(sid)["state"] == "running"
    repo_profiles.upsert_profile(sid, status="failed")
    failed = profile_sync.profile_state(sid)
    assert failed["state"] == "failed" and "重试" in failed["reason"]


def test_overview_counts_needs_work_and_ready(s7_env: dict[str, Any]) -> None:
    """总览：语料多的排前面；needs_work / ready 两个汇总数界面上直接用。"""

    big = _attribution(s7_env, name="过门槛", raw=RAW_MAIN)
    _attribution(s7_env, name="语料不足", raw=RAW_TINY)
    data = profile_sync.overview()
    assert data["summary"]["total"] == 2
    assert data["summary"]["counts"] == {"missing": 2}
    assert data["summary"]["needs_work"] == 2 and data["summary"]["ready"] == 1
    assert data["items"][0]["speaker_id"] == big
    assert set(profile_sync.STATE_LABEL) >= {"missing", "ok", "stale", "insufficient"}


# ---------------- 三、批量补跑与定稿自动更新 ----------------


def test_batch_enqueues_only_speakers_over_the_threshold(s7_env: dict[str, Any]) -> None:
    """批量补跑：过门槛的排队，语料不足的只说明原因 —— 不入队、不写行、不花钱。"""

    big = _attribution(s7_env, name="过门槛", raw=RAW_MAIN)
    small = _attribution(s7_env, name="语料不足", raw=RAW_TINY)
    provider = _provider(s7_env["settings"], name="补跑指定的模型", is_default=0)
    st = _FakeState(s7_env["settings"])

    out = asyncio.run(profile_sync.batch(st, scope="needs_work", provider_id=provider.id))

    assert [e["speaker_id"] for e in out["enqueued"]] == [big]
    assert out["enqueued_count"] == 1 and out["skipped_count"] == 1
    assert out["skipped"][0]["speaker_id"] == small
    assert "不足" in out["skipped"][0]["reason"]
    assert repo_profiles.get_profile(small) is None, "语料不足的人不该留下任何痕迹"
    call = st.orchestrator.calls[0]
    assert call["project_id"] == s7_env["pid"] and call["ref_id"] == big
    assert call["kind"] == TaskKind.PROFILE.value
    row = repo_profiles.get_profile(big)
    assert row is not None and row.status == "pending"
    assert row.evidence()["requested_provider_id"] == provider.id
    assert row.evidence()["requested_model"] == provider.model


def test_batch_does_not_queue_twice_while_running(s7_env: dict[str, Any]) -> None:
    """已经在跑的人不重复排队（重复排队 = 两倍 token 账单）。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    repo_profiles.upsert_profile(sid, status="running", generation=1)
    st = _FakeState(s7_env["settings"])
    out = asyncio.run(profile_sync.batch(st, scope="all"))
    assert out["enqueued_count"] == 0 and st.orchestrator.calls == []
    assert sid not in [s["speaker_id"] for s in out["skipped"]]


def test_batch_rejects_unknown_scope(s7_env: dict[str, Any]) -> None:
    st = _FakeState(s7_env["settings"])
    with pytest.raises(ValueError, match="scope"):
        asyncio.run(profile_sync.batch(st, scope="everything"))


def test_speaker_coverage_map_aggregates_in_one_query(s7_env: dict[str, Any]) -> None:
    """总览一次聚合出句数/时长/字符/工程，和逐人 coverage 口径一致。"""

    sid = _attribution(s7_env, name="聚合", raw=RAW_MAIN)
    cov = profile_sync.coverage(sid)
    agg = repo_utterances.speaker_coverage_map()[sid]
    assert agg["sentences"] == cov["sentences"]
    assert agg["corpus_ms"] == cov["corpus_ms"]
    assert agg["chars"] == cov["chars"]
    assert agg["project_ids"] == cov["project_ids"]
    assert agg["seconds"] == round(cov["corpus_ms"] / 1000)


def test_estimate_batch_prices_before_enqueue(s7_env: dict[str, Any]) -> None:
    """批量预估有单价时给出非零区间，且不写画像行、不排队。"""

    sid = _attribution(s7_env, name="预估", raw=RAW_MAIN)
    provider = _provider(s7_env["settings"], name="预估模型", is_default=0,
                         price_in=1.0, price_out=2.0)
    st = _FakeState(s7_env["settings"])

    out = profile_sync.estimate_batch(st, scope="needs_work", provider_id=provider.id)
    assert out["priced"] is True
    assert out["estimated_count"] == 1 and out["eligible"] == 1
    item = next(x for x in out["items"] if x["speaker_id"] == sid)
    assert item["est_cost_yuan"] > 0 and item["est_cost_max_yuan"] >= item["est_cost_yuan"]
    assert item["est_calls"][0] >= 1
    assert st.orchestrator.calls == []
    assert repo_profiles.get_profile(sid) is None


def test_estimate_batch_says_unpriced_when_provider_has_no_price(
    s7_env: dict[str, Any],
) -> None:
    """没填单价时明确 priced=false，不把 0 元伪装成免费。"""

    _attribution(s7_env, name="无单价", raw=RAW_MAIN)
    provider = _provider(s7_env["settings"], name="无单价模型", is_default=0,
                         price_in=0.0, price_out=0.0)
    st = _FakeState(s7_env["settings"])
    out = profile_sync.estimate_batch(st, scope="needs_work", provider_id=provider.id)
    assert out["priced"] is False
    assert out["est_cost_yuan"] == 0 and out["est_cost_max_yuan"] == 0


def test_on_project_finalized_gates_on_status_and_switches(s7_env: dict[str, Any]) -> None:
    """自动更新只在「已定稿」动作；没开自动建档时，没画像的人只被记一笔跳过原因。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    pid = s7_env["pid"]

    repo_projects.set_status(pid, "completed_need_review")
    st = _FakeState(s7_env["settings"])
    assert asyncio.run(profile_sync.on_project_finalized(st, pid))["enqueued_count"] == 0
    assert st.orchestrator.calls == [], "没定稿就重算 = 认名还在改，钱白花"

    repo_projects.set_status(pid, "finalized")
    out = asyncio.run(profile_sync.on_project_finalized(st, pid))
    assert out["enqueued_count"] == 0
    assert [s["speaker_id"] for s in out["skipped"]] == [sid]
    assert "自动建档" in out["skipped"][0]["reason"]

    st2 = _FakeState(dataclasses.replace(s7_env["settings"], profile_auto_create=True))
    out2 = asyncio.run(profile_sync.on_project_finalized(st2, pid))
    assert [e["speaker_id"] for e in out2["enqueued"]] == [sid]
    assert out2["enqueued"][0]["from"] == "missing"


def test_on_project_finalized_refreshes_only_stale_ones(s7_env: dict[str, Any]) -> None:
    """已有画像且是最新的不动它；有新语料的才重算（不为「保险」无脑烧钱）。"""

    stale_sid = _attribution(s7_env, name="该重算", raw=RAW_MAIN)
    fresh_sid = _attribution(s7_env, name="已最新", raw=RAW_OTHER)
    pid = s7_env["pid"]
    repo_projects.set_status(pid, "finalized")
    repo_profiles.upsert_profile(stale_sid, status="ok", generation=1, evidence_json={})
    repo_profiles.upsert_profile(
        fresh_sid, status="ok", generation=1,
        evidence_json={"projects": [{"project_id": pid, "sentences": 999}]},
    )

    st = _FakeState(s7_env["settings"])
    out = asyncio.run(profile_sync.on_project_finalized(st, pid))

    assert [e["speaker_id"] for e in out["enqueued"]] == [stale_sid]
    assert out["enqueued"][0]["from"] == "stale"
    assert [c["ref_id"] for c in st.orchestrator.calls] == [stale_sid]


def test_on_project_finalized_skips_when_no_provider(s7_env: dict[str, Any]) -> None:
    """一个模型都没配 → 什么都不做，只回一句原因（而不是排队等一次必然的失败）。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    for p in repo_llm.list_providers():
        assert repo_llm.delete_provider(p.id)
    repo_projects.set_status(s7_env["pid"], "finalized")
    st = _FakeState(s7_env["settings"])
    out = asyncio.run(profile_sync.on_project_finalized(st, s7_env["pid"]))
    assert out["enqueued_count"] == 0 and "Provider" in out["reason"]
    assert repo_profiles.get_profile(sid) is None


def test_kick_on_finalized_never_raises_outside_event_loop() -> None:
    """没起 app（进程内没有 AppState）时，钩子安静跳过：不硬造事件循环、不抛异常。"""

    from src import state as app_state

    app_state.set_current(None)
    profile_sync.kick_on_finalized("whatever-pid")      # 不抛异常即通过


# ---------------- 四、接口与资产 ----------------


def test_overview_route_lists_state_and_labels(api: TestClient, s7_env: dict[str, Any]) -> None:
    big = _attribution(s7_env, name="过门槛", raw=RAW_MAIN)
    _attribution(s7_env, name="语料不足", raw=RAW_TINY)
    r = api.get("/api/profiles/overview")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["summary"]["total"] == 2 and data["summary"]["needs_work"] == 2
    assert data["items"][0]["speaker_id"] == big
    assert data["items"][0]["state"] == "missing"
    assert data["state_labels"]["insufficient"] == "语料不足"

    repo_speakers.archive_speaker(big)
    assert api.get("/api/profiles/overview").json()["data"]["summary"]["total"] == 1
    got = api.get("/api/profiles/overview?include_archived=true").json()["data"]
    assert got["summary"]["total"] == 2


def test_overview_route_lists_active_profile_jobs(
    api: TestClient, s7_env: dict[str, Any]
) -> None:
    """画像进度挂在声纹库页：总览接口必须给出活动任务及其 anchor 工程。"""

    sid = _attribution(s7_env, name="画像进度", raw=RAW_MAIN)
    tid = new_id()
    repo_projects.create_task(
        tid=tid,
        project_id=s7_env["pid"],
        stage=STAGE_PROFILE,
        kind=TaskKind.PROFILE.value,
        ref_id=sid,
    )
    data = api.get("/api/profiles/overview").json()["data"]
    assert len(data["active_jobs"]) == 1
    job = data["active_jobs"][0]
    assert job["id"] == tid and job["kind"] == "profile"
    assert job["project_id"] == s7_env["pid"]
    assert job["ref_id"] == sid and job["status"] == "running"


def test_sync_route_enqueues_and_audits(
    api: TestClient, s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """批量补跑接口：入队 + 审计留痕；非法 scope 由 schema 挡住（422）。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    _attribution(s7_env, name="语料不足", raw=RAW_TINY)
    llm_transport(_ok_transport(_profile_json("先看排产再定交付")))

    r = api.post("/api/profiles/sync", json={"scope": "needs_work"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["scope"] == "needs_work"
    assert [e["speaker_id"] for e in data["enqueued"]] == [sid]
    assert data["skipped_count"] == 1
    assert any(a["action"] == "profile_sync" for a in repo_audit.list_recent(limit=50))
    # 非法 scope 由 schema 的 pattern 挡住（全局异常处理器统一翻成 400）
    assert api.post("/api/profiles/sync", json={"scope": "everything"}).status_code == 400


def test_sync_dry_run_returns_estimate_without_writing_or_queueing(
    api: TestClient, s7_env: dict[str, Any]
) -> None:
    """dry_run 只读：返回预估、不建 pending 行、不入队、不写审计。"""

    sid = _attribution(s7_env, name="预演", raw=RAW_MAIN)
    before_audit = len(repo_audit.list_recent(limit=200))
    r = api.post("/api/profiles/sync", json={"scope": "needs_work", "dry_run": True})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["dry_run"] is True and data["scope"] == "needs_work"
    assert data["eligible"] == 1
    assert repo_profiles.get_profile(sid) is None
    assert len(repo_audit.list_recent(limit=200)) == before_audit


def test_profile_view_before_generation_has_state_and_empty_history(
    api: TestClient, s7_env: dict[str, Any]
) -> None:
    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    data = api.get("/api/speakers/" + sid + "/profile").json()["data"]
    assert data["exists"] is False and data["history"] == []
    assert data["state"]["state"] == "missing"
    assert data["state"]["sentences"] == 146 and data["state"]["enough"] is True


def test_profile_view_carries_state_and_version_history(
    api: TestClient, s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """画像视图带上 state + 版本轨迹（雷达图「上一版虚线」与维度变化的数据源）。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    quote, _ = _lines_of(s7_env, sid, 1)[0]
    llm_transport(_ok_transport(_profile_json(quote)))
    settings, pid = s7_env["settings"], s7_env["pid"]
    asyncio.run(profile_runner.run(_profile_ctx(settings, pid, sid)))

    data = api.get("/api/speakers/" + sid + "/profile").json()["data"]
    assert data["state"]["state"] == "ok"
    assert [h["gen"] for h in data["history"]] == [1]
    h0 = data["history"][0]
    assert h0["ts"] > 0 and set(h0["axes"]) == set(axes.AXIS_KEYS)
    assert h0["stats"]["utterances"] == 146 and h0["insufficient"] is False
    # 每一版都带当次调用的 id：版本清单上点「审计」要能看到这版喂了什么、模型回了什么。
    assert h0["calls"] and h0["calls"] == data["call_ids"]

    content = data["content"]
    assert content["portrait"]
    rows = {i["key"]: i for i in content["axes"]["items"]}
    assert len(rows) == 8
    assert rows["data"]["model_score"] == 90
    assert rows["data"]["local_score"] is not None
    assert rows["data"]["score"] == round((rows["data"]["local_score"] + 90) / 2)
    assert rows["data"]["note"] == "开口就是数字"

    # 第二版：轨迹两条、最新的排第一行
    asyncio.run(profile_runner.run(_profile_ctx(settings, pid, sid)))
    data2 = api.get("/api/speakers/" + sid + "/profile").json()["data"]
    assert [h["gen"] for h in data2["history"]] == [2, 1]


def test_insufficient_version_track_admits_no_model_call(
    api: TestClient, s7_env: dict[str, Any]
) -> None:
    """语料不足也算一版轨迹，但如实写明「没调模型」—— 界面上不给审计入口（没有交互可看）。"""

    sid = _attribution(s7_env, name="语料不足", raw=RAW_TINY)
    asyncio.run(profile_runner.run(_profile_ctx(s7_env["settings"], s7_env["pid"], sid)))

    data = api.get("/api/speakers/" + sid + "/profile").json()["data"]
    h0 = data["history"][0]
    assert h0["insufficient"] is True
    assert h0["calls"] == [] and data["call_ids"] == []


def test_view_backfills_calls_for_legacy_top_version(
    api: TestClient, s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """老画像（history 里还没有 calls 字段）也要能点进审计：最新一版用 row.call_ids 补上。

    补的前提是版本号与当前 generation 对得上 —— 更早的版本调用记录本来就没存，
    宁可留空（前端显示「无审计记录」），也不能拿最新一版冒充旧版。
    """

    sid = _attribution(s7_env, name="老画像", raw=RAW_MAIN)
    quote, _ = _lines_of(s7_env, sid, 1)[0]
    llm_transport(_ok_transport(_profile_json(quote)))
    asyncio.run(profile_runner.run(_profile_ctx(s7_env["settings"], s7_env["pid"], sid)))

    row = repo_profiles.get_profile(sid)
    assert row is not None
    legacy = [{k: v for k, v in h.items() if k != "calls"} for h in row.history()]
    repo_profiles.upsert_profile(sid, history_json=legacy)

    data = api.get("/api/speakers/" + sid + "/profile").json()["data"]
    assert data["history"][0]["calls"] == data["call_ids"] != []

    # 版本号对不上就不补（假装有审计记录比没有更糟）
    stale = [dict(legacy[0], gen=99)]
    repo_profiles.upsert_profile(sid, history_json=stale)
    data2 = api.get("/api/speakers/" + sid + "/profile").json()["data"]
    assert "calls" not in data2["history"][0]


def test_profile_markdown_asset_carries_portrait_and_axis_table(
    s7_env: dict[str, Any], llm_transport: Callable[[Any], None]
) -> None:
    """md 资产（用户随时打开的那份）也要有一句话画像与八维表，不许和界面各说各话。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    quote, _ = _lines_of(s7_env, sid, 1)[0]
    llm_transport(_ok_transport(_profile_json(quote)))
    asyncio.run(profile_runner.run(_profile_ctx(s7_env["settings"], s7_env["pid"], sid)))

    text = profile_md(
        s7_env["settings"].projects_dir, sid, create=False).read_text(encoding="utf-8")
    assert "## 一句话画像" in text and "先看数字再拍板" in text
    assert "## 表达维度" in text
    assert "| 维度 | 综合 | 本地基线 | 模型 | 说明 |" in text
    assert "开口就是数字" in text


def test_generate_is_rejected_while_a_job_is_already_running(
    api: TestClient, s7_env: dict[str, Any]
) -> None:
    """防重复计费：已有作业在跑时再点「生成画像」→ 400 明确说明。"""

    sid = _attribution(s7_env, name="甲", raw=RAW_MAIN)
    p = repo_llm.get_default_provider()
    assert p is not None
    repo_profiles.upsert_profile(sid, status="running", generation=1)
    r = api.post("/api/speakers/" + sid + "/profile", json={"provider_id": p.id})
    assert r.status_code == 400
    assert "重复计费" in r.json()["message"]
