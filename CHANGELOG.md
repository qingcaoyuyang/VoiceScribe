# 更新日志 · VoiceScribe

本项目每一次代码改动都会发一个版本：版本号写在 `src/__init__.py`（单一事实源），
界面右上角与 GitHub Release 都读它。发版请用 `./release.sh "说明"`，不要手改版本号。


## [0.11.1] - 2026-10-18

紧急修复设置页整页打不开：settings.js 里一个多余的右括号让整个脚本在浏览器里 SyntaxError 报错，左侧 8 个分组、参数表单、搜索框、导入导出全都渲染不出来；同时把三处发版门禁从 node --check 改成按 ES module 解析（旧口径对 .js 走 CommonJS，遇到 import 就放弃，正是这个错能一路发到线上的原因）

### 本次改动

```
 7 files changed, 45 insertions(+), 11 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.11.1`（与本次 Release 对应）


## [0.11.0] - 2026-10-18

设置页补齐三项能力：顶部搜索框跨分组找设置项（不再逐个点开 8 个分组）、新增「导入配置」（走既有校验路，凭据与越界项一律拒收）、磁盘看板列出最大的 10 个工程并可直接点进

### 本次改动

```
 10 files changed, 296 insertions(+), 31 deletions(-)
新增文件 1 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.11.0`（与本次 Release 对应）


## [0.10.0] - 2026-10-18

浅色主题可读性打磨：修复浅色下淡蓝底压白字看不清（待确认高亮/选中句/卡拉OK跟读/阶段进度/设置与画像页签）、色板选中环在浅色卡片上消失的问题；统一工程页「N 段待确认」与点开筛选的计数口径（此前标注 3 条点开只有 2 条）

### 本次改动

```
 7 files changed, 51 insertions(+), 20 deletions(-)
新增文件 1 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.10.0`（与本次 Release 对应）


## [0.9.0] - 2026-10-18

设置页按用途重排为 8 个分组（概览/外观/声纹/纪要/画像/成本/存储/隐私），每项显示默认值并可单点恢复、支持一键恢复出厂默认与导出配置；设置改动写入操作审计；新增深色/浅色主题开关（跟随系统/浅色/深色，记忆在本机，全站顶栏一键切换）；修复全站提示小字字号失效

### 本次改动

```
 17 files changed, 761 insertions(+), 199 deletions(-)
新增文件 2 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.9.0`（与本次 Release 对应）


## [0.8.0] - 2026-10-18

安全加固：入口守卫挡住 DNS rebinding 与跨站写操作，导入包加体积/解压总量闸门，工程 id 白名单

### 本次改动

```
 13 files changed, 324 insertions(+), 82 deletions(-)
新增文件 2 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.8.0`（与本次 Release 对应）


## [0.7.0] - 2026-10-17

实时录制韧性 + 声纹同名防护：上行断流（等包超时 45000081）不再中断录音，自动指数退避重连，重连不成可点「↻ 重试转写」或直接结束，保存后由文件转写补齐逐字稿；新建/改名声纹时同名（含全角、空格、大小写差异）一律拦截并给出「先选他/换名字/合并人员」的行动指引

### 本次改动

```
 11 files changed, 506 insertions(+), 45 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.7.0`（与本次 Release 对应）


## [0.6.6] - 2026-10-15

修复画像页签无法点击（点击回调误把包装对象当 DOM 节点）

### 本次改动

```
 5 files changed, 28 insertions(+), 11 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.6.6`（与本次 Release 对应）


## [0.6.5] - 2026-10-15

标记旧版画像并纳入荣格八功能历史补跑

### 本次改动

```
 6 files changed, 42 insertions(+), 3 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.6.5`（与本次 Release 对应）


## [0.6.4] - 2026-10-15

修复声纹库页面模块语法错误并校正设置页健康检查

### 本次改动

```
 5 files changed, 17 insertions(+), 5 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.6.4`（与本次 Release 对应）


## [0.6.3] - 2026-10-15

修复 Chrome 复用旧声纹库模块缓存导致页面停在检测中的问题

### 本次改动

```
 5 files changed, 5 insertions(+), 4 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.6.3`（与本次 Release 对应）


## [0.6.2] - 2026-10-15

修复声纹库与设置页初始化阻塞，健康探测不再影响页面加载

### 本次改动

```
 5 files changed, 5 insertions(+), 5 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.6.2`（与本次 Release 对应）


## [0.6.1] - 2026-10-15

修复浏览器健康探测无响应时页面无限停在检测中

### 本次改动

```
 4 files changed, 8 insertions(+), 4 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.6.1`（与本次 Release 对应）


## [0.6.0] - 2026-10-15

升级人物画像：荣格八功能推导 MBTI、补充沟通建议并改造页签体验

### 本次改动

```
 11 files changed, 390 insertions(+), 49 deletions(-)
```

### 提交

- feat: add Jung function MBTI derivation (64db5a4)
- docs: 添加荣格 MBTI 画像实现计划 (5df51e5)
- docs: 设计荣格八功能与 MBTI 画像升级 (c546def)

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.6.0`（与本次 Release 对应）


## [0.5.0] - 2026-10-13

逐字稿交互打磨 + 工程合并（T-209~T-212）：单击一句只播放不再跳屏（列表停在当前位置）；「不可建库」等标记并入姓名行省一行高度；双击改字不再先从头播一遍（230ms 单击判别窗口）；新增「合并工程」：列表页选多个工程排序后合并成一个新工程——音频 ffmpeg 拼成一条、逐字稿时间平移全局重编号、已确认的认名结论原样带走、说话人编号跨工程不撞号、声纹样本拷贝留档但绝不影响中心向量，失败整体回滚源工程无损，纪要在新工程重新生成

### 本次改动

```
 15 files changed, 356 insertions(+), 27 deletions(-)
新增文件 2 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.5.0`（与本次 Release 对应）


## [0.4.1] - 2026-10-13

修复「待确认」筛选少显示一行的 bug：虚拟列表二分查找把未测量行高度当 0，首帧漏挂第一行且永不恢复（标 3 条只显示 2 条）；未测量行回落到估算高度，并加 T-208 回归测试钉住

### 本次改动

```
 5 files changed, 25 insertions(+), 4 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.4.1`（与本次 Release 对应）


## [0.4.0] - 2026-10-13

阅读态标点齐全：词级渲染把整句标点回贴到每个词 span（此前阅读态缺标点、编辑一句后全篇才出现）；波形点哪播哪：region 点击不再拦截，波形任意位置精确 seek，且点某个词直接从该词时刻播放；待确认闭环：头部「N 段待确认」可点击直接筛选，新增「无需识别」终局状态（旁听者/路人不建档、不算待确认，工程可正常定稿），整组卡片/单句✎弹窗/批量条/编码区间改派四个入口齐全且支持 Cmd+Z 撤销；页脚「当前显示 N 句」随筛选联动

### 本次改动

```
 18 files changed, 257 insertions(+), 36 deletions(-)
新增文件 1 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.4.0`（与本次 Release 对应）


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
