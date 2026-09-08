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
  status         TEXT NOT NULL DEFAULT 'created',
  last_stage     INTEGER DEFAULT 0,         -- 断点续跑用（1..8）
  error          TEXT,
  tos_cleaned    INTEGER DEFAULT 0,         -- R8：云端副本是否已删
  cost_yuan      REAL DEFAULT 0,            -- 0.8 元/小时 × 音频时长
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

-- 声纹库：人员（F6 全局共用）—— 需先于 utterances 建，因其被外键引用
CREATE TABLE IF NOT EXISTS speakers (
  id               TEXT PRIMARY KEY,
  name             TEXT NOT NULL,
  note             TEXT DEFAULT '',          -- 部门/角色
  color            TEXT NOT NULL,            -- #RRGGBB，跨工程一致
  center_embedding BLOB NOT NULL,            -- ⚠️ 时长加权中心，比对唯一依据（M2/H4）
  center_version   INTEGER NOT NULL DEFAULT 1,
  total_dur_ms     INTEGER NOT NULL DEFAULT 0,
  sample_count     INTEGER NOT NULL DEFAULT 0,
  model_version    TEXT NOT NULL,            -- DR3：不一致则提示重算
  first_seen_project TEXT,
  last_seen_project  TEXT,
  owner_id         TEXT DEFAULT 'local',
  archived         INTEGER NOT NULL DEFAULT 0,  -- 软删除，保留历史关联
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
  embedding_blob BLOB                        -- 192 × float32 = 768 字节
);
CREATE INDEX IF NOT EXISTS idx_utt_project_seq ON utterances(project_id, seq);
CREATE INDEX IF NOT EXISTS idx_utt_project_spk ON utterances(project_id, speaker_raw);
CREATE INDEX IF NOT EXISTS idx_utt_speaker     ON utterances(speaker_id);
CREATE INDEX IF NOT EXISTS idx_utt_state       ON utterances(project_id, match_state);

-- 声纹库：样本（审计与重算用途，不参与实时比对 H4）
CREATE TABLE IF NOT EXISTS speaker_samples (
  id             TEXT PRIMARY KEY,
  speaker_id     TEXT NOT NULL REFERENCES speakers(id) ON DELETE CASCADE,
  project_id     TEXT,
  utterance_id   TEXT,
  embedding      BLOB NOT NULL,
  duration_ms    INTEGER NOT NULL,           -- 加权中心的权重
  quality        REAL,
  snr            REAL,
  source         TEXT NOT NULL,              -- auto_enroll|user_confirmed|user_created
  revoked        INTEGER NOT NULL DEFAULT 0, -- 被纠正的误判样本，不参与重算
  created_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_samples_speaker ON speaker_samples(speaker_id, revoked);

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
