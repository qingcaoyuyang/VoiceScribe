# AGENTS.md · VoiceScribe 协作约定

给在本仓库里干活的 AI 协作者（以及未来的自己）。**这些是硬约定，不是建议。**


## 发版纪律（用户明确要求，优先级最高）

用户原话：「每次对代码做了编辑，都要更新一个版本到我的 github，而且要做好版本更新的说明，
同步更新系统右上方的版本号，要与代码版本号对应起来。」

因此**改完代码不要只提交，要发版**：

```bash
./release.sh "这次改了什么（一句话说清用户能感知的变化）"
./release.sh minor "新增了什么"      # 0.3.x → 0.4.0，默认是 +patch
./release.sh "…" --dry-run           # 预演，不改任何文件
```

`release.sh` 一条命令依次做完：门禁（ruff / mypy / node --check / 凭据扫描 / pytest）→ 版本号 +1 →
追加 [CHANGELOG.md](CHANGELOG.md) → 提交 → 打 tag → 推 `master` → 建 GitHub Release。

**不要手改版本号。** 版本号只认一处事实源：`src/__init__.py` 的 `__version__`；
`pyproject.toml` 与 `uv.lock` 由 `scripts/version.py` 一并同步。改完发版，界面右上角
（读的是 `/api/health.version`）与 GitHub 上那一版自动一致 —— 不存在需要手工同步的第二处。

发版后重启服务再给人看：`./stop.sh && ./preview.sh`（后端无热重载，必须重启才生效）。


## 交付约定

- **每次交付都要先把服务跑起来并给出地址**，用户打开就能看；不要只给代码。
  启动：`./preview.sh`（幂等，自动开浏览器；`VS_NO_OPEN=1 ./preview.sh` 只打印地址）。
- 改了后端必须重启（无热重载）；改了前端提示用户 `Cmd + Shift + R` 硬刷新。
- 汇报用中文，**先结论后细节**；映射关系用表格；文件引用用可点击的绝对路径链接。


## 工程硬约束

- 解释器一律 `.venv/bin/python`（本机 python 不在 PATH）。
- 编辑文件用 `apply_patch`；**一个 patch 不能对同一文件做两处 operation**。
- shell 里变量插值一律写 `${VAR}`：`$VAR` 后紧跟非 ASCII 字符在 bash 3.2 + `set -u` 下会崩，
  `tests/test_shell_scripts.py` 会扫全仓库拦住它。
- 不打印 `.env` 里的凭据；查库用 `sqlite3 -readonly`；`data/voicescribe.db.bak` 不要动。
- 敏感记录在 `docs/00-凭据与云服务验证报告.md`（含火山账号/TOS 开通记录），**这是仓库保持私有的原因**。


## 门禁口径（提交前必须全绿）

```bash
.venv/bin/python -m ruff check src tests scripts     # 注意 SIM300：「常量 == 函数()」会被拦，写「函数() == 常量」
.venv/bin/python -m mypy src
for f in web/js/*.js; do node --check "$f"; done
.venv/bin/python scripts/check_no_secrets.py
.venv/bin/python -m pytest -q
```

CI（`.github/workflows/ci.yml`）在 push 到 `master` 时跑同一套。


## 文档地图

| 想了解 | 看哪里 |
|---|---|
| AI 快速接管（推荐先读） | [docs/09-AI接管手册.md](docs/09-AI接管手册.md) |
| 需求与设计 | `docs/01-系统架构设计方案.md`、`docs/02-全局开发计划.md` |
| 当前进度与计划 | `docs/05-全量版详细开发计划.md`、`docs/06-画像与实时录音开发计划.md` |
| 产品化与发行（待开发） | `docs/07-产品化与发行计划.md` |
| 网盘同步（待授权） | `docs/08-工程同步与网盘绑定方案.md` |
| 日常命令 | [COMMANDS.md](COMMANDS.md) |
| 版本台账 | [CHANGELOG.md](CHANGELOG.md) |
| 用户视角说明 | [README.md](README.md) |

