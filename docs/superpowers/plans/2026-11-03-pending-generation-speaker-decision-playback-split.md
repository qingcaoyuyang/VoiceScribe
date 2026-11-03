# 待生成中心、统一认名、播放回定位与手工拆分 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让纪要/画像经用户确认后生成，统一说话人认名入口，支持播放回定位和手工拆组。

**Architecture:** 待生成候选由现有 `projects/notes/speaker_profiles` 实时推导，不新增状态表；前端任务坞负责汇总确认并逐项调用现有单条生成接口。说话人交互复用现有排行、建档与 resolve 接口，回定位复用虚拟列表 API，手工拆组复用现有 split 接口。

**Tech Stack:** FastAPI、SQLite、原生 ES Modules、现有 Python/Node 测试。

## Global Constraints

- 不新增依赖、常驻服务、前端构建步骤或任务队列。
- 待生成接口只读，不得写 `notes/speaker_profiles/tasks/llm_calls`。
- 所有付费生成必须由用户确认；无 Provider、语料不足、任务运行中不可生成。
- 拆分只改 `speaker_raw`，不改文本、时间轴或 `speaker_id` 事实。
- 改动完成后执行仓库门禁、`./release.sh minor`、`./stop.sh && ./preview.sh`。

### Task 1: 待生成候选 API

**Files:**
- Modify: `src/profile/sync.py`
- Modify: `src/api/routes_tasks.py`
- Modify: `web/js/api.js`
- Test: `tests/test_pending_generation.py`

**Interfaces:**
- Produces: `profile_sync.profile_candidates()` returning profile rows with all source project names.
- Produces: `GET /api/tasks/pending` returning `{items, summary, provider}`.

- [ ] Write tests for stable-project notes candidates, profile source projects, hidden running jobs, no-Provider ineligible items, and zero writes.
- [ ] Run the tests and confirm they fail.
- [ ] Implement candidate derivation using existing project, note, profile and estimate helpers.
- [ ] Expose `VS.pendingGeneration()` and rerun tests.

### Task 2: 任务坞待生成页签

**Files:**
- Modify: `web/js/taskdock.js`
- Modify: `web/js/progress.js`
- Modify: `web/css/style.css`
- Test: `tests/test_frontend_flow.py`

**Interfaces:**
- Consumes: `VS.pendingGeneration()`.
- Consumes: existing `VS.createNote()`, `VS.createProfile()`.

- [ ] Add frontend contract tests for the third tab, source-project labels, confirm-all summary and disabled reasons.
- [ ] Run the focused frontend tests and confirm they fail.
- [ ] Implement pending cards, single generate and confirm-all with per-item result reporting.
- [ ] Add compact responsive styles and rerun tests.

### Task 3: 停用自动扣费并更新设置语义

**Files:**
- Modify: `src/pipeline/orchestrator.py`
- Modify: `src/profile/sync.py`
- Modify: `web/js/settings.js`
- Test: `tests/test_pending_generation.py`

**Interfaces:**
- Consumes: existing `auto_notes`, `profile_auto_update`, `profile_auto_create`.
- Produces: these flags only affect pending-list inclusion; they never enqueue paid jobs.

- [ ] Write regression tests proving completion/finalization cannot auto-enqueue notes or profiles.
- [ ] Run the tests and confirm they fail.
- [ ] Remove automatic enqueue calls and update setting labels/help text.
- [ ] Rerun tests.

### Task 4: 统一说话人确认弹窗

**Files:**
- Modify: `web/js/annotate.js`
- Modify: `web/js/project.js`
- Modify: `web/js/match_ui.js`
- Modify: `web/css/style.css`
- Test: `tests/test_frontend_flow.py`

**Interfaces:**
- Consumes: `VS.speakerMatches()`, `VS.resolveSpeaker()`, existing speaker form helpers.
- Produces: unified modal with search, ranking, new-person form and secondary actions.

- [ ] Add frontend tests for one primary modal, name search, full ranking, new-person form and secondary actions.
- [ ] Run focused tests and confirm they fail.
- [ ] Implement the unified modal and route card/row actions into it.
- [ ] Preserve consent, duplicate-name validation, undo and accessibility.

### Task 5: 播放回定位

**Files:**
- Modify: `web/project.html`
- Modify: `web/js/project.js`
- Modify: `web/js/transcript.js`
- Modify: `web/css/style.css`
- Test: `tests/test_frontend_flow.py`

**Interfaces:**
- Produces: `transcript.scrollToCurrent()` and `VS` page button `#btn-follow-current`.

- [ ] Add tests for the button and forced-current-scroll API.
- [ ] Run focused tests and confirm they fail.
- [ ] Implement forced scroll, follow re-enable and empty-state toast.
- [ ] Rerun tests.

### Task 6: 手工拆分工作台

**Files:**
- Modify: `web/js/project.js`
- Modify: `web/js/api.js`
- Modify: `web/css/style.css`
- Test: `tests/test_frontend_flow.py`

**Interfaces:**
- Consumes: `VS.batchReassign()` or selected utterance IDs and `VS.groupSplit()`.
- Produces: selected-row split action that preserves undo.

- [ ] Add contract tests for selected-row split, grouped calls by original raw and undo capture.
- [ ] Run focused tests and confirm they fail.
- [ ] Implement split action using existing backend split endpoint.
- [ ] Rerun tests.

### Task 7: 文档、门禁与发布

**Files:**
- Modify: `docs/09-AI接管手册.md`
- Modify: `README.md`
- Modify: `COMMANDS.md`
- Modify: `CHANGELOG.md` through release script only

**Interfaces:**
- Produces: user-facing explanation of pending generation, unified speaker confirmation, playback return and manual split.

- [ ] Update docs without exposing credentials or changing version manually.
- [ ] Run ruff, mypy, node --check, secret scan and pytest.
- [ ] Run `./release.sh minor "新增待生成中心、统一认名、播放回定位与手工拆分"`.
- [ ] Run `./stop.sh && ./preview.sh`, verify `/api/health.version` and browser entry.

