# VoiceScribe A1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 完成 A1 的备份保护、费用预检、上传恢复、列表分页、可访问性、窄屏、录音恢复、设置生效提示、错误动作化，以及 12 条待补回归测试。

**Architecture:** 保持 FastAPI 单进程、SQLite、无前端构建链。后端只新增纪要费用预检只读接口；前端继续通过 `web/js/api.js` 的 `VS` 封装访问 API。用户体验修复优先复用现有 dialog、toast、IndexedDB 和分页能力，不做分片上传或新服务。

**Tech Stack:** Python 3、FastAPI、SQLite、原生 ES Module JavaScript、Bash、pytest、ruff、mypy、node `--check`

## Global Constraints

- 解释器一律 `.venv/bin/python`。
- 编辑使用 `apply_patch`；同一文件一个 patch 不放入两处 operation。
- Shell 变量插值一律写 `${VAR}`。
- 不读取、不打印 `.env` 或 `docs/00-凭据与云服务验证报告.md`。
- 查库只用 `sqlite3 -readonly`；不修改 `data/voicescribe.db.bak` 及其历史副本。
- 不引入 CDN、前端构建链、Redis、Celery 或向量库。
- 所有真实 LLM 调用继续走 `src.llm.client.chat()`；A1 不调用云端或真实 LLM。
- 版本号只由 `./release.sh` 修改。
- A1 完成后必须发版、重启、报告并停下；不得进入 A2。

---

### Task 1: 备份密钥二次确认

**Files:**
- Modify: `backup.sh`
- Modify: `tests/test_shell_scripts.py`
- Modify: `COMMANDS.md`
- Modify: `docs/09-AI接管手册.md`

**Interfaces:**
- Produces: `./backup.sh [--with-projects] [--with-key] [--yes]`
- Behavior: `--with-key` 交互式必须输入 `yes`；非交互无 `--yes` 必须 exit 2；确认前不得生成备份包。

- [ ] **Step 1: 写失败测试**

```python
@needs_bash
def test_backup_with_key_requires_confirmation_in_noninteractive_mode(tmp_path: Path) -> None:
    script = _place_script(tmp_path, "backup.sh")
    _empty_db(tmp_path / "data" / "voicescribe.db")
    (tmp_path / "data" / ".keyfile").write_text("ZmFrZWtleQ==\n", encoding="utf-8")
    r = subprocess.run(
        [_bash(), str(script), "--with-key"],
        cwd=tmp_path, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        timeout=60, errors="replace",
    )
    assert r.returncode == 2
    assert "--yes" in (r.stdout + r.stderr)
    assert not (tmp_path / "backups").exists()
```

- [ ] **Step 2: 验证红灯**

Run: `.venv/bin/python -m pytest tests/test_shell_scripts.py::test_backup_with_key_requires_confirmation_in_noninteractive_mode -q`
Expected: FAIL，当前脚本直接备份。

- [ ] **Step 3: 最小实现**

在备份开始前加入：

```bash
if [[ "${WITH_KEY}" == "1" && "${ASSUME_YES}" != "1" ]]; then
  if [[ ! -t 0 ]]; then
    echo "✗ --with-key 需要交互式确认；非交互执行请显式加 --yes" >&2
    exit 2
  fi
  echo "⚠ 即将把主密钥放入备份包。拿到该包即可解密声纹库。"
  read -r -p "输入 yes 继续：" answer
  [[ "${answer}" == "yes" ]] || { echo "✗ 已取消，未生成备份" >&2; exit 2; }
fi
```

- [ ] **Step 4: 更新既有显式密钥测试**

把 `--with-key` 调用改为 `--with-key --yes`；新增交互式输入 `yes` 与错误输入取消两条测试。

- [ ] **Step 5: 验证绿灯**

Run: `.venv/bin/python -m pytest tests/test_shell_scripts.py -q`
Expected: PASS。

### Task 2: 纪要费用预检接口

**Files:**
- Modify: `src/api/routes_notes.py`
- Modify: `web/js/api.js`
- Test: `tests/test_api_smoke.py`

**Interfaces:**
- Produces: `GET /api/projects/{pid}/notes/estimate?provider_id=<id>&template=minutes`
- Response: `{project_id, chars, provider:{id,name,model}, template, cost_estimate}`
- Guarantees: 不创建 note、不入队、不写 `llm_calls`。

- [ ] **Step 1: 写失败测试**

```python
def test_note_cost_estimate_is_read_only_and_uses_selected_provider(
    client: TestClient, pid: str
) -> None:
    from src.llm import registry
    from src.storage import repo_llm
    provider = repo_llm.create_provider(
        name="估价测试", protocol="openai_compatible",
        base_url="https://example.invalid/v1", model="fake",
        price_in=2.0, price_out=8.0,
    )
    before = repo_llm.list_notes(pid)
    r = client.get(
        f"/api/projects/{pid}/notes/estimate",
        params={"provider_id": provider.id},
    )
    data = _data(r)
    assert data["provider"]["id"] == provider.id
    assert data["chars"] > 0
    assert data["cost_estimate"]["max_yuan"] >= data["cost_estimate"]["min_yuan"]
    assert repo_llm.list_notes(pid) == before
```

- [ ] **Step 2: 验证红灯**

Run: `.venv/bin/python -m pytest tests/test_api_smoke.py::test_note_cost_estimate_is_read_only_and_uses_selected_provider -q`
Expected: FAIL 404。

- [ ] **Step 3: 实现共享估价 helper 和 GET 路由**

把字符统计、Provider resolve、`estimate_note_cost()` 收进一个 helper；
创建纪要与预检共用，避免两套计算分叉。

- [ ] **Step 4: 验证绿灯**

Run: `.venv/bin/python -m pytest tests/test_api_smoke.py::test_note_cost_estimate_is_read_only_and_uses_selected_provider -q`
Expected: PASS。

### Task 3: 纪要生成前确认界面

**Files:**
- Modify: `web/js/project.js`
- Modify: `tests/test_frontend_flow.py`

**Interfaces:**
- Consumes: `VS.estimateNote(pid, providerId)`
- Produces: 可访问的结构化确认弹窗；用户取消时不创建 note。

- [ ] **Step 1: 写静态失败契约**

```python
def test_notes_have_preflight_cost_confirmation() -> None:
    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    project = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    assert "estimateNote:" in api
    assert "/notes/estimate" in api
    assert "confirmNoteGeneration" in project
    assert "生成前无法精确报价" not in project
    assert "生成纪要会调用大模型并产生费用" not in project
```

- [ ] **Step 2: 验证红灯**

Run: `.venv/bin/python -m pytest tests/test_frontend_flow.py::test_notes_have_preflight_cost_confirmation -q`
Expected: FAIL。

- [ ] **Step 3: 实现确认弹窗**

确认弹窗显示：

- Provider 名称与模型；
- 字符量；
- 调用次数区间；
- 金额区间；
- “估算不是最终账单，实际以 AI 调用记录为准”；
- “取消 / 确认生成”两个按钮，默认焦点在取消。

切换模型后重新清空估价，生成按钮点击时先取最新估价。

- [ ] **Step 4: 验证绿灯**

Run: `.venv/bin/python -m pytest tests/test_frontend_flow.py::test_notes_have_preflight_cost_confirmation -q`
Expected: PASS。

### Task 4: 上传失败重试与错误动作化

**Files:**
- Modify: `web/js/api.js`
- Modify: `web/js/list.js`
- Modify: `web/css/style.css`
- Test: `tests/test_frontend_flow.py`

**Interfaces:**
- Produces: `toastAction(message, { kind, ms, actionLabel, onAction })`
- Produces: 上传失败清单与“重试失败项”按钮。
- Preserves: 取消仍然只取消剩余项；已完成工程不回滚、不重复创建。

- [ ] **Step 1: 写失败契约**

```python
def test_upload_failure_has_inline_retry_action() -> None:
    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    list_js = (WEB / "js" / "list.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    assert "export function toastAction(" in api
    assert "重试失败项" in list_js
    assert "failedFiles" in list_js
    assert ".toast-action" in css
```

- [ ] **Step 2: 验证红灯**

Run: `.venv/bin/python -m pytest tests/test_frontend_flow.py::test_upload_failure_has_inline_retry_action -q`
Expected: FAIL。

- [ ] **Step 3: 实现通用动作 toast**

保持 `toast()` 向后兼容；新增 `toastAction()`，让错误提示内部可以放一个键盘可达按钮。
按钮点击后执行回调并移除 toast。

- [ ] **Step 4: 实现上传失败重试**

把单文件上传抽成可重复调用函数；失败文件保存在 `failedFiles`，队列摘要显示
“重试失败项（N）”。重试仍走同一 `createProjectUpload()`，不伪造断点续传。

- [ ] **Step 5: 验证绿灯**

Run: `.venv/bin/python -m pytest tests/test_frontend_flow.py::test_upload_failure_has_inline_retry_action -q`
Expected: PASS。

### Task 5: 设置生效范围与 Provider 高级头提示

**Files:**
- Modify: `web/js/settings.js`
- Modify: `web/css/style.css`
- Test: `tests/test_frontend_flow.py`

**Interfaces:**
- `FIELDS` 每项新增 `effect`: `immediate | next_task | next_start`
- 页面显示“立即生效 / 仅新任务生效 / 重启后生效”
- `extra_headers` 使用 textarea，展示受保护头与敏感值风险说明。

- [ ] **Step 1: 写失败契约**

```python
def test_settings_show_effective_scope_and_header_warning() -> None:
    text = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert "EFFECT_LABEL" in text
    assert "仅新任务生效" in text
    assert 'key: "extra_headers"' in text
    assert "Authorization" in text and "Cookie" in text
```

- [ ] **Step 2: 验证红灯**

Run: `.venv/bin/python -m pytest tests/test_frontend_flow.py::test_settings_show_effective_scope_and_header_warning -q`
Expected: FAIL。

- [ ] **Step 3: 实现生效范围**

认名/展示阈值与开关标“立即生效”；ASR 模型版本、并发数、纪要分段标“仅新任务生效”；
Provider 编辑说明“下一次调用生效”。保存成功文案按提交项汇总，而非一律“已生效”。

- [ ] **Step 4: 实现高级请求头**

默认折叠，展开后显示风险说明。后端 `validate_extra_headers()` 继续拒绝危险头；
前端保存错误使用带“查看字段”的动作 toast。

- [ ] **Step 5: 验证绿灯**

Run: `.venv/bin/python -m pytest tests/test_frontend_flow.py::test_settings_show_effective_scope_and_header_warning -q`
Expected: PASS。

### Task 6: 12 条待补回归测试

**Files:**
- Modify: `tests/test_frontend_flow.py`
- Modify: `tests/test_api_smoke.py`
- Modify: `tests/test_shell_scripts.py`
- Modify: `tests/test_s2_speakers.py`

**Interfaces:**
- 测试必须验证真实行为，不以“源码有某个字符串”替代可以运行的行为测试。
- 导入、取消、回滚、handler 类问题优先用 API 或 AST 运行时验证。

- [ ] **Step 1: BUG-06 录制目标空工程**

静态 + 行为契约验证 `loadTarget()` 只在 `source_kind === "empty"` 时保留 `S.pid`，
否则清空并提示另存。

- [ ] **Step 2: BUG-08 列表分页**

API 测试创建 101+ 个轻量工程，断言 `limit/offset/total`；前端断言轮询
`keepLoaded: true` 且 append 使用当前 `S.items.length` 为 offset。

- [ ] **Step 3: BUG-09 导入待确认状态**

构造含一个 `candidate` 或 `new` 句子的 `.vsproj`，导入后断言状态为
`completed_need_review`，不得硬编码 `completed_named`。

- [ ] **Step 4: BUG-12 长录音分块**

断言录音 v2 使用独立 `chunks` store、`appendChunks()` 写入 `pending`、
`loadChunks()` 按 seq 排序，不在主线程维持完整录音 Blob。

- [ ] **Step 5: BUG-13 保存失败复用工程**

Node/静态行为契约断言首次创建后立即写 `S.savePid` 与 `saveSession({ savePid })`，
失败重试优先取 `S.savePid`。

- [ ] **Step 6: BUG-23 394px 窄屏**

CSS 行为契约覆盖：

```python
def test_narrow_394_layout_has_overflow_guards() -> None:
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    narrow = css.split("@media (max-width: 520px) {", 1)[1].split("}\n\n", 1)[0]
    assert "min-width: 0" in narrow
    assert ".filter-row { flex-wrap: nowrap" in narrow
```

再用真实浏览器在 394px 检查 `document.documentElement.scrollWidth <= innerWidth`。

- [ ] **Step 7: BUG-28 导入坏行行号**

构造 `speakers.jsonl` 第一行合法、第二行坏 JSON 的包，断言错误消息包含“第 2 行”。
对 `utterances.jsonl` 重复一次。

- [ ] **Step 8: BUG-29 跨模型声纹拒绝**

构造同名声纹档案但 `model_version` 与当前库不同的包，断言 400，且不新增工程或声纹。

- [ ] **Step 9: BUG-30 probe 失败回滚**

monkeypatch `ffmpeg.probe` 抛错；导入后断言工程行和目录均不存在，已创建声纹也回滚。

- [ ] **Step 10: BUG-31 音频导入入队失败回滚**

对空工程 `import-audio` 注入 `enqueue()` 异常，断言工程仍是 `empty`，
`source.*` 被删除，状态不残留 `created`。

- [ ] **Step 11: BUG-47 handler 只注册一次**

AST 扫描 `src/api/app.py`，断言 `exception_handler(UnsafeProjectId)` 恰好一处；
运行时请求非法 pid 仍返回 404 信封。

- [ ] **Step 12: BUG-52 返回 dict 无重复键**

AST 解析 `_do_no_need()` 的 return 字典，断言键集合长度等于字面量键数量。

- [ ] **Step 13: 分批验证**

Run: `.venv/bin/python -m pytest tests/test_api_smoke.py tests/test_frontend_flow.py tests/test_s2_speakers.py tests/test_shell_scripts.py -q`
Expected: PASS。

### Task 7: 可访问性、窄屏与录音恢复验收

**Files:**
- Modify: `web/js/api.js`（仅在测试暴露缺陷时）
- Modify: `web/js/record.js`（仅在测试暴露缺陷时）
- Modify: `tests/test_frontend_flow.py`

**Interfaces:**
- 保留 `dialog()` 唯一弹窗实现。
- 嵌套弹窗只有最上层响应 Esc/Tab。
- 页面级弹窗必须有 `role=dialog`、`aria-modal`、可访问标题、焦点陷阱和关闭后恢复焦点。

- [ ] **Step 1: 写弹窗栈契约**

若测试暴露嵌套弹窗会同时响应 Esc，增加 dialog 栈；否则只补页面级使用清单测试，
确保没有页面绕过 `dialog()`。

- [ ] **Step 2: 写录音恢复契约**

断言 `restorePendingSession()`：

- 选择最新未保存 session；
- 从 chunks store 读取；
- 恢复 `savePid` 与目标工程提示；
- 保存入口可复用该工程。

- [ ] **Step 3: 真实验收**

发版重启后用浏览器在桌面和 394px 各检查一次；
录音恢复若无法自动模拟浏览器崩溃，至少验证刷新恢复面板和人工保存路径。

### Task 8: 文档、门禁与发版

**Files:**
- Modify: `docs/10-VoiceScribe-全面审计与产品优化建议.md`
- Modify: `CHANGELOG.md`（由 `release.sh` 自动追加）
- Modify: `COMMANDS.md`
- Modify: `docs/09-AI接管手册.md`

**Interfaces:**
- 审计文档必须反映真实状态，不得把所有条目写成“完全修复”。
- A1 发版后停下，等待用户通知再做 A2。

- [ ] **Step 1: 更新审计状态**

记录 A1 实际修复、剩余风险和新增测试证据；20 条 FEAT 维持“由用户决定”，不把 A1
基础设施误写成完整产品扩展。

- [ ] **Step 2: 跑完整门禁**

```bash
git diff --check
.venv/bin/python -m ruff check src tests scripts
.venv/bin/python -m mypy src
for f in web/js/*.js; do
  node --check --input-type=module < "${f}" || exit 1
done
.venv/bin/python scripts/check_no_secrets.py
.venv/bin/python -m pytest --collect-only -q
.venv/bin/python -m pytest -q
```

- [ ] **Step 3: 发版**

```bash
./release.sh "完成 A1：备份确认、上传与费用可信度、可访问性和窄屏体验"
```

- [ ] **Step 4: 重启与验证**

```bash
./stop.sh
VS_NO_OPEN=1 ./preview.sh
curl -s http://127.0.0.1:8787/api/health
```

Expected: `status=ok`，版本为 `release.sh` 递增后的新版本。

- [ ] **Step 5: 停下报告**

报告 A1 完成项、仍未完成或仅部分完成项、测试数、门禁结果、新版本、Release 链接、
服务地址和硬刷新提醒；明确等待用户确认后再做 A2。

