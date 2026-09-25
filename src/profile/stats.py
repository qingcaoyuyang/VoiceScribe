"""人物画像的本地统计（S7-new T-183）：纯函数，零费用、零网络。

这些量只由 **文本** 与 **时间轴** 算出（语速 / 口头禅 / 高频词 / 话语权 / 对话邻接 / 打断），
不碰任何声学特征 —— 与 VoiceBase《需求文档》X2「不基于声学信号推断人格」是同一条边界。
大模型只负责在「本地统计 + 逐字稿」之上做归纳（MBTI / 风格 / 价值观 / 金句 / 观点时间线）。

为什么本地能算的先本地算：这部分**免费、确定、可解释**，也是用户核对大模型是否胡说八道的锚点；
而且语料不足时（< 3 分钟或 < 20 句）可以据此**直接短路不调模型**，省下没意义的钱。
"""

from __future__ import annotations

import unicodedata
from typing import Any

# 数据不足门槛（R7-9）：任一不满足 → 只回本地统计并明说「数据不足」，不调大模型。
MIN_CORPUS_MS = 180_000
MIN_UTTERANCES = 20

# n-gram 统计：中文没有分词器（不新增依赖），用 2/3 字滑窗近似「口头禅 / 高频词」。
# 出现 < 3 次不收 —— 一次口误不是口头禅。
MIN_NGRAM_COUNT = 3
TOP_N = 15
TOP_FILLERS = 10

# 打断判定：后一句比前一句早开始、且重叠超过这个阈值，才算真的抢话（不是切分的微小交叠）。
INTERRUPT_OVERLAP_MS = 200


def _keep_char(ch: str) -> bool:
    """只留字母与数字（中文字属于 Lo）——标点、空格、表情一律不进 n-gram。"""

    return unicodedata.category(ch)[0] in ("L", "N")


def _chars(text: str) -> list[str]:
    return [c for c in (text or "") if _keep_char(c)]


def _ngrams(chars: list[str], n: int) -> list[str]:
    return ["".join(chars[i : i + n]) for i in range(max(0, len(chars) - n + 1))]


def _count_grams(texts: list[str], *, prefix: bool, n: int) -> dict[str, int]:
    """统计 n-gram 频次。prefix=True 时只看**句首**（口头禅多半在句首冒出来）。"""

    counts: dict[str, int] = {}
    for t in texts:
        cs = _chars(t)
        grams = _ngrams(cs[: n + 2], n) if prefix else _ngrams(cs, n)
        for g in grams:
            if len(g) == n:
                counts[g] = counts.get(g, 0) + 1
    return counts


def _top_grams(texts: list[str], *, prefix: bool, limit: int) -> list[dict[str, Any]]:
    """2 字与 3 字合并排序：频次优先，其次长词优先（更具体），再按字典序稳定输出。"""

    merged: dict[str, int] = {}
    for n in (2, 3):
        for g, c in _count_grams(texts, prefix=prefix, n=n).items():
            if c >= MIN_NGRAM_COUNT:
                merged[g] = merged.get(g, 0) + c
    items = sorted(merged.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0]))
    return [{"text": g, "count": c} for g, c in items[:limit]]


def speaker_rows(by_project: dict[str, list[Any]], speaker_id: str) -> list[Any]:
    """这个人在各工程里的发言（保持每个工程内的 seq 顺序）。"""

    out: list[Any] = []
    for rows in by_project.values():
        out.extend(r for r in rows if str(r.speaker_id or "") == speaker_id)
    return out


def project_order(by_project: dict[str, list[Any]], speaker_id: str) -> list[str]:
    """工程顺序：以「这个人在这里第一次开口」的时间戳排序（跨工程比较只用于稳定排序）。"""

    def first_ms(pid: str) -> tuple[int, str]:
        mine = [r for r in by_project[pid] if str(r.speaker_id or "") == speaker_id]
        return (min((int(r.start_ms) for r in mine), default=0), pid)

    mine_projects = [p for p in by_project if any(str(r.speaker_id or "") == speaker_id
                                                    for r in by_project[p])]
    return sorted(mine_projects, key=first_ms)


def build_corpus(
    by_project: dict[str, list[Any]], speaker_id: str, name_of: dict[str, str]
) -> list[dict[str, Any]]:
    """逐字稿语料 + **全局序号 gid**。

    跨工程聚合时 seq 会重复（每个工程都从 1 开始），直接给模型会指代不清；
    所以按「工程顺序 → 工程内 seq」重新编号成 1..N 的 gid，模型只引用 gid，
    本地再映射回 (project_id, seq) —— 前端凭此拼回听链接。
    """

    from src.util.timefmt import ms_to_clock

    out: list[dict[str, Any]] = []
    for pid in project_order(by_project, speaker_id):
        for r in by_project[pid]:
            if str(r.speaker_id or "") != speaker_id:
                continue
            out.append({
                "gid": len(out) + 1,
                "project_id": pid,
                "seq": int(r.seq),
                "start_ms": int(r.start_ms),
                "end_ms": int(r.end_ms),
                "clock": ms_to_clock(int(r.start_ms)),
                "text": str(r.text or ""),
                "who": name_of.get(speaker_id, speaker_id),
            })
    return out


def _identity(row: Any, name_of: dict[str, str]) -> tuple[str, str]:
    """相邻发言者的标识：有档案用档案，没有就退化成「说话人N」（不编造人名）。"""

    sid = str(row.speaker_id or "")
    if sid and sid in name_of:
        return sid, name_of[sid]
    return "", "说话人" + str(row.speaker_raw)


def local_stats(
    speaker_id: str, by_project: dict[str, list[Any]], name_of: dict[str, str]
) -> dict[str, Any]:
    """本地可算的全部指标。返回结构与 content_json 的对应子集一致。"""

    mine = speaker_rows(by_project, speaker_id)
    own_texts = [str(r.text or "") for r in mine]
    n_utt = len(mine)
    total_ms = sum(max(0, int(r.end_ms) - int(r.start_ms)) for r in mine)
    own_chars = sum(len(_chars(t)) for t in own_texts)
    all_chars = sum(len(_chars(str(r.text or "")))
                    for rows in by_project.values() for r in rows)
    wpm = round(own_chars / (total_ms / 60000)) if total_ms > 0 else 0
    share = round(own_chars / all_chars, 4) if all_chars else 0.0

    relations: dict[str, dict[str, Any]] = {}
    interrupts = 0
    interrupted_by = 0
    adjacent = 0
    for rows in by_project.values():
        for i in range(1, len(rows)):
            prev, cur = rows[i - 1], rows[i]
            prev_me = str(prev.speaker_id or "") == speaker_id
            cur_me = str(cur.speaker_id or "") == speaker_id
            overlap = int(prev.end_ms) - int(cur.start_ms)
            if overlap > INTERRUPT_OVERLAP_MS:
                if cur_me and not prev_me:
                    interrupts += 1
                elif prev_me and not cur_me:
                    interrupted_by += 1
            other = prev if cur_me and not prev_me else (cur if prev_me and not cur_me else None)
            if other is not None:
                adjacent += 1
                key = str(other.speaker_id or "") or ("raw:" + str(other.speaker_raw))
                oid, oname = _identity(other, name_of)
                item = relations.setdefault(key, {"speaker_id": oid, "name": oname, "turns": 0})
                item["turns"] += 1
    rel = sorted(relations.values(), key=lambda x: (-x["turns"], x["name"]))[:5]
    for item in rel:
        item["share"] = round(item["turns"] / adjacent, 4) if adjacent else 0.0

    insufficient = total_ms < MIN_CORPUS_MS or n_utt < MIN_UTTERANCES
    return {
        "stats": {
            "utterances": n_utt,
            "seconds": round(total_ms / 1000),
            "wpm": wpm,            # 中文按「字/分钟」算（无误导：前端标签写「语速（字/分）」）
            "word_share": share,
            "interrupts": interrupts,
            "interrupted_by": interrupted_by,
            "projects": len(project_order(by_project, speaker_id)),
        },
        "fillers": _top_grams(own_texts, prefix=True, limit=TOP_FILLERS),
        "top_words": _top_grams(own_texts, prefix=False, limit=TOP_N),
        "relations": rel,
        "insufficient": insufficient,
    }
