"""S2 声纹精度与库健康（《05》§3）的后端契约：T-111~T-119。

单元层用合成向量：two_means / suggest_split / match_project 短句降级 —— 不碰云端、零花费。
集成层在黄金样本的**隔离副本**上走 TestClient：separation-report / groups merge / split / recheck。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy
import pytest
from fastapi.testclient import TestClient

from src.config import TUNABLE_KEYS, Settings, apply_scene
from src.constants import EMBED_DIM, MatchState, TaskKind
from src.storage import db, repo_projects, repo_speakers, repo_utterances
from src.storage.repo_speakers import emb_to_blob
from src.util.ids import new_id


def _basis(i: int) -> numpy.ndarray:
    """标准正交基向量：任意两个的余弦恰好为 0，合成数据不靠运气。"""
    return numpy.eye(EMBED_DIM, dtype=numpy.float32)[i]


def _near(base: numpy.ndarray, spread: float, seed: int) -> numpy.ndarray:
    """离 base 很近的一条向量（模拟同一个人的另一句话）。"""
    rng = numpy.random.default_rng(seed)
    v = base + spread * rng.standard_normal(EMBED_DIM).astype(numpy.float32)
    return (v / numpy.linalg.norm(v)).astype(numpy.float32)


def _settings(**over: Any) -> Settings:
    base: dict[str, Any] = {
        'data_dir': Path('/tmp/vs-s2'),
        'model_path': Path('/tmp/vs-s2/m.onnx'),
        'speech_api_key': 'k',
        'tos_ak': 'a',
        'tos_sk': 's',
        'tos_bucket': 'b',
    }
    base.update(over)
    return Settings(**base)


class Row:
    """suggest_split / match_project / recheck.detect 只读这几个属性 —— 轻量替身，不碰数据库。"""

    def __init__(self, uid: str, emb: numpy.ndarray, dur_ms: int, raw: int = 1) -> None:
        self.id = uid
        self.embedding = emb_to_blob(emb)
        self.enrollable = 1
        self.seg_dur_ms = dur_ms
        self.quality = 1.0
        self.start_ms = 0
        self.end_ms = dur_ms
        self.speaker_raw = raw
        self.speaker_id = None
        self.match_state = MatchState.NEW.value
        self.seq = 0
        self.text = ''
        self.candidates: list[Any] = []


class Spk:
    """matcher 只读 id/name/color。"""

    def __init__(self, sid: str, name: str) -> None:
        self.id = sid
        self.name = name
        self.color = '#3B82F6'


def _group(a: int, n: int, dur_ms: int, seed0: int, raw: int = 1) -> list[Row]:
    return [Row(f'g{a}-{i}', _near(_basis(a), 0.02, seed0 + i), dur_ms, raw) for i in range(n)]


# ---------------- T-112 拆分建议（TC-114 / TC-115 / TC-116）----------------

def test_suggest_split_fires_for_two_people() -> None:
    """TC-114：两组各 6 句、各 180s → 建议拆分，两侧句子分得干净。"""
    from src.voice.split import suggest_split

    rows = _group(0, 6, 30_000, 100) + _group(1, 6, 30_000, 200)
    sug = suggest_split(rows, cos_max=0.45, min_sec=60.0)
    assert sug is not None
    assert sug.cos < 0.45
    assert sug.m1_sec >= 60.0 and sug.m2_sec >= 60.0
    assert len(sug.uids_a) + len(sug.uids_b) == 12
    side_a, side_b = set(sug.uids_a), set(sug.uids_b)
    assert not (side_a & side_b)
    assert len({(r.id in side_a) for r in rows[:6]}) == 1


def test_suggest_split_single_person_quiet() -> None:
    """TC-115：同一个人 12 句 → 不误报（不打扰用户）。"""
    from src.voice.split import suggest_split

    assert suggest_split(_group(0, 12, 30_000, 300), cos_max=0.45, min_sec=60.0) is None


def test_suggest_split_needs_enough_rows() -> None:
    """TC-115 边界：一侧只有 2 条可建库片段 → 子中心不可信，不提示。"""
    from src.voice.split import suggest_split

    rows = _group(0, 2, 30_000, 400) + _group(1, 2, 30_000, 500)
    assert suggest_split(rows, cos_max=0.45, min_sec=60.0) is None


def test_suggest_split_respects_min_sec() -> None:
    """双条件：一侧总时长不足 split_min_sec → 不提示（避免把一个人拆开）。"""
    from src.voice.split import suggest_split

    rows = _group(0, 6, 30_000, 600) + _group(1, 6, 1_000, 700)
    assert suggest_split(rows, cos_max=0.45, min_sec=60.0) is None


# ---------------- T-113 短句治理（TC-119 / TC-120）----------------

def test_short_group_not_auto_named() -> None:
    """TC-119：整组可建库总时长 < auto_name_min_ms → AUTO 降 CANDIDATE。"""
    from src.voice.matcher import match_project

    spk = Spk('spk-1', '张三')
    centers = _basis(0).reshape(1, -1)
    s = _settings(auto_name_min_ms=1500, threshold_high=0.5, threshold_low=0.3)
    short = [Row('u1', _basis(0), 800)]
    assert match_project(short, centers, [spk], s)[1].state == MatchState.CANDIDATE.value


def test_long_group_still_auto_named() -> None:
    """TC-120：同一条 3s 句子不受短句治理影响。"""
    from src.voice.matcher import match_project

    spk = Spk('spk-1', '张三')
    centers = _basis(0).reshape(1, -1)
    s = _settings(auto_name_min_ms=1500, threshold_high=0.5, threshold_low=0.3)
    long = [Row('u2', _basis(0), 3000)]
    assert match_project(long, centers, [spk], s)[1].state == MatchState.AUTO.value


# ---------------- T-111 错分检出（TC-111 / TC-112）----------------

def test_recheck_flags_only_the_odd_one_out() -> None:
    """TC-111/TC-112：只有贴向他组中心的句子被标出来，本组句子不误报。"""
    from src.voice.recheck import detect

    utts = [
        Row('ok1', _near(_basis(0), 0.02, 1), 3000),
        Row('odd', _near(_basis(1), 0.02, 2), 3000),
        Row('ok2', _near(_basis(0), 0.02, 3), 3000),
    ]
    found = detect(utts, {1: _basis(0), 2: _basis(1)}, margin=0.1)
    assert [m.utterance_id for m in found] == ['odd']
    assert found[0].suggest_raw == 2
    assert found[0].delta > 0.1


def test_recheck_single_group_never_fires() -> None:
    """只有一个说话人编号时无所谓「错分」。"""
    from src.voice.recheck import detect

    utts = [Row('u', _near(_basis(0), 0.5, 9), 3000)]
    assert detect(utts, {1: _basis(0)}, margin=0.1) == []


def test_contamination_detects_known_speaker_inside_a_group() -> None:
    """A 组里混入两句 B：逐句比对能发现，整组中心比对发现不了。"""

    from src.voice.centroid import group_centroid
    from src.voice.contamination import detect_contamination

    rows = _group(0, 4, 4_000, 300)
    b_rows = _group(1, 2, 4_000, 400)
    for r in rows + b_rows:
        r.speaker_raw = 1
        r.speaker_id = "A"
    speakers = [Spk("A", "甲"), Spk("B", "乙")]
    centers = numpy.stack([_basis(0), _basis(1)]).astype(numpy.float32)
    hits = detect_contamination(
        rows + b_rows, speakers, centers,
        current_speaker_id="A", group_center=group_centroid(rows + b_rows),
        threshold=0.80, margin=0.10,
    )
    assert len(hits) == 1
    assert hits[0].speaker_id == "B"
    assert hits[0].count == 2
    assert set(hits[0].uids) == {r.id for r in b_rows}


def test_contamination_does_not_flag_clean_group() -> None:
    """全是 A 的组不能被误报成混入 B。"""

    from src.voice.centroid import group_centroid
    from src.voice.contamination import detect_contamination

    rows = _group(0, 5, 4_000, 500)
    for r in rows:
        r.speaker_raw = 1
        r.speaker_id = "A"
    speakers = [Spk("A", "甲"), Spk("B", "乙")]
    centers = numpy.stack([_basis(0), _basis(1)]).astype(numpy.float32)
    assert detect_contamination(
        rows, speakers, centers,
        current_speaker_id="A", group_center=group_centroid(rows),
        threshold=0.80, margin=0.10,
    ) == []


# ---------------- T-115 场景阈值（TC-123 / TC-124）----------------

def test_scene_preset_applies() -> None:
    """TC-123：会议/培训/日常三套预设各自生效。"""
    s = _settings()
    meeting = apply_scene(s, 'meeting')
    # T-201：三套预设的 auto_confirm_pct 各 +0.05（收紧自动认名，少替用户猜）
    assert (meeting.threshold_high, meeting.threshold_low, meeting.auto_confirm_pct) == (0.80, 0.62, 0.70)
    training = apply_scene(s, 'training')
    assert training.threshold_high == 0.78 and training.auto_confirm_pct == 0.60


def test_scene_unknown_keeps_defaults() -> None:
    """TC-124：空/未知场景原样返回（老工程不受影响）。"""
    s = _settings()
    assert apply_scene(s, '') is s
    assert apply_scene(s, 'nope') is s


def test_s2_tunables_registered() -> None:
    """五个新参数必须进 TUNABLE_KEYS，否则设置页调不动。"""
    for k in ('recheck_margin', 'split_cos', 'split_min_sec',
              'auto_name_min_ms', 'min_pct_show'):
        assert k in TUNABLE_KEYS


# ---------------- 集成层（golden_copy，零云端）----------------

@pytest.fixture
def client(golden_copy: dict[str, Any]) -> Iterator[TestClient]:
    from src.api.app import create_app

    db.close_thread_connection()
    db.init_db(golden_copy['settings'].db_path)
    with TestClient(create_app(golden_copy['settings'])) as c:
        yield c
    db.close_thread_connection()


@pytest.fixture
def pristine_client(pristine_golden: dict[str, Any]) -> Iterator[TestClient]:
    """跑在**没被本模块其他用例动过**的副本上 —— 才能看到「整组还没人认名」的初始形态。"""

    from src.api.app import create_app

    db.close_thread_connection()
    db.init_db(pristine_golden['settings'].db_path)
    with TestClient(create_app(pristine_golden['settings'])) as c:
        yield c
    db.close_thread_connection()


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, f'{resp.status_code} {resp.text[:400]}'
    body = resp.json()
    assert body['ok'] is True
    return body['data']


def _raw_uids(pid: str, raw: int) -> list[str]:
    return [r.id for r in repo_utterances.rows_by_speaker_raw(pid, raw)]


def test_separation_report_shape(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """TC-118：矩阵是方阵、对角线 ≈ 1，每组统计齐全。"""
    pid = golden_copy['pid']
    d = _data(client.get(f'/api/projects/{pid}/separation-report'))
    raws = d['raws']
    assert len(raws) >= 2 and len(d['matrix']) == len(raws)
    for i, row in enumerate(d['matrix']):
        assert len(row) == len(raws)
        assert abs(row[i] - 1.0) < 0.02
    assert len(d['groups']) >= len(raws)
    for g in d['groups']:
        assert g['utt_count'] > 0 and g['dur_sec'] > 0


def test_split_then_merge_keeps_group_count(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """TC-116/TC-117：拆分 +1 组、合并 -1 组，句子数守恒。"""
    pid = golden_copy['pid']
    rep = _data(client.get(f'/api/projects/{pid}/separation-report'))
    target = max(rep['groups'], key=lambda g: g['enrollable_count'])
    raw = target['speaker_raw']
    uids = _raw_uids(pid, raw)
    assert len(uids) >= 4
    take = uids[: len(uids) // 2]
    r = _data(client.post(f'/api/speakers/groups/{pid}/{raw}/split', json={'uids': take}))
    assert r['moved'] == len(take)
    new_raw = r['new_raw']
    rep2 = _data(client.get(f'/api/projects/{pid}/separation-report'))
    assert len(rep2['groups']) == len(rep['groups']) + 1
    m = _data(client.post(f'/api/speakers/groups/{pid}/merge',
                          json={'a': raw, 'b': new_raw}))
    assert m['moved'] == len(take)
    rep3 = _data(client.get(f'/api/projects/{pid}/separation-report'))
    assert len(rep3['groups']) == len(rep['groups'])


def test_manual_split_keeps_new_group_unnamed(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """手工拆出的新组必须停在未认名，不能立刻被声纹库自动认回原人。"""

    pid = golden_copy['pid']
    rep = _data(client.get(f'/api/projects/{pid}/separation-report'))
    target = max(rep['groups'], key=lambda g: g['enrollable_count'])
    raw = target['speaker_raw']
    take = _raw_uids(pid, raw)[:2]
    r = _data(client.post(
        f'/api/speakers/groups/{pid}/{raw}/split',
        json={'uids': take, 'relabel': False},
    ))
    assert r['moved'] == len(take)
    assert r['relabeled'] == {}
    new_rows = repo_utterances.rows_by_speaker_raw(pid, r['new_raw'])
    assert {row.id for row in new_rows} == set(take)
    assert all(row.speaker_id is None for row in new_rows)
    assert all(row.match_state == MatchState.NEW.value for row in new_rows)


def test_split_rejects_group_it_cannot_split(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """不能拆的组 → 400 明确说明，而不是默默拆坏。"""
    pid = golden_copy['pid']
    rep = _data(client.get(f'/api/projects/{pid}/separation-report'))
    raw = rep['groups'][0]['speaker_raw']
    resp = client.post(f'/api/speakers/groups/{pid}/{raw}/split', json={})
    if resp.status_code == 200:
        pytest.skip('这一组本来就够两个人，换个组才有意义')
    assert resp.status_code == 400
    assert resp.json()['ok'] is False


def test_recheck_enqueues_zero_cost_job(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """复核是纯本地作业：入队即声明 ¥0。"""
    pid = golden_copy['pid']
    d = _data(client.post(f'/api/projects/{pid}/recheck', json={}))
    assert d['kind'] == TaskKind.RECHECK.value
    assert d['est_cost_yuan'] == 0.0
    task = repo_projects.get_task(d['task_id'])
    assert task is not None and task.kind == TaskKind.RECHECK.value


def test_recheck_run_project_is_idempotent(golden_copy: dict[str, Any]) -> None:
    """复核落库幂等：连跑两次，标记数不累积（先清后写）。"""
    from src.voice import recheck

    db.close_thread_connection()
    db.init_db(golden_copy['settings'].db_path)
    pid = golden_copy['pid']
    out = recheck.run_project(pid, golden_copy['settings'])
    assert set(out) >= {'flag_misassign', 'suggest_split', 'suggest_merge', 'groups'}
    assert out['groups'] >= 2
    assert len(repo_utterances.misassigned_rows(pid)) == out['flag_misassign']
    out2 = recheck.run_project(pid, golden_copy['settings'])
    assert len(repo_utterances.misassigned_rows(pid)) == out2['flag_misassign']
    db.close_thread_connection()

def test_separation_report_lists_split_suggestions(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """T-112：矩阵接口顺带给拆分建议（界面据此「先看证据再点」）。"""
    pid = golden_copy['pid']
    d = _data(client.get(f'/api/projects/{pid}/separation-report'))
    assert 'splits' in d and isinstance(d['splits'], list)
    assert d['split_cos'] > 0 and d['split_min_sec'] > 0
    for s in d['splits']:
        assert s['cos'] < d['split_cos'] and min(s['m1_sec'], s['m2_sec']) >= d['split_min_sec']
        assert set(s['uids_a']).isdisjoint(s['uids_b'])


def test_reassign_utterance_to_other_raw_group(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """T-111 一键改派：并进哪一组就采纳那一组的结论，而不是掉回「新说话人」。"""
    pid = golden_copy['pid']
    rep = _data(client.get(f'/api/projects/{pid}/separation-report'))
    groups = sorted(rep['groups'], key=lambda g: g['enrollable_count'], reverse=True)
    target, src = groups[0], groups[1]
    # 先给目标组建档命名 —— 只有这样才谈得上「并进去要继承身份」
    _data(client.post(f"/api/projects/{pid}/speakers/{target['speaker_raw']}/resolve",
                      json={'action': 'new', 'name': '复核测试目标', 'apply_all': True,
                            'consent': True}))
    rep2 = _data(client.get(f'/api/projects/{pid}/separation-report'))
    tgt = next(g for g in rep2['groups'] if g['speaker_raw'] == target['speaker_raw'])
    assert tgt['speaker_id'], '建档后目标组应带上 speaker_id'

    uid = _raw_uids(pid, src['speaker_raw'])[0]
    d = _data(client.patch(f'/api/projects/{pid}/utterances/{uid}',
                           json={'speaker_raw': tgt['speaker_raw']}))
    assert d['speaker_raw'] == tgt['speaker_raw']
    assert d['speaker_id'] == tgt['speaker_id']
    assert d['match_state'] == tgt['match_state']
    assert bool(d['corrected']) is True
    # 再指一次同一个目标组：不动也不报错
    again = _data(client.patch(f'/api/projects/{pid}/utterances/{uid}',
                               json={'speaker_raw': tgt['speaker_raw']}))
    assert again['speaker_id'] == tgt['speaker_id']


def test_utt_view_exposes_recheck_flags(golden_copy: dict[str, Any]) -> None:
    """复核结果要能被逐字稿接口带出来，否则界面无法显示「疑似说话人N」。"""
    from src.voice import recheck

    db.close_thread_connection()
    db.init_db(golden_copy['settings'].db_path)
    pid = golden_copy['pid']
    recheck.run_project(pid, golden_copy['settings'])
    rows = repo_utterances.all_by_project(pid)
    flagged = [r for r in rows if r.recheck_flag]
    assert flagged, '黄金样本上复核应至少标出一句（否则阈值太钝）'
    db.close_thread_connection()


# ---------------- S9：未认名句不隐身 + 单句建档 ----------------


def _dur_ms(u: Any) -> int:
    return int(u.seg_dur_ms or (u.end_ms - u.start_ms))


def _longest(pid: str) -> Any:
    return max(repo_utterances.all_by_project(pid), key=_dur_ms)


def test_unnamed_count_exposes_half_named_groups(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """S9：「说话人2」这类组（长句认了名、短句留着 NULL）以前整组隐身。

    现在卡片与接口都必须把它算出来 —— 用户在右侧清单里看得见「这一组还有 N 句没认名」。

    必须用 pristine 副本：本模块更早的用例会 resolve(apply_all) 把整组认名，
    那样「组里还剩一批没认名」的初始形态就没了（曾经因此出现只在这一条挂的假失败）。
    """

    pid = pristine_golden['pid']
    # 先把组 1 里最长的一句认名 —— 造出「组里有人认了名、大批句子还挂着 NULL」的真实形态
    # （线上就是这样：长句 auto 认了名，short_follow 的短句留空 →「说话人2」整组隐身）
    g1 = repo_utterances.rows_by_speaker_raw(pid, 1)
    assert not any(r.speaker_id for r in g1), 'pristine 副本里组 1 应该还没人认名'
    target = max(g1, key=_dur_ms)
    assert _dur_ms(target) >= 1500, '黄金样本组 1 应有一句够长的可建库片段'
    sid = _data(pristine_client.post(f'/api/projects/{pid}/utterances/{target.id}/enroll',
                                     json={'action': 'new', 'name': '半认名-张三',
                                           'consent': True}))['speaker_id']

    d = _data(pristine_client.get(f'/api/projects/{pid}/speakers'))
    assert 'unlabeled_group_count' in d
    # 混组时接口会**额外**补一张 kind='unnamed' 的「说话人 N」卡（与代表卡同 raw，
    # 只代表那批没归属的句子）—— 下面的「已认名 + 未认名 == 全部」只对代表卡成立，
    # 因为它统计的是整个编号。两大类卡各自的口径在 test_graph… 与前端用例里钉。
    groups = [c for c in d['cards'] if c['kind'] == 'group']
    assert groups, '至少要有代表卡'
    for c in groups:
        rows = repo_utterances.rows_by_speaker_raw(pid, c['speaker_raw'])
        assert c['unnamed_count'] == sum(1 for r in rows if not r.speaker_id)
        # 口径只有一处：已认名 + 未认名 == 全部（不许两处各说各话）
        assert c['named_count'] + c['unnamed_count'] == c['utterance_count'] == len(rows)
    # 混组的「说话人 N」在这条用例里必须看得见（这正是用户报的 bug：右侧清单里找不到它）
    unnamed = [c for c in d['cards'] if c['kind'] == 'unnamed']
    assert unnamed, '组里既有已认名又有未认名句子时，要补一张「说话人 N」卡'
    for c in unnamed:
        assert c['speaker_id'] is None and c['named_count'] == 0
        assert c['unnamed_count'] == c['utterance_count'] > 0
        assert c['color'].startswith('#')
    # 组数只数代表卡：混组那张跟随卡与它同属一组，不能把 1 个混组报成 2 组
    assert d['unlabeled_group_count'] == sum(
        1 for c in groups if c['unnamed_count'] > 0)
    # 黄金样本里「说话人2」就是这种组：short_follow 短句全都没 speaker_id
    c1 = next(c for c in groups if c['speaker_raw'] == 1)
    assert c1['named_count'] == 1                       # 刚认名的那一句
    assert c1['unnamed_count'] == c1['utterance_count'] - 1
    assert c1['unnamed_count'] > 0                       # ← 关键：同一张卡上并存，不再隐身
    assert d['unlabeled_group_count'] >= 1
    assert any(s.utterance_id == target.id for s in repo_speakers.list_samples(sid))


def test_enroll_single_utterance_new_then_confirm(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """S9：双击那一句就能给它建声纹 —— 新建人员 / 补进既有人员两条路都通。"""

    pid = golden_copy['pid']
    u = _longest(pid)
    from src.voice import extractor as extractor_mod

    window_calls: list[tuple[int, int]] = []
    real_embed_window = extractor_mod.EmbeddingExtractor.embed_window

    def _record_window(self: Any, path: Any, start_ms: int, end_ms: int) -> Any:
        window_calls.append((int(start_ms), int(end_ms)))
        return real_embed_window(self, path, start_ms, end_ms)

    extractor_mod.EmbeddingExtractor.embed_window = _record_window  # type: ignore[method-assign]
    try:
        r = client.post(f'/api/projects/{pid}/utterances/{u.id}/enroll',
                        json={'action': 'new', 'name': '单句-王小明', 'consent': True})
    finally:
        extractor_mod.EmbeddingExtractor.embed_window = real_embed_window  # type: ignore[method-assign]
    assert window_calls == [(u.start_ms, u.end_ms)], "单句建档只应解码该句时间窗"
    assert r.status_code == 200, r.text
    d = _data(r)
    assert d['action'] == 'new' and d['dur_ms'] == _dur_ms(u) >= 1500
    sid = d['speaker_id']
    sp = repo_speakers.get_speaker(sid)
    assert sp is not None and sp.name == '单句-王小明'
    # 这一句从此既是结论（speaker_id/manual），也是可复用样本
    u2 = repo_utterances.get(u.id)
    assert u2 is not None and u2.speaker_id == sid
    assert u2.match_state == MatchState.MANUAL.value
    assert any(s.utterance_id == u.id for s in repo_speakers.list_samples(sid))
    assert repo_speakers.get_speaker(sid).sample_count >= 1  # type: ignore[union-attr]

    # 同名再建 → 409（同名活跃档案唯一，提示改用合并）
    dup = client.post(f'/api/projects/{pid}/utterances/{u.id}/enroll',
                      json={'action': 'new', 'name': '单句-王小明', 'consent': True})
    assert dup.status_code == 409 and '合并' in dup.text

    # confirm：把第二句作为样本补进同一个人，中心只小幅挪一版
    u3 = next(x for x in sorted(repo_utterances.all_by_project(pid), key=_dur_ms,
                                reverse=True) if x.id != u.id)
    before = repo_speakers.get_speaker(sid)
    assert before is not None
    r3 = client.post(f'/api/projects/{pid}/utterances/{u3.id}/enroll',
                     json={'action': 'confirm', 'speaker_id': sid, 'consent': True})
    assert r3.status_code == 200, r3.text
    assert _data(r3)['action'] == 'confirm'
    after = repo_speakers.get_speaker(sid)
    assert after is not None and after.center_version == before.center_version + 1
    assert after.sample_count == before.sample_count + 1
    assert repo_utterances.get(u3.id).speaker_id == sid  # type: ignore[union-attr]


def test_enroll_rejects_missing_consent_and_short_clip(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """S6/T-162：没勾同意不建档；短于下限的句子明确拒绝并说清下限（不静默失败）。"""

    pid = golden_copy['pid']
    u = _longest(pid)
    row = client.post(f'/api/projects/{pid}/utterances/{u.id}/enroll',
                      json={'action': 'new', 'name': '未勾同意', 'consent': False})
    assert row.status_code == 400 and '同意' in row.text
    assert repo_speakers.get_speaker_by_name('未勾同意') is None

    shortest = min(repo_utterances.all_by_project(pid), key=_dur_ms)
    if _dur_ms(shortest) < 1500:
        bad = client.post(f'/api/projects/{pid}/utterances/{shortest.id}/enroll',
                          json={'action': 'new', 'name': '太空', 'consent': True})
        assert bad.status_code == 422 and '短' in bad.text
        assert repo_speakers.get_speaker_by_name('太空') is None

    # 入参本身不合法（action 只能是 new/confirm）→ 直接挡住，不进业务逻辑
    weird = client.post(f'/api/projects/{pid}/utterances/{u.id}/enroll',
                       json={'action': 'whatever', 'name': 'X', 'consent': True})
    assert weird.status_code >= 400


def test_enroll_unknown_speaker_or_utterance_is_404(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """确认时指向不存在的档案 / 不存在的句子 → 明确报错，不产生半个样本。"""

    pid = golden_copy['pid']
    u = _longest(pid)
    ghost = client.post(f'/api/projects/{pid}/utterances/{u.id}/enroll',
                        json={'action': 'confirm', 'speaker_id': 'nosuchid', 'consent': True})
    assert ghost.status_code == 404
    missing = client.post(f'/api/projects/{pid}/utterances/nosuchuid/enroll',
                     json={'action': 'new', 'name': '无句', 'consent': True})
    assert missing.status_code >= 400 and repo_speakers.get_speaker_by_name('无句') is None


# ---------------- T-215 同名防护（三种入口 + 归一化兜底）----------------


def test_name_key_folds_width_space_and_case() -> None:
    """同名判定的尺子：NFKC + 去空白 + 小写。前端 speakerNameKey 与之同口径。"""

    assert repo_speakers.name_key(' 张总 ') == '张总'
    assert repo_speakers.name_key('张 总') == '张总'
    assert repo_speakers.name_key('Ｔｏｍ') == repo_speakers.name_key('tom')
    assert repo_speakers.name_key('') == ''


def test_get_speaker_by_name_folds_non_literal_variants(tmp_path: Path) -> None:
    """T-215：字面不等但归一化同名的也要认出来（否则库里会出现两张看着一样的卡）。

    自备一个空库：**绝不能写进会话级 golden** —— 声纹向量是加密落库的（S6 T-161），
    而 _copy_golden_tree 只拷 projects/ 与主库、不拷 .keyfile，一旦把密文留在共享 golden 里，
    后面每个模块的副本都会带着「解不开的密文」跑，全库用例连锁报 CRYPTO_UNAVAILABLE。
    """

    from src.storage import db
    from src.util.crypto import get_box

    db.close_thread_connection()
    db.init_db(tmp_path / 'voicescribe.db')
    # 密钥盒也必须指向本用例的目录：向量读写要同一把钥匙（get_box 会在这里生成 .keyfile）
    repo_speakers.set_secret_box(get_box(tmp_path))
    try:
        sid = new_id()
        repo_speakers.create_speaker(
            sid=sid, name='张总', center=_basis(5), color='#111', model_version='mv',
        )
        # 精确命中优先，语义不变
        assert repo_speakers.get_speaker_by_name('张总').id == sid
        # 全角/空格/大小写差异也要认出来
        assert repo_speakers.get_speaker_by_name(' 张总').id == sid
        assert repo_speakers.get_speaker_by_name('张 总').id == sid
        # 归档后不再算「活跃档案同名」
        repo_speakers.archive_speaker(sid)
        assert repo_speakers.get_speaker_by_name('张 总') is None
        assert repo_speakers.get_speaker_by_name('张 总', include_archived=True).id == sid
    finally:
        db.close_thread_connection()
        repo_speakers.set_secret_box(None)


def test_resolve_new_rejects_variant_name(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """T-215：整组建档时，「张 总」不许再建一份（库里已有「张总」）。"""

    pid = pristine_golden['pid']
    raw = int(repo_utterances.all_by_project(pid)[0].speaker_raw)
    first = pristine_client.post(f'/api/projects/{pid}/speakers/{raw}/resolve',
                                 json={'action': 'new', 'name': '归一-张总', 'consent': True})
    assert first.status_code == 200, first.text
    before = len(repo_speakers.list_speakers())
    dup = pristine_client.post(f'/api/projects/{pid}/speakers/{raw}/resolve',
                               json={'action': 'new', 'name': ' 归一-张总 ', 'consent': True})
    assert dup.status_code == 409, dup.text
    assert dup.json()['error_code'] == 'DUPLICATE_SPEAKER_NAME'
    assert '合并' in dup.text
    assert len(repo_speakers.list_speakers()) == before, '同名不得新增档案'


def test_patch_speaker_rejects_variant_name(tmp_path: Path) -> None:
    """T-215：改名撞上「归一化同名」也要拦，提示指向「合并人员」。

    自备空库 + 自己的 app（与 test_realtime 的 app_client 同思路）：不碰共享 golden。
    """

    from src.api.app import create_app

    db.close_thread_connection()
    settings = _settings(data_dir=tmp_path)
    a = new_id()
    b = new_id()
    with TestClient(create_app(settings)) as c:
        # app 启动时已把密钥盒指向 tmp_path，这里建档才能被服务端正常解密/改名
        repo_speakers.create_speaker(sid=a, name='甲某', center=_basis(0), color='#111',
                                    model_version='mv')
        repo_speakers.create_speaker(sid=b, name='乙某', center=_basis(1), color='#222',
                                    model_version='mv')
        r = c.patch(f'/api/speakers/{b}', json={'name': ' 甲某 '})
        assert r.status_code == 409, r.text
        assert r.json()['error_code'] == 'DUPLICATE_SPEAKER_NAME'
        assert repo_speakers.get_speaker(b).name == '乙某', '被拒时原名不能改'
    db.close_thread_connection()


def test_duplicate_message_carries_actionable_hint() -> None:
    """错误文案必须能直接照做（用户原话：一定要做提示）。"""

    from src.pipeline.errors import DuplicateSpeakerName

    msg = DuplicateSpeakerName('张三').message
    assert '张三' in msg and '合并' in msg and '换个能区分的名字' in msg
