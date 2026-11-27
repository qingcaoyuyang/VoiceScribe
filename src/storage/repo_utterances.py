"""utterances 数据访问（T-019）。

批量写入必须走 transaction：352 句 / 1760 句压力样本下，逐行 autocommit 会慢一个量级（DR1）。
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from src.constants import MatchState


@dataclass
class UttRow:
    id: str
    project_id: str
    seq: int
    start_ms: int
    end_ms: int
    text: str
    words: list[dict[str, Any]]
    speaker_raw: int
    speaker_id: str | None
    match_state: str
    confidence: float | None
    candidates: list[dict[str, Any]]
    seg_path: str | None
    seg_dur_ms: int | None
    quality: float | None
    enrollable: bool
    corrected: bool
    embedding: bytes | None
    recheck_flag: str | None = None      # S2 复核：疑似更适合的 speaker_raw（字符串形式）
    recheck_delta: float | None = None   # S2 复核：他组中心余弦 − 本组中心余弦

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> UttRow:
        return cls(
            id=r["id"],
            project_id=r["project_id"],
            seq=r["seq"],
            start_ms=r["start_ms"],
            end_ms=r["end_ms"],
            text=r["text"],
            words=json.loads(r["words_json"] or "[]"),
            speaker_raw=int(r["speaker_raw"]),
            speaker_id=r["speaker_id"],
            match_state=r["match_state"],
            confidence=r["confidence"],
            candidates=json.loads(r["candidates_json"] or "[]"),
            seg_path=r["seg_path"],
            seg_dur_ms=r["seg_dur_ms"],
            quality=r["quality"],
            enrollable=bool(r["enrollable"]),
            corrected=bool(r["corrected"]),
            embedding=r["embedding_blob"],
            recheck_flag=r["recheck_flag"],
            recheck_delta=r["recheck_delta"],
        )


_COLS = (
    "id,project_id,seq,start_ms,end_ms,text,words_json,speaker_raw,speaker_id,match_state,"
    "confidence,candidates_json,seg_path,seg_dur_ms,quality,enrollable,corrected,embedding_blob,"
    "recheck_flag,recheck_delta"
)

_INSERT = f"""INSERT OR REPLACE INTO utterances({_COLS})
              VALUES({','.join('?' * len(_COLS.split(',')))})"""

# update_utt 允许的列（防拼错列名 / 防注入；H10 只在本模块出现 SQL）
_UPDATABLE: frozenset[str] = frozenset(
    {
        "text",
        "words_json",
        "speaker_raw",
        "speaker_id",
        "match_state",
        "confidence",
        "candidates_json",
        "seg_path",
        "seg_dur_ms",
        "quality",
        "enrollable",
        "corrected",
        "embedding_blob",
        "recheck_flag",
        "recheck_delta",
    }
)

# 语义别名：调用方写 embedding=/words= 更自然，这里落到真实列名
_FIELD_ALIASES: dict[str, str] = {"embedding": "embedding_blob", "words": "words_json"}

# 未归属句的**宽口径**：还没认给任何人、且不是用户做过的终局判定（no_need）。
# 「让一组的短句跟随本组新结论」用它 —— short_follow 句 speaker_id 也是 NULL，正属于这里。
UNNAMED_ROW_SQL = "speaker_id IS NULL AND match_state<>'no_need'"

# 「还等着认名」的**窄口径**（= 宽口径再排除「有意留空」的 short_follow 句）：
#   * speaker_id IS NULL —— 已认给某人的句子（机器或人工）不该被重新认名翻掉；
#   * match_state<>'no_need' —— no_need 句 speaker_id 也是 NULL，那是用户已做完的终局判定；
#   * enrollable=1 OR match_state<>'short_follow' —— 组内**有**可建库片段时，短句 short_follow
#     是「有意留空、跟随同组」，不属于待认名（stage⑦ 从不认领它们）；整组一句可建库片段
#     都没有时，短句才真的等着认名（与 stage⑦ 的 has_long 门一致）。
# 判定「这一组还有活要干吗」以及「重认该写哪些长句」用它，免得把 short_follow 翻成 new
# （那会在工程里凭空造出一批「待确认」，用户看到的却是原本已认好的组）。
PENDING_UNNAMED_SQL = UNNAMED_ROW_SQL + " AND (enrollable=1 OR match_state<>'short_follow')"


def _to_tuple(u: UttRow) -> tuple[Any, ...]:
    return (
        u.id,
        u.project_id,
        u.seq,
        u.start_ms,
        u.end_ms,
        u.text,
        json.dumps(u.words, ensure_ascii=False),
        int(u.speaker_raw),
        u.speaker_id,
        u.match_state,
        u.confidence,
        json.dumps(u.candidates, ensure_ascii=False),
        u.seg_path,
        u.seg_dur_ms,
        u.quality,
        int(u.enrollable),
        int(u.corrected),
        u.embedding,
        u.recheck_flag,
        u.recheck_delta,
    )


def bulk_upsert(rows: Iterable[UttRow]) -> int:
    """批量写入（幂等：INSERT OR REPLACE）。TC-029 import 幂等依赖它 + clear_project。"""

    from src.storage import db

    tuples = [_to_tuple(r) for r in rows]
    if not tuples:
        return 0
    with db.transaction() as c:
        c.executemany(_INSERT, tuples)
    return len(tuples)


def clear_project(project_id: str) -> int:
    """先清后写（TC-029：对同一工程连跑两次 import 仍是 352 句）。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute("DELETE FROM utterances WHERE project_id=?", (project_id,))
        return cur.rowcount or 0


def clear_seg_paths() -> int:
    """把所有 utterances.seg_path 置空（切片已删，路径必须失效，T-106 瘦身迁移）。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute("UPDATE utterances SET seg_path=NULL WHERE seg_path IS NOT NULL")
        return cur.rowcount or 0


def get(uid: str) -> UttRow | None:
    from src.storage import db

    r = db.query_one(f"SELECT {_COLS} FROM utterances WHERE id=?", (uid,))
    return UttRow.from_row(r) if r else None


def _filter_clause(
    project_id: str,
    *,
    speaker_id: str | None = None,
    speaker_raw: int | None = None,
    match_state: str | None = None,
    q: str | None = None,
) -> tuple[str, list[Any]]:
    """分页查询与计数**共用**的 WHERE 构造（两个函数各写一遍必然漂移：
    曾出现「列表按筛选出 37 条、total 却是全工程 352」的口径不一致）。
    """

    sql = " FROM utterances WHERE project_id=?"
    params: list[Any] = [project_id]
    if speaker_id:
        sql += " AND speaker_id=?"
        params.append(speaker_id)
    if speaker_raw is not None:
        sql += " AND speaker_raw=?"
        params.append(int(speaker_raw))
    if match_state:
        sql += " AND match_state=?"
        params.append(match_state)
    if q:
        sql += " AND text LIKE ?"
        params.append(f"%{q}%")
    return sql, params


def list_by_project(
    project_id: str,
    *,
    limit: int = 500,
    offset: int = 0,
    speaker_id: str | None = None,
    speaker_raw: int | None = None,
    match_state: str | None = None,
    q: str | None = None,
    order_by_seq: bool = True,
) -> list[UttRow]:
    from src.storage import db

    where, params = _filter_clause(
        project_id, speaker_id=speaker_id, speaker_raw=speaker_raw,
        match_state=match_state, q=q,
    )
    sql = f"SELECT {_COLS}{where}"
    # ⚠️ speaker_raw 是 int，排序为数值序（TC-020：不出现 1,10,2 字典序）
    sql += " ORDER BY seq ASC" if order_by_seq else " ORDER BY start_ms ASC"
    sql += " LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    return [UttRow.from_row(r) for r in db.query(sql, tuple(params))]


def all_by_project(project_id: str) -> list[UttRow]:
    from src.storage import db

    sql = f"SELECT {_COLS} FROM utterances WHERE project_id=? ORDER BY seq ASC"
    return [UttRow.from_row(r) for r in db.query(sql, (project_id,))]


def all_by_speaker(speaker_id: str) -> list[UttRow]:
    """某个人**跨全部工程**的发言（S7-new 画像语料）。

    按 (project_id, seq) 排序：同一工程内保持时间顺序，工程之间按 id 聚拢 ——
    画像要引用原句，所以必须带上 project_id 才能拼回听链接（跨工程聚合，不能只给 seq）。
    """

    from src.storage import db

    sql = (f"SELECT {_COLS} FROM utterances WHERE speaker_id=? "
           "ORDER BY project_id ASC, seq ASC")
    return [UttRow.from_row(r) for r in db.query(sql, (speaker_id,))]


def speaker_coverage_map() -> dict[str, dict[str, Any]]:
    """一次聚合所有已认名发言：speaker_id → 句数/时长/字符/工程集合。

    画像总览用它替代「每个人一次 all_by_speaker」的 N+1 查询。只返回聚合值，
    不把逐字稿正文带进内存。
    """

    from src.storage import db

    rows = db.query(
        """SELECT speaker_id,
                  COUNT(*) AS sentences,
                  COALESCE(SUM(MAX(0,end_ms-start_ms)),0) AS corpus_ms,
                  COALESCE(SUM(LENGTH(COALESCE(text,''))),0) AS chars,
                  GROUP_CONCAT(DISTINCT project_id) AS project_ids
             FROM utterances
            WHERE speaker_id IS NOT NULL AND speaker_id<>''
            GROUP BY speaker_id"""
    )
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        pids = sorted(
            {str(x) for x in str(r["project_ids"] or "").split(",") if x}
        )
        out[str(r["speaker_id"])] = {
            "sentences": int(r["sentences"] or 0),
            "corpus_ms": int(r["corpus_ms"] or 0),
            "seconds": round(int(r["corpus_ms"] or 0) / 1000),
            "chars": int(r["chars"] or 0),
            "project_ids": pids,
        }
    return out


def count_by_project(
    project_id: str,
    *,
    speaker_id: str | None = None,
    speaker_raw: int | None = None,
    match_state: str | None = None,
    q: str | None = None,
) -> int:
    """与 list_by_project **同一套筛选**下的总数（前端「共 N 句」）。"""

    from src.storage import db

    where, params = _filter_clause(
        project_id, speaker_id=speaker_id, speaker_raw=speaker_raw,
        match_state=match_state, q=q,
    )
    sql = f"SELECT COUNT(*){where}"
    return int(db.scalar(sql, tuple(params), 0))


def project_stats(project_id: str) -> dict[str, Any]:
    """工程详情与验收断言用：句数/词数/字数/speaker 数/短片段数。"""

    from src.storage import db

    r = db.query_one(
        """SELECT COUNT(*) AS n,
                  COALESCE(SUM(seg_dur_ms),0) AS total_ms,
                  COUNT(DISTINCT speaker_raw) AS spk,
                  SUM(CASE WHEN enrollable=0 THEN 1 ELSE 0 END) AS short_n
           FROM utterances WHERE project_id=?""",
        (project_id,),
    )
    rows = db.query(
        "SELECT text, words_json FROM utterances WHERE project_id=? ORDER BY seq", (project_id,)
    )
    word_count = 0
    char_count = 0
    for row in rows:
        with contextlib.suppress(json.JSONDecodeError):
            word_count += len(json.loads(row["words_json"] or "[]"))
        char_count += len(str(row["text"] or ""))
    return {
        "utterance_count": int(r["n"]) if r else 0,
        "word_count": word_count,
        "char_count": char_count,
        "speaker_count": int(r["spk"]) if r else 0,
        "short_seg_count": int(r["short_n"] or 0) if r else 0,
    }


def speaker_group_stats(project_id: str) -> list[dict[str, Any]]:
    """每个 speaker_raw 的段数/总时长/已认名与**未认名**句数 —— 说话人卡片与列表页都用它。

    unnamed_n 是 S9 补的：长片段认名后，组内短句（short_follow）会被有意留空
    speaker_id，于是「组里大多数人已认名、却有一批句子挂着」的组，只看 named_n
    会显得完全处理完毕 —— 用户发现不了「说话人2」这类漏网的组。

    T-202：no_need（无需识别）不算「未认名」—— 那是用户已经做完的终局判定
    （旁听者不建档），再提示「组内有 N 句未认名」就是催用户做他已经决定不做的事。
    no_need_n 单独保留，供工程页提示「整组确认时会一并恢复多少句」。
    """

    from src.storage import db

    rows = db.query(
        """SELECT speaker_raw,
                  COUNT(*) AS n,
                  COALESCE(SUM(end_ms-start_ms),0) AS dur_ms,
                  SUM(CASE WHEN speaker_id IS NOT NULL THEN 1 ELSE 0 END) AS named_n,
                  SUM(CASE WHEN speaker_id IS NULL AND match_state<>'no_need'
                      THEN 1 ELSE 0 END) AS unnamed_n,
                  SUM(CASE WHEN match_state='no_need' THEN 1 ELSE 0 END) AS no_need_n,
                  MIN(start_ms) AS first_ms, MAX(end_ms) AS last_ms
           FROM utterances WHERE project_id=?
           GROUP BY speaker_raw ORDER BY speaker_raw ASC""",
        (project_id,),
    )
    return [dict(r) for r in rows]


def match_state_counts(project_id: str) -> dict[str, int]:
    from src.storage import db

    rows = db.query(
        "SELECT match_state, COUNT(*) AS n FROM utterances WHERE project_id=? GROUP BY match_state",
        (project_id,),
    )
    out = {s.value: 0 for s in MatchState}
    for r in rows:
        out[str(r["match_state"])] = int(r["n"])
    return out


def update_utt(uid: str, **fields: Any) -> None:
    """单句更新（改派说话人 / 写回认名结果 / 声纹向量）。

    语义别名：embedding → embedding_blob，words → words_json，candidates → candidates_json。
    列名写错会立刻 ValueError，而不是把 SQL 错误埋进任务失败信息里（调试成本极高）。
    """

    from src.storage import db

    if not fields:
        return
    fields = dict(fields)
    old_text: str | None = None
    if "text" in fields:
        old = get(uid)
        old_text = old.text if old is not None else None
    if "candidates" in fields:
        fields["candidates_json"] = fields.pop("candidates")
    fields = {_FIELD_ALIASES.get(k, k): v for k, v in fields.items()}
    bad = sorted(set(fields) - _UPDATABLE)
    if bad:
        raise ValueError(f"utterances 不可更新字段：{','.join(bad)}")
    if "candidates_json" in fields and not isinstance(fields["candidates_json"], str):
        fields["candidates_json"] = json.dumps(fields["candidates_json"], ensure_ascii=False)
    if "words_json" in fields and not isinstance(fields["words_json"], str):
        fields["words_json"] = json.dumps(fields["words_json"], ensure_ascii=False)
    for b in ("enrollable", "corrected"):
        if b in fields:
            fields[b] = int(bool(fields[b]))
    if "match_state" in fields and isinstance(fields["match_state"], MatchState):
        fields["match_state"] = fields["match_state"].value
    cols = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE utterances SET {cols} WHERE id=?", (*fields.values(), uid))
    # 原文一变，所有语言的译文立即失效；下一次翻译作业只补这一句。
    # 批量替换、撤销/重做都调用本函数，因此 stale 语义只在这一处维护。
    if "text" in fields and old_text != str(fields["text"]):
        from src.storage import repo_translations

        repo_translations.mark_stale(uid, str(fields["text"] or ""))


def bulk_update_match(
    project_id: str,
    speaker_raw: int,
    *,
    speaker_id: str | None,
    match_state: MatchState | str,
    confidence: float | None = None,
    candidates: list[dict[str, Any]] | None = None,
    corrected: bool | None = None,
    only_short: bool = False,
    only_long: bool = False,
    only_unassigned_short: bool = False,
    skip_corrected: bool = False,
    only_unnamed: bool = False,
    skip_revoked: bool = False,
    skip_manual: bool = False,
) -> int:
    """整组写回认名结论（⑦ 阶段与批量改派共用，避免逐句 UPDATE）。

    skip_corrected=True 时跳过用户手动改派过的句子（corrected=1）——
    「重新认名」用它保护用户的校准结果，只重认机器判定的部分。

     only_unnamed=True 时只写**还没人认领**的句子（speaker_id IS NULL）——
     这是「重新认名」在**混组成员**（一部分已认名、一部分留着 NULL）上的正确口径：
     组内已认名的句子无论机器判的还是人工定的，都不该被这次重认翻掉。
     没有它，一个「A、B 被切成同一组、用户已把 B 那批撤销认名」的组会连带把 A 的
     几百句一起重写 —— 用户手工撤销的成果就白做了。

     skip_revoked=True 时跳过「用户亲手撤销出来的句子」（corrected=1 且 speaker_id IS NULL）——
     「整组确认认名」用它：A、B 被切成同一编号、用户把 B 那批「撤销认名」之后，
     整组确认若把它们一并写回 A，撤销就白做了。与 only_unnamed 不可互换 ——
     only_unnamed 是「NULL 且非 no_need」，而要挡住的恰是 NULL 的句子。
     但 no_need 是另一回事：用户随后明确把整组确认给某人时，这批句子应当被恢复，
     不能因为 corrected=1 继续残留「无需识别」标签。

     skip_manual=True 时跳过 match_state='manual' 的人工结论。全量重认用它，
     防止人工确认后被外部状态改成 NULL 的行又被机器写回。

    only_long / only_unassigned_short 是重新认名把长句和短句分开写回时的精确口径：
    长句先按本组结论写，短句再单独跟随；后者只包含「没归属、不是 no_need」的短句，
    因此既能让旧 short_follow 跟随新结论，又不会覆盖其他人员或用户终局判定。
    """

    from src.storage import db

    state = match_state.value if isinstance(match_state, MatchState) else str(match_state)
    cand_json = json.dumps(candidates or [], ensure_ascii=False)
    set_parts = ["speaker_id=?", "match_state=?", "confidence=?", "candidates_json=?"]
    params: list[Any] = [speaker_id, state, confidence, cand_json]
    if corrected is not None:
        set_parts.append("corrected=?")
        params.append(1 if corrected else 0)
    sql = f"UPDATE utterances SET {', '.join(set_parts)} WHERE project_id=? AND speaker_raw=?"
    if only_short:
        sql += " AND enrollable=0"
    if only_long:
        sql += " AND enrollable=1"
    if only_unassigned_short:
        sql += (
            " AND enrollable=0 AND speaker_id IS NULL AND match_state<>'no_need'"
        )
    if skip_corrected:
        sql += " AND corrected=0"
    if only_unnamed:
        sql += " AND " + PENDING_UNNAMED_SQL
    if skip_revoked:
        # 「用户亲手撤销出来的句子」= corrected=1、没人认，且不是 no_need。
        # no_need 也满足前两项，但它是“暂时不识别”的终局标签；用户明确整组确认某人时，
        # 这批句子必须能恢复并认给目标人员，否则卡片会永远残留「无需识别」。
        # ⚠️ 不能写成 corrected=0：那样连「整组撤销后要整组认回」这种正常回退也一并挡住。
        sql += (
            " AND NOT (corrected=1 AND speaker_id IS NULL AND match_state<>'no_need')"
        )
    if skip_manual:
        sql += " AND match_state<>'manual'"
    with db.transaction() as c:
        cur = c.execute(
            sql, (*params, project_id, int(speaker_raw))
        )
        return cur.rowcount or 0


def reset_match_scope(
    project_id: str,
    *,
    preserve_manual: bool = True,
    include_no_need: bool = False,
) -> dict[str, Any]:
    """把本轮允许机器重算的认名结果清回「新说话人」。

    这是“全量重新认名”的前置步骤，不是用户撤销认名：
      * preserve_manual=True 时，match_state='manual' 的人工确认结果原样保留；
      * include_no_need=False 时，用户标过的 no_need 是终局判定，不参与重算；
      * 其余 auto / candidate / new / short_follow 一律回到 NULL + new + corrected=0，
        这样后面的 bulk_update_match(only_unnamed=True) 能统一写回。

    同时撤销这些句子曾自动入库的声纹样本，避免旧结论继续污染中心。
    返回 uids 与旧 speaker_id 集合，调用方据此做局部重算和中心修复。
    """

    from src.storage import db

    where = ["project_id=?"]
    params: list[Any] = [project_id]
    if preserve_manual:
        where.append("match_state<>?")
        params.append(MatchState.MANUAL.value)
    if not include_no_need:
        where.append("match_state<>?")
        params.append(MatchState.NO_NEED.value)
    cond = " AND ".join(where)

    with db.transaction() as c:
        rows = c.execute(
            f"SELECT id, speaker_id FROM utterances WHERE {cond}", tuple(params)
        ).fetchall()
        uids = [str(r["id"]) for r in rows]
        old_sids = sorted({str(r["speaker_id"]) for r in rows if r["speaker_id"]})
        if not uids:
            return {"reset": 0, "uids": [], "old_speaker_ids": []}

        # 先撤销旧自动样本，再改 utterances。两句 SQL 都在同一事务里，
        # 不会出现「句子已经回 new、样本还挂在上一个人中心上」的中间态。
        c.execute(
            f"""UPDATE speaker_samples SET revoked=1
                WHERE revoked=0 AND utterance_id IN (
                    SELECT id FROM utterances WHERE {cond}
                )""",
            tuple(params),
        )
        cur = c.execute(
            f"""UPDATE utterances
                SET speaker_id=NULL, match_state=?, confidence=NULL,
                    candidates_json='[]', corrected=0
                WHERE {cond}""",
            (MatchState.NEW.value, *params),
        )
        return {
            "reset": cur.rowcount or 0,
            "uids": uids,
            "old_speaker_ids": old_sids,
        }


def reassign_speaker_global(old_speaker_id: str, new_speaker_id: str) -> int:
    """跨全部工程重指向（合并档案时历史关联也要跟着走）。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute(
            "UPDATE utterances SET speaker_id=? WHERE speaker_id=?",
            (new_speaker_id, old_speaker_id),
        )
        return cur.rowcount or 0


def reset_speaker_global(sid: str) -> tuple[int, list[str]]:
    """物理删除声纹前置：全部工程里标为该人的句子回到「未标识」（new）。

    人都不存在了，manual 改派也失去指向对象，因此不区分 corrected 一律重置。
    返回 (重置句数, 受影响工程 id 列表)，调用方据此逐工程刷新终态。
    """

    from src.storage import db

    with db.transaction() as c:
        pids = [
            str(r["project_id"])
            for r in c.execute(
                "SELECT DISTINCT project_id FROM utterances WHERE speaker_id=?", (sid,)
            )
        ]
        cur = c.execute(
            """UPDATE utterances
               SET speaker_id=NULL, match_state=?, confidence=NULL, candidates_json='[]'
               WHERE speaker_id=?""",
            (MatchState.NEW.value, sid),
        )
        return cur.rowcount or 0, pids


def enrollable_rows(project_id: str) -> list[UttRow]:
    """≥ min_seg_sec 的可建库片段（⑥ 提取与中心计算的输入）。"""

    from src.storage import db

    sql = f"SELECT {_COLS} FROM utterances WHERE project_id=? AND enrollable=1 ORDER BY seq ASC"
    return [UttRow.from_row(r) for r in db.query(sql, (project_id,))]


def rows_by_speaker_raw(project_id: str, speaker_raw: int) -> list[UttRow]:
    from src.storage import db

    sql = f"SELECT {_COLS} FROM utterances WHERE project_id=? AND speaker_raw=? ORDER BY seq ASC"
    return [UttRow.from_row(r) for r in db.query(sql, (project_id, int(speaker_raw)))]


def pending_unnamed_rows(project_id: str, speaker_raw: int) -> list[UttRow]:
    """组内「还等着认名」的句子（口径 = PENDING_UNNAMED_SQL，与 rematch 完全一致）。

    用途：「把未认名的句子独立成新说话人」—— 组被拆错/AB 混在一起时，用户把还没归属的
    那批拎出来另起一个编号，自己接着认。口径必须和 rematch 一致，否则会出现
    「拎出来的不是 rematch 会重认的那批」这种自相矛盾。
    """

    from src.storage import db

    sql = (
        f"SELECT {_COLS} FROM utterances "
        f"WHERE project_id=? AND speaker_raw=? AND {PENDING_UNNAMED_SQL} ORDER BY seq ASC"
    )
    return [UttRow.from_row(r) for r in db.query(sql, (project_id, int(speaker_raw)))]


def unnamed_rows(project_id: str, speaker_raw: int) -> list[UttRow]:
    """组内**未归属**的句子（口径 = 宽口径 UNNAMED_ROW_SQL：speaker_id IS NULL 且非 no_need）。

    与 pending_unnamed_rows（窄口径，额外排除「有意留空的 short_follow」）的分工：
    那个是「重认要写哪些长句」的机器口径；这个是**界面口径** —— 卡片上的 unnamed_count
    就是按它数出来的。两边必须同一套，否则会出现「卡片说这组有 25 句未认名，点进去
    只有 20 句」这种对不上账的情况（用户会以为功能坏了）。

    用途：给混组里那批「挂着『说话人 N』的句子」一个能被单独认名的取数口 —— 也就是
    用户找不到的那个「说话人 2」。
    """

    from src.storage import db

    sql = (
        f"SELECT {_COLS} FROM utterances "
        f"WHERE project_id=? AND speaker_raw=? AND {UNNAMED_ROW_SQL} ORDER BY seq ASC"
    )
    return [UttRow.from_row(r) for r in db.query(sql, (project_id, int(speaker_raw)))]


def longest_segments(project_id: str, speaker_raw: int, n: int = 3) -> list[UttRow]:
    """标注弹窗的代表片段：该 speaker 时长最长的 n 段（T-043）。"""

    from src.storage import db

    sql = f"""SELECT {_COLS} FROM utterances
              WHERE project_id=? AND speaker_raw=? AND enrollable=1
              ORDER BY (end_ms-start_ms) DESC LIMIT ?"""
    return [UttRow.from_row(r) for r in db.query(sql, (project_id, int(speaker_raw), n))]


def uids_in_seq_range(project_id: str, from_seq: int, to_seq: int) -> list[str]:
    """按**界面编码**（1-based，闭区间）取句子 id，按 seq 升序（每个 id 只出现一次）。

    说话人认错往往成片（AB 两人被切成同一个人，几十句连在一起），逐句勾选再批量改
    很痛苦（用户原话）。这个函数就是「按编码区间改派」的取数口。

    ⚠️ 1-based ↔ 0-based 的换算**只在这里发生一次**：界面与 API 都按人读习惯说「第 N 句」，
    库里 seq 是 0-based。调用方（路由、前端）都传 1-based，谁都不用自己 -1。
    范围外的编码自然取不到（SQL 过滤），越界不报错、返回空列表由调用方给提示。
    """

    from src.storage import db

    lo = max(0, int(from_seq) - 1)
    hi = int(to_seq) - 1
    rows = db.query(
        "SELECT id FROM utterances WHERE project_id=? AND seq>=? AND seq<=? ORDER BY seq ASC",
        (project_id, lo, hi),
    )
    return [str(r["id"]) for r in rows]


def clear_recheck_flags(project_id: str) -> int:
    """清空本工程的全部复核标记（重跑复核前调用，保证幂等）。"""

    from src.storage import db

    with db.transaction() as c:
        cur = c.execute(
            "UPDATE utterances SET recheck_flag=NULL, recheck_delta=NULL "
            "WHERE project_id=? AND recheck_flag IS NOT NULL",
            (project_id,),
        )
        return cur.rowcount or 0


def set_recheck_flag(uid: str, *, suggest_raw: int | None, delta: float | None) -> None:
    """写单句复核结论（suggest_raw=None → 清除该句标记）。"""

    from src.storage import db

    db.execute(
        "UPDATE utterances SET recheck_flag=?, recheck_delta=? WHERE id=?",
        (None if suggest_raw is None else str(int(suggest_raw)), delta, uid),
    )


def misassigned_rows(project_id: str) -> list[UttRow]:
    """被复核标记为「疑似错分」的句子（按 delta 降序，最可疑的在前）。"""

    from src.storage import db

    sql = f"""SELECT {_COLS} FROM utterances
              WHERE project_id=? AND recheck_flag IS NOT NULL
              ORDER BY recheck_delta DESC"""
    return [UttRow.from_row(r) for r in db.query(sql, (project_id,))]


def max_speaker_raw(project_id: str) -> int:
    """本工程当前最大的 speaker_raw（拆分时给新组编号用）。"""

    from src.storage import db

    return int(db.scalar(
        "SELECT COALESCE(MAX(speaker_raw),0) FROM utterances WHERE project_id=?",
        (project_id,), 0,
    ))


def move_group(
    project_id: str, from_raw: int, to_raw: int, uids: list[str], *,
    mark_corrected: bool = True,
) -> int:
    """把一组里的**指定句子**并到另一个 speaker_raw（T-112 拆分 = 另起一个新编号）。

    mark_corrected=False 用于「把未认名的句子独立成新说话人」：那是用户想**接着认名**
    的一批句子，标成 corrected=1 会让「重新认名」再也不敢碰它们（skip_corrected），
    等于刚独立出来就锁死了。拆分（T-112）仍用默认 True。
    """

    from src.storage import db

    if not uids:
        return 0
    marks = ",".join("?" * len(uids))
    sql = (
        "UPDATE utterances SET speaker_raw=?, speaker_id=NULL, match_state=?,"
        f" corrected={1 if mark_corrected else 0}, candidates_json='[]'"
        f" WHERE project_id=? AND speaker_raw=? AND id IN ({marks})"
    )
    with db.transaction() as c:
        cur = c.execute(
            sql,
            (int(to_raw), MatchState.NEW.value, project_id, int(from_raw), *uids),
        )
        return cur.rowcount or 0


def search_terms(q: str) -> list[str]:
    """把用户输入拆成可检索词；保留中文短语，去掉纯标点。"""

    import re

    out: list[str] = []
    seen: set[str] = set()
    for raw in re.split(r"[\s,，。；;、:：!?！？()（）\[\]【】\"'“”]+", q.strip()):
        term = raw.strip()
        if not term or term in seen:
            continue
        seen.add(term)
        out.append(term)
    return out[:12]


def search_text(
    q: str,
    limit: int = 100,
    *,
    project_id: str | None = None,
    speaker_id: str | None = None,
) -> list[sqlite3.Row]:
    """跨工程句子检索（B1）。

    3 字及以上优先走 FTS5 trigram（中文无需分词、支持子串），短词或 FTS 不可用时
    回退 LIKE。多个词之间是 AND 关系，避免用户搜两个词时被任一泛词淹没。
    """

    from src.storage import db

    terms = search_terms(q)
    if not terms:
        return []
    filters = ""
    scope_params: list[Any] = []
    if project_id:
        filters += " AND u.project_id=?"
        scope_params.append(project_id)
    if speaker_id:
        filters += " AND u.speaker_id=?"
        scope_params.append(speaker_id)
    select = """SELECT u.project_id, p.name AS project_name, u.id, u.seq, u.text,
                       u.start_ms, u.end_ms, u.speaker_id, u.speaker_raw
                  FROM utterances u JOIN projects p ON p.id = u.project_id"""
    if all(len(t) >= 3 for t in terms):
        match = " AND ".join('"' + t.replace('"', '""') + '"' for t in terms)
        try:
            return db.query(
                select
                + " JOIN utterance_fts f ON f.rowid=u.rowid"
                + " WHERE utterance_fts MATCH ?" + filters
                + " ORDER BY p.created_at DESC, u.seq LIMIT ?",
                (match, *scope_params, int(limit)),
            )
        except Exception:
            # FTS 表缺失/损坏不能让跨工程检索整页失败，LIKE 仍可给出结果。
            pass
    where: list[str] = []
    like_params: list[Any] = []
    for term in terms:
        esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("u.text LIKE ? ESCAPE '\\'")
        like_params.append(f"%{esc}%")
    return db.query(
        select
        + " WHERE " + " AND ".join(where) + filters
        + " ORDER BY p.created_at DESC, u.seq LIMIT ?",
        (*like_params, *scope_params, int(limit)),
    )
