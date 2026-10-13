# 更新日志 · VoiceScribe

本项目每一次代码改动都会发一个版本：版本号写在 `src/__init__.py`（单一事实源），
界面右上角与 GitHub Release 都读它。发版请用 `./release.sh "说明"`，不要手改版本号。


## [0.3.6] - 2026-10-13

新增 AGENTS.md 把「每次改代码都发版」写成长期约定（含门禁、重启、交付口径），并用测试钉住不被删

### 本次改动

```
 4 files changed, 17 insertions(+), 3 deletions(-)
新增文件 1 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.3.6`（与本次 Release 对应）


## [0.3.5] - 2026-10-13

文档口径与版本号门禁收尾：README/COMMANDS 说明改为四处同步（含 uv.lock）

### 本次改动

```
 5 files changed, 11 insertions(+), 9 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.3.5`（与本次 Release 对应）


## [0.3.4] - 2026-10-13

版本号门禁补上 uv.lock（此前锁文件里还留着 0.1.0，与界面/Release 对不上）

### 本次改动

```
 5 files changed, 66 insertions(+), 5 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.3.4`（与本次 Release 对应）


## [0.3.3] - 2026-10-13

CI 修复：阈值正好压线的用例拆成独立边界用例，档位与实现算出的 float32 点积自洽（消除 macOS/Linux BLAS 差异导致的假红）

### 本次改动

```
 3 files changed, 32 insertions(+), 8 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.3.3`（与本次 Release 对应）


## [0.3.2] - 2026-10-13

CI 修复：阈值边界用例改用真实点积判档（跨平台浮点一致）；干净克隆下缺少 data/e2e-sample 的用例改为 skip 而非 error

### 本次改动

```
 4 files changed, 28 insertions(+), 6 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.3.2`（与本次 Release 对应）


## [0.3.1] - 2026-10-13

建立发版纪律：新增 ./release.sh 一条命令发版（门禁 → 版本号 → 更新说明 → tag → GitHub Release）；界面右上角版本号与 GitHub 上那一版一一对应，并带提交短 sha

### 本次改动

```
 4 files changed, 40 insertions(+), 7 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.3.1`（与本次 Release 对应）

## [0.3.0] - 2026-10-13

**首次发布到 GitHub，并建立「每次改动都发版」的纪律。**

把仓库名定为 `VoiceScribe`，建为**私有库**（`docs/` 里有火山账号开通记录与一批真实会议名，
不适合公开），并补上一条发版命令 `./release.sh "说明"`：跑门禁 → bump 版本号 → 追加本文件
→ 提交 → 打 tag → 推送 → 建 GitHub Release。界面右上角的版本号从此与 GitHub 上那一版一一对应，
并且多带一段提交短 sha（形如 `运行中 v0.3.0 · 397059b`）—— 不用再猜「我推的是不是这一份」。

### 本次之前已完成的全部内容（按交付顺序）

- 8 阶段流水线：解析 → TOS 中转 → 云端转写（火山豆包录音文件识别 2.0）→ 入库 → 切片 →
  本地声纹提取 → 认名比对 → 云端副本清理；断点续跑与从归档零付费重跑。
- 声纹：sherpa-onnx + CAM++（192 维，Mac CPU 本地推理），时长加权中心 + 确认时增量写回，
  认名三档阈值（自动认名 / 候选待确认 / 新说话人），全库匹配排行与「重新认名」全工程匹配分析。
- 逐字稿工作台：双击改字、音频双向跟随、按说话人筛选、批量改派、按编码区间批量改派、撤销。
- 声纹库：跨工程共用、合并 / 重命名 / 备注 / 颜色 / 重算中心 / 归档，声纹加密落库 + 一键抹除。
- 人物画像：跨工程汇总发言推断性格（MBTI 百分比，可纠正）/ 沟通风格 / 价值主张 / 金句沉淀 /
  观点时间线；八维雷达图、长期积累自动更新、逐版审计（喂给模型的内容与模型返回原文可查）。
- 会议纪要：一版 = 详细纪要 + 简洁纪要两份 md 资产，版本清单 + 每版审计，模型可选。
- 实时录制：麦克风采集 + 火山流式语音识别 2.0（`/ws/realtime`），录完保存为工程走同一套流水线。
- 运维：单进程单端口（8787）、`preview.sh` 一键起并开预览、备份 / 恢复 / 脱敏诊断包、费用看板、
  月度预算提示、磁盘看板与保留策略。

### 本次新增

- `release.sh`：一条命令发版（门禁 → 版本号 → CHANGELOG → tag → Release）。
- `scripts/version.py`：版本号单一事实源读写 + `check`（防止两处漂移）。
- `CHANGELOG.md`：本文件，版本更新说明的台账（最新版本在最上）。
- `/api/health` 新增 `git_rev` 字段；界面右上角与设置页显示 `vX.Y.Z · <短sha>`。
- `tests/test_versioning.py`：版本号一致性、前端展示、发版脚本、CHANGELOG 顺序共 6 条门禁。
- `.github/workflows/ci.yml`：每次 push / PR 自动跑 ruff + mypy + 前端语法 + 凭据扫描 + 全量回归。

### 校验

- 门禁：ruff / mypy（77 文件）/ node --check（13 个 JS）/ 凭据扫描 / `pytest 378 passed`（较基线 +6）。
- 界面版本：右上角显示 `v0.3.0`（与本次 Release 对应）。
