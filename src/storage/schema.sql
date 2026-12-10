-- VoiceScribe 全部 DDL（唯一真相源，《03》§2.1）
-- 幂等：全部 IF NOT EXISTS；重复启动不报错（TC-028 校验 PRAGMA 生效）

PRAGMA journal_mode = WAL;        -- 单进程也开 WAL，读写不互相阻塞
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

-- 工程（F11：一段音频 = 一个工程）
CREATE TABLE IF NOT EXISTS projects (
  id             TEXT PRIMARY KEY,          -- uuid4
  name           TEXT NOT NULL,             -- 默认取文件名
  source_path    TEXT NOT NULL,             -- projects/<id>/source.<ext>
  source_kind    TEXT NOT NULL,             -- audio | video
  source_ext     TEXT NOT NULL,             -- mp3/mp4/wav/m4a...
  duration_ms    INTEGER,
  size_bytes     INTEGER,
  sample_rate    INTEGER,
  channels       INTEGER,
  language_hint  TEXT DEFAULT '',           -- 空 = 自动中英（R6）
  ssd_version    TEXT DEFAULT '300',
  hotwords_json  TEXT DEFAULT '[]',         -- 本项目术语表（C9 优先级①）
  scene          TEXT NOT NULL DEFAULT '',  -- M-01 会议/培训/日常（S2 阈值预设）
  status         TEXT NOT NULL DEFAULT 'created',
  last_stage     INTEGER DEFAULT 0,         -- 断点续跑用（1..8）
  error          TEXT,
  tos_cleaned    INTEGER DEFAULT 0,         -- R8：云端副本是否已删
  cost_yuan      REAL DEFAULT 0,            -- 0.8 元/小时 × 音频时长
  translation_enabled INTEGER NOT NULL DEFAULT 0, -- A2：本工程是否开启双语逐字稿
  translation_lang    TEXT NOT NULL DEFAULT 'en', -- A2：目标语言
  owner_id       TEXT DEFAULT 'local',      -- N1 商业化预留
  created_at     INTEGER NOT NULL,
  updated_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_status  ON projects(status);
CREATE INDEX IF NOT EXISTS idx_projects_created ON projects(created_at DESC);

-- 处理任务（一个工程可多次重跑）
CREATE TABLE IF NOT EXISTS tasks (
  id             TEXT PRIMARY KEY,
  project_id     TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  stage          INTEGER NOT NULL,          -- 当前/失败所在阶段 1..8
  kind           TEXT NOT NULL DEFAULT 'pipeline', -- M-05 pipeline|notes|recheck
  ref_id         TEXT,                      -- notes → notes.id
  progress       REAL NOT NULL DEFAULT 0,   -- 0..1（映射架构 §4.1 区间）
  stage_label    TEXT,
  asr_task_id    TEXT,                      -- ⚠️ = X-Api-Request-Id，必须落库
  tos_key        TEXT,                      -- 中转对象键（Cleanup 用）
  status         TEXT NOT NULL DEFAULT 'running',
  error_code     TEXT,
  error          TEXT,
  poll_count     INTEGER DEFAULT 0,
  started_at     INTEGER NOT NULL,
  finished_at    INTEGER,
  duration_ms    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id, started_at DESC);
-- 全局后台任务坞：跨工程按状态取运行中/刚结束的任务，避免每页各猜一套。
CREATE INDEX IF NOT EXISTS idx_tasks_status_started ON tasks(status, started_at DESC);

-- 声纹库：人员（F6 全局共用）—— 需先于 utterances 建，因其被外键引用
CREATE TABLE IF NOT EXISTS speakers (
  id               TEXT PRIMARY KEY,
  name             TEXT NOT NULL,
  note             TEXT DEFAULT '',          -- 部门/角色
  role             TEXT NOT NULL DEFAULT '', -- M-04 角色（主持人/参会人…）
  org              TEXT NOT NULL DEFAULT '', -- M-04 单位/职务
  color            TEXT NOT NULL,            -- #RRGGBB，跨工程一致
  enc_version      INTEGER NOT NULL DEFAULT 0, -- M-08 0=明文历史 1=AES-GCM
  center_embedding BLOB NOT NULL,            -- ⚠️ 时长加权中心，比对唯一依据（M2/H4）
  center_version   INTEGER NOT NULL DEFAULT 1,
  total_dur_ms     INTEGER NOT NULL DEFAULT 0,
  sample_count     INTEGER NOT NULL DEFAULT 0,
  model_version    TEXT NOT NULL,            -- DR3：不一致则提示重算
  first_seen_project TEXT,
  last_seen_project  TEXT,
  owner_id         TEXT DEFAULT 'local',
  archived         INTEGER NOT NULL DEFAULT 0,  -- 软删除，保留历史关联
  -- S10（声纹属性）：据以做更完整的人物画像。性别必填（建/改档案时由业务层把关），
  -- 生日与爱好选填。**都存空串而不是 NULL** —— 老库 ADD COLUMN 带默认值后不用回填，
  -- 读取端也不必到处判 None（与 note/role/org 同一口径）。
  gender           TEXT NOT NULL DEFAULT '',   -- male | female | other | 空（历史档案未填）
  birthday         TEXT NOT NULL DEFAULT '',   -- YYYY-MM-DD（只到「哪天生日」，不存年份也允许）
  hobbies          TEXT NOT NULL DEFAULT '',   -- 自由文本：爱好 / 兴趣 / 关注点
  created_at       INTEGER NOT NULL,
  updated_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_speakers_active ON speakers(archived, updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_speakers_name_active
  ON speakers(name) WHERE archived = 0;      -- 同名活跃档案唯一，防重复建档（TC-056）

-- 逐字稿分句
CREATE TABLE IF NOT EXISTS utterances (
  id             TEXT PRIMARY KEY,
  project_id     TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  seq            INTEGER NOT NULL,           -- 时间顺序号（0-based）
  start_ms       INTEGER NOT NULL,
  end_ms         INTEGER NOT NULL,
  text           TEXT NOT NULL,
  words_json     TEXT NOT NULL DEFAULT '[]', -- [{w,s,e}]（不含 confidence，恒 0 已弃用 H3）
  speaker_raw    INTEGER NOT NULL,           -- ⚠️ 云端字符串已转 int（H1）
  speaker_id     TEXT REFERENCES speakers(id),
  match_state    TEXT NOT NULL DEFAULT 'new',
  confidence     REAL,                       -- softmax 前的原始余弦
  candidates_json TEXT DEFAULT '[]',         -- [{speaker_id,name,score,pct}] Top-K
  seg_path       TEXT,                       -- 切片相对路径（<1.5s 者为空）
  seg_dur_ms     INTEGER,
  quality        REAL,                       -- ∈ (0,1]，RMS/SNR 评分
  enrollable     INTEGER NOT NULL DEFAULT 0, -- seg_dur_ms >= min_seg_sec*1000
  corrected      INTEGER NOT NULL DEFAULT 0,
  recheck_flag   TEXT,                       -- M-02 疑似错分标记（可空）
  recheck_delta  REAL,                       -- M-02 best-own 的 Δ
  embedding_blob BLOB                        -- 192 × float32 = 768 字节
);
CREATE INDEX IF NOT EXISTS idx_utt_project_seq ON utterances(project_id, seq);
CREATE INDEX IF NOT EXISTS idx_utt_project_spk ON utterances(project_id, speaker_raw);
CREATE INDEX IF NOT EXISTS idx_utt_speaker     ON utterances(speaker_id);
CREATE INDEX IF NOT EXISTS idx_utt_state       ON utterances(project_id, match_state);

-- B1：跨工程全文检索。trigram 对中文无需分词即可子串命中；触发器保证逐字稿
-- 增删改与索引同步，查询端对 1–2 字短词仍回退 LIKE。
CREATE VIRTUAL TABLE IF NOT EXISTS utterance_fts USING fts5(
  text,
  content='utterances',
  content_rowid='rowid',
  tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS utterances_fts_ai AFTER INSERT ON utterances BEGIN
  INSERT INTO utterance_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS utterances_fts_ad AFTER DELETE ON utterances BEGIN
  INSERT INTO utterance_fts(utterance_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
END;
CREATE TRIGGER IF NOT EXISTS utterances_fts_au AFTER UPDATE OF text ON utterances BEGIN
  INSERT INTO utterance_fts(utterance_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
  INSERT INTO utterance_fts(rowid, text) VALUES (new.rowid, new.text);
END;

-- A2：译文是独立派生层，原文、时间轴与词级高亮仍是唯一事实源。
-- source_hash 判断译文是否对应当前原文；missing/pending/running/failed/stale
-- 一律由展示层与导出层回退原文，绝不隐藏句子。
CREATE TABLE IF NOT EXISTS utterance_translations (
  utterance_id TEXT NOT NULL REFERENCES utterances(id) ON DELETE CASCADE,
  project_id   TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  lang         TEXT NOT NULL,
  text         TEXT NOT NULL DEFAULT '',
  source_hash  TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'pending',
  provider_id  TEXT,
  model        TEXT,
  error        TEXT NOT NULL DEFAULT '',
  updated_at   INTEGER NOT NULL,
  PRIMARY KEY (utterance_id, lang)
);
CREATE INDEX IF NOT EXISTS idx_translations_project
  ON utterance_translations(project_id, lang, status);

-- B2：章节是逐字稿之上的可重建派生层。起止时间与句子 id 都保留，点击章节可
-- 直接定位播放；标题、概述和明细由整篇语义整理生成，也允许用户人工修订。
CREATE TABLE IF NOT EXISTS project_chapters (
  id                 TEXT PRIMARY KEY,
  project_id         TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  idx                INTEGER NOT NULL,
  title              TEXT NOT NULL,
  summary            TEXT NOT NULL DEFAULT '',
  points_json        TEXT NOT NULL DEFAULT '[]',
  start_seq          INTEGER NOT NULL,
  end_seq            INTEGER NOT NULL,
  start_ms           INTEGER NOT NULL,
  end_ms             INTEGER NOT NULL,
  start_utterance_id TEXT,
  method             TEXT NOT NULL DEFAULT 'local',
  created_at         INTEGER NOT NULL,
  updated_at         INTEGER NOT NULL,
  UNIQUE(project_id, idx)
);
CREATE INDEX IF NOT EXISTS idx_chapters_project
  ON project_chapters(project_id, idx);

-- 声纹库：样本（审计与重算用途，不参与实时比对 H4）
CREATE TABLE IF NOT EXISTS speaker_samples (
  id             TEXT PRIMARY KEY,
  speaker_id     TEXT NOT NULL REFERENCES speakers(id) ON DELETE CASCADE,
  project_id     TEXT REFERENCES projects(id) ON DELETE CASCADE,
  utterance_id   TEXT REFERENCES utterances(id) ON DELETE CASCADE,
  embedding      BLOB NOT NULL,
  duration_ms    INTEGER NOT NULL,           -- 加权中心的权重
  quality        REAL,
  snr            REAL,
  source         TEXT NOT NULL,              -- auto_enroll|user_confirmed|user_created
  scene          TEXT,                       -- M-03 样本来源场景，供分层重算
  revoked        INTEGER NOT NULL DEFAULT 0, -- 被纠正的误判样本，不参与重算
  confirmed_at   INTEGER,                    -- 清洗时人工确认「这就是本人」的时间；NULL = 待确认
  created_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_samples_speaker ON speaker_samples(speaker_id, revoked);
CREATE INDEX IF NOT EXISTS idx_samples_project ON speaker_samples(project_id);
CREATE INDEX IF NOT EXISTS idx_samples_utterance ON speaker_samples(utterance_id);

-- 过度分离提示（R9 / M3）
CREATE TABLE IF NOT EXISTS merge_hints (
  id             TEXT PRIMARY KEY,
  project_id     TEXT NOT NULL,
  speaker_raw_a  INTEGER NOT NULL,
  speaker_raw_b  INTEGER NOT NULL,
  cos            REAL NOT NULL,              -- > merge_hint_cos 才入库
  resolved       INTEGER NOT NULL DEFAULT 0,
  created_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hints_project ON merge_hints(project_id, resolved);

-- 配置（settings 表覆盖 .env，便于设置页在线调阈值）
CREATE TABLE IF NOT EXISTS settings (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);

-- 成本与调用审计（控预算，《02》§5.3 三条硬规则的可观测性）
CREATE TABLE IF NOT EXISTS asr_calls (
  id             TEXT PRIMARY KEY,
  project_id     TEXT,
  asr_task_id    TEXT NOT NULL,
  audio_dur_ms   INTEGER NOT NULL,
  cost_yuan      REAL NOT NULL,              -- dur_h × 0.8
  status_code    TEXT,                       -- X-Api-Status-Code
  reused_archive INTEGER NOT NULL DEFAULT 0, -- 1 = 复用归档未付费
  created_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calls_project ON asr_calls(project_id, created_at DESC);

-- ===================== schema v2 新增（S1–S6，逐条见《05》§8）=====================

-- M-09 迁移元数据：已应用的迁移 id
CREATE TABLE IF NOT EXISTS migrations (
  id         TEXT PRIMARY KEY,
  applied_at INTEGER NOT NULL
);

-- M-06 大模型 Provider（用户自备，可配多个，一个默认）
CREATE TABLE IF NOT EXISTS llm_providers (
  id            TEXT PRIMARY KEY,
  name          TEXT NOT NULL,
  protocol      TEXT NOT NULL,                -- openai_compatible | ollama
  base_url      TEXT NOT NULL,
  model         TEXT NOT NULL,
  api_key_enc   BLOB,                         -- AES-GCM 密文（H11），Ollama 可空
  temperature   REAL NOT NULL DEFAULT 0.3,
  timeout_sec   INTEGER NOT NULL DEFAULT 120,
  max_tokens    INTEGER NOT NULL DEFAULT 32768,   -- 思考型模型会先花思考 token，给足预算
  reasoning_effort TEXT NOT NULL DEFAULT 'high', -- low | high | max | none（S9 默认「高」）
  extra_headers TEXT DEFAULT '{}',
  price_in      REAL NOT NULL DEFAULT 0,      -- 元/百万 token
  price_out     REAL NOT NULL DEFAULT 0,
  enabled       INTEGER NOT NULL DEFAULT 1,
  is_default    INTEGER NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);

-- M-06 H12：每一次大模型调用都必须落这里，不允许绕过
CREATE TABLE IF NOT EXISTS llm_calls (
  id                TEXT PRIMARY KEY,
  project_id        TEXT,
  provider_id       TEXT NOT NULL,
  provider_name     TEXT NOT NULL,            -- 冗余：Provider 删了记录仍可读
  model             TEXT NOT NULL,
  purpose           TEXT NOT NULL,            -- connectivity_test | notes_minutes | ...
  request_json      TEXT NOT NULL,
  response_text     TEXT,
  prompt_tokens     INTEGER,
  completion_tokens INTEGER,
  total_tokens      INTEGER,
  latency_ms        INTEGER,
  cost_yuan         REAL,
  status            TEXT NOT NULL,            -- ok | error | timeout
  error             TEXT,
  created_at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_project ON llm_calls(project_id, created_at DESC);

-- M-06 纪要（一次生成一条，可多版本）
CREATE TABLE IF NOT EXISTS notes (
  id           TEXT PRIMARY KEY,
  project_id   TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  provider_id  TEXT,
  provider_name TEXT,
  model        TEXT,
  template     TEXT NOT NULL DEFAULT 'minutes',
  content_json TEXT NOT NULL,
  markdown     TEXT,
  markdown_brief TEXT,                            -- T-202 简洁纪要正文（同一版本的第二份产物）
  brief_error  TEXT NOT NULL DEFAULT '',          -- 简洁版失败时的原因（详细版仍然可用）
  llm_call_id  TEXT,
  version      INTEGER NOT NULL DEFAULT 1,        -- 同一工程第几版（S9）
  call_ids_json TEXT NOT NULL DEFAULT '[]',       -- 本次生成的全部调用 id（审计日志）
  status       TEXT NOT NULL DEFAULT 'ok',
  created_at   INTEGER NOT NULL,
  updated_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_project ON notes(project_id, created_at DESC);

-- M-07 知情同意（S6）：建档 / 录样本前必须勾选
CREATE TABLE IF NOT EXISTS consents (
  id          TEXT PRIMARY KEY,
  speaker_id  TEXT,
  kind        TEXT NOT NULL,                  -- enroll | sample
  method      TEXT NOT NULL DEFAULT 'ui',     -- ui | api
  note        TEXT DEFAULT '',
  created_at  INTEGER NOT NULL
);

-- M-07 审计日志（S6）：创建/确认/改派/合并/拆分/删除/导出
CREATE TABLE IF NOT EXISTS audit_log (
  id         TEXT PRIMARY KEY,
  action     TEXT NOT NULL,
  target     TEXT,
  project_id TEXT,
  detail     TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at DESC);

-- S7-new 人物画像（T-182）：声纹档案之上的人格 / 风格 / 价值观 / 金句沉淀。
-- 硬边界（VoiceBase《需求文档》X2）：**只依据文本发言内容推断**，不基于声学信号（音高/
-- 语速以外的副语言特征）下人格结论；MBTI 只给百分比区间 + 置信度，样本不足就标「数据不足」。
-- 一人一行（upsert）：语料重算是「刷新当前画像」，用户的纠正留在 overrides_json，重跑不覆盖。
-- 金句（quotes）刻意做**累积**：每次重算都把新抽到的并进 content_json，旧金句不丢。
CREATE TABLE IF NOT EXISTS speaker_profiles (
  speaker_id     TEXT PRIMARY KEY REFERENCES speakers(id) ON DELETE CASCADE,
  content_json   TEXT NOT NULL DEFAULT '{}',   -- 本地统计 + LLM 归纳的完整画像
  overrides_json TEXT NOT NULL DEFAULT '{}',   -- 用户纠正（MBTI 等），重跑不覆盖
  evidence_json  TEXT NOT NULL DEFAULT '{}',   -- 生成元信息 / 语料覆盖 / 告警
  corpus_ms      INTEGER NOT NULL DEFAULT 0,   -- 参与推断的发言总时长（数据不足判定）
  llm_call_id    TEXT,                         -- 最后一次（收尾）调用
  call_ids_json  TEXT NOT NULL DEFAULT '[]',   -- 本次生成的全部调用 id（交互记录）
  history_json   TEXT NOT NULL DEFAULT '[]',   -- 版本轨迹：每版存维度分 + 语料量（雷达图对比）
  generation     INTEGER NOT NULL DEFAULT 0,   -- 第几次生成（每次重算 +1）
  cost_yuan      REAL NOT NULL DEFAULT 0,
  status         TEXT NOT NULL DEFAULT 'pending', -- pending | running | ok | failed
  created_at     INTEGER NOT NULL,
  updated_at     INTEGER NOT NULL
);

-- S10 标签（T-223）：声纹库越攒越大之后，「在选人时找到某个人」变成主要成本。
-- 标签是**全局**的（不绑定工程）：部门、项目组、外部/内部、常联系……由用户自己定义。
-- 名称唯一走 name_key 归一（NFKC + 去空白 + 小写，与 repo_speakers.name_key 同一把尺子）：
-- 否则会出现「客户」「客户 」两张看着一样的标签在筛选条上并排，用户不知道该点哪个。
CREATE TABLE IF NOT EXISTS tags (
  id         TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  name_key   TEXT NOT NULL,
  color      TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tags_name_key ON tags(name_key);

-- 人员 ↔ 标签 多对多。两侧都 ON DELETE CASCADE：
--   删标签 → 关联自然消失（不该留下指不到标签的孤儿行）；
--   抹除人员 → 关联跟着走（speakers 物理删除时不会因为外键被挡下）。
CREATE TABLE IF NOT EXISTS speaker_tags (
  speaker_id TEXT NOT NULL REFERENCES speakers(id) ON DELETE CASCADE,
  tag_id     TEXT NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (speaker_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_speaker_tags_tag ON speaker_tags(tag_id);

-- 工程标签（S11 T-232）：工程越攒越多之后，「在列表里找到那个工程」成为主要成本。
-- 刻意**不复用声纹的 tags 表**：
--   1) 声纹标签是「人的分类」（部门/角色/内外），工程标签是「事的分类」（客户/季度/评审），
--      两类语义不同的词表混在一张表里，筛选条上会出现一堆与本域无关的标签；
--   2) 计数口径不同 —— 声纹标签数「未归档人数」，工程标签数「未删除工程数」，
--      同一列算不出两个口径。
-- 命名归一仍是同一把尺子（repo_speakers.name_key → src.util.text.common_key）。
CREATE TABLE IF NOT EXISTS project_tags (
  id         TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  name_key   TEXT NOT NULL,
  color      TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_project_tags_name_key ON project_tags(name_key);

CREATE TABLE IF NOT EXISTS project_tag_links (
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  tag_id     TEXT NOT NULL REFERENCES project_tags(id) ON DELETE CASCADE,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (project_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_project_tag_links_tag ON project_tag_links(tag_id);

-- 全局术语表（热词，v0.16.0）：**整个系统一套**，不再按工程各存一份。
-- 用户原话：「术语表应该是共用的，整个系统维护一套术语表，当用户在查看某一具体的工程时，
-- 可以来操作和管理这些术语」。同一批人名/专有名词（四定表、战略屋、颖总……）在每个工程里
-- 都是同一批，每开一个工程重填一遍纯属重复劳动；散在各工程里还会让「为什么这个工程认得出
-- 人名、那个认不出」变得无从解释。
-- 一行一个词，name_key 归一（NFKC + 去空白 + 小写，与标签/声纹同一把尺子）保证同名只存一次；
-- seq 是「下发顺序」—— 超预算截断时，谁先被喂给 ASR 由它决定（用户排在前面的更优先）。
-- 工程级 hotwords_json 列保留但**不再从界面写入**（老数据由迁移 M-22 合并进本表）。
CREATE TABLE IF NOT EXISTS glossary (
  id         TEXT PRIMARY KEY,
  term       TEXT NOT NULL,
  name_key   TEXT NOT NULL,
  seq        INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_glossary_name_key ON glossary(name_key);

-- B4：轻量实体与逐句证据关联。实体是全局词条，mention 表保留工程/句子定位；
-- 不引入图数据库，共现关系直接由同一句中的实体对实时聚合。
CREATE TABLE IF NOT EXISTS entities (
  id         TEXT PRIMARY KEY,
  kind       TEXT NOT NULL,
  name       TEXT NOT NULL,
  name_key   TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(kind, name_key)
);
CREATE INDEX IF NOT EXISTS idx_entities_name ON entities(name_key);

CREATE TABLE IF NOT EXISTS utterance_entities (
  utterance_id TEXT NOT NULL REFERENCES utterances(id) ON DELETE CASCADE,
  entity_id    TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  project_id   TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  start_ms     INTEGER NOT NULL,
  created_at   INTEGER NOT NULL,
  PRIMARY KEY(utterance_id, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_utt_entities_entity
  ON utterance_entities(entity_id, project_id);
CREATE INDEX IF NOT EXISTS idx_utt_entities_project
  ON utterance_entities(project_id, entity_id);

-- 知识库连接器（v0.18）：只保存 AES-GCM 密文与可公开的接入元数据。
-- 库级 API Key 只能访问绑定知识库；AK/SK 仅用于需要列库的管理场景。
-- 单例表（id=1），避免多套互相矛盾的连接配置。
CREATE TABLE IF NOT EXISTS knowledge_connector_config (
  id                 INTEGER PRIMARY KEY CHECK (id = 1),
  api_key_enc        BLOB,
  ak_enc             BLOB,
  sk_enc             BLOB,
  region             TEXT NOT NULL DEFAULT 'cn-beijing',
  endpoint           TEXT NOT NULL DEFAULT 'api-knowledgebase.mlp.cn-beijing.volces.com',
  collection_name    TEXT NOT NULL DEFAULT '',
  project            TEXT NOT NULL DEFAULT '',
  semantic_enabled   INTEGER NOT NULL DEFAULT 1,
  rerank_enabled     INTEGER NOT NULL DEFAULT 1,
  connection_status  TEXT NOT NULL DEFAULT 'not_configured',
  last_tested_at     INTEGER,
  last_error_code    TEXT NOT NULL DEFAULT '',
  created_at         INTEGER NOT NULL,
  updated_at         INTEGER NOT NULL
);

-- 会议知识云端索引（v0.21）：一会议一文档，成功切换活动版本后才删除旧版。
-- 这里只保存派生索引元数据与 TOS 临时对象键，不上传音频、不复制逐字稿正文。
CREATE TABLE IF NOT EXISTS knowledge_index_state (
  project_id      TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
  collection_name TEXT NOT NULL DEFAULT '',
  active_doc_id   TEXT NOT NULL DEFAULT '',
  generation      INTEGER NOT NULL DEFAULT 0,
  content_hash    TEXT NOT NULL DEFAULT '',
  status          TEXT NOT NULL DEFAULT 'not_indexed',
  progress        REAL NOT NULL DEFAULT 0,
  error           TEXT NOT NULL DEFAULT '',
  last_synced_at  INTEGER,
  updated_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_knowledge_index_state_status
  ON knowledge_index_state(status, updated_at DESC);

CREATE TABLE IF NOT EXISTS knowledge_index_docs (
  doc_id          TEXT PRIMARY KEY,
  project_id      TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  collection_name TEXT NOT NULL,
  generation      INTEGER NOT NULL,
  content_hash    TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'preparing',
  cloud_status    INTEGER,
  progress        REAL NOT NULL DEFAULT 0,
  tos_key         TEXT NOT NULL DEFAULT '',
  cleanup_status  TEXT NOT NULL DEFAULT '',
  error           TEXT NOT NULL DEFAULT '',
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL,
  UNIQUE(project_id, collection_name, generation)
);
CREATE INDEX IF NOT EXISTS idx_knowledge_index_docs_project
  ON knowledge_index_docs(project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_knowledge_index_docs_status
  ON knowledge_index_docs(status, updated_at DESC);

-- 待生成任务的显式取消（v0.23）：只记住用户取消时的候选指纹，不删纪要/画像原文，
-- 也不影响计费事实。候选语料或状态变化后指纹变化，任务会自动重新出现。
CREATE TABLE IF NOT EXISTS pending_generation_dismissals (
  candidate_key TEXT PRIMARY KEY,
  fingerprint   TEXT NOT NULL,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);
