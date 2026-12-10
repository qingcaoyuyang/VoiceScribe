# 更新日志 · VoiceScribe

本项目每一次代码改动都会发一个版本：版本号写在 `src/__init__.py`（单一事实源），
界面右上角与 GitHub Release 都读它。发版请用 `./release.sh "说明"`，不要手改版本号。


## [0.32.0] - 2026-12-10

确认时自动拦下不像本人的声音入库并弹窗逐句试听改判；清洗弹窗按来源会议聚合离群样本，支持一键剔除整场

### 本次改动

```
 11 files changed, 353 insertions(+), 35 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.32.0`（与本次 Release 对应）


## [0.31.0] - 2026-12-10

声纹清洗增加待确认/已确认状态：每条样本可点「确认是本人」，确认后落库并从待确认清单里消掉，默认不显示已确认（勾「显示已确认」可复查/撤销）；确认或剔除后不再跳回列表顶部

### 本次改动

```
 13 files changed, 252 insertions(+), 29 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.31.0`（与本次 Release 对应）


## [0.30.1] - 2026-12-10

修掉声纹库卡片中间大片空白（全局 .empty 样式撞名把无备注那一行撑到 92px 高）以及顶部本人色条漏成四边彩框的问题

### 本次改动

```
 5 files changed, 26 insertions(+), 12 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.30.1`（与本次 Release 对应）


## [0.30.0] - 2026-12-10

声纹库改成一人一张卡片（搜索/排序/画像状态筛选，画像总览不再重复列人）；清洗弹窗每条样本后面直接带「剔除/改判给…/已核对」，并修掉勾选后底部仍显示已选 0 条的问题

### 本次改动

```
 7 files changed, 510 insertions(+), 126 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.30.0`（与本次 Release 对应）


## [0.29.0] - 2026-12-10

声纹库清洗：体检档案是否被写脏（离群样本、是否混进两个人、动手前预览），逐条勾选后剔除或改判归属；自动入库加离群闸门

### 本次改动

```
 12 files changed, 501 insertions(+), 9 deletions(-)
新增文件 2 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.29.0`（与本次 Release 对应）


## [0.28.0] - 2026-11-27

修复重新认名后短句与无需识别残留导致说话人筛选只显示少数句子，统一逐句处理作用域与全量恢复流程

### 本次改动

```
 11 files changed, 203 insertions(+), 67 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.28.0`（与本次 Release 对应）


## [0.27.1] - 2026-11-26

完善无需识别恢复提示，明确全量重认与整组确认的差异

### 本次改动

```
 6 files changed, 11 insertions(+), 6 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.27.1`（与本次 Release 对应）


## [0.27.0] - 2026-11-26

整组确认身份时恢复无需识别残留，修正说话人卡片代表状态与提示

### 本次改动

```
 11 files changed, 171 insertions(+), 26 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.27.0`（与本次 Release 对应）


## [0.26.0] - 2026-11-26

重新认名支持全量恢复与无需识别回滚；逐句检测组内混入的已建档人员并可确认拆出

### 本次改动

```
 15 files changed, 657 insertions(+), 56 deletions(-)
新增文件 1 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.26.0`（与本次 Release 对应）


## [0.25.0] - 2026-11-23

修复认名弹窗在整组无可建库片段时隐藏声纹库的问题：全库兜底列出并标注未比对，可直接指认已有人员，不再被迫重复建档

### 本次改动

```
 9 files changed, 126 insertions(+), 26 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.25.0`（与本次 Release 对应）


## [0.24.0] - 2026-11-06

待生成画像只保留可生成项并自动合并新工程，工程页支持快速确认匹配并修复说话人逐句筛选

### 本次改动

```
 13 files changed, 558 insertions(+), 39 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.24.0`（与本次 Release 对应）


## [0.23.0] - 2026-11-06

录音页全新控制台设计并消除录音缓存误报，待生成任务支持取消且仅在工程完成后出现

### 本次改动

```
 25 files changed, 1057 insertions(+), 218 deletions(-)
新增文件 1 个
```

### 提交

- feat: require trim confirmation before project creation (6014955)
- feat: add post-recording trim editor (609293a)
- feat: make realtime transcription optional and failure-isolated (e38d820)
- feat: add recording device picker and workbench (bb220ca)
- feat: expose recording MP3 bitrate setting (ae1902b)
- feat: support WAV and MP3 recording storage (fa69ef4)
- feat: add recording trim model (e546a43)
- docs: plan recording workbench implementation (6f9e8c4)
- docs: design recording workbench workflow (56a836b)

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.23.0`（与本次 Release 对应）


## [0.22.1] - 2026-11-03

待生成任务未配置模型单价时明确提示费用无法估算

### 本次改动

```
 7 files changed, 33 insertions(+), 7 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.22.1`（与本次 Release 对应）


## [0.22.0] - 2026-11-03

新增待生成中心、统一认名、播放回定位与手工拆分

### 本次改动

```
 23 files changed, 860 insertions(+), 262 deletions(-)
新增文件 4 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.22.0`（与本次 Release 对应）


## [0.21.1] - 2026-10-28

新增 macOS 双击启动器，一键启动并打开 VoiceScribe

### 本次改动

```
 3 files changed, 3 insertions(+), 3 deletions(-)
新增文件 1 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.21.1`（与本次 Release 对应）


## [0.21.0] - 2026-10-25

完成会议知识闭环：逐字稿云端索引、跨会议语义问答、证据图谱与索引管理

### 本次改动

```
 29 files changed, 2395 insertions(+), 600 deletions(-)
新增文件 4 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.21.0`（与本次 Release 对应）


## [0.20.2] - 2026-10-25

重构会议知识为 AI 检索与知识图谱双页签，优化窄屏证据到回答路径

### 本次改动

```
 15 files changed, 1075 insertions(+), 296 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.20.2`（与本次 Release 对应）


## [0.20.1] - 2026-10-24

优化任务坞稳定更新与失败提示，重构图谱检索工作台

### 本次改动

```
 16 files changed, 661 insertions(+), 315 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.20.1`（与本次 Release 对应）


## [0.20.0] - 2026-10-24

完成命令面板与证据关系图增强：新增全站快捷入口、同句/同章知识图谱与证据回跳

### 本次改动

```
 14 files changed, 993 insertions(+), 88 deletions(-)
新增文件 2 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.20.0`（与本次 Release 对应）


## [0.19.4] - 2026-10-24

优化后台任务收纳文案，无运行任务时显示最近任务记录数量

### 本次改动

```
 5 files changed, 13 insertions(+), 15 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.19.4`（与本次 Release 对应）


## [0.19.3] - 2026-10-24

修复后台任务抽屉初始化异常，统一任务清单现已可展开查看最近记录

### 本次改动

```
 7 files changed, 47 insertions(+), 8 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.19.3`（与本次 Release 对应）


## [0.19.2] - 2026-10-24

统一全站后台任务清单，章节、纪要、画像等任务可立即查看并保留历史

### 本次改动

```
 12 files changed, 133 insertions(+), 53 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.19.2`（与本次 Release 对应）


## [0.19.1] - 2026-10-23

标记旧版按停顿生成的章节并引导重新整理，避免与新语义章节混淆

### 本次改动

```
 7 files changed, 25 insertions(+), 7 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.19.1`（与本次 Release 对应）


## [0.19.0] - 2026-10-23

完成后台语义章节与会议侧栏重构：章节按整篇理解并显示真实进度，筛选器固定与逐字稿自适应窗口

### 本次改动

```
 22 files changed, 926 insertions(+), 256 deletions(-)
新增文件 3 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.19.0`（与本次 Release 对应）


## [0.18.3] - 2026-10-23

澄清本地问答与 Viking 语义增强边界，并修复实时录音 IndexedDB 缓存自愈

### 本次改动

```
 9 files changed, 224 insertions(+), 80 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.18.3`（与本次 Release 对应）


## [0.18.2] - 2026-10-23

修复 Viking 知识库 API Key 鉴权失败：自动识别绑定项目，并支持配置地域与 Endpoint

### 本次改动

```
 13 files changed, 435 insertions(+), 70 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.18.2`（与本次 Release 对应）


## [0.18.1] - 2026-10-23

修正 Viking 知识库鉴权诊断与配置流程：不再写死库名，支持先列库后填 Key，并区分 API Key 与 AK/SK 错误

### 本次改动

```
 16 files changed, 411 insertions(+), 80 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.18.1`（与本次 Release 对应）


## [0.18.0] - 2026-10-23

接入火山 Viking 知识库连接、测试与语义检索

### 本次改动

```
 19 files changed, 951 insertions(+), 68 deletions(-)
新增文件 3 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.18.0`（与本次 Release 对应）


## [0.17.1] - 2026-10-23

修复知识库首次打开 500，并补充解决什么问题、适用场景与证据边界说明

### 本次改动

```
 10 files changed, 143 insertions(+), 10 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.17.1`（与本次 Release 对应）


## [0.17.0] - 2026-10-23

完成 B 迭代：全站任务进度、跨工程检索、章节摘要、引用问答、实体关联与多样本声纹治理

### 本次改动

```
 27 files changed, 1193 insertions(+), 122 deletions(-)
新增文件 7 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.17.0`（与本次 Release 对应）


## [0.16.18] - 2026-10-22

新增后台任务真实进度与双语重新生成：翻译按句显示、完成自动刷新，纪要与画像统一进度

### 本次改动

```
 26 files changed, 1106 insertions(+), 109 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.18`（与本次 Release 对应）


## [0.16.17] - 2026-10-22

新增火山专用机器翻译引擎，保留大模型翻译与自动回退

### 本次改动

```
 15 files changed, 649 insertions(+), 94 deletions(-)
新增文件 3 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.17`（与本次 Release 对应）


## [0.16.16] - 2026-10-22

同步全面审计与双语翻译研究的最终验证基线

### 本次改动

```
 5 files changed, 12 insertions(+), 9 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.16`（与本次 Release 对应）


## [0.16.15] - 2026-10-22

完成双语翻译质量、费用、速度与语气词展示优化

### 本次改动

```
 15 files changed, 292 insertions(+), 57 deletions(-)
新增文件 2 个
```

### 提交

- docs: 补充四项暂缓功能的价值成本与风险 (4e5c2f9)

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.15`（与本次 Release 对应）


## [0.16.14] - 2026-10-22

完成 A2：键盘审校、双语逐字稿与 Markdown 导出

### 本次改动

```
 24 files changed, 705 insertions(+), 96 deletions(-)
新增文件 7 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.14`（与本次 Release 对应）


## [0.16.13] - 2026-10-22

完成 A1：备份确认、上传与费用可信度、可访问性和窄屏体验

### 本次改动

```
 19 files changed, 1131 insertions(+), 213 deletions(-)
新增文件 2 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.13`（与本次 Release 对应）


## [0.16.12] - 2026-10-22

完成全面审计修复与体验优化：强化数据安全、长内容、画像/纪要费用与窄屏可用性

### 本次改动

```
 62 files changed, 2497 insertions(+), 316 deletions(-)
新增文件 1 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.12`（与本次 Release 对应）


## [0.16.11] - 2026-10-21

新增 AI 接管手册与 Graphify 代码图谱，修复数据库表完整性校验，并清理文档中的版本/测试数漂移

### 本次改动

```
 9 files changed, 27 insertions(+), 9 deletions(-)
新增文件 2 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.11`（与本次 Release 对应）


## [0.16.10] - 2026-10-21

撤销认名后右侧说话人栏：未认名的「说话人 N」卡不再被栏顶待办条挤出栏外，静止状态就完整可见；栏顶只留一行摘要，Cmd+Z 撤销也会把卡定位出来

### 本次改动

```
 8 files changed, 159 insertions(+), 48 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.10`（与本次 Release 对应）


## [0.16.9] - 2026-10-21

栏顶「还有未认名的句子」定位条：每个按钮标明编号与句数（不再出现两个同名按钮），并说明点一下会跳到对应卡片

### 本次改动

```
 4 files changed, 10 insertions(+), 5 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.9`（与本次 Release 对应）


## [0.16.8] - 2026-10-21

撤销认名后右侧说话人栏：未认名的卡会自动提到栏顶、滚到眼前并闪两下，栏内滚动条常驻可见 —— 「找不到说话人 2」彻底解决；切回标签页自动刷新

### 本次改动

```
 6 files changed, 191 insertions(+), 11 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.8`（与本次 Release 对应）


## [0.16.7] - 2026-10-21

页面「卡在旧版本」的兜底提示：后端重启后，一直开着的标签页会在 30 秒内自己发现「服务已更新」，底部弹出「立即刷新」横幅（点一下硬刷新即可），根治反复出现的「打开还是原来的网页」

### 本次改动

```
 6 files changed, 49 insertions(+), 3 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.7`（与本次 Release 对应）


## [0.16.6] - 2026-10-21

撤销认名后右侧会补出一张「说话人 N」卡（虚线边框）：可直接给这批未认名的句子认名/建档、标为无需识别，且只作用于这批句子；行内「重新认名」也会单独列出它们。另修复：单句「撤销认名」此前会误清整组几百句的认名结果

### 本次改动

```
 12 files changed, 419 insertions(+), 86 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.6`（与本次 Release 对应）


## [0.16.5] - 2026-10-20

工程清单页把标签/状态/视图并成一行（竖线分隔），标签自动配色（存量标签启动时补齐），卡片上标签紧跟状态不再单独占一行，新增「按标签」分组视图且分组可折叠并记住状态

### 本次改动

```
 13 files changed, 593 insertions(+), 48 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.5`（与本次 Release 对应）


## [0.16.4] - 2026-10-20

修复两处影响使用的问题：①逐字稿说话人颜色与右侧卡片颜色不一致（实时录制和上传录音都受影响，第2个人起就对不上）；②A、B被认成同一人后，把B的发言「撤销认名」会导致「说话人2」在右侧清单与「重新认名」里都消失——现在可一键把未认名的句子「独立成新说话人」并继续认名，卡片/匹配分析/弹窗三处都会提示混组

### 本次改动

```
 11 files changed, 298 insertions(+), 37 deletions(-)
新增文件 1 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.4`（与本次 Release 对应）


## [0.16.3] - 2026-10-19

提示词弹层编辑器：打开时定位到开头（此前 3000+ 字模板一进弹层直接甩到文末），修 AI 交互记录中「简洁纪要」用途不显示中文名

### 本次改动

```
 4 files changed, 18 insertions(+), 6 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.3`（与本次 Release 对应）


## [0.16.2] - 2026-10-19

设置里保存的纪要提示词现在改完立即生效（此前要重启服务才生效）；设置页的提示词改成弹层大编辑器，可查看内置默认原文

### 本次改动

```
 12 files changed, 246 insertions(+), 11 deletions(-)
新增文件 1 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.2`（与本次 Release 对应）


## [0.16.1] - 2026-10-18

工程页筛选行严格一行：搜索框宽度随窗口变化、标签区横向滚动；修复按钮文字被挤成两行 / 下拉项文案被覆盖 / 搜索框未套主题

### 本次改动

```
 5 files changed, 43 insertions(+), 13 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.1`（与本次 Release 对应）


## [0.16.0] - 2026-10-18

工程页头改两行布局：导出/更多收进下拉、双击标题改名、删除工程移回列表页；术语表升级为全系统共用一张表（含历史工程热词自动迁移）

### 本次改动

```
 21 files changed, 636 insertions(+), 212 deletions(-)
新增文件 3 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.16.0`（与本次 Release 对应）


## [0.15.0] - 2026-10-18

工程详情页头再收紧：状态与全部动作按钮并入工程名右侧同一行（取消「更多」菜单，11 个按钮全部平铺）、分离质检与工程信息改成按钮弹窗（面板内操作后可就地刷新）、搜索框并入标签筛选行、返回按钮加高做到与标题等高

### 本次改动

```
 8 files changed, 197 insertions(+), 129 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.15.0`（与本次 Release 对应）


## [0.14.1] - 2026-10-18

工程详情页窄屏页头重排：「返回」与状态标签单独一行，工程名不再被截断成『…』，顶栏按钮不再被压成竖排单字

### 本次改动

```
 4 files changed, 6 insertions(+), 3 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.14.1`（与本次 Release 对应）


## [0.14.0] - 2026-10-18

工程详情页排版重做：顶部动作按钮收进「更多」菜单不再折行、说话人栏可一键收起（会记住选择）、逐字稿可视高度加大、分离质检与工程信息改为逐字稿下方的折叠面板

### 本次改动

```
 6 files changed, 180 insertions(+), 30 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.14.0`（与本次 Release 对应）


## [0.13.1] - 2026-10-18

修复给工程或声纹贴一个已被删掉的标签时报 500「服务内部错误」：现在会忽略这个不存在的标签，其余标签照常保存（常见于开了两个标签页、其中一个页删掉标签后回另一个页保存）

### 本次改动

```
 7 files changed, 108 insertions(+), 3 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.13.1`（与本次 Release 对应）


## [0.13.0] - 2026-10-18

新增工程标签与三种列表视图（卡片/清单/按月份分组），工程可打标签并在列表页按标签筛选；新增两份计划文档：docs/07 产品化与发行计划（首启配置引导，暂不开发）、docs/08 工程同步与百度网盘绑定方案（含百度开放平台三条硬限制与授权前置说明）

### 本次改动

```
 14 files changed, 563 insertions(+), 26 deletions(-)
新增文件 4 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.13.0`（与本次 Release 对应）


## [0.12.0] - 2026-10-18

声纹库三项升级：配色不再只有 10 色循环，改为按人眼可分辨度自动挑色（25 人时最坏色差从 6.63 提到 12.18，颜色不再撞车），声纹库右上角新增「重新配色」可一键重排；声纹档案新增性别（必填）／生日／爱好，画像分析会把它当作本人自述事实纳入；声纹库新增标签管理，新建/编辑声纹时可建标签、贴标签、删标签，库页顶部可按标签筛选，找人不翻长列表（标签也会跟着 .vsproj 工程包一起走，换机器不丢）。

### 本次改动

```
 21 files changed, 1349 insertions(+), 42 deletions(-)
新增文件 2 个
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.12.0`（与本次 Release 对应）


## [0.11.2] - 2026-10-18

修复窄屏（含内置预览窗口）下中文被压成竖排单字：顶栏三个导航项、页头动作按钮、设置页 8 个分组都会挤成一列一个字；现在禁止内部折行并允许换行/横向滚动，宽屏布局不变

### 本次改动

```
 4 files changed, 17 insertions(+), 4 deletions(-)
```

### 校验

- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿
- 界面版本：右上角显示 `v0.11.2`（与本次 Release 对应）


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
