# 荣格八功能与 MBTI 画像升级 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在现有人物画像作业和声纹库画像弹窗中，增加可回溯的荣格八功能分析、由八功能确定性推导的 MBTI 四轴百分比与沟通建议，并将画像界面改为五个页签。

**Architecture:** 保持现有 `speaker_profiles.content_json` JSON 存储和画像异步作业；新增纯函数模块负责八功能清洗、16 类型功能栈匹配和四轴汇总，模型只提供证据与功能评分，最终 MBTI 由本地推导。前端继续使用原生 DOM 和现有 SVG 雷达图，不引入图表或 UI 依赖，在 `speakers.js` 的画像弹窗中增加左侧导航和右侧页签内容。

**Tech Stack:** Python 3.12、FastAPI、SQLite JSON 字段、pytest、原生 ES modules、原生 SVG/CSS。

## Global Constraints

- 只依据逐字稿文本和可回溯引用，不使用声纹、音色、音量或语速推断人格。
- 四轴百分比每轴合计 100；类型始终显示为倾向/工作假设，数据不足时必须显示低置信度或数据不足说明。
- 模型直接返回的 `type` 不参与最终 MBTI 计算；最终类型由八功能在本地确定性推导。
- 每条八功能证据、反向证据和沟通建议必须带有效 `gid` 引用；无有效引用的条目丢弃。
- 旧画像没有 `jung` 或 `communication` 字段时仍可打开，不反向编造新字段。
- 不新增 Python/前端依赖；解释器使用 `.venv/bin/python`。
- 编辑文件使用 `apply_patch`；同一文件每个 patch 只做一个 operation。
- 任何代码变更完成后按 `AGENTS.md` 用 `./release.sh` 发版，重启服务并验证 `/api/health`。

---

### Task 1: 建立八功能和 MBTI 推导的失败测试

**Files:**
- Create: `tests/test_profile_mbti.py`
- Test reference: `src/profile/mbti.py`（此任务只引用尚不存在的接口）

**Interfaces:**
- Later implementation must provide `FUNCTION_KEYS`, `FUNCTION_LABELS`, `TYPE_STACKS`, `clean_function_rows(raw, valid_gids, warnings)`, and `derive_mbti(rows)`.
- `clean_function_rows` returns a list of eight rows keyed by `Se, Si, Ne, Ni, Te, Ti, Fe, Fi`; absent evidence uses `score=None`.
- `derive_mbti` returns `type`, `EI`, `SN`, `TF`, `JP`, `axis_confidence`, `unstable_axes`, `confidence`, and `derived_from`.

- [ ] **Step 1: Write the failing pure-function tests**

```python
from src.profile import mbti


def _rows(**scores):
    return [{"key": key, "score": value, "confidence": "medium"}
            for key, value in scores.items()]


def test_function_keys_and_type_stacks_cover_the_complete_model():
    assert set(mbti.FUNCTION_KEYS) == {"Se", "Si", "Ne", "Ni", "Te", "Ti", "Fe", "Fi"}
    assert len(mbti.TYPE_STACKS) == 16
    assert all(len(stack) == 4 for stack in mbti.TYPE_STACKS.values())


def test_clean_function_rows_keeps_valid_support_and_counter_evidence():
    warnings = []
    rows = mbti.clean_function_rows(
        {"Te": {"score": 78, "confidence": "medium",
                 "support": [{"text": "先定责任人", "cites": [2, 99]}],
                 "counter": [{"text": "也会照顾团队感受", "cites": [3]}]}},
        {1, 2, 3}, warnings,
    )
    te = next(row for row in rows if row["key"] == "Te")
    assert te["score"] == 78
    assert te["support"][0]["cites"] == [2]
    assert te["counter"][0]["cites"] == [3]
    assert all(row["key"] in mbti.FUNCTION_KEYS for row in rows)


def test_derive_mbti_uses_function_stack_and_returns_four_axis_percentages():
    result = mbti.derive_mbti(_rows(Te=90, Ni=80, Se=60, Fi=45, Ti=20, Ne=20, Fe=15, Si=10))
    assert result["type"] == "ENTJ"
    for axis in ("EI", "SN", "TF", "JP"):
        assert sum(result[axis].values()) == 100
    assert result["derived_from"] == "jung_functions"


def test_derive_mbti_marks_close_axes_as_unstable_without_hiding_type():
    result = mbti.derive_mbti(_rows(Te=51, Ti=49, Fe=50, Fi=50, Se=50, Si=50,
                                    Ne=50, Ni=50))
    assert len(result["type"]) == 4
    assert set(result["unstable_axes"]) >= {"EI", "SN", "TF", "JP"}
    assert result["confidence"] == "low"
```

- [ ] **Step 2: Run only the new tests and verify the expected missing-module failure**

Run: `.venv/bin/python -m pytest -q tests/test_profile_mbti.py`

Expected: FAIL with `ModuleNotFoundError` or missing `src.profile.mbti`; no production implementation exists yet.

---

### Task 2: Implement deterministic Jung-function scoring and MBTI derivation

**Files:**
- Create: `src/profile/mbti.py`
- Test: `tests/test_profile_mbti.py`

**Interfaces:**
- `FUNCTION_KEYS: tuple[str, ...]` and `FUNCTION_LABELS: dict[str, str]` define the eight functions and Chinese labels.
- `TYPE_STACKS: dict[str, tuple[str, str, str, str]]` contains all 16 standard stacks.
- `clean_function_rows(raw: Any, valid_gids: set[int], warnings: list[str]) -> list[dict[str, Any]]` normalizes scores, confidence, support and counter evidence.
- `derive_mbti(rows: list[dict[str, Any]]) -> dict[str, Any]` computes type and axis percentages without model calls.

- [ ] **Step 1: Implement only the constants, cleaning, and weighted stack calculation needed by the failing tests**

Implementation rules:

- Accept only the eight function keys; clamp valid numeric scores to 0–100; treat booleans and non-numbers as missing.
- Normalize confidence to `low|medium|high`, default invalid values to `low` and append a warning.
- Clean evidence with the same citation semantics as `prompts._cites`; keep text under 240 characters and at most three items per side.
- Use stack weights `(0.40, 0.30, 0.20, 0.10)` and ignore missing function scores rather than treating them as zero.
- Convert the 16 stack scores to stable positive weights, sum candidates by each type letter, and round each axis to integer percentages with the second pole set to `100 - first`.
- Mark an axis unstable when its percentage difference is below 12 points; derive `low`, `medium`, `high` from valid function count, top-two type margin, and count of unstable axes.

- [ ] **Step 2: Run the focused tests and verify they pass**

Run: `.venv/bin/python -m pytest -q tests/test_profile_mbti.py`

Expected: all focused tests PASS.

- [ ] **Step 3: Run the existing profile tests to expose compatibility regressions**

Run: `.venv/bin/python -m pytest -q tests/test_s7_profile.py tests/test_s7_profile_sync.py`

Expected: existing tests remain green because this module is pure and not wired into the runner yet.

- [ ] **Step 4: Commit the pure algorithm unit**

```bash
git add src/profile/mbti.py tests/test_profile_mbti.py
git commit -m "feat: add Jung function MBTI derivation"
```

---

### Task 3: Extend prompt validation, runner output, history, and Markdown

**Files:**
- Modify: `src/profile/prompts.py`
- Modify: `src/profile/runner.py`
- Modify: `tests/test_s7_profile.py`
- Modify: `tests/test_s7_profile_sync.py`
- Test: `tests/test_profile_mbti.py`

**Interfaces:**
- `prompts.validate()` returns `content["jung"]` and `content["communication"]` when valid new fields are present, while preserving legacy `content["mbti"]` for old fixtures.
- `runner._history_entry()` adds compact `jung` function scores and `mbti` snapshot to each new history row.
- `runner.render_md()` includes sections for Jung functions, MBTI axes, and communication guidance.

- [ ] **Step 1: Add failing validation and runner tests**

Add tests that feed a valid model JSON containing `jung_functions` and `communication`, then assert:

```python
content, warnings = prompts.validate(data, corpus)
assert {row["key"] for row in content["jung"]["functions"]} == set(mbti.FUNCTION_KEYS)
assert content["communication"]["effective"][0]["cites"] == [1]
assert "mbti" not in content or content["mbti"]["derived_from"] == "jung_functions"
```

Add a history test asserting a generated history item contains `jung` score keys and an `mbti` type snapshot. Add a Markdown assertion for `荣格八功能`, `MBTI`, and `沟通方式` headings.

- [ ] **Step 2: Run the new tests and verify they fail for the missing fields**

Run: `.venv/bin/python -m pytest -q tests/test_profile_mbti.py tests/test_s7_profile.py -k 'jung or communication or markdown or history'`

Expected: FAIL because validation and Markdown do not yet expose the new fields.

- [ ] **Step 3: Extend `PROFILE_SYSTEM_PROMPT`, map prompt, and reduce prompt**

Require the model to return `jung_functions` for all eight keys and `communication` with cited `effective`/`avoid` items. Explicitly state that the model’s direct `mbti.type` is informational only and the server will derive the final type.

- [ ] **Step 4: Add validation helpers in `src/profile/prompts.py`**

Call `mbti.clean_function_rows()` with the corpus gid set. Validate communication entries with `_clean_items`, keep optional `functions` only from the eight-key whitelist, and drop uncited entries. Preserve old `mbti` parsing for legacy model fixtures.

- [ ] **Step 5: Wire local derivation in `src/profile/runner.py`**

After `validate()` returns, derive MBTI from `content["jung"]["functions"]`; set `content["mbti"]` to the derived result and retain the model’s direct type only in evidence warnings if present. If the model omitted new functions, keep the old validated MBTI and add a warning saying the profile needs regeneration for Jung analysis.

- [ ] **Step 6: Extend history and Markdown rendering**

Store only compact function scores and MBTI axes in history. Add Markdown sections that use the same content as the UI: type/axis percentages, function stack, evidence notes, and communication suggestions. Keep old content rendering intact when new fields are absent.

- [ ] **Step 7: Run all profile tests and commit**

Run: `.venv/bin/python -m pytest -q tests/test_profile_mbti.py tests/test_s7_profile.py tests/test_s7_profile_sync.py`

Expected: all listed profile tests PASS.

```bash
git add src/profile/prompts.py src/profile/runner.py tests/test_profile_mbti.py tests/test_s7_profile.py tests/test_s7_profile_sync.py
git commit -m "feat: generate evidence-based Jung and communication profile"
```

---

### Task 4: Build the five-tab profile dialog UI

**Files:**
- Modify: `web/js/speakers.js`
- Modify: `web/css/style.css`
- Modify: `tests/test_frontend_flow.py`

**Interfaces:**
- Keep the existing `openProfileDialog(s)` entry point used by speaker cards and overview rows.
- The dialog renders a stable `profile-shell` with a left navigation and a right `profile-pane`; tab keys are `overview`, `mbti`, `communication`, `evidence`, and `quotes`.
- Existing functions `radarSvg`, `quotesBlock`, `historyBlock`, `openCalls`, and audio segment playback remain reusable.

- [ ] **Step 1: Add frontend needle tests before implementation**

Add assertions to `tests/test_frontend_flow.py` that source files contain:

```python
assert 'profile-shell' in speakers_js
assert 'MBTI / 荣格八维' in speakers_js
assert '沟通方式' in speakers_js
assert 'jung' in speakers_js
assert 'unstable_axes' in speakers_js
assert 'profile-tab' in style_css
```

- [ ] **Step 2: Run the new frontend tests and verify they fail**

Run: `.venv/bin/python -m pytest -q tests/test_frontend_flow.py -k 'profile or mbti or tab'`

Expected: FAIL because the current dialog is one long stacked document and has no profile shell/tab class.

- [ ] **Step 3: Add CSS for the confirmed A layout**

Add focused classes to `web/css/style.css`: `profile-shell`, `profile-nav`, `profile-tab`, `profile-tab.active`, `profile-pane`, `profile-function-card`, `profile-evidence`, and responsive rules that turn the left navigation into horizontal scroll on narrow widths. Preserve existing color variables, focus rings, and button styles.

- [ ] **Step 4: Add tab rendering and MBTI function-stack rendering**

Update `openProfileDialog` so the header/status/footer remain stable while the body contains a two-column shell. Add:

- `renderProfileTabs(active)` to create keyboard-focusable buttons and switch the active pane without refetching;
- `jungBlock(jung, mbti)` to render type, four axis bars, instability labels, top four function stack, and expandable all-function evidence cards;
- evidence chips that reuse the existing segment playback helper;
- fallback copy for old profiles without `jung`.

- [ ] **Step 5: Add communication and evidence panes**

Render `content.communication` as summary, effective, avoid, meeting template, and evidence. Move statistics, history, provider/audit, warnings, and source projects into the `evidence` pane. Keep quotes/values/consistency together in `quotes` pane. The overview pane retains portrait, radar, and data coverage.

- [ ] **Step 6: Run frontend tests and syntax checks**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_frontend_flow.py -k 'profile or mbti or tab'
for f in web/js/*.js; do node --check "$f"; done
```

Expected: focused tests PASS and every JavaScript file exits 0.

- [ ] **Step 7: Commit the UI unit**

```bash
git add web/js/speakers.js web/css/style.css tests/test_frontend_flow.py
git commit -m "feat: organize profile analysis into evidence tabs"
```

---

### Task 5: Full regression, visual verification, and documentation

**Files:**
- Modify: `docs/06-画像与实时录音开发计划.md`
- Modify: `CHANGELOG.md` (only through `release.sh`)
- Verify: all files changed by Tasks 1–4

- [ ] **Step 1: Run the complete repository gates**

Run exactly:

```bash
.venv/bin/python -m ruff check src tests scripts
.venv/bin/python -m mypy src
for f in web/js/*.js; do node --check "$f"; done
.venv/bin/python scripts/check_no_secrets.py
.venv/bin/python -m pytest -q
```

Expected: all commands exit 0; pytest reports zero failures.

- [ ] **Step 2: Update the development plan**

Append a dated section to `docs/06-画像与实时录音开发计划.md` documenting the Jung-function model, evidence rules, five tabs, and the user-confirmed communication guidance boundary. Do not duplicate the full implementation spec.

- [ ] **Step 3: Run release discipline**

Use the repository release command with a user-visible summary:

```bash
./release.sh minor "荣格八功能画像与证据化 MBTI 分析：新增五个画像页签、四轴百分比和可回溯沟通建议"
```

This must update the single source version, changelog, commit/tag, push `master`, and create the GitHub Release.

- [ ] **Step 4: Restart and verify the running service**

Run:

```bash
./stop.sh && VS_NO_OPEN=1 ./preview.sh
curl -s http://localhost:8787/api/health
```

Expected: the health response reports the newly released version and a successful service status.

- [ ] **Step 5: Browser smoke test**

Open the running service’s voice library page and verify:

- a speaker card opens the profile dialog;
- left navigation switches all five panes;
- an old profile does not crash and shows regeneration copy;
- a new profile displays type, four-axis percentages, function stack, evidence, and communication recommendations;
- evidence playback and AI audit still work;
- the dialog is usable at narrow width.

- [ ] **Step 6: Final verification before reporting**

Run `git status --short --branch`, `git log -1 --oneline`, and `/api/health` again. Report only the observed version, commit/tag, test counts, preview URL, and any required user action such as `Cmd + Shift + R`.

## Self-review checklist

- Spec coverage: Tasks 2–3 cover eight functions, type derivation, percentages, evidence, communication, legacy data, history, and Markdown; Task 4 covers all five tabs and interactions; Task 5 covers gates, release, restart, and smoke testing.
- Placeholder scan: all implementation steps contain concrete files, signatures, commands, and expected outcomes.
- Type consistency: `clean_function_rows` and `derive_mbti` are defined in Task 2 and consumed with the same names in Task 3; UI keys match the JSON fields in the design spec.
- Dependency check: no new package or service is introduced.
