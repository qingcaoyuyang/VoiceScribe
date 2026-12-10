"""请求/响应模型与统一信封（《03》§6：ok 信封 / 错误信封）。

路由模块一律经 ok() 出参；错误由 VoiceScribeError → app 级 handler 转信封。
请求体用这里的 Pydantic 模型收参，避免裸 dict 在业务层里流动（mypy strict 友好）。
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from pydantic import BaseModel, Field

from src.state import AppState

# ---------------- 统一信封 ----------------

def ok(data: Any = None) -> dict[str, Any]:
    return {"ok": True, "data": data}


def vs(request: Request) -> AppState:
    """取进程级共享状态（lifespan 里挂到 app.state.vs）。"""

    state: AppState = request.app.state.vs
    return state


# ---------------- 请求体模型 ----------------

class ResolveBody(BaseModel):
    """POST /api/projects/{id}/speakers/{raw}/resolve

    action:
      confirm  → 确认候选（speaker_id 必填），组内批量应用 + 增量写回中心
      new      → 新建人员建档（name 必填），center = 组内加权中心
      unassign → 撤销认名（组回到 new，误判样本 revoked）
      no_need  → 整组标「无需识别」（T-202）：旁听者只说了一两句，不建档、
                 不算待确认 —— 用户不必为不认识的路人建声纹档，工程能正常定稿。
    confirm 的整组作用域会恢复本组旧的 no_need：用户明确把整组认给某人后，
    “无需识别”不应继续作为残留标签存在；只处理某个人的快速确认仍走
    only_speaker_id，不会顺带改写同编号下的其他人。
    apply_all=False 时只改 utterance_id 指定的单句（改派 → manual + corrected）。
    """

    action: str = Field(pattern="^(confirm|new|unassign|no_need)$")
    speaker_id: str | None = None
    utterance_id: str | None = None
    apply_all: bool = True
    # 「说话人 N」卡（混组里那批还没归属的句子）专用作用域：只动这一组里**未认名**的句子，
    # 已认名的句子一句不碰。没有它，在 unnamed 卡上建档/确认会把同组已认名的几百句一起
    # 改写 —— 那正是「撤销认名」想避免的事（A、B 被切到同一个编号时会踩到）。
    # 与 apply_all=False 的区别：那是「只改最长的那一句」，这是「只改这一批（可能几十句）」。
    only_unnamed: bool = False
    # 快速确认已有系统匹配时使用：只动当前编号下仍归属 old speaker_id 的那批句子。
    # 混组里可能同时存在 A、B 两拨人，不能用整组作用域把 B 一起改写。
    only_speaker_id: str | None = None
    name: str | None = None
    note: str = ""
    color: str | None = None
    # S10：建档时就可以带上属性与标签（工程页的整组建名弹窗）。改档案走 PATCH /api/speakers/{sid}。
    gender: str = ""
    birthday: str = ""
    hobbies: str = ""
    tags: list[str] | None = None
    consent: bool = False   # T-162：confirm / new 会入库样本，必须为 true（未同意 → 400）


class UttPatchBody(BaseModel):
    """PATCH /api/projects/{id}/utterances/{uid}：单句改派（manual + corrected=1）。"""

    speaker_id: str | None = None
    text: str | None = None
    # S2：改派到本录音内的另一个 speaker_raw 组（复核错分的一键修正，优化点6）
    speaker_raw: int | None = None


class ReplaceTextBody(BaseModel):
    """POST /api/projects/{id}/utterances/replace-text：批量替换逐字稿文本。

    场景：STT 把「颖总」整篇识别成「尹总」，用户一次性改回来。
    scope="all" → 全工程；scope={"speaker_raw": N} → 只替换该说话人组的句子。
    纯子串替换（str.replace，非正则），与用户直觉一致。
    ⚠️ 被改的句子词级时间戳清空（words_json="[]"）：旧词切分与新文本不再对应，
    该句卡拉OK降级为整句高亮（诚实降级，见 transcript.js buildRow 的空 words 回落）。
    """

    find: str
    replace: str
    scope: str = Field(default="all", pattern="^(all|speaker_raw:\\d+)$")


class UttBatchBody(BaseModel):
    """POST /api/projects/{id}/utterances/reassign：多选批量改派 / 确认 / 撤销认名。

    只作用 uids 里点名的句子（用户原话：批量只作用「当前选中项」）。
      assign   → speaker_id 必填，选中句改为该人（manual + corrected）
      confirm  → 保留机器给的 speaker_id，只是锁死为人工确认（manual + corrected）
      unassign → 清空 speaker_id，回到「说话人N」（new + corrected）
      no_need  → 标记「无需识别」（旁听者只说了一两句，不建档、不算待确认）
    """

    uids: list[str] = Field(min_length=1)
    action: str = Field(pattern="^(assign|confirm|unassign|no_need)$")
    speaker_id: str | None = None


class UttRangeBody(BaseModel):
    """POST /api/projects/{id}/utterances/reassign-range：按「行编码区间」批量改派。

    用户原话：「每一行的讲话需要有一个编码，然后我可以指定从编码多少到多少，把这些
    都调成同一个人」—— 取代按住 Shift 逐行连选那种「勾的过程很痛苦」的操作。

    ⚠️ 编码口径：界面显示 1-based（第 1 句、第 2 句……，就是逐字稿左侧那个 #N），
    而库里 utterances.seq 是 0-based，二者差 1。**接口与界面统一 1-based**，
    换算只发生在 repo 层一处（uids_in_seq_range），避免调用方各写各的错位。

    区间是**闭区间** [from_seq, to_seq]，与用户读「第 12 到第 40 句」的直觉一致。
    action 语义与多选批量改派完全一致（assign / confirm / unassign / no_need）。
    """

    from_seq: int = Field(ge=1)
    to_seq: int = Field(ge=1)
    action: str = Field(pattern="^(assign|confirm|unassign|no_need)$")
    speaker_id: str | None = None


class MergeProjectsBody(BaseModel):
    """POST /api/projects/merge：把多个工程按给定顺序拼成一个新工程（T-212）。

    project_ids 的顺序就是合并顺序（音频首尾相接、逐字稿依序平移），
    第一个工程的名字成为新工程的名字。上下限与 src/merge.py 校验一致，
    这里先用 Pydantic 挡一道，让明显错误的请求不进业务层。
    """

    project_ids: list[str] = Field(min_length=2, max_length=20)


class RestoreItem(BaseModel):
    """一条「回到旧值」的还原指令（T-103 撤销/重做的数据单元）。

    只写**出现在请求体里**的字段（Pydantic v2 的 model_fields_set），
    所以 speaker_id=null 表示「清空归属」，字段缺省表示「别动这一列」。
    """

    uid: str
    text: str | None = None
    speaker_id: str | None = None
    match_state: str | None = None
    corrected: bool | None = None
    speaker_raw: int | None = None


class UttRestoreBody(BaseModel):
    """POST /api/projects/{id}/utterances/restore —— 撤销/重做的唯一写库入口。

    设计理由（《05》§2.2 T-103）：撤销 = 用旧值发起一次新的写库操作，不做前端快照回滚。
    与其为「批量替换 / 整组重认 / 单句改派 / 合并拆分」各写一套逆运算（四种近似、
    四种边界），不如给一个通用的「按 uid 还原若干列」原语 —— 四种操作的撤销都是它。
    """

    items: list[RestoreItem] = Field(min_length=1, max_length=3000)


class MergeHintResolveBody(BaseModel):
    action: str = Field(pattern="^(merge|dismiss)$")


class ChapterPatchBody(BaseModel):
    """章节标题、概述与明细事项的人工修订。空字段表示不改。"""

    title: str | None = None
    summary: str | None = None
    points: list[str] | None = Field(default=None, max_length=8)


class ChapterGenerateBody(BaseModel):
    """付费确认后才整理章节；provider_id 不传则使用默认大模型。"""

    provider_id: str | None = None
    confirm: bool = False


class KnowledgeAskBody(BaseModel):
    """带证据引用的会议问答。

    `confirm=true` 是付费闸门：一次请求会调用一次用户配置的 LLM。没有证据时
    服务端不会调用模型，仍返回可解释的拒答。
    """

    question: str = Field(min_length=2, max_length=500)
    project_ids: list[str] = Field(default_factory=list, max_length=20)
    provider_id: str | None = None
    confirm: bool = False


class EntityRebuildBody(BaseModel):
    """重建实体索引；project_id 为空时重建所有未归档工程。"""

    project_id: str | None = None


class KnowledgeIndexSyncBody(BaseModel):
    """地图检索的云端索引范围。

    首次同步必须显式 confirm；scope=project 时使用 project_ids，recent/all 由服务端
    从稳定会议中选择。不会在用户没有确认时静默上传任何逐字稿。
    """

    scope: str = Field(default="project", pattern="^(project|recent|all)$")
    project_ids: list[str] = Field(default_factory=list, max_length=200)
    recent: int = Field(default=20, ge=1, le=200)
    force: bool = False
    confirm: bool = False


class KnowledgeConfigBody(BaseModel):
    """Viking 连接配置。

    `api_key` / `ak` / `sk` 留空表示保留已保存的密文。首次保存可以提供
    库级 API Key + 真实库名，也可以只提供 AK/SK 先加载知识库列表。
    `clear_management_credentials=true` 会明确移除 AK/SK，不影响库级 API Key。
    """

    api_key: str | None = Field(default=None, max_length=2048)
    ak: str | None = Field(default=None, max_length=1024)
    sk: str | None = Field(default=None, max_length=2048)
    clear_management_credentials: bool = False
    collection_name: str = Field(default="", max_length=128)
    project: str = Field(default="", max_length=128)
    region: str = Field(default="", max_length=64)
    endpoint: str = Field(default="", max_length=255)
    semantic_enabled: bool = True
    rerank_enabled: bool = True


class SamplePatchBody(BaseModel):
    """多样本治理：撤销或恢复一条样本参与中心重算。"""

    revoked: bool


class SampleHygieneActionBody(BaseModel):
    """POST /api/speakers/{sid}/samples/hygiene —— 批量处理体检出的可疑样本。

    四种动作，用户勾选后一次提交：
      revoke   → 剔除（不参与中心重算，样本保留可恢复）
      reassign → 改判归属：这段声音其实是另一个人的，迁到 to_speaker_id 的档案下
      keep     → 确认「这就是本人」：写 confirmed_at，样本不动（清单里从此少一条）
      unconfirm → 撤销确认：confirmed_at 清空，这条重新回到待确认

    ⚠️ reassign 是**跨档案迁移**，源档案与目标档案的中心都会重算。
    consent 必须为 true（声音在档案间迁移，同意留痕要跟着走）。
    """

    sample_ids: list[str] = Field(min_length=1, max_length=500)
    action: str = Field(pattern="^(revoke|reassign|keep|unconfirm)$")
    to_speaker_id: str | None = None
    consent: bool = False


class SpeakerMergeBody(BaseModel):
    """POST /api/speakers/merge：source 并入 target，source 归档。"""

    source_id: str
    target_id: str


class GroupMergeBody(BaseModel):
    """POST /api/speakers/groups/{pid}/merge：同一录音内两个说话人组并成一组。"""

    a: int
    b: int


class GroupSplitBody(BaseModel):
    """POST /api/speakers/groups/{pid}/{raw}/split：把某组的部分句子拆成新编号。"""

    uids: list[str] | None = None
    relabel: bool = True


class RematchBody(BaseModel):
    """POST /api/projects/{pid}/rematch：按当前声纹库重新认名。

    scope="pending" 保留旧行为：只补认还没归属的句子，不碰已认名 / 无需识别。
    scope="all" 是“声纹结果被搞乱后恢复”的入口：先清空本轮要重算的机器结果，
    再按当前声纹库重新匹配。默认保留人工确认；只有显式 include_no_need=true
    才会把用户标过的“无需识别”也重新交给机器判断。
    """

    scope: str = Field(default="pending", pattern="^(pending|all)$")
    preserve_manual: bool = True
    include_no_need: bool = False


class ContaminationRepairBody(BaseModel):
    """把某组里明显更像另一位已建档人员的句子拆出并改判。

    这是用户确认后的治理动作，不是机器自动拆组：uids 由前端从只读检测结果带入，
    consent 必须为 true（改判会把这段声音作为确认样本写入本地声纹库）。
    """

    speaker_id: str
    uids: list[str] = Field(min_length=1)
    consent: bool = False


class UttEnrollBody(BaseModel):
    """POST /api/projects/{id}/utterances/{uid}/enroll —— 拿**这一句**建声纹（S9）。

    为什么单句要单开一条路：整组认名时短句会被有意留空 speaker_id（stage_match 的
    short_follow 策略），于是「说话人2」这类组在界面上既没进右侧清单、也没有任何入口
    能建库。用户听那一句听得明明白白，却无路可走 —— 这里就地补上。

    action:
      new     → 用这一句建新人员（name 必填），center 就是这一句的向量（样本数 1）
      confirm → 把这一句作为样本补进既有人员（speaker_id 必填）并小幅更新中心
    consent 必须为 true（T-162：写进本地声纹库前先确认已获得本人同意）。
    """

    action: str = Field(pattern="^(new|confirm)$")
    name: str | None = None
    speaker_id: str | None = None
    note: str = ""
    color: str | None = None
    # S10：单句建档也能带属性/标签 —— 用户在逐字稿里就地听到「这是新来的李工」，
    # 不该被迫先建档、再去声纹库页补性别。
    gender: str = ""
    birthday: str = ""
    hobbies: str = ""
    tags: list[str] | None = None
    consent: bool = False


class SpeakerPatchBody(BaseModel):
    """PATCH /api/speakers/{sid}：改档案。**字段缺省 = 不动这一列**（与 RestoreItem 同口径）。

    S10 新增性别/生日/爱好：这三项会作为「背景已知信息」注入画像提示词，
    让年龄阶段（由生日推算）与兴趣领域参与判断 —— 但提示词里写明它们是**自述事实**，
    不是人格证据（否则就违反了 X2：不得依据文本之外的信息下人格结论）。

    gender 必填只在**界面表单**与「建档时显式传了空值」这一种情形下把关（见 routes_speakers），
    不在 schema/DB 层强制：库里的 25 条历史档案建库时还没有这个字段，
    在数据层强加 NOT NULL 会让老库连启动都过不去。
    """

    name: str | None = None
    note: str | None = None
    color: str | None = None
    role: str | None = None      # T-130 角色（主持人/参会人…）
    org: str | None = None       # T-130 单位/职务
    gender: str | None = None     # S10：male | female | other（"" = 未填）
    birthday: str | None = None   # S10：YYYY-MM-DD 或 MM-DD
    hobbies: str | None = None    # S10：自由文本
    tags: list[str] | None = None  # S10：整组覆盖的标签 id 集合


class TagBody(BaseModel):
    """POST /api/tags 与 PATCH /api/tags/{tid}：标签名（必填，建/改都要）+ 可选颜色。"""

    name: str
    color: str = ""


class ProjectTagBody(BaseModel):
    """工程标签（S11 T-232）：与 TagBody 同形，但走 /api/project-tags 这一套端点。

    刻意不复用 TagBody：两套标签各自独立（人 vs 事），共用一个模型会让
    「这个 name 到底写进哪张表」变成隐式约定，改一端容易漏另一端。
    """

    # name 可选（T-233）：PATCH 只改颜色时不该被「name 缺失」拦下 ——
    # 改色是独立操作（标签管理弹窗里点色块），用户没道理顺带把名字重传一遍。
    # POST 仍要求有名字，由路由层把关（见 create_project_tag）。
    name: str | None = None
    color: str = ""


class ProviderBody(BaseModel):
    """POST/PUT /api/llm/providers：字段全可选，按 model_fields_set 判断「是否传了」。

    api_key 语义：不传 = 不动；传空串 = 清除；传明文 = 加密落库（永不回显明文）。

    S9：界面上只让用户填 5 项（name / protocol / base_url / model / api_key），
    其余参数**都还有**（PUT 旧配置、脚本化调用仍然可用），但不再出现在表单里 ——
    不传就走 repo_llm 的默认值（max_tokens=32768 / timeout=180 / reasoning_effort=high）。
    """

    name: str | None = None
    protocol: str | None = Field(default=None, pattern="^(openai_compatible|ollama)$")
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    temperature: float | None = None
    timeout_sec: int | None = None
    max_tokens: int | None = None
    reasoning_effort: str | None = Field(default=None, pattern="^(low|high|max|none|off|disabled)$")
    extra_headers: str | None = None
    price_in: float | None = None
    price_out: float | None = None
    enabled: bool | None = None
    is_default: bool | None = None


class ProviderTestBody(BaseModel):
    """ping = 验网络与鉴权；json = 验结构化输出能力（纪要真正依赖的能力）。"""

    mode: str = Field(default="ping", pattern="^(ping|json)$")


class NoteBody(BaseModel):
    provider_id: str | None = None      # 不传 → 用默认 Provider
    template: str = Field(default="minutes", pattern="^(minutes|summary)$")


class TranslationBody(BaseModel):
    """A2：开启/重试双语逐字稿。confirm 是付费前的显式二次确认。"""

    lang: str = Field(default="en", pattern="^[a-z]{2}(-[A-Za-z]{2,4})?$")
    provider_id: str | None = None
    confirm: bool = False
    regenerate: bool = False


class EmptyProjectBody(BaseModel):
    """POST /api/projects/empty（S8a R8-1）：只要一个名字，不传则用「未命名录音」。"""

    name: str = ""


class GlossaryBody(BaseModel):
    """PUT /api/glossary（v0.16.0）：全局术语表整组覆盖，提交的是最终集合。"""

    terms: list[str] = Field(default_factory=list)


class NotePatchBody(BaseModel):
    """编辑纪要：只收结构化 content，markdown 由后端统一渲染（避免两份真相）。"""

    content: dict[str, Any] | None = None
    markdown: str | None = None
    markdown_brief: str | None = None     # T-202：简洁纪要正文（逐字稿式自由文本，直接存）


class ProfileBody(BaseModel):
    """POST /api/speakers/{sid}/profile：不传 provider_id 就用默认 Provider。"""

    provider_id: str | None = None


class ProfilePatchBody(BaseModel):
    """用户对画像的主观纠正（S7-new R7-10）：目前只开放 MBTI 四轴与性格概述。

    刻意收窄可改范围 —— 画像若能被随便改成「自述」，就不再是 AI 分析结果了。"""

    mbti: dict[str, Any] | None = None
    summary: str | None = None
    reset: bool = False          # 恢复 AI 原值：清空全部 overrides（重跑不动 AI 产出）


class ProfileSyncBody(BaseModel):
    """POST /api/profiles/sync：批量补跑画像（S7-new2 T-195）。

    scope 决定补哪些人：
      needs_work → 未生成 + 待更新 + 上次失败（默认，也是「先把历史跑一遍」的意思）
      missing    → 只补从来没生成过的
      stale      → 只补有新语料、该重算的
      all        → 连「已是最新」的一起重算（慎用，按 token 计费）
    语料不足的人一律不进队列、不花钱，只在返回的 skipped 里说明原因。
    """

    scope: str = Field(default="needs_work", pattern="^(needs_work|missing|stale|all)$")
    provider_id: str | None = None
    dry_run: bool = False


class PendingCancelBody(BaseModel):
    """POST /api/tasks/pending/cancel：取消一个或多个待生成候选。

    取消只隐藏当前候选指纹，不删除纪要/画像或调用记录；有新语料、新工程或状态变化时，
    候选会自动重新出现。``all=true`` 忽略 keys，取消当前列表里的全部候选。
    """

    keys: list[str] = Field(default_factory=list, max_length=500)
    all: bool = False


class SettingsPutBody(BaseModel):
    """PUT /api/settings：只接受 TUNABLE_KEYS 白名单里的键（H5：阈值集中管理）。"""

    values: dict[str, Any] = Field(default_factory=dict)
