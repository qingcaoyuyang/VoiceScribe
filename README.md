# VoiceScribe · 录音转写与说话人识别工作台

> 上传录音/视频 → 云端转写逐字稿（火山豆包录音文件识别 2.0）→ 本地声纹分离与认名
> （sherpa-onnx + CAM++，Mac CPU 本地推理）→ 浏览器里逐字稿与音频双向跟随播放。
> 单进程、单端口（8787）、SQLite 存储，`./preview.sh` 一键起并开预览、`./stop.sh` 停，不留任何后台服务。

VoiceScribe is a local-first transcription and speaker-diarization workbench. It combines
Volcengine Doubao ASR with local sherpa-onnx CAM++ voiceprint matching, stores transcripts
and voiceprints in SQLite, and runs as a single process on port 8787. Licensed under MIT.

仓库：[qingcaoyuyang/VoiceScribe](https://github.com/qingcaoyuyang/VoiceScribe)。
当前版本以 `src/__init__.py` 的 `__version__` 为唯一事实源；界面右上角与 GitHub Release
始终读取同一版本号，不在文档里另写一份。

## 快速开始

```bash
cd VoiceScribe

# 1. 首次使用：配置凭据（.env 已 gitignore，绝不入库）
cp .env.example .env
#    编辑 .env，填入 4 项：VS_SPEECH_API_KEY / VS_TOS_AK / VS_TOS_SK / VS_TOS_BUCKET

# 2. 环境自检（ffmpeg / 模型 / 凭据 / 依赖，缺哪项报哪项）
uv run python -m src.cli selftest

# 3. 启动（后台运行，写 PID 文件，健康探测通过后自动打开浏览器）
./preview.sh
#    或改用 ./start.sh，只起服务不开浏览器

# 4. 停止 / 查看状态
./stop.sh
./status.sh
```

依赖：macOS（Apple Silicon 验证）+ [uv](https://docs.astral.sh/uv/) + ffmpeg（`brew install uv ffmpeg`）。
Python 3.12 与全部依赖由 `uv sync` 自动管理；声纹模型（CAM++ ONNX，28MB）已内置在 `data/models/`，无需下载。

## 使用流程

从首页 **🎙️ 录音** 进 `record.html`。录制页默认只录音，不连接实时转写；需要预览文字时可手动开启，
也可先选择系统默认、USB 或已配对蓝牙麦克风。实时转写断线、鉴权失败或服务异常不会停止录音。
点击「结束」后先进入原音试听与裁剪，支持首尾裁剪和多个中间删除区；只有点击
「确认并生成工程」后才创建工程并执行文件转写。

- 工程音频默认 WAV，也可选择 MP3；MP3 码率在设置页选择 `32 / 64 / 96 / 128 kbps`（默认 64）。
- 实时转写**只出字、不出说话人名**；谁在说要等工程生成后的声纹比对。
- 关闭听剪弹窗不会创建或删除工程，录音草稿仍保留在浏览器中，可继续听剪或丢弃。
- 如果浏览器暂时无法使用录音缓存，页面会继续录制，并只在录音台内提示“临时内存缓存”，
  不再弹出结构异常提示；此时完成前不要刷新或关闭页面。

1. **上传**：首页拖入音频/视频（mp3/m4a/wav/mp4/mov 等；视频自动分离音轨）。支持中文文件名与空格。
2. **等待处理**：8 阶段流水线实时进度（SSE）——解析 → TOS 中转上传 → 云端转写（付费）→ 入库 →
   切片 → 本地声纹提取 → 认名比对 → 清理云端副本。20 分钟录音约 3~4 分钟、约 ¥0.26。
3. **标注**：工程页显示说话人卡片（自动认名 / 候选待确认 / 新说话人 三态，候选附百分比）。
   点「确认身份 / 建档」进入统一工作台：可按姓名模糊检索、查看全库声纹排行并试听比较；
   有合适的人直接确认身份，没有就当场新建人员声纹档案。无需识别、撤销认名与拆分收在次要操作区。
4. **跟随播放**：逐字稿按时间线排列，点任意一句音频跳过去；播放时高亮跟随；可按说话人筛选。
   手动翻看其他位置后，点播放器上的「回到播放」即可强制滚回当前句并恢复自动滚动。
   多人混聊被识别成同一个编号时，勾选属于另一个人的句子，点「拆成新说话人」即可拆出未认名新组，
   再走统一认名工作台继续确认；操作可 `Cmd + Z` 撤销。
5. **声纹库**：全局共用（`speakers.html`）。下次任何新录音里出现同一个人 → 自动认名或给出候选百分比。
   支持重命名/备注/颜色、合并（同人两份档案）、重算中心、归档（软删除）。
   卡片上的 **🧠 人物画像** 会跨工程汇总这个人的发言，先分析荣格八功能，再由功能栈推导性格倾向（MBTI 百分比，可纠正）／
   沟通风格／价值主张／金句沉淀／观点时间线。金句是**逐字原文**且能点「回听」跳回当时那句话，
   每次重新生成会**累积**已沉淀的金句；md 资产存在 `data/profiles/`。

   > 画像只依据**发言文本**推断，给百分比与置信度，不做临床诊断；语料不足（<20 句或 <3 分钟）
   > 时只出本地统计、不调模型一分钱不花。详见 `docs/06`。

   页面顶部还有**人物画像总览**：每人「已最新 / 待更新（说清为什么）/ 未生成 / 语料不足」一屏看完，
   带「一键补跑历史」（语料不足的人不排队、不花钱）。画像与纪要现在都先进入顶栏任务坞的
   **「待生成」**：画像会列出该人来自哪几个工程及各自句数，你查看费用区间后可逐项「确认生成」，
   或在顶部「一键生成全部」。只有已完成或已定稿工程才会进入候选；待确认工程不会提前出现。
   每项都可单独「取消」，也可「全部取消」；取消不会删除已有纪要或画像，也不会扣费，
   之后有新工程或新增确认语料时会自动重新出现。
   弹出的人像页按「总览 / 荣格与 MBTI / 沟通方式 / 证据沉淀 / 版本与审计」分栏；荣格页先展示主导、
   辅助、第三、劣势功能栈，再展开八功能证据，并显示四轴百分比。表达页以**八维雷达图**打头（同一张图上叠上一版虚线），每维都能展开看「本地词表基线 /
   大模型分」两个数并点「回听」核对原话；**版本清单**一行一版，每行有「审计」直达当次喂给模型的
   内容和模型返回的原文。工程详情页的发言人卡片上也有「🧠 画像」入口。

## 数据安全与隐私

- **本地优先**：音频、逐字稿、声纹库、DB 全部在 `data/`（已 gitignore）。声纹提取纯本地 CPU，不出网。
- **云端只有转写**：录音经 TOS 私有桶中转（预签名 URL，1 小时过期），转写完成**立即删除云端副本并确认 404**；
  TOS 桶另配 1 天生命周期规则兜底。设置页可手动重试清理（`POST /api/settings/tos-cleanup`）。
- **凭据**：只存 `.env`（0600 权限）；日志与 API 全程脱敏（`1111***` / `AKLT***`），预签名 URL 打码后才进日志。
- **备份**：拷走 `data/` + `.env` 即完整备份（含声纹库）。工程也可在页面导出 `.vsproj` 单文件。

## 费用

- 云端转写：豆包录音文件识别 2.0，约 **¥0.0133/分钟**（20 分钟会议 ≈ ¥0.27）。声纹部分零费用（本地）。
- 实时转写（默认关闭）：豆包流式语音识别，**¥1.0/小时**，按实际上行音频时长（暂停不计费）。
  默认纯录音不上传、不产生流式费用；听剪确认并生成工程后，音频再按录音文件识别的
  0.8 元/小时计一次（要再走一遍转写才能进逐字稿），**不做抵扣**。
- 断点续跑/重跑 ④~⑧ 阶段**不重复付费**（云端结果已归档在工程目录 `asr_raw.json`，自动复用）。
- 审计：`uv run python -m src.cli costs` 或设置页「费用」卡片，逐笔记录每次云端调用。

## 常用命令

> 完整清单（含排障、备份恢复、命令行干活）见 **[COMMANDS.md](COMMANDS.md)**。

```bash
./preview.sh                        # 起服务 + 打开浏览器（幂等，推荐）
./start.sh                          # 只起服务，不开浏览器（幂等：已在跑则提示）
./stop.sh                           # 停止（优雅退出+端口兜底清理）
./status.sh                         # 状态：PID/端口/健康/队列/最近日志

uv run python -m src.cli selftest   # 环境自检
uv run python -m src.cli run <音频>  # 命令行直跑一个文件（等效网页上传）
uv run python -m src.cli replay <pid>   # 从归档重跑 ④~⑧（零付费）
uv run python -m src.cli resume <pid>   # 断点续跑
uv run python -m src.cli costs          # 付费审计

uv run pytest tests -q              # 全量测试（条数以 --collect-only 为准，离线）
uv run ruff check src tests scripts # 静态检查
uv run mypy src                     # 类型检查（strict）
```

## 发版

**每次对代码做了编辑，都发一个版本到 GitHub**（版本号 = 界面右上角显示的那个）：

```bash
./release.sh "这次改了什么"        # 一条命令：门禁 → 版本号 → 更新说明 → 提交 → tag → 推送 → Release
./release.sh minor "新增了什么"    # 版本号 0.3.x → 0.4.0（默认是 +patch）
```

它同时更新四处且保证一致：`src/__init__.py`（唯一事实源，界面右上角读它）、`pyproject.toml`、
`uv.lock`、[CHANGELOG.md](CHANGELOG.md)。线上版本说明见
[Releases](https://github.com/qingcaoyuyang/VoiceScribe/releases)。
细节与排障见 [COMMANDS.md](COMMANDS.md) 的「发版到 GitHub」一节。

## Docker 运行（可选）

```bash
# 前置：Docker Desktop 已启动；.env 已配置；data/models/ 里有 ONNX 模型（随项目自带）
docker compose up -d        # 构建并启动（单容器，只绑 127.0.0.1:8787）
docker compose logs -f      # 看日志
docker compose down         # 停止（数据保留在 ./data 卷）
```

容器与本地运行共享同一个 `./data` 卷（SQLite + 工程 + 声纹库），二者不要同时跑。
注意：容器内 ffmpeg 已内置；CAM++ 模型通过卷挂载进容器，无需联网下载。

⚠️ **默认只绑 `127.0.0.1`，不要随手改成 `VS_HOST=0.0.0.0`**：容器端口一旦对局域网开放，
任何能连上这台机器的人都能读工程、删工程、改声纹 —— 这套服务**没有登录与鉴权**，
它设计上就是本机单人工具。真要给同事看，请在 `.env` 里显式声明 `VS_ALLOWED_HOSTS=你的IP`
（入口守卫会按它放行），并自行确保网络可信。

## 排障

| 症状 | 处理 |
|---|---|
| `./start.sh` 报端口占用 | `./status.sh` 看占用者；`./stop.sh` 兜底清理；或改 `.env` 的 `VS_PORT` |
| 自检报缺凭据 | 按提示补 `.env` 对应键（只报键名，不回显已有值） |
| 云端转写失败 | 工程页点「重试」：从失败阶段续跑，已有归档不重复付费 |
| 认名结果不对 | 单句改派 / 撤销认名 / 合并档案 / 设置页调阈值（threshold_high/low） |
| 日志在哪 | `logs/voicescribe.log`（滚动）；`tail -f` 实时看 |
| 数据库损坏 | 停服后用 `sqlite3 data/voicescribe.db "PRAGMA integrity_check"` 检查 |

## 目录结构

```
VoiceScribe/
├── src/            # 后端：api（路由）/ pipeline（8 阶段）/ voice（声纹）/ cloud（火山）/ storage
├── web/            # 前端：纯 HTML/CSS/JS，无构建步骤，FastAPI 静态托管
├── tests/          # 测试集（离线为主；付费用例打 cloud 标记；条数以 --collect-only 为准）
├── scripts/        # p4_perf.py 性能对标 / recalibrate.py 阈值复校 / check_no_secrets.py
├── docs/           # 00 凭据验证 / 01 架构设计 / 02 全局计划 / 03 MVP 详细计划
├── data/           # 运行数据（gitignore）：DB / 工程 / 声纹库 / 模型
├── COMMANDS.md     # 命令速查（起服务 / 停服 / 排障 / 备份恢复，照抄即可）
├── preview.sh start.sh stop.sh status.sh
├── Dockerfile docker-compose.yml .dockerignore
└── .env            # 凭据（gitignore；模板见 .env.example）
```

## 技术要点

- **转写**：豆包录音文件识别 2.0（`volc.seedasr.auc`，ssd_version=300 多人分离），热词以声纹库人名自动反哺
  （`request.context`，不设 language 键，避免与热词冲突——C9 决策）。
- **声纹**：阿里 3D-Speaker CAM++（Apache 2.0，192 维）经 sherpa-onnx 在 Mac CPU 推理；RTF≈0.006；
  库内采用「时长加权中心 + 确认时增量写回」，认名三档阈值：≥0.80 自动认名，0.62~0.80 候选待确认，<0.62 新说话人。
- **架构**：单进程单端口 + SQLite（WAL），无 Redis/Celery/向量库/PyTorch——快速启停、易备份、易容器化。
