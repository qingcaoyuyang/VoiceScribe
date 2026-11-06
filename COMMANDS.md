# 命令速查 · VoiceScribe

> 一条命令看效果：`./preview.sh`（起服务 + 打开浏览器）。
> 只占 8787 一个端口，不装任何常驻服务；一条命令停：`./stop.sh`。

## 最常用

| 我想…… | 命令 |
|---|---|
| **看效果（推荐）** | `./preview.sh` |
| 起服务但不自动开浏览器 | `./start.sh` |
| 停服务 | `./stop.sh` |
| 看现在什么状态 | `./status.sh` |
| 改完代码重启 | `./stop.sh && ./preview.sh` |
| **改完代码发一个版本到 GitHub** | `./release.sh "这次改了什么"` |

`preview.sh` 与 `start.sh` 起出来的服务完全一样，唯一区别是**怎么起**：

- `./start.sh` —— 在你自己的终端窗口里起，适合手动操作。
- `./preview.sh` —— 把服务放进**独立会话**再起，父进程退出不受影响。从启动器、IDE、
  自动化脚本里拉起时必须用它，否则父会话一结束服务就被一起收掉，表现就是**链接打不开**。

两个都是**幂等**的：已经在跑就只打印地址，不会起出第二个进程。

## 服务管理

| 命令 | 作用 |
|---|---|
| `./preview.sh` | 确保服务在跑，并打开浏览器 |
| `./start.sh` | 后台起服务（自检 → 查端口 → 写 PID → 健康探测） |
| `./stop.sh` | 优雅停服（先 TERM 等 8s，再 KILL；最后核对端口已释放） |
| `./status.sh` | PID / 监听 / 健康 / 队列 / 数据体积 / 最近日志 |
| `tail -f logs/voicescribe.log` | 实时跟服务日志（Ctrl+C 退出，不影响服务） |
| `tail -f logs/boot.out` | 跟启动阶段输出 |
| `VS_NO_OPEN=1 ./preview.sh` | 只打印地址、不开浏览器 |

访问地址：

| 页面 | 地址 |
|---|---|
| 首页（上传 / 工程列表） | http://127.0.0.1:8787 |
| 新建录音 | http://127.0.0.1:8787/record.html |
| 声纹库 | http://127.0.0.1:8787/speakers.html |
| 设置（费用 / 清理 / 开关） | http://127.0.0.1:8787/settings.html |

看某个人的**人物画像**：打开声纹库 → 顶部「人物画像总览」点「查看画像」，或某人卡片上的「🧠 人物画像」。
页面上没有入口时也可直接访问 `http://127.0.0.1:8787/speakers.html?profile=<speaker_id>`（工程详情
页发言人卡片上的「🧠 画像」按钮就是这么跳的）。画像总览里「一键补跑历史」会把还没做 / 过期的
人排队生成一次（语料不足的人不排队、不花钱）。日常更推荐从顶栏后台任务坞的「待生成」页签进入：
纪要和画像都会列出目标、全部来源工程、句数、Provider 与费用区间；点「确认生成」才调用模型，
也可在顶部「一键生成全部」。只有已完成/已定稿工程会进入清单；每项可单独取消，也可「全部取消」，
取消不删除已有结果也不扣费，新工程或新确认语料到来时会自动重新出现。

**改完代码页面还是老样子？先看清是哪种旧。** 后端改动必须重启（`./stop.sh && ./preview.sh`）；
纯前端改动不需要重启，正常情况下刷新页面就能看到。若刷新也没变，先确认服务发的是不是新文件
（`curl -sI http://127.0.0.1:8787/js/<文件>.js` 看 `last-modified`），服务侧是新的话就是浏览器在吃
自己的缓存。为此静态资源已统一带 `Cache-Control: no-cache`：每次回源校验，没变回 304、变了立刻拿
新内容 —— 以后不必再手动清缓存（历史遗留的旧副本仍需一次硬刷新，见下）。

### Chrome 里一直是旧页面？那是 Chrome 自己的缓存

判断方法：服务端是新文件（上面 `curl` 查过）、换成无痕窗口或内置浏览器又是新的 —— 那就是 Chrome
抱着旧副本不放。根因是旧缓存条目里没有 `Cache-Control`，浏览器按 Last-Modified 走**启发式缓存**
（≈ 距上次修改时间的 10%，上限约 24 小时），这段时间里它不问服务端，服务端改什么都没用。

| 做法 | 说明 |
|---|---|
| `Cmd + Shift + R` | **硬刷新**，最省事，通常这一条就够了 |
| DevTools → Network → 勾 `Disable cache` → 刷新 | 开着 DevTools 期间都不走缓存，排查最顺手 |
| DevTools → Application → Storage → `Clear site data` | 只清 `127.0.0.1:8787` 这一个站点，最彻底 |

现在响应已统一带 `Cache-Control: no-cache`，所以**硬刷新一次之后就不会再犯**；不需要改 Chrome 设置。

## 开发常用

| 命令 | 作用 |
|---|---|
| `uv run pytest tests -q` | 全量测试（条数以 `--collect-only` 为准，离线） |
| `uv run pytest tests/test_realtime.py -q` | 只跑某个文件 |
| `.venv/bin/python -m pytest tests/test_recording_workbench.py -q` | 录音设备、可选实时转写、听剪与保存契约 |
| `node --test tests/js/record_trim.test.mjs` | 听剪区间、PCM 切片与 WAV 头算法测试 |
| `uv run ruff check src tests scripts` | 静态检查 |
| `uv run mypy src` | 类型检查（strict） |
| `uv run python scripts/check_no_secrets.py` | 凭据泄漏扫描（提交前必过） |
| `for f in web/js/*.js; do node --check "$f"; done` | 前端语法检查 |
| `uv run python -m src.cli selftest` | 环境自检（ffmpeg / 模型 / 凭据 / 依赖） |

提交前门禁五件套 = 上面 4 条 + 前端语法检查。

## 发版到 GitHub

仓库是 **[qingcaoyuyang/VoiceScribe](https://github.com/qingcaoyuyang/VoiceScribe)**（私有）。
**每次改完代码都发一个版本**，一条命令走完全流程（门禁 → 版本号 → 更新说明 → 提交 → tag → 推送 → Release）：

| 我想…… | 命令 |
|---|---|
| 发一个小版本（0.3.0 → 0.3.1） | `./release.sh "修了 xxx，优化了 yyy"` |
| 发一个中版本（0.3.x → 0.4.0） | `./release.sh minor "新增了 zzz"` |
| 只改文档、不想升版本号 | `./release.sh "只改文档" --no-bump` |
| 紧急发版（跳过全量测试） | `VS_SKIP_TESTS=1 ./release.sh "说明"` |
| 预演一次（跑门禁 + 打印将写入的说明，不改任何文件） | `./release.sh "说明" --dry-run` |
| 只看当前版本号 | `.venv/bin/python scripts/version.py get` |
| 校验版本号三处一致（含 uv.lock） | `.venv/bin/python scripts/version.py check` |

发版脚本做的事，与**界面右上角**的关系是这条链：`release.sh` 改写 `src/__init__.py` 的
`__version__` → `/api/health` 返回它 → 右上角渲染成「运行中 vX.Y.Z · <短sha>」。
所以**看到的版本号和 GitHub 上那一版永远对得上**，不需要手工同步任何一处。
发布后用 `./stop.sh && ./preview.sh` 重启，右上角就是新版本号。

版本更新说明进两个地方：仓库里的 **[CHANGELOG.md](CHANGELOG.md)**，以及 GitHub 的
[Releases 页](https://github.com/qingcaoyuyang/VoiceScribe/releases)（每次发版自动建）。

> 版本号只认 `src/__init__.py` 一处（`pyproject.toml` 与 `uv.lock` 由脚本一并同步）。手改版本号
> 会被 `tests/test_versioning.py` 拦住 —— 「界面显示一版、代码是另一版」正是这道门禁要防的事。

## 命令行干活（不开网页）

| 命令 | 作用 |
|---|---|
| `uv run python -m src.cli run <音频路径>` | 直接跑一个文件，等效网页上传（**付费**） |
| `uv run python -m src.cli resume <工程ID>` | 断点续跑 |
| `uv run python -m src.cli replay <工程ID>` | 从归档重跑 ④~⑧ 阶段（**零付费**） |
| `uv run python -m src.cli costs` | 付费审计：逐笔云端调用与金额 |
| `uv run python -m src.cli recalibrate <工程ID>` | 用已归档声纹重算认名阈值（零付费） |
| `uv run python -m src.cli serve` | 前台起服务（Ctrl+C 停，调试用） |

## 数据与运维

| 命令 | 作用 |
|---|---|
| `./backup.sh` | 备份数据库（默认不含主密钥；**不含 .env**） |
| `./backup.sh --with-key` | 连同主密钥一起备份；交互式必须完整输入 `yes`，需单独保管 |
| `./backup.sh --with-key --yes` | 非交互/自动化显式确认后带主密钥备份（高危，确认后再执行） |
| `./backup.sh --with-projects` | 连工程音频一起备份 |
| `./restore.sh backups/xxx.tar.gz` | 恢复（先校验再覆盖，覆盖前自动留回滚快照） |
| `./diagnose.sh` | 生成脱敏诊断包 `logs/diag-*.zip` |
| `uv run python scripts/shrink_projects.py --dry-run` | 预演：旧工程能省多少磁盘 |
| `uv run python scripts/shrink_projects.py --apply` | 真删旧版派生音频（只删写死的三类） |
| `uv run python scripts/verify_no_plaintext_embedding.py` | 校验声纹库无明文向量 |

备份/恢复的边界：`.env`（凭据）永不进备份包；`data/.keyfile`（主密钥）默认**不进包**，
需要整机灾备时显式加 `--with-key`。不带密钥的备份更安全，但换机恢复声纹库前必须先恢复
原钥匙串或 `.keyfile`；带密钥的包等同于声纹库钥匙，必须单独保管。`--with-key` 在终端里
必须亲手输入 `yes`；非交互任务没有 `--yes` 会直接拒绝且不生成备份包。

## 排障

| 症状 | 怎么办 |
|---|---|
| **链接打不开** | `./status.sh` 看服务在不在；不在就 `./preview.sh` |
| `./start.sh` 报端口 8787 被占用 | `./status.sh` 看占用者；`./stop.sh` 会兜底清理；或改 `.env` 的 `VS_PORT` |
| `./stop.sh` 说未找到 PID 文件 | 正常，它会按端口兜底清理；看 `./status.sh` 确认 |
| 改完代码没生效 | `./stop.sh && ./preview.sh`（服务不会热重载） |
| 起不来、想看原因 | `tail -20 logs/boot.out`，或 `./diagnose.sh` 出诊断包 |
| 设置页改了阈值/并发没反应 | 部分设置需重启：`./stop.sh && ./preview.sh` |
| `logs/preview.out` | `preview.sh` 启动阶段的输出（start.sh 的屏幕输出记在这里） |

残留进程自查（应该什么都不输出）：

```bash
lsof -nP -iTCP:8787 -sTCP:LISTEN
```

## 常用接口

```bash
curl -s http://127.0.0.1:8787/api/health          # 健康 + 版本 + 队列
curl -s http://127.0.0.1:8787/api/projects        # 工程列表
curl -s http://127.0.0.1:8787/api/settings/costs  # 费用明细
```

## Docker（可选）

```bash
docker compose up -d      # 启动（只绑 127.0.0.1:8787）
docker compose logs -f    # 看日志
docker compose down       # 停止（数据保留在 ./data）
```

## 冷启动（换机器 / 首次使用）

```bash
brew install uv ffmpeg          # 依赖
cp .env.example .env            # 填 4 项凭据：VS_SPEECH_API_KEY / VS_TOS_AK / VS_TOS_SK / VS_TOS_BUCKET
uv run python -m src.cli selftest   # 自检
./preview.sh                    # 起服务并打开浏览器
```
