# VoiceScribe A2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to
> implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 完成 A2 的键盘审校、双语逐字稿与 Markdown/Obsidian 导出，并在发版、重启、验收后停下等待 B 阶段确认。

**Architecture:** 继续使用 FastAPI 单进程、SQLite 单库和原生 ES Module。翻译结果存独立
`utterance_translations` 表，原文时间轴与词级高亮保持唯一事实源；翻译作为
`TaskKind.TRANSLATION` 异步作业执行，所有模型调用经过 `src.llm.client.chat()`。
Markdown 导出复用现有下载通道，其他逐字稿格式也遵循同一翻译展示策略。

**Tech Stack:** Python 3、FastAPI、SQLite、原生 ES Module JavaScript、pytest、ruff、mypy、node `--check`

**Status:** 已完成。A2 已实现并通过离线全量门禁，发版后按约定停在 A2，等待用户确认 B。

## Global Constraints

- 解释器一律 `.venv/bin/python`。
- 编辑使用 `apply_patch`；同一文件一个 patch 不放入两处 operation。
- Shell 变量插值一律写 `${VAR}`。
- 不读取、不打印 `.env` 或 `docs/00-凭据与云服务验证报告.md`。
- 查库只用 `sqlite3 -readonly`；不修改 `data/voicescribe.db.bak` 及其历史副本。
- 不引入 CDN、前端构建链、Redis、Celery 或向量库。
- 所有真实 LLM 调用必须走 `src.llm.client.chat()`，翻译的 purpose 固定为 `translation`。
- 测试全程离线，不调用云端或真实 LLM。
- 版本号只由 `./release.sh` 修改。
- A2 完成后必须发版、重启、报告并停下；不得进入 B。

---

### Task 1: 翻译数据层与 stale 语义

**Files:**
- Modify: `src/storage/schema.sql`
- Modify: `src/storage/db.py`
- Add: `src/storage/repo_translations.py`
- Modify: `src/storage/repo_projects.py`
- Modify: `src/storage/repo_utterances.py`
- Test: `tests/test_migrations.py`
- Test: `tests/test_a2_translation.py`

**Interfaces:**
- Produces: `projects.translation_enabled INTEGER NOT NULL DEFAULT 0`
- Produces: `projects.translation_lang TEXT NOT NULL DEFAULT 'en'`
- Produces: `utterance_translations(utterance_id, project_id, lang, text, source_hash, status, ...)`
- Produces: `repo_translations.mark_stale(uid, source_text)`、`upsert_result(...)`、`project_map(...)`
- Guarantees: 原文变化只把对应句译文标为 `stale`；缺译/失败/stale 永远可回退原文。

- [x] **Step 1: 写迁移与仓储失败测试**
- [x] **Step 2: 验证红灯**
- [x] **Step 3: 实现 schema、迁移和 repo 最小链路**
- [x] **Step 4: 验证绿灯**

### Task 2: 翻译作业与费用预检

**Files:**
- Modify: `src/constants.py`
- Modify: `src/pipeline/errors.py`
- Modify: `src/pipeline/orchestrator.py`
- Add: `src/translation/__init__.py`
- Add: `src/translation/runner.py`
- Add: `src/api/routes_translation.py`
- Modify: `src/api/app.py`
- Modify: `src/api/schemas.py`
- Test: `tests/test_a2_translation.py`

**Interfaces:**
- Produces: `TaskKind.TRANSLATION`、`STAGE_TRANSLATION = 104`
- Produces: `GET /api/projects/{pid}/translation/estimate?lang=en`
- Produces: `POST /api/projects/{pid}/translation`
- Guarantees: 预检只读；作业只补 missing/stale/failed；成功项重试不重复调用。

- [x] **Step 1: 写作业与 API 失败测试**
- [x] **Step 2: 验证红灯**
- [x] **Step 3: 实现最小翻译作业和预检接口**
- [x] **Step 4: 验证绿灯**

### Task 3: 逐字稿双语 API 与导出

**Files:**
- Modify: `src/api/routes_projects.py`
- Modify: `src/api/routes_transcript.py`
- Modify: `web/js/api.js`
- Test: `tests/test_a2_translation.py`

**Interfaces:**
- Produces: `/transcript` 返回 `project.translation` 与逐句 `translation`
- Produces: `/export/transcript.md`
- Guarantees: `bilingual` 导出原文 + 译文；`second_only` 导出译文，缺失回退原文；
  txt/pdf/docx/srt/vtt 同口径，不丢时间轴。

- [x] **Step 1: 写展示模式与导出失败测试**
- [x] **Step 2: 验证红灯**
- [x] **Step 3: 实现 API 与全部导出格式**
- [x] **Step 4: 验证绿灯**

### Task 4: 设置、双语界面与键盘审校

**Files:**
- Modify: `src/config.py`
- Modify: `web/js/settings.js`
- Modify: `web/project.html`
- Modify: `web/js/project.js`
- Modify: `web/js/transcript.js`
- Modify: `web/js/player.js`
- Modify: `web/css/style.css`
- Test: `tests/test_frontend_flow.py`

**Interfaces:**
- Produces: `translation_default_lang`（默认 `en`）
- Produces: `translation_display_mode`（`bilingual | second_only`，默认 `bilingual`）
- Produces: 工程页“开启双语”入口、语言选择、费用确认、禁用/重试
- Produces: `J/K` 上下句、`Space` 播放暂停、`U` 撤销、`E` 编辑当前句

- [x] **Step 1: 写设置、渲染与快捷键失败契约**
- [x] **Step 2: 验证红灯**
- [x] **Step 3: 实现设置控件与工程页双语交互**
- [x] **Step 4: 实现互不冲突的键盘审校**
- [x] **Step 5: 验证绿灯**

### Task 5: 文档、门禁、发版与重启

**Files:**
- Modify: `docs/10-VoiceScribe-全面审计与产品优化建议.md`
- Modify: `docs/09-AI接管手册.md`
- Modify: `CHANGELOG.md`（由发版脚本追加）

**Acceptance:**
- [x] `git diff --check`
- [x] `ruff / mypy / node --check / check_no_secrets`
- [x] `.venv/bin/python -m pytest -q`
- [x] `./release.sh "完成 A2：键盘审校、双语逐字稿与 Markdown 导出"`
- [x] `./stop.sh && VS_NO_OPEN=1 ./preview.sh`
- [x] `/api/health` 返回新版本
- [x] 报告后停下，等待用户确认 B
