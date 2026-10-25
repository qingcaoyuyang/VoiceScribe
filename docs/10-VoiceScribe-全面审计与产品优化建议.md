# VoiceScribe 全面审计与产品优化建议

> 审计版本：`0.16.11`（提交 `80dfe52`）  
> 当前验证版本：`0.21.0`（会议知识闭环：稳定会议逐字稿显式同步 Viking、FTS + 语义混合召回、
> 引用回链、带类型/方向/置信度的证据图谱、索引覆盖管理与全站索引任务；前序版本为 `0.20.2`
> 双页签、`0.20.1` 任务坞稳定增量、`0.20.0` 命令面板与证据图、`0.19.x` 章节与任务统一、
> `0.18.x` 连接器、`0.17.0` B 迭代、`0.16.13/14` A1/A2；最终以 `release.sh` 与
> `/api/health.version` 为准）
> 审计日期：2026-10-25
> 审计范围：`src/`、`web/`、脚本、数据库 schema 与真实库只读抽样、浏览器桌面/窄屏体验、同类产品公开资料  
> 文档性质：产品与工程质量审计 + 本轮修复验证记录。审计发现与修复状态分开记录，不能把“已定位”当成“已修复”。

## 0. 阅读约定

本文把结论分成五类，避免把“看到的代码风险”误说成“已经复现的事故”：

| 标记 | 含义 | 处理口径 |
|---|---|---|
| **已确认** | 源码路径与行为可直接推出，或有真实数据/浏览器证据 | 应进入缺陷修复队列 |
| **待复现** | 静态路径高度可疑，但缺少运行时或特定环境复现 | 先补测试再改 |
| **UX 判断** | 基于可用性、可访问性与视觉检查的设计评估 | 由产品决策 |
| **建议** | 竞品能力映射或产品方向建议 | 不代表当前实现有 bug |
| **需决策** | 涉及范围、成本、隐私或产品取舍 | 请用户在决策表选择 |

严重度口径：

| 级别 | 定义 | 例子 |
|---|---|---|
| **P0** | 可能造成数据误改、隐私失守、无法恢复，或让核心流程整体不可用 | 撤销认名误清同组；主密钥失败后明文落库 |
| **P1** | 高频流程明显错误、费用/数据不可控，或长任务无法完成 | 录制目标工程失效；超长逐字稿打不开；永久云端错误反复重试 |
| **P2** | 局部体验、边界数据、代码卫生或可维护性问题 | Cmd+Z 定位失效；文案阈值漂移；重复异常处理器 |

## 1. 执行摘要

### 1.1 结论

VoiceScribe 已经不是一个“转写 demo”，而是一个有明确差异化的**本地优先、单人使用、声纹治理优先的会议工作台**。它的核心竞争力不是再做一个通用会议助手，而是：

1. **长期人物身份**：本地 CAM++ 声纹库、跨工程人物档案、人工认名与证据链；
2. **可纠错的数据治理**：撤销、改派、合并、拆分、无需识别、重跑与审计；
3. **本地数据主权**：SQLite + 本机文件 + 用户自备 LLM Provider，不依赖云端账号体系；
4. **费用可控的离线优先架构**：归档 `asr_raw.json` 后重跑不重复付费，单进程、单端口、无 Redis/Celery。

当前最需要修的不是“功能不够多”，而是**治理动作的边界与失败路径**。尤其是撤销认名的作用域、录制保存目标、长逐字稿/长列表降级、云端永久错误重试、主密钥失败策略。这些会直接破坏用户对“数据不会被误改”的信任。

### 1.2 本次审计的核心数字

| 指标 | 结果 | 说明 |
|---|---:|---|
| 测试收集数 | 667 | 修复前 548；A1/A2/B 与连接器阶段后 659，命令面板与证据关系图增强后 662；`0.20.2` 后 663；`0.21.0` 知识闭环后 666；旧活动索引失败保留回归后 667，见 §13 |
| Python 源文件 | 103 | `src/**/*.py` |
| 测试文件 | 44 | `tests/test_*.py` |
| Web 文件 | 28 | `web/**` |
| 真实库工程 | 18 | 只读查询，不披露名称 |
| 真实库逐字稿 | 8,948 句 | 只读查询 |
| 真实库声纹人数 | 30 | 只读查询 |
| 真实库样本 | 761 | 只读查询 |
| 工程孤儿样本 | 0 | 迁移清理后只读复核 |
| 句子孤儿样本 | 0 | 迁移清理后只读复核 |
| 定稿但仍带错误文案 | 1 | `status=finalized AND error` 非空 |
| 单工程最大句数 | 1,341 | 当前未触发 6,000 句上限，但增长后必触发 |

### 1.3 建议的优先级

| 顺序 | 主题 | 原因 |
|---|---|---|
| 1 | 修 P0/P1 数据边界与失败路径 | 先保证“不会误改、不会丢、不会无限等” |
| 2 | 修长内容与窄屏可用性 | 当前真实库已接近部分边界，增长后是确定性故障 |
| 3 | 做费用透明与任务中心 | LLM/ASR 都是付费能力，用户必须可预期 |
| 4 | 补可访问性与键盘操作 | 不影响所有人，但直接影响高频审校效率 |
| 5 | 再做跨工程检索、行动项、导出生态 | 差异化建立后再扩面，避免功能摊薄 |

## 2. 项目意图与能力地图

### 2.1 产品定位

根据 `docs/09-AI接管手册.md` 与代码实现，VoiceScribe 的准确定位是：

> **本机单人使用的录音转写与说话人识别工作台**：先把声音转成可校正的逐字稿，再把“谁说了什么”沉淀为可复用的人物身份与证据链。

它刻意不是：

- 多租户 SaaS；
- 会议机器人；
- 实时协作平台；
- 以“AI 自动总结一切”为唯一卖点的通用助手；
- 以声学推断人格、健康、欺骗等高风险结论的产品。

### 2.2 六个页面与职责

| 页面 | 文件 | 核心职责 | 审计观察 |
|---|---|---|---|
| 工程列表 | `web/index.html` | 上传、空工程、导入/合并、标签与状态筛选 | 信息层次清楚，但 200 条上限是硬伤 |
| 工程详情 | `web/project.html` | 播放器、逐字稿、说话人卡、导出、纪要 | 核心工作台成熟，窄屏存在横向裁切 |
| 实时录制 | `web/record.html` | 麦克风采集、流式上屏、保存为工程 | 目标工程判断有确定性 bug；长录音内存高 |
| 设置 | `web/settings.html` | 阈值、Provider、费用、磁盘、隐私与审计 | 分组合理，但费用与默认行为提示不足 |
| 声纹库 | `web/speakers.html` | 全局人员、标签、合并/拆分、画像、抹除 | 人物治理能力是差异化核心 |
| 图谱检索 | `web/knowledge.html` | `检索问答`（关键词、混合语义检索、引用问答、索引覆盖）与 `关系图谱`（类型化实体关系与证据） | `0.21.0` 完成真实知识闭环：稳定会议必须由用户确认后同步 Viking；AI 只用当前活动文档召回并回链本地原句；图谱显示关系类型、方向、置信度与证据；索引任务进入全站任务坞 |

### 2.3 八阶段流水线

| 阶段 | 作用 | 失败/费用特征 | 审计重点 |
|---|---|---|---|
| 1 Ingest | 源文件 → 可播放基准音频 | 本地 ffmpeg | 时间轴基准必须唯一 |
| 2 Upload | 音频 → TOS 中转对象 | 云端上传 | 同 key 覆写、清理 |
| 3 Transcribe | 云端 ASR → `asr_raw.json` | **付费** | 续查、重签、永久错误分类 |
| 4 Parse | 云端 JSON → 规范化逐字稿 | 本地 | speaker 字符串唯一转 int |
| 5 Segment | 分句、质量与可建库标记 | 本地 | 短句继承语义 |
| 6 Embed | 片段 → 192 维声纹 | 本地 CPU | 加密落库、模型版本 |
| 7 Match | 组中心 vs 声纹库 | 本地 | 三档判定与展示下限 |
| 8 Cleanup | 删除 TOS 中转对象 | 云端删除 | 失败可重试、只清自己的对象 |

### 2.4 数据模型的关键边界

| 数据 | 事实源 | 审计结论 |
|---|---|---|
| 工程/任务 | `projects`、`tasks` | 状态流转清楚；导入后已按待确认句重算 |
| 逐字稿 | `utterances` | `speaker_raw` 是机器分组，`speaker_id` 是人工身份，二者不能混用 |
| 声纹中心 | `speakers.center_embedding` | 比对唯一依据，不能改成“遍历样本取最大” |
| 声纹样本 | `speaker_samples` | 审计/重算用途；本轮已补唯一约束，工程/句子孤儿由迁移清理 |
| LLM 审计 | `llm_calls` | 纪要调用有工程归属，画像调用 `project_id=None`；本轮已分别按上限裁剪 |
| 纪要/画像 | `notes`、`speaker_profiles` | 版本化资产清楚；本轮已补纪要中间结果与详细版 reduce 复用 |

## 3. 审计方法与证据边界

### 3.1 已做的工作

1. 阅读 `docs/09-AI接管手册.md` 全文，建立架构、数据流、契约与禁止事项；
2. 静态审阅主要后端路由、流水线、存储、LLM、画像、恢复脚本和核心前端 JS；
3. 对 `resolve_speaker`、`_do_unassign`、`create_speaker` 等关键路径做 AST/参数核对；
4. 以 `sqlite3 -readonly` 查询真实库，只记录聚合数量，不读取或披露真实姓名、工程名、逐字稿；
5. 浏览器检查桌面工程列表、工程详情、设置页与 394px 窄屏；
6. 阅读同类产品官方页面，区分“官方功能说明”与“分析判断”；
7. 运行 `pytest --collect-only` 确认测试基线；修复前 548 条，A1 补回归后 597 条，
   A2 后 613 条，双语优化后 618 条，任务进度后 632 条，B 迭代后 639 条，
   知识库连接器后 645 条，鉴权与配置流程修正后 649 条，项目自动识别后 652 条，
   本地问答边界澄清与录音自愈后 654 条，语义章节与会议侧栏重构后 659 条，
   命令面板与证据关系图增强后 662 条；会议知识双页签重设计后 663 条；本轮知识闭环、
   索引覆盖与图谱重设计后 666 条；旧活动索引失败保留回归后 667 条。
8. B 迭代完成后重新审阅 FTS5 同步、章节语义归纳、实体关联、引用问答拒答路径、
   样本撤销/恢复中心重算与全站任务坞，并重跑全量离线门禁。
9. `0.21.0` 进一步审阅 Viking 文档新增/状态查询/删除协议、TOS 临时中转、内容指纹、
   活动版本切换、失败保留旧索引、跨会议引用回链和索引覆盖 UI，并对这些路径补充离线 mock 测试。

### 3.2 证据边界

- 修复轮已重新运行 `ruff / mypy / node --check / 凭据扫描 / pytest`，最终结果见 §13；审计初稿中的“仅 collect”表述已不代表当前状态。
- 本次**没有**在真实库上执行写操作、删除、重跑、云端调用或 LLM 调用。
- 真实库只用于聚合验证，报告不包含真实工程名、人名、逐字稿内容。
- 浏览器窄屏检查使用临时视口，结束后已恢复；报告中的截图结论以 DOM 测量和实际裁切现象为准。
- 对同类产品的价格、套餐与功能，以官方页面当日公开信息为准；价格可能变化，采购前需复核。

### 3.3 关键排除项

交接中曾怀疑 `create_speaker` 的参数数量错误。经 AST 核对，SQL 占位符为 21 个、绑定值为 21 个，**该怀疑不成立，本文不作为缺陷记录**。

## 4. 缺陷总表

> 编号用于后续决策与修复跟踪。**本节表格的 `状态` 是审计初稿的证据强度**（已确认 / 待复现），不表示修复状态；真实修复状态以下方 §4.3 的 52 条状态表为准。

### 4.1 P0 / P1

| ID | 级别 | 状态 | 缺陷 | 影响 | 主要位置 |
|---|---|---|---|---|---|
| BUG-01 | P0 | 已确认 | 混组撤销认名忽略 `only_unnamed` | 用户只撤销一批未认名句，可能把同组已认名句一起清空 | `src/api/routes_speakers.py:488`、`:689` |
| BUG-02 | P1 | 已确认 | 单句 resolve 未校验 `utterance_id` 属于 URL 的 `raw` | 客户端传错 `raw` 仍会修改另一组句子 | `src/api/routes_speakers.py:496` |
| BUG-03 | P1 | 已确认 | 鉴权失败和永久云端错误被无效重试 | 无意义等待、重复提交，违背“鉴权/配额一次不重试”契约 | `src/pipeline/errors.py:106`、`:143`；`src/pipeline/orchestrator.py:449` |
| BUG-04 | P0 | 已确认 | 主密钥初始化失败仍允许启动并可能明文落库 | 声纹隐私保护静默降级，用户不知情 | `src/state.py:93` |
| BUG-05 | P1 | 已确认 | 恢复校验可能优先使用当前机器钥匙串 | 跨机器恢复用错钥匙，误判包内密文不可解 | `restore.sh:89`、`src/util/crypto.py:149` |
| BUG-06 | P1 | 已确认 | 实时录制带 `?id=` 的目标空工程失效 | 保存时另建新工程，目标工程仍为空 | `web/js/record.js:642` |
| BUG-07 | P1 | 已确认 | 超过 6,000 句的逐字稿整页打不开 | 工程详情页整体加载失败，无分页降级 | `src/api/routes_transcript.py:98`、`web/js/project.js:120` |
| BUG-08 | P1 | 已确认 | 工程列表第 201 个以后静默不可见 | 数据“消失”，无分页/加载更多提示 | `web/js/list.js:70`、`:677` |
| BUG-09 | P1 | 已确认 | 导入工程状态曾硬编码为 `completed_named` | 有待确认句却显示“已完成”，状态与真实待办不一致 | `src/api/routes_projects.py:867` |
| BUG-10 | P1 | 已确认 | 声纹样本存在工程/句子孤儿 | 审计、重算、隐私抹除口径被污染 | `src/storage/schema.sql:116`、`src/storage/repo_projects.py:248` |
| BUG-11 | P1 | 已确认 | 样本幂等检查在事务外且无唯一索引 | 并发确认/建档可能重复写样本，中心被重复加权 | `src/storage/repo_speakers.py:414` |
| BUG-12 | P1 | 已确认 | 长录音实时录制内存峰值高 | 2 小时录音可能占用数百 MB，移动端/低内存机器易崩 | `web/js/record.js:387`、`:562` |
| BUG-13 | P1 | 已确认 | 录制保存失败留下空工程且重试再建一个 | 工程列表出现空壳，用户不知如何清理 | `web/js/record.js:579` |
| BUG-14 | P1 | 已确认 | 纪要/画像费用不透明 | 用户无法在付费前预估，批量画像无总览 | `src/api/routes_notes.py:122`、`src/api/routes_profiles.py:211` |
| BUG-15 | P1 | 已确认 | 画像 LLM 调用记录无限增长 | 长期使用后 `llm_calls` 与磁盘持续膨胀 | `src/llm/client.py:289`、`src/profile/runner.py:290` |

### 4.2 P1 / P2

| ID | 级别 | 状态 | 缺陷 | 影响 | 主要位置 |
|---|---|---|---|---|---|
| BUG-16 | P1 | 已确认 | 撤销认名后 Cmd+Z 定位失效 | 卡片能恢复，但不会自动定位到对应“说话人 N” | `web/js/project.js:243`、`web/js/undo.js:61` |
| BUG-17 | P2 | 已确认 | “待听判”文案硬编码 `<60%` | 默认阈值已是 65%，界面与实际判定不一致 | `web/js/project.js:1165` |
| BUG-18 | P2 | 已确认 | `karaoke_enabled` 设置未在工程页生效 | 设置页关闭后工程页仍默认开启 | `web/js/settings.js:60`、`web/project.html:134` |
| BUG-19 | P2 | 已确认 | 弹窗缺少对话框语义与焦点管理 | 键盘/读屏用户无法可靠操作，Esc 后焦点丢失 | `web/js/api.js:598` |
| BUG-20 | P2 | 已确认 | 大量 chip/卡片使用 `span/div + onclick` | 无法 Tab 聚焦、无 Enter/Space 语义 | `web/js/project.js:764`、`web/js/list.js:881` |
| BUG-21 | P2 | 已确认 | 深色主题部分强调色对比度不足 | 白字蓝/橙/红底低于 WCAG AA 常规文本要求 | `web/css/style.css:14`、`:26` |
| BUG-22 | P2 | 已确认 | 窄屏顶栏换行后固定定位仍按 56/66px | 设置导航、播放器、说话人栏被顶栏遮挡 | `web/css/style.css:165`、`:462`、`:500`、`:908` |
| BUG-23 | P2 | 已确认 | 394px 工程详情存在横向溢出 | 工程信息、费用胶囊、待确认胶囊、筛选条右侧被裁切 | `web/project.html:123`、`web/css/style.css:195`、`:534` |
| BUG-24 | P2 | 已确认 | 上传顺序执行且无字节进度/取消/超时/续传 | 大文件上传体验差，失败后只能整包重来 | `web/js/list.js:788`、`web/js/api.js:20` |
| BUG-25 | P2 | 待复现 | `create_project` 文件已写、DB/入队失败无回滚 | 可能留下孤儿目录或半成品 | `src/api/routes_projects.py:193` |
| BUG-26 | P2 | 待复现 | `.vsproj` 音频整体读入内存 | 大包导入峰值内存高 | `src/api/routes_projects.py:826` |
| BUG-27 | P2 | 待复现 | 导入只信任 zip header 的 `file_size` | 恶意/损坏包可能绕过累计解压字节复核 | `src/api/routes_projects.py:84` |
| BUG-28 | P2 | 待复现 | `speakers.jsonl` 逐行解析缺少上下文 | 坏包只报笼统错误，难定位哪一行 | `src/api/routes_projects.py:634` |
| BUG-29 | P1 | 待复现 | 同名档案复用现有 id，但不校验模型版本/维度 | 跨模型包可能把不兼容向量带入现有人员 | `src/api/routes_projects.py:637` |
| BUG-30 | P2 | 待复现 | 导入最后 `probe()` 不在回滚范围内 | 已导入工程可能返回错误但残留 | `src/api/routes_projects.py:867` |
| BUG-31 | P2 | 待复现 | 导入音频的写文件、DB 更新、入队非原子 | 失败后工程状态与文件可能不一致 | `src/api/routes_projects.py:285` |
| BUG-32 | P2 | 已确认 | 纪要 Markdown 只删越界引用，不校验每条结论是否有引用 | 防幻觉承诺强于实际能力 | `src/llm/prompts.py:349`、`src/notes/runner.py:94` |
| BUG-33 | P2 | 已确认 | `looks_like_markdown()` 门槛过松 | 拒答式标题也可能被当成纪要收下 | `src/llm/prompts.py:328` |
| BUG-34 | P2 | 已确认 | 纪要 map 任一 chunk 坏会整体失败，重试重跑全部 map | 重复付费，长会议成本放大 | `src/notes/runner.py:166` |
| BUG-35 | P2 | 已确认 | 详细版失败不保存已成功 map/reduce 中间结果 | 重试从零开始，长会议重复付费 | `src/notes/runner.py:188` |
| BUG-36 | P2 | 已确认 | 简洁版补跑仍会重新跑 map | `partials` 只在进程内，跨任务不复用 | `src/notes/runner.py:147` |
| BUG-37 | P2 | 已确认 | 简洁版 map 固定使用详细版模板 | 用户以为两套模板独立，实际 map 不独立 | `src/notes/runner.py:177` |
| BUG-38 | P2 | 已确认 | 画像 stale 用句子数 1.2 倍判断 | 短句增多可能误判/漏判，和 token/语料量脱节 | `src/profile/sync.py:153` |
| BUG-39 | P2 | 已确认 | `profiles_overview()` 每人一次全量查询 | 人数增长后 N+1，声纹库页变慢 | `src/profile/sync.py:162` |
| BUG-40 | P2 | 已确认 | Provider 删除不检查画像/纪要引用 | 作业运行时才报“Provider 不存在”，不可操作 | `src/api/routes_llm.py:140`、`src/llm/registry.py:22` |
| BUG-41 | P2 | 已确认 | Provider 默认/停用状态缺少全局提示 | 用户不知道当前默认是谁，自动纪要可能换模型 | `src/storage/repo_llm.py:119`、`web/js/settings.js:818` |
| BUG-42 | P2 | 已确认 | `extra_headers` 可填任意 HTTP 头且无风险提示 | 可能误配敏感头、覆盖认证头 | `src/llm/registry.py:53` |
| BUG-43 | P1 | 已确认 | 备份包含 `.keyfile` 且备份包本身不加密 | 拿到备份包即可解密声纹库 | `backup.sh:65`、`COMMANDS.md:134` |
| BUG-44 | P2 | 已确认 | `diagnose.sh` 声称只读但调用 `db.init_db()` | 可能执行迁移、回填、生成 `.bak` | `src/diag.py:135` |
| BUG-45 | P2 | 已确认 | 脚本硬编码 8787，忽略 `VS_PORT` | 改端口后 start/stop/status/diagnose 不一致 | `start.sh:12`、`preview.sh:18`、`stop.sh:8` |
| BUG-46 | P2 | 已确认 | `db.connect()` 异常时无条件 ROLLBACK | 可能用“没有活动事务”覆盖原始异常 | `src/storage/db.py:267` |
| BUG-47 | P2 | 已确认 | `app.py` 重复注册 `UnsafeProjectId` handler | 代码卫生与维护风险，行为取决于注册顺序 | `src/api/app.py:125`、`:221` |
| BUG-48 | P2 | 已确认 | `health()` 重复调用 `check_tables()` | 健康检查多做一次全表检查 | `src/api/app.py:282`、`:308` |
| BUG-49 | P2 | 已确认 | TOS cleanup 只查前 1,000 个工程 | 历史工程可能漏清理 | `src/api/routes_settings.py:257` |
| BUG-50 | P2 | 已确认 | `get_segment` 未显式拒绝负 `start` | ffmpeg 参数语义不确定，可能报错或异常切片 | `src/api/routes_audio.py:147` |
| BUG-51 | P1 | 已确认 | 单句建档每次整段解码音频 | 长音频重复解码，内存与延迟高 | `src/api/routes_speakers.py:765`、`src/util/ffmpeg.py:260` |
| BUG-52 | P2 | 已确认 | `_do_no_need()` 返回 dict 有重复键 | 行为无影响，但属代码卫生问题 | `src/api/routes_speakers.py:759` |

### 4.3 本轮修复状态（原 52 条 + 验收补记 BUG-53/54/55）

> 下表坚持区分“代码已改”与“有回归证明”。当前 52 条的真实状态是：
> **36 条已修复且有测试、12 条代码已修复但测试待补、3 条部分修复、1 条需要用户决策**。
> 不能因为功能可手工使用，就把待补测试或收窄范围写成“全部完全修复”。

| ID | 级别 | 状态 | 修复摘要 | 证据或测试 | 剩余风险 |
|---|---|---|---|---|---|
| BUG-01 | P0 | 已修复且有测试 | `only_unnamed` 贯穿撤销路径，只清未认名子集 | `test_only_unnamed_unassign_does_not_clear_named_rows` | 仍需真实混组数据演练 |
| BUG-02 | P1 | 已修复且有测试 | 单句 resolve 校验 `utterance_id` 属于 URL 的 `raw` | `test_resolve_rejects_utterance_from_another_speaker_group` | 无 |
| BUG-03 | P1 | 已修复且有测试 | 鉴权/配额/永久错误不重试；续查失败按 `retryable` 决策 | `test_s5_reliability` 重试分类；`CloudError` 分支断言 | 真实云端状态码仍需观察 |
| BUG-04 | P0 | 已修复且有测试 | 生产模式主密钥失败即禁止写声纹，健康检查降级 | `test_t161_production_mode_refuses_plaintext_embedding` | 只读老明文库的迁移仍需真实演练 |
| BUG-05 | P1 | 已修复且有测试 | 恢复校验优先包内 `.keyfile` | `test_restore_prefers_bundled_keyfile_over_current_keychain` | 无 |
| BUG-06 | P1 | 代码已修复，测试待补 | 录制目标空工程正确解析 `project` 并写回 | 仅有静态/人工路径，缺少目标工程端到端回归 | 真实麦克风 + `?id=` 人工冒烟 |
| BUG-07 | P1 | 已修复且有测试 | 超长逐字稿降级为前 6,000 句并标 `degraded` | `test_transcript_degrades_instead_of_failing_when_over_full_limit` | 其余句子只能搜索/筛选/导出查看 |
| BUG-08 | P1 | 代码已修复，测试待补 | 工程列表分页、加载更多与轮询保持已加载行 | 缺少直接命名该契约的自动化回归 | 超大数据量仍需浏览器性能验收 |
| BUG-09 | P1 | 代码已修复，测试待补 | 导入后按 candidate/new 重算状态 | 缺少导入后状态重算的独立回归 | 无 |
| BUG-10 | P1 | 已修复且有测试 | 启动迁移清工程/句子孤儿，硬删显式清样本 | `test_sample_orphans_are_cleaned_and_uniqueness_is_enforced` | 真实库上线前仍建议备份并对账 |
| BUG-11 | P1 | 已修复且有测试 | 唯一索引 + `INSERT OR IGNORE` 做并发幂等 | `test_add_sample_idempotent_per_utterance` | 多进程并发仍建议真实压测 |
| BUG-12 | P1 | 代码已修复，测试待补 | 录音分块写 IndexedDB，按 seq 恢复，内存只留未落盘片段 | 缺少分块恢复的自动化契约 | 仍需真实长录音与浏览器崩溃恢复冒烟 |
| BUG-13 | P1 | 代码已修复，测试待补 | 首次创建后记住 `savePid`，失败重试复用工程且只归档一次实时文本 | 缺少保存失败重试复用的端到端测试 | 仍需上传失败后的人工浏览器验收 |
| BUG-14 | P1 | 部分修复 | 纪要已有只读预检与确认，画像依赖 dry-run；批量画像总览和统一费用视图仍未完成 | 已有预检测试，但未覆盖完整批量费用体验 | 估算仍是保守区间，真实账单以 `llm_calls` 为准 |
| BUG-15 | P1 | 已修复且有测试 | 画像/全局 LLM 调用也按保留条数裁剪 | `test_trim_calls_bounds_global_records_too`；`client._record` | 裁剪是数量上限，不按磁盘预算 |
| BUG-16 | P1 | 已修复且有测试 | 撤销快照记录 `speaker_raw`，Cmd+Z 后定位卡片 | `test_unnamed_card_is_not_squeezed_out_of_the_rail`；`undo.js` | 需真实键盘操作走查 |
| BUG-17 | P2 | 已修复且有测试 | 待听判文案读取当前 `auto_confirm_pct` | `project.js` 使用 `confirmPct` | 无 |
| BUG-18 | P2 | 已修复且有测试 | 工程页读取设置中的 `karaoke_enabled` | `project.js` 设置读取 + 页面契约 | 需刷新/切换页面验收 |
| BUG-19 | P2 | 已修复且有测试 | 弹窗补 `role=dialog`、ARIA、焦点陷阱与恢复 | `test_dialog_has_aria_modal_focus_trap_and_restore` | 需读屏软件实测 |
| BUG-20 | P2 | 已修复且有测试 | chip/tag/色板改 button 语义并补焦点样式 | `test_clickable_chips_and_tags_use_button_semantics` | 需全页面 Tab 顺序走查 |
| BUG-21 | P2 | 已修复且有测试 | 深色强调色与前景色调整为可读组合 | `test_theme_light` 与 CSS 变量检查 | 尚无自动全量对比度扫描 |
| BUG-22 | P2 | 已修复且有测试 | 实测顶栏高度写 `--topbar-h`，监听 `ResizeObserver` | `test_topbar_height_is_measured_not_hardcoded` | 需 Safari/Firefox 实测 |
| BUG-23 | P2 | 代码已修复，测试待补 | 520px 以下单列页头、工具区与 grid 子项 `min-width:0` | 仅有零散静态断言，缺少本缺陷专属回归 | Safari/Firefox 仍需实机验收 |
| BUG-24 | P2 | 部分修复 | 字节进度、取消、超时、失败清单与当前页重试已完成；分片/断点续传未实现 | 重试路径有覆盖，续传能力没有实现或测试 | 网络中断后“服务端是否已提交”仍需刷新确认 |
| BUG-25 | P2 | 已修复且有测试 | 上传建工程 DB/入队失败时删库行与目录 | `test_upload_rolls_back_db_and_directory_when_enqueue_fails` | 无 |
| BUG-26 | P2 | 已修复且有测试 | 音频 zip 成员流式写盘，失败删除半截文件 | `test_copy_zip_member_limited_charges_actual_bytes_and_cleans_partial_file` | 仍需超大真实包压测 |
| BUG-27 | P2 | 已修复且有测试 | 按实际解压字节跨成员累计，防伪造 header | 同 BUG-26 测试 + zip bomb 测试 | 无 |
| BUG-28 | P2 | 代码已修复，测试待补 | `speakers.jsonl` / `utterances.jsonl` 报错带准确行号并全量回滚 | 缺少两类坏行同时覆盖的稳定回归 | 无 |
| BUG-29 | P1 | 代码已修复，测试待补 | 同名档案校验 `model_version`，不兼容时拒绝且全量回滚 | 缺少跨模型版本导入的独立回归 | 无 |
| BUG-30 | P2 | 代码已修复，测试待补 | `probe()` 与状态重算移入导入回滚范围 | 缺少 probe 失败全回滚回归 | 无 |
| BUG-31 | P2 | 代码已修复，测试待补 | 空工程导入入队失败后删文件并恢复 `empty` | 缺少入队失败恢复状态的回归 | DB 更新中途崩溃仍非严格跨资源原子 |
| BUG-32 | P2 | 已修复且有测试 | 拒答识别 + 无引用列表结论告警 | `test_markdown_refusal_and_uncited_conclusions_are_flagged` | 本地只能提示，不能证明语义 |
| BUG-33 | P2 | 已修复且有测试 | `looks_like_markdown()` 拦截标题式拒答 | 同上 | 复杂拒答文案仍可能漏判 |
| BUG-34 | P2 | 已修复且有测试 | map 分段成功即落盘，重试只补失败段 | `test_long_notes_resume_from_saved_map_partials` | 缓存文件损坏时需重跑该段 |
| BUG-35 | P2 | 已修复且有测试 | reduce 成功落盘，详细版成功后简洁版可复用 | `test_successful_detail_reduce_is_reused_when_brief_retry` | 缓存不跨工程复用 |
| BUG-36 | P2 | 已修复且有测试 | 简洁版补跑复用已落盘 map | 同 BUG-34 测试 | 无 |
| BUG-37 | P2 | 已修复且有测试 | map 固定中性模板，详细/简洁只在 reduce 分叉 | `test_shared_map_is_neutral_for_both_minutes_versions` | 自定义模板质量仍需人工评估 |
| BUG-38 | P2 | 已修复且有测试 | stale 判定改用有效语音时长/字符量 | `test_profile_state_uses_effective_corpus_not_just_sentence_count` | 老画像退回句数口径 |
| BUG-39 | P2 | 已修复且有测试 | 画像总览一次聚合，消除逐人 N+1 | `test_speaker_coverage_map_aggregates_in_one_query` | 人数极多时仍需索引/分页评估 |
| BUG-40 | P2 | 已修复且有测试 | Provider 被纪要/画像引用时删除返回 409 | `test_provider_delete_requires_force_when_notes_or_profiles_reference_it` | 仅统计显式引用，历史调用不阻止 |
| BUG-41 | P2 | 已修复且有测试 | 设置页显示当前默认 Provider 与无默认提示 | `test_settings_explain_current_default_provider` | 仍需真实页面走查 |
| BUG-42 | P2 | 部分修复 | 前端风险提示、受保护头拦截与非法配置 400 已完成；仍未实现命名白名单与敏感值分类 | 已有静态契约，但未覆盖所有危险头组合 | `extra_headers` 明文存本地，仍不得填写敏感凭据 |
| BUG-43 | P1 | 需要用户决策 | 默认备份不含 `.keyfile`，带密钥需二次确认；备份包本身是否必须加密尚未选定 | 已有命令契约，产品级加密方案未获用户确认 | 需在“默认无密钥 / 独立加密包 / 引入密钥托管”三种方案中选择 |
| BUG-44 | P2 | 已修复且有测试 | 诊断改用 SQLite `mode=ro`，不跑迁移 | `test_diagnose_is_read_only_and_does_not_create_backup` | 无 |
| BUG-45 | P2 | 已修复且有测试 | 脚本统一读取 `${VS_PORT:-8787}` | `test_all_scripts_share_one_port_constant` | 无 |
| BUG-46 | P2 | 已修复且有测试 | 仅在有活动事务时 ROLLBACK | `test_connect_does_not_mask_original_error_with_rollback` | 无 |
| BUG-47 | P2 | 代码已修复，测试待补 | `UnsafeProjectId` handler 只注册一次 | 缺少异常处理器注册次数的自动化断言 | 无 |
| BUG-48 | P2 | 已修复且有测试 | `health()` 只调用一次 `check_tables()` | `test_health_checks_tables_once` | 无 |
| BUG-49 | P2 | 已修复且有测试 | TOS 清理按 500 条分页遍历全部工程 | `test_tos_cleanup_walks_all_project_pages` | 真实云端删除仍需小批量演练 |
| BUG-50 | P2 | 已修复且有测试 | `get_segment` 显式拒绝负 `start` | `test_segment_slice_fast_and_validated` | 无 |
| BUG-51 | P1 | 已修复且有测试 | 单句建档按时间窗解码，不再整段 PCM | `test_enroll_single_utterance_new_then_confirm` 断言窗口参数 | 尚未做长音频峰值内存基准 |
| BUG-52 | P2 | 代码已修复，测试待补 | `_do_no_need()` 返回 dict 去重 | 缺少重复键删除的独立回归 | 无 |
| BUG-53 | P1 | 已修复且有测试 | 「全部工程」实体列表始终 JOIN mention 表，不再引用不存在的 `ue.utterance_id` | `test_chapters_are_generated_editable_and_index_entities` 增加无 `project_id` 查询断言 | 无；知识库首次打开路径已覆盖 |
| BUG-54 | P1 | 已修复且有测试 | 任务坞保留最近 50 条所有状态；章节、纪要、画像等作业统一可回看；入队后立即刷新；结束后清理幽灵 `_running_tasks` | `test_active_tasks_endpoint_lists_cross_project_progress`、`test_chapters_are_generated_editable_and_index_entities`、`test_global_task_dock_is_visible_on_every_page` | 任务中心当前是最近 50 条，不是无限归档 |
| BUG-55 | P1 | 已修复且有测试 | 修复任务坞抽屉 `el(..., null, ...)` 导致浏览器 `TypeError`、只剩空按钮的问题；`el()` 兼容 `null` 属性并输出初始化错误 | `test_global_task_dock_is_visible_on_every_page` 断言 `attrs = attrs || {}`；Headless Chrome 实测抽屉含 50 条任务 | `el()` 单测仍以静态契约为主，真实 DOM 冒烟为发布前人工门禁 |
| BUG-56 | P2 | 已修复且有测试 | 任务坞主视图只显示正在执行；历史记录独立页签；轮询改为 keyed 增量更新并移除闪烁动画 | `test_global_task_dock_is_visible_on_every_page` 断言 `syncCards` / `paintTaskView`、默认空态与历史页签；真实 Chrome 复核 | 尚无长期大数据量下的 50 条历史渲染性能基准 |
| BUG-57 | P2 | 已修复且有测试 | 首次任务快照只建立失败基线，历史翻译/画像失败不在每次切页或刷新时重复 toast；新失败仍提示 | 同 BUG-56 契约断言 `state.firstSnapshot`、`noteNewFailures`、`failuresSeen` 去重；真实 Chrome 切换页面复核 | 新失败提示仍是页内 toast，不进入系统通知 |
| BUG-58 | P2 | 已修复且有测试 | `0.21.0` 统一为“图谱检索”，页签为“检索问答 / 关系图谱”，补索引覆盖、混合召回和类型化证据图 | `test_knowledge_page_separates_search_and_graph_workflows`、`test_b_iteration_frontend_surfaces_exist`、`test_command_palette_is_global_and_accessible` | Safari/Firefox 与读屏软件仍需人工走查 |

状态统计：**36 条已修复且有测试；12 条代码已修复但测试待补；3 条部分修复；1 条需要用户决策**。
待补测试的是 BUG-06、08、09、12、13、23、28、29、30、31、47、52；部分修复的是
BUG-14、24、42；需要用户决策的是 BUG-43。验收补记 BUG-53～BUG-58 单独计数，
不改变原 52 条的统计口径，也不能据此写成“52 条全部完全修复”。

### 4.4 总表之外的“设计判断”

以下不是缺陷，但会影响产品方向：

| 判断 | 说明 |
|---|---|
| 单进程单端口是优点 | 对本地单人工具，简单性比横向扩展更重要；不建议为“看起来工程化”引入 Redis/Celery |
| 无登录是合理边界 | 只要坚持只绑 `127.0.0.1`，无登录不是缺陷；一旦暴露到局域网就必须重新设计 |
| 本地优先是差异化 | 与 Otter/Fireflies 等云端会议助手相比，VoiceScribe 的价值在“人物身份与证据链留在本机” |
| 自动纪要不该默认静默产生费用 | 自动能力可以默认开，但必须有可见的“本次预计费用/已产生费用”与一键关闭 |

## 5. 逐项缺陷详情

> 为避免文档变成代码注释的复制品，每条只保留：现象、影响、复现、根因、修复建议、回归测试。行号以审计版本为准。

### BUG-01 混组撤销认名可能误清同组已认名句子

**现象**

在“说话人 N”混组卡上，只对未认名子集执行“撤销认名”时，界面和后端先按 `only_unnamed` 选出目标子集，但最终撤销写回仍对整个 `speaker_raw` 执行 `bulk_update_match`，且没有把 `only_unnamed` 传下去。

**影响**

- 用户只想撤销 23 句，可能把同组另外几百句已认名句子一起清空；
- 直接破坏“撤销认名”的信任边界，属于数据误改；
- 与项目注释中反复强调的“撤销不能反向事故”直接冲突。

**复现条件**

1. 同一 `speaker_raw` 下同时存在已认名句和未认名句；
2. 对 `only_unnamed=true` 的混组卡执行 `unassign`；
3. 观察同组已认名句的 `speaker_id` 是否被清空。

**根因**

`resolve_speaker()` 已按 `only_unnamed` 选出 `target`，`bulk_update_match()` 本身也有 `only_unnamed` 参数；但 `_do_unassign()` 没有接收该标志，非单句路径仍调用：

```python
repo_utterances.bulk_update_match(
    pid, raw, speaker_id=None, match_state=MatchState.NEW.value, ...
)
```

因此问题不是“仓储层缺能力”，而是“路由层没有把已计算好的作用域传到底”。

**修复建议**

- 给 `_do_unassign()` 增加 `only_unnamed` 参数；
- `only_unnamed=True` 时逐句更新 `target`，不要按 `raw` 整组更新；
- 返回值 `applied` 使用实际更新句数，而不是 `len(target)` 的推断值；
- 在 UI 上明确“本次只撤销这 N 句未认名句子”。

**回归测试**

- 构造同组 2 句已认名 + 3 句未认名；
- 调用 `only_unnamed=true` 的 `unassign`；
- 断言仅 3 句变为 `new`，2 句 `speaker_id` 不变；
- 断言被撤销样本数只对应这 3 句。

### BUG-02 单句 resolve 未校验句子属于 URL 的 `raw`

**现象**

`resolve_speaker()` 对单句只校验 `single.project_id == pid`，没有校验 `single.speaker_raw == raw`。客户端若把 `raw=1` 与另一组的 `utterance_id` 组合，接口仍会按 URL 的 `raw` 执行确认/新建/撤销。

**影响**

- 错误请求可能修改另一组句子；
- 前端正常路径不易触发，但 API 契约不成立，脚本/第三方调用会踩坑；
- 审计日志会记录错误的“说话人 N”，后续追溯失真。

**复现条件**

1. 工程内存在 `speaker_raw=1` 与 `speaker_raw=2`；
2. 调用 `/api/projects/{pid}/speakers/1/resolve`，body 使用 `apply_all=false` 且 `utterance_id` 属于 raw=2；
3. 观察接口是否返回成功并修改 raw=2 的句子。

**根因**

`src/api/routes_speakers.py:505` 只检查 `project_id`，缺少 `speaker_raw` 一致性校验。

**修复建议**

- 在单句分支增加 `single.speaker_raw != raw` → `InvalidRequest`；
- 错误文案明确“句子不属于该说话人编号，请刷新后重试”；
- 前端在请求前也做一次防御性校验，但后端必须是最终闸门。

**回归测试**

- 单句 `raw` 不匹配返回 400；
- 不产生任何 `utterance`/`speaker_samples` 变更；
- 审计日志无新增。

### BUG-03 鉴权失败和永久云端错误被无效重试

**现象**

`AuthFailed.retryable = True`；`CloudError.retryable = True`，导致参数错误、音频格式不支持、音频时长超限等永久错误也进入 `1s / 4s / 16s` 退避。`_query_existing()` 还捕获所有 `VoiceScribeError`，包括鉴权失败，清空 `asr_task_id` 后重新提交。

**影响**

- 鉴权失败时用户多等 21 秒，且可能重复云端操作；
- 参数/格式错误被当成“网络抖动”，错误文案与真实原因错位；
- 与接管手册“鉴权/配额一次都不重试”的契约冲突。

**复现条件**

- 使用无效 API Key 触发 `45000005`；
- 或构造 `45000001/45000003/45000004`；
- 观察阶段重试次数与 `asr_task_id` 是否被清空。

**根因**

- `src/pipeline/errors.py:106` 将 `AuthFailed` 标为可重试；
- `src/pipeline/errors.py:143` 将全部 `CloudError` 标为可重试；
- `src/pipeline/stage_transcribe.py:164` 宽捕获所有业务异常并退回重新提交。

**修复建议**

- `AuthFailed.retryable = False`；
- 将 `CloudError` 拆成“可重试网络/服务端错误”和“不可重试参数/格式/时长错误”，或按状态码白名单决定；
- `_query_existing()` 只对明确可恢复的异常清空 `asr_task_id`，鉴权/配额直接上抛；
- 错误详情带 `status_code` 与“是否已重试”字段，前端展示更准确。

**回归测试**

- `45000005` 只调用一次，不进入阶段退避；
- `45000001/2/3/4` 不重试；
- `55000001` 或网络超时按预期重试；
- 续查遇鉴权失败不清空 `asr_task_id`。

### BUG-04 主密钥初始化失败仍允许启动并可能明文落库

**现象**

`AppState.start()` 捕获主密钥初始化异常后只记录 warning，随后继续启动。后续新增声纹样本可能以明文写入。

**影响**

- 用户以为声纹库仍受 AES-GCM 保护，实际新数据可能明文；
- 与“主密钥丢失等于声纹库作废”的隐私承诺不一致；
- 没有健康检查降级状态，用户无法从界面发现。

**复现条件**

- 让 `get_box(data_dir)` 抛异常（权限、钥匙串不可用、密钥文件损坏）；
- 启动服务；
- 新建声纹并检查 `speaker_samples.embedding` 的加密标记。

**根因**

`src/state.py:95-98` 的异常分支只 warning，不改变可用能力；`repo_speakers._spk_blob()` 在无 secret box 时允许明文。

**修复建议**

- 主密钥不可用时进入明确降级态：健康检查 `ok=false` 或 `degraded=true`；
- 禁止新增/更新加密资产（声纹、Provider API Key），而不是静默明文；
- 设置页顶部显示“声纹加密不可用”的可操作提示；
- 允许只读浏览已有数据，但写操作返回明确业务错误。

**回归测试**

- 主密钥失败时启动后健康检查为降级；
- 新建声纹返回错误，不写明文；
- 已有明文历史数据仍可只读查看；
- 恢复密钥后写能力恢复。

### BUG-05 恢复时可能用错钥匙串密钥

**现象**

`restore.sh` 注释说“优先用随包 `.keyfile`”，但实际调用 `get_box(data_dir)`；`get_box()` 默认优先 macOS 钥匙串，再回退文件。跨机器恢复时可能用当前机器的钥匙串密钥去解包内密文。

**影响**

- 恢复失败或误判“包内密钥不可用”；
- 用户被引导去排查错误方向；
- 在自动化恢复/灾备场景中不可预测。

**复现条件**

- 机器 A 备份包含 `.keyfile`；
- 机器 B 钥匙串中已有同 service 的另一把密钥；
- 在机器 B 执行 `restore.sh`。

**根因**

`restore.sh:89` 使用 `get_box(data_dir)`，而 `src/util/crypto.py:149` 的 `_load()` 先查钥匙串。

**修复建议**

- 恢复校验使用显式的 `SecretBox(..., use_keychain=False)` 或 `get_box(data_dir, prefer_file=True)`；
- 恢复完成后明确提示“本次使用包内 keyfile”；
- 若包内无 `.keyfile`，再回退钥匙串并给出警告。

**回归测试**

- 构造“钥匙串有错 key + 包内有正确 keyfile”的场景；
- 断言恢复成功且使用包内 keyfile；
- 包内无 keyfile 时给出明确提示。

### BUG-06 实时录制带 `?id=` 的目标工程失效

**现象**

`VS.getProject()` 已直接返回项目对象，但 `loadTarget()` 检查 `p.project.source_kind`。该条件恒为 false，最终把 `S.pid` 清空，保存时另建新工程。

**影响**

- 从空工程进入录制，录制完成后目标空工程仍为空；
- 用户看到“保存目标”提示与实际行为不一致；
- 产生额外空工程，增加清理负担。

**复现条件**

1. 新建空工程；
2. 从该工程进入 `record.html?id=<pid>`；
3. 录制并保存；
4. 观察是否写入目标工程。

**根因**

`web/js/record.js:645-650` 使用了错误的对象层级。

**修复建议**

- 改为 `p.source_kind === "empty"`；
- 对 `p` 缺失/字段缺失给出明确错误，不要静默另存；
- 保存成功后把目标工程状态从 `empty` 正确推进，并在 UI 显示目标工程名。

**回归测试**

- `?id=` 指向空工程时保存到该工程；
- 指向已有音频工程时明确提示“另存为新工程”；
- 指向不存在工程时不创建空壳。

### BUG-07 长逐字稿超过 6,000 句完全打不开

**现象**

`/transcript` 超过 `MAX_FULL_TRANSCRIPT=6000` 直接抛错；工程详情页没有分页降级，`Promise.all` 中该请求失败会导致整页加载失败。

**影响**

- 长会议/多日录音无法进入详情页；
- 用户没有“查看前 6,000 句”或“分页浏览”的退路；
- 真实库最大工程 1,341 句，尚未触发，但增长后是确定性问题。

**复现条件**

- 构造超过 6,000 句的工程；
- 打开 `/project.html?id=<pid>`。

**根因**

- `src/api/routes_transcript.py:109` 直接抛错；
- `web/js/project.js:120` 使用 `Promise.all`，没有对该错误做降级。

**修复建议**

- 前端检测 `TRANSCRIPT_TOO_LONG` 后切换到分页/虚拟加载模式；
- 后端提供 `cursor` 或 `offset/limit` 的稳定分页，并返回 `total`；
- 首屏只加载当前视口附近数据，避免一次拉全量；
- 保留“导出全量”能力，导出走流式或后台任务。

**回归测试**

- 6,001 句工程详情页可打开；
- 首屏、滚动加载、跳转句子、筛选、批量操作均可用；
- 导出仍为全量。

### BUG-08 工程列表第 201 个以后静默不可见

**现象**

列表固定 `limit: 200`，没有分页、加载更多或无限滚动；合并选择器同样限制 200。

**影响**

- 工程数量增长后，旧工程“消失”；
- 用户无法合并第 201 个以后的工程；
- 没有提示，容易被误认为数据丢失。

**复现条件**

- 创建 201 个工程；
- 打开列表页或合并弹窗。

**根因**

`web/js/list.js:70` 与 `:677` 固定上限。

**修复建议**

- 列表改为分页/无限滚动，显示“已加载 X / 共 Y”；
- 合并选择器支持搜索与远程分页；
- 保留当前筛选条件与滚动位置；
- 对超过 200 条的旧行为提供一次性迁移提示。

**回归测试**

- 第 201 个工程可见；
- 筛选、标签、状态、合并均能触达全部工程；
- 列表刷新后不跳回顶部。

### BUG-09 导入工程状态硬编码

**现象**

导入完成后直接 `set_status(pid, "completed_named")`，没有根据 `candidate/new` 重新计算。

**影响**

- 有待确认句却显示“已完成”；
- 用户可能跳过复核，或误以为可以直接定稿；
- 用户对工程状态与待办数量产生矛盾认知。

**复现条件**

- 导入一个含 `candidate` 或 `new` 句子的 `.vsproj`；
- 查看工程列表/详情状态。

**根因**

`src/api/routes_projects.py:867` 硬编码状态。

**本轮修复**

- 导入完成后按 `candidate/new` 重算状态，不再写死完成态；
- 含待确认句时落到待复核状态，全部认名才视为完成。

**本轮测试**

- `test_import_recomputes_status_from_match_states`：含 `candidate` + `new` 的包
  导入后为 `completed_need_review`，详情中的待确认统计同时正确；
- 既有导出/导入 roundtrip 覆盖正常导入链路，防止状态重算引入回归。

### BUG-10 声纹样本孤儿与状态不一致

**现象**

`speaker_samples.project_id` 与 `utterance_id` 没有外键；硬删工程只删 `projects` 行，样本残留。真实库只读确认：

- 工程孤儿样本 24；
- 句子孤儿样本 36；
- 样本总数 773。

**影响**

- 重算中心时可能使用已删除工程/句子的样本；
- 隐私抹除与审计口径不完整；
- 长期使用后数据库膨胀且难以解释。

**复现条件**

- 删除一个已有声纹样本的工程；
- 查询 `speaker_samples` 中对应 `project_id`。

**根因**

- `src/storage/schema.sql:116` 未定义工程/句子外键；
- `src/storage/repo_projects.py:248` 硬删只删工程行。

**修复建议**

- 增加工程删除时的样本清理/标记逻辑；
- 评估为 `project_id`、`utterance_id` 增加外键或至少增加清理任务；
- 提供一次性孤儿清理脚本（先 dry-run，再执行）；
- 在健康检查/设置页显示孤儿数量。

**回归测试**

- 硬删工程后无对应样本；
- 软删工程不误删可恢复数据；
- 孤儿清理可预演且幂等。

### BUG-11 样本幂等检查在事务外且无唯一索引

**现象**

`add_sample()` 先 `SELECT COUNT(*)` 判断是否已存在，再 `INSERT`；检查与写入不在同一事务，表上也没有 `(speaker_id, utterance_id)` 唯一索引。

**影响**

- 并发确认/建档可能重复写样本；
- 同一句声音被重复加权，中心漂移；
- 重跑/重试时更难保证幂等。

**复现条件**

- 两个请求同时确认同一句到同一人；
- 观察 `speaker_samples` 是否出现两条相同 `(speaker_id, utterance_id)`。

**根因**

`src/storage/repo_speakers.py:414` 的“先查后写”缺少数据库级约束。

**修复建议**

- 增加部分唯一索引（`utterance_id IS NOT NULL` 时唯一）；
- 或使用 `INSERT ... ON CONFLICT DO NOTHING`；
- 迁移前先清理重复样本；
- 保留“手动确认/建档 utterance_id 为空可多次入样”的现有语义。

**回归测试**

- 并发写入只产生一条样本；
- 重跑阶段 7 不重复入样；
- 手动补样仍可按设计新增。

### BUG-12 长录音实时录制内存峰值高

**现象**

全部 PCM 存在 `S.chunks`；保存时 `buildWav()` 再分配完整 `ArrayBuffer` 并复制所有 chunk。

**影响**

- 16k/16bit 单声道 2 小时约 230MB PCM；
- 保存峰值可能超过 450MB；
- 低内存设备/长会议容易崩溃，且崩溃时录音丢失。

**复现条件**

- 连续录制 1–2 小时；
- 点击保存；
- 观察浏览器内存与是否崩溃。

**根因**

`web/js/record.js:387` 持续 push；`:562` 一次性构建完整 WAV。

**修复建议**

- 录制期间分块写入 IndexedDB/OPFS；
- 保存时流式拼装 WAV 或让后端接收分块；
- UI 显示已录制时长、占用空间与“正在落盘”状态；
- 崩溃恢复时能从分块恢复录音。

**回归测试**

- 2 小时模拟录制内存不超过设定阈值；
- 保存过程中刷新页面可恢复；
- 分块拼接后的 WAV 可被 ffmpeg 正常解析。

### BUG-13 录制保存失败留下空工程

**现象**

保存流程先 `createEmptyProject()`，再 `importAudio()`；后者失败时没有清理空工程，`S.pid` 也未更新，用户重试会再建一个空工程。

**影响**

- 工程列表出现空壳；
- 用户重复点击会制造多个空工程；
- 失败原因与“已创建工程”状态不透明。

**复现条件**

- 让 `importAudio` 返回错误（网络中断、格式问题、磁盘满）；
- 重试保存。

**根因**

`web/js/record.js:579-596` 的两步操作没有补偿逻辑（审计初稿）。

**本轮修复**

- 首次创建成功后记住 `savePid`，重试复用同一工程；
- 失败提示明确指向已创建工程，不再重复建空壳；
- 后端一次性创建+导入接口仍可作为后续简化方案。

**本轮测试**

- `test_record_target_chunk_recovery_and_save_retry_contract`：保存失败后复用 `savePid`，
  且保存面板只归档一次实时文本；
- `test_record_target_chunk_recovery_and_save_retry_contract`：IndexedDB chunk store
  使用 `seq` 排序恢复，目标工程 `?id=` 仍被正确识别。

### BUG-14 纪要/画像费用不透明

**现象**

- 纪要创建接口固定 `est_cost_yuan: 0.0`；
- 长会议 map-reduce 会多次调用；
- 画像批量补跑没有费用预估、确认或批量总览；
- 画像定稿自动更新默认开启。

**影响**

- 用户无法在付费前判断成本；
- 自动行为可能产生未预期费用；
- 批量画像在人数多时成本不可控。

**复现条件**

- 对长逐字稿生成纪要；
- 对多人执行“一键补跑历史”；
- 观察费用提示与实际 `llm_calls`。

**根因**

- `src/api/routes_notes.py:122` 曾固定 0；
- `src/api/routes_profiles.py:211` 曾无预估；
- `src/profile/sync.py:272` 默认自动更新。

**本轮修复**

- 画像批量补跑支持 `dry_run`，先显示人数与费用区间；
- 新增只读 `GET /api/projects/{pid}/notes/estimate`，创建纪要与预检共用同一估价 helper；
- 前端在创建 note / 入队前显示 Provider、字符量、调用次数区间、金额区间和“估算不是账单”；
- 任务完成后以 `llm_calls` 实际费用为准。

**本轮测试**

- `test_note_cost_estimate_is_read_only_and_uses_selected_provider`：预检不建 note、
  不入队、不写 `llm_calls`，并匹配当前库内逐字稿字符口径；
- `test_notes_have_preflight_cost_confirmation`：付费前确认界面与取消路径契约。

**明确边界**

- 金额是保守估算，不是报价；Provider 单价未配置时明确显示无法估算；
- 自动开关与最近一次费用尚未在设置页合并展示，属于后续 UX 优化。

### BUG-15 画像 LLM 调用记录无限增长

**现象**

`llm_calls_keep` 只裁剪 `project_id` 非空的调用；画像调用 `project_id=None`，因此不裁剪。

**影响**

- 长期使用后 `llm_calls` 无限增长；
- 数据库与备份体积膨胀；
- 审计查询变慢。

**复现条件**

- 多次批量生成画像；
- 查询 `llm_calls WHERE project_id IS NULL` 的数量。

**根因**

`src/llm/client.py:289` 仅在 `project_id` 真值时裁剪；画像调用在 `src/profile/runner.py:290` 等位置传 `None`。

**本轮修复**

- 工程调用与全局调用分别按 `llm_calls_keep` 裁剪；
- 全局裁剪只作用于 `project_id IS NULL`，不会误删工程审计；
- 仍保留“按磁盘预算裁剪”作为后续增强。

**本轮测试**

- `test_trim_calls_bounds_global_records_too`：全局调用超过上限后只留最新 N 条；
- `test_trim_calls_keeps_newest_and_spares_connectivity_tests`：工程裁剪不波及全局记录。

### BUG-16 撤销认名后 Cmd+Z 定位失效

**现象**

撤销认名后卡片能恢复，但 Cmd+Z 不会自动定位到“说话人 N”卡。

**影响**

- 用户需要手动在长列表中寻找；
- 与已有的 `revealSpeakerCard()` 设计意图不符；
- 高频审校流程被打断。

**复现条件**

- 对混组执行撤销认名；
- 按 Cmd+Z；
- 观察是否定位到对应卡片。

**根因**

`MATCH_FIELDS` 只有 `speaker_id / match_state / corrected`，没有 `speaker_raw`；`undo.js` 从 `before` 取 `speaker_raw` 必为空。

**修复建议**

- 把 `speaker_raw` 加入撤销快照字段，或单独记录 `raws`；
- 恢复后调用 `revealSpeakerCard()`；
- 对单句/整组/混组分别写回归测试。

**回归测试**

- 撤销后快照包含 `speaker_raw`；
- Cmd+Z 后目标卡进入视口并闪烁；
- 连续多次撤销/重做不定位错卡。

### BUG-17 “待听判”文案硬编码 `<60%`

**现象**

界面写“Top-1 相对可能性 <60%”，但默认 `auto_confirm_pct` 已是 0.65，预设也可能不同。

**影响**

- 用户按文案理解阈值，实际判定不同；
- 调参后文案不跟着变，产生不信任。

**修复建议**

- 从 `/api/settings` 或匹配分析响应读取阈值；
- 文案统一使用 `auto_confirm_pct` 的实时值；
- 在设置页与工程页使用同一格式化函数。

**回归测试**

- 修改阈值后文案同步变化；
- 预设切换后文案同步变化。

### BUG-18 `karaoke_enabled` 设置未在工程页生效

**现象**

设置页有“词级卡拉OK高亮”，工程页复选框默认 `checked`，启动时没有读取设置值；`/transcript` 返回的 `karaoke` 只是 `bool(words)`。

**影响**

- 用户关闭设置后仍看到逐词高亮；
- 老机器性能优化失效；
- 设置项“看起来存在但不生效”。

**修复建议**

- 工程页初始化时读取 `/api/settings`；
- 用 `karaoke_enabled` 设置复选框与 `S.list.setKaraoke()`；
- `/transcript` 的 `karaoke` 字段要么返回设置值，要么移除，避免双事实源。

**回归测试**

- 设置关闭后工程页默认不高亮；
- 用户临时勾选只影响当前页面，不反写设置（除非明确设计）；
- 刷新后行为一致。

### BUG-19 弹窗可访问性不足

**现象**

`dialog()` 只创建 `modal-mask` 和 `modal`，缺少 `role="dialog"`、`aria-modal`、`aria-labelledby`、焦点陷阱、初始聚焦与关闭后焦点恢复。

**影响**

- 键盘用户 Tab 会跑到遮罩后的页面；
- 读屏软件无法识别对话框边界；
- Esc 关闭后焦点回到 body，后续操作迷失。

**修复建议**

- 增加对话框 ARIA 语义；
- 打开时聚焦首个可操作元素或标题；
- 实现焦点陷阱；
- 关闭时恢复到触发按钮；
- 保留 Esc 与遮罩关闭行为。

**回归测试**

- Tab 不逃出弹窗；
- Esc 关闭后焦点回到触发按钮；
- 读屏树中对话框有可读标题。

### BUG-20 大量 chip/卡片不可键盘操作

**现象**

筛选 chip、标签 chip、视图 chip 等使用 `span/div + onclick`，没有 `tabindex`、`role`、Enter/Space 处理。

**影响**

- 键盘用户无法筛选、切换视图或管理标签；
- 与已有可访问按钮的交互不一致；
- 自动化测试也难以稳定定位。

**修复建议**

- 可点击 chip 改为 `<button type="button">`；
- 保留视觉样式，补 `:focus-visible`；
- 对必须使用 `div` 的场景补 `role="button"`、`tabindex="0"` 与键盘事件。

**回归测试**

- 所有筛选/视图/标签 chip 可 Tab 到达；
- Enter/Space 行为与鼠标点击一致；
- AX 树中角色为按钮。

### BUG-21 深色主题部分强调色对比度不足

**现象**

白字蓝底 `#3b82f6` 约 3.68:1；白字橙 `#f59e0b` 约 2.2:1；白字红 `#ef4444` 约 3.76:1。

**影响**

- 常规文本未达到 WCAG AA 4.5:1；
- 低视力用户在深色主题下更难读；
- 状态色与文字色的组合不一致。

**修复建议**

- 为强调色定义专用的 `--on-accent`，按背景亮度选择深/浅文字；
- 或调整底色明度，使白字达到 4.5:1；
- 用自动化对比度测试覆盖主题变量。

**回归测试**

- 深色/浅色主题所有语义色组合达到目标对比度；
- 状态标签、按钮、警告条均覆盖。

### BUG-22 窄屏顶栏与固定定位冲突

**现象**

顶栏在 394px 下换行，实际高度约 96px；播放器、说话人栏、设置导航仍使用 `top: 56px` 或 `66px`。

**影响**

- 设置导航被顶栏遮挡；
- 播放器/说话人栏吸顶位置错误；
- 窄屏下核心操作被遮住。

**修复建议**

- 用 CSS 变量 `--topbar-h`，由 JS 测量或 `ResizeObserver` 更新；
- 所有 sticky `top` 使用 `calc(var(--topbar-h) + gap)`；
- 窄屏下减少顶栏内容或改为可折叠导航。

**回归测试**

- 394px/720px/桌面三档下无遮挡；
- 顶栏换行后 sticky 元素仍正确；
- 设置页导航可见可点。

### BUG-23 394px 工程详情横向溢出

**现象**

394×820 下工程信息行、费用胶囊、待确认胶囊、筛选条与“批量改派”右侧被裁切；页面内容宽于视口。

**影响**

- 用户看不到完整状态与操作；
- 横向滚动不是显式设计，容易被误认为布局损坏；
- 窄屏/分屏用户无法完成审校。

**修复建议**

- 页头在窄屏改为单列：标题、状态、信息、动作依次排列；
- 费用/待确认胶囊允许换行或折叠为摘要；
- 筛选条在窄屏改为两行或可展开工具区；
- 给 `.detail`、`.ph-*`、`.filter-row` 增加 `min-width: 0` 与溢出测试。

**回归测试**

- 394px 下 `document.documentElement.scrollWidth <= innerWidth`；
- 所有按钮可点击且不被裁切；
- 320px 也不出现不可达操作。

### BUG-24 上传缺少进度、取消、超时与续传

**现象**

上传按文件顺序 `await`，注释写“并发上传”但实际串行；没有字节进度、取消、超时、断点续传。

**影响**

- 大文件上传时用户不知道进度；
- 网络中断只能重来；
- 多文件上传体验差。

**本轮修复**

- 使用 XHR 提供字节进度、取消与超时；
- 多文件逐个保留失败清单，当前页可直接“重试失败项”；
- 错误 toast 支持可访问的动作按钮，不再只报错不给出下一步；
- 文案明确：若上次其实已提交成功，需先刷新列表确认，禁止无依据宣称重试不会重复建工程。

**本轮测试**

- `test_upload_failure_has_inline_retry_action`：进度、取消、超时、动作 toast 与失败重试契约。

**明确残余**

- 未实现分片上传、幂等键或断点续传；
- 该能力需要新的上传协议与清理/对账规则，必须单独立项，不能由前端按钮伪装完成。

### BUG-25 上传建工程非原子

**现象**

`create_project()` 先建目录、写文件，再写 DB、入队；DB 或 enqueue 失败没有回滚。

**影响**

- 可能留下孤儿目录或半成品；
- 重试可能重复创建；
- 磁盘与列表状态不一致。

**修复建议**

- 用“临时目录 + 成功后原子 rename”或补偿清理；
- DB 失败删除目录；
- enqueue 失败删除 DB 行与目录，或标记为可恢复的 `created` 状态；
- 记录失败清理结果。

**回归测试**

- DB 失败无目录残留；
- enqueue 失败无工程行或可重试状态；
- 成功路径不受影响。

### BUG-26 导入音频整体读入内存

**现象**

`zf.read(audio_entry)` 整体读入内存；虽然有总量限制，但大包仍有峰值压力。

**影响**

- 大工程包导入可能 OOM；
- 与上传路径的流式写入不一致；
- 用户体验为“导入卡死/失败”。

**修复建议**

- 使用 `zf.open()` 流式复制到目标文件；
- 复制时累计实际解压字节，二次校验上限；
- 失败时删除半截文件。

**回归测试**

- 大包导入内存峰值受控；
- 超过上限时中途终止且无残留；
- 正常包内容完整。

### BUG-27 导入只信任 zip header

**现象**

`_open_import_zip()` 用 `i.file_size` 判断总解压大小，但实际读取时没有累计复核。

**影响**

- 恶意 zip 可伪造 header，绕过总量限制；
- 与“防 zip bomb”的安全目标不完全一致；
- 需要结合条目数、压缩比与实际读取字节。

**修复建议**

- 流式读取时累计实际字节；
- 超过上限立即中止；
- 增加压缩比阈值与单条目大小限制；
- 记录拒绝原因到审计日志（不含敏感内容）。

**回归测试**

- 伪造 `file_size` 的包被实际读取上限拦截；
- 正常大包不被误杀；
- 拒绝后无临时文件残留。

### BUG-28 `speakers.jsonl` 坏行缺少上下文

**现象**

每行 `json.loads` 没有行号/字段上下文，坏包只报笼统错误。

**影响**

- 用户无法判断包哪里坏了；
- 支持成本高；
- 导入失败后难以自救。

**修复建议**

- 捕获 `JSONDecodeError` 并附带成员名、行号、字段名；
- 错误信息不回显敏感内容；
- 前端展示“第 N 行 speakers.jsonl 格式错误”。

**回归测试**

- 坏行返回可定位错误；
- 错误信息不包含完整敏感文本；
- 正常包不受影响。

### BUG-29 跨模型包复用同名档案

**现象**

`_restore_speakers()` 同名档案直接复用现有 id，不校验 `model_version` 与中心维度。

**影响**

- 跨模型包可能把不兼容向量带入现有人员；
- 后续比对可能报版本不匹配或产生错误相似度；
- 用户以为“同名就是同一人”，但声纹空间不同。

**修复建议**

- 同名但模型版本不同 → 明确提示并让用户选择“复用/新建”；
- 校验中心维度；
- 在导入预览中列出冲突人员；
- 记录导入决策到审计日志。

**回归测试**

- 不同模型版本的同名档案不被静默复用；
- 维度不一致被拒绝；
- 用户选择新建时映射正确。

### BUG-30 导入最后 `probe()` 不在回滚范围

**现象**

`try` 块结束后才 `probe()`；若 probe 失败，工程已导入但接口返回错误。

**影响**

- 用户看到失败却留下工程；
- 重试可能重复导入；
- 状态与文件可能不完整。

**修复建议**

- 把 probe 纳入事务/补偿范围；
- 或 probe 失败只降级为 warning，返回“已导入但音频信息未读取”；
- 明确前端提示与重试入口。

**回归测试**

- probe 失败时要么完整回滚，要么返回可恢复成功；
- 不产生重复工程。

### BUG-31 导入音频非原子

**现象**

写文件、更新 DB、入队是三步；中间失败可能留下“有文件但状态未更新”或“状态已更新但未入队”。

**影响**

- 工程状态不可预测；
- 用户重试行为不一致；
- 需要人工排查。

**修复建议**

- 统一状态机：`empty → importing → created`；
- 失败回到 `empty` 并清理半截文件；
- 入队失败可重试，不重复写文件；
- UI 显示当前步骤。

**回归测试**

- 任一步失败后状态可恢复；
- 重试幂等；
- 成功路径只入队一次。

### BUG-32 纪要防幻觉承诺强于实际

**现象**

Markdown 路径只删除越界引用，没有检查每条结论是否带引用，也没有核验引用内容与结论语义。

**影响**

- 用户可能把“有引用角标”误认为“已核实”；
- 长纪要中的错误结论仍可能通过；
- 与设置页“三条防幻觉规则强制执行”的文案不完全一致。

**修复建议**

- 明确区分“引用可定位”和“结论已被原文支持”；
- 对关键段落（决议、行动项、负责人）做结构化校验；
- UI 显示“未带引用的结论”清单；
- 不要承诺本地无法保证的语义核验。

**回归测试**

- 无引用结论被标记；
- 越界引用被删除并告警；
- 行动项负责人不在花名册时被拒绝或标记。

### BUG-33 `looks_like_markdown()` 门槛过松

**现象**

≥40 字且有一个标题就收下；拒答式标题也可能被当纪要。

**影响**

- 失败被伪装成成功；
- 用户需要自己发现内容不可用；
- 重试机制不触发。

**修复建议**

- 增加必需章节/关键词/最小结构校验；
- 检测常见拒答模式；
- 对“只有标题+一句道歉”直接判失败；
- 保留用户可覆盖的“仍然保存”入口。

**回归测试**

- 拒答文本被判失败；
- 合法短纪要不被误杀；
- 失败后触发一次带错重试。

### BUG-34 / BUG-35 / BUG-36 / BUG-37 纪要长稿中间结果与模板问题

**现象**

- 任一 map chunk JSON 坏 → 整体失败；
- 重试重新跑全部 map；
- 详细版失败不保存已成功 map/reduce；
- 简洁版补跑仍重新跑 map；
- 简洁版 map 固定使用详细版模板。

**影响**

- 长会议重复付费；
- 用户等待时间成倍增加；
- 设置页对两套模板的预期与实际不一致。

**修复建议**

- 将 map 结果按 chunk 持久化（带内容哈希/模板版本）；
- 重试只补失败 chunk；
- 简洁版复用同一份 map 结果，或明确说明 map 共用详细版模板；
- 失败任务保留部分结果与“从断点继续”入口。

**回归测试**

- 第二个 chunk 失败后重试只调用失败 chunk；
- 简洁版补跑不重复 map；
- 模板变更使缓存失效；
- 费用记录与实际调用次数一致。

### BUG-38 / BUG-39 画像 stale 与 N+1

**现象**

画像 stale 用句子数相对 1.2 倍判断；`profiles_overview()` 对每个 speaker 调 `profile_state()`，每人全量查询。

**影响**

- 短句增多可能误判/漏判；
- 人数多时声纹库页变慢；
- 用户不理解“为什么说过期/不过期”。

**修复建议**

- 用 token/字符/有效语音时长等更稳定的语料量；
- 批量查询覆盖统计，避免 N+1；
- 在 UI 显示“新增了多少有效语料”；
- 提供手动标记“无需更新”。

**回归测试**

- 新增大量短句不误判；
- 新增有效长语音会触发 stale；
- 100 人总览查询次数为常数级。

### BUG-40 / BUG-41 / BUG-42 Provider 生命周期与安全提示

**现象**

- 删除 Provider 不检查画像/纪要引用；
- 默认/停用状态缺少全局提示；
- `extra_headers` 可填任意 HTTP 头且无风险提示。

**影响**

- 作业运行时才失败；
- 自动纪要可能悄悄换模型；
- 用户可能误配敏感头或覆盖认证头。

**本轮修复**

- 删除前检查纪要/画像引用并返回 409，要求显式 `force`；
- 设置页常驻当前默认 Provider，并提示“没有默认模型”；
- 设置页新增默认折叠的高级 JSON `extra_headers` 编辑器与明文存储风险说明；
- 前后端共同拒绝 `Authorization`、`Proxy-Authorization`、`Cookie`、`Host`、
  `Content-Length`、`Content-Type` 等受保护头；
- 后端校验错误改为 `InvalidRequest`，非法配置返回 `400 INVALID_REQUEST`，不再误报 `502 LLM_ERROR`；
- Provider 报错会自动展开高级区并把焦点定位到对应字段。

**本轮测试**

- `test_provider_delete_requires_force_when_notes_or_profiles_reference_it`；
- `test_settings_explain_current_default_provider`；
- `test_settings_show_effective_scope_and_header_warning`；
- `test_provider_api_rejects_protected_extra_headers`。

### BUG-43 备份包含主密钥且不加密

**现象**

备份包包含 `.keyfile`，备份包本身不加密；拿到包即可解密声纹库。

**影响**

- 备份文件成为高价值攻击目标；
- 用户可能把备份放到网盘/共享目录；
- 与“本地优先、隐私优先”的定位存在张力。

**用户决策与本轮修复（A 方案）**

- 默认备份不含 `data/.keyfile`，避免“拿到包即可解密声纹库”；
- `--with-key` 不再是静默开关：交互式必须完整输入 `yes`；
- 非交互环境没有 `--yes` 时 exit 2，且在确认前不创建任何备份包；
- 自动化确需整机灾备时，必须显式执行 `./backup.sh --with-key --yes`；
- MANIFEST 与命令文档明确标注密钥是否在包内。

**本轮测试**

- `test_backup_with_key_requires_confirmation_in_noninteractive_mode`；
- `test_backup_with_key_accepts_explicit_interactive_confirmation`；
- `test_backup_sh_excludes_env_and_states_key_position`。

**明确残余**

- A 方案不加密备份包；带 `.keyfile` 的包仍等同于声纹库钥匙，必须与包分开保管；
- 密码派生密钥加密（B 方案）未实施，如未来需要应单独立项并处理口令遗失不可恢复的风险。

### BUG-44 `diagnose.sh` 声称只读但会初始化数据库

**现象**

`_database_text()` 调用 `db.init_db()`，可能执行迁移、回填标签颜色、生成 `.bak`。

**影响**

- 诊断可能改变生产库；
- 用户以为只是“看状态”；
- 与“诊断只读”的预期不符。

**修复建议**

- 诊断使用只读连接与 `check_tables()`，不执行迁移；
- 需要迁移检查时单独提供 `--migrate` 显式参数；
- 诊断报告标注“只读/可能写入”。

**回归测试**

- 诊断前后数据库 mtime/内容不变；
- 缺表时只报告，不自动创建；
- 显式迁移模式才写入。

### BUG-45 脚本硬编码 8787

**现象**

`start.sh`、`preview.sh`、`stop.sh`、`status.sh`、`diagnose.sh` 硬编码 8787，忽略 `VS_PORT`。

**影响**

- 用户改 `.env` 后脚本行为不一致；
- 可能停错/查错端口；
- 与单端口契约的可配置性冲突。

**修复建议**

- 从 `.env` 读取 `VS_PORT`，默认 8787；
- 所有脚本共用同一解析函数/文件；
- 输出中显示实际端口。

**回归测试**

- `VS_PORT=9000` 时所有脚本一致；
- 未设置时默认 8787；
- 端口占用提示正确。

### BUG-46 `db.connect()` 异常时无条件 ROLLBACK

**现象**

`connect()` 在异常时执行 `con.execute("ROLLBACK")`；autocommit 连接没有活动事务时，可能用“没有活动事务”覆盖原始异常。

**影响**

- 真实错误被掩盖；
- 排查成本增加；
- 可能影响错误分类。

**修复建议**

- 检查 `con.in_transaction` 再回滚；
- 或用 `contextlib.suppress(sqlite3.Error)` 保留原始异常；
- 记录回滚失败但不覆盖主异常。

**回归测试**

- 无活动事务时原始异常保留；
- 有活动事务时正常回滚；
- 错误分类不漂移。

### BUG-47 / BUG-48 重复注册与重复检查

**现象**

- `app.py` 重复注册 `UnsafeProjectId` handler；
- `health()` 通过 `db_ok()` 与 `tables_ok` 重复调用 `check_tables()`。

**影响**

- 维护风险；
- 健康检查多做一次全表检查；
- 行为依赖注册顺序，测试可能掩盖。

**修复建议**

- 删除重复 handler；
- `health()` 复用已计算的 `tables_ok`；
- 增加静态检查/测试防止重复注册。

### BUG-49 TOS cleanup 只查前 1,000 个工程

**现象**

`tos_cleanup` 使用 `list_projects(limit=1000)`，历史工程可能漏清理。

**影响**

- 云端中转对象残留；
- 隐私与费用风险；
- 用户以为“一键清理”已全清。

**修复建议**

- 分页遍历全部未清理工程；
- 显示总数、成功、失败、跳过；
- 支持按工程精确清理。

### BUG-50 `get_segment` 未拒绝负 `start`

**现象**

只校验 `end <= start` 与最大 120 秒，未显式拒绝 `start < 0`。

**影响**

- ffmpeg 参数语义不确定；
- 可能产生异常或非预期切片；
- API 契约不完整。

**修复建议**

- 增加 `start >= 0`；
- 增加 `end <= duration`（若已知）；
- 返回统一 400 错误。

### BUG-51 单句建档整段解码

**现象**

每次单句建档调用 `ffmpeg.decode_pcm16()` 整段解码音频，再切片。

**影响**

- 长音频重复解码，内存与延迟高；
- 多次建档时成本叠加；
- 可能阻塞线程池。

**修复建议**

- 优先使用已提取的 utterance embedding；
- 没有时用 ffmpeg 直接按时间窗解码，而不是整段；
- 增加缓存或批量接口。

### BUG-52 `_do_no_need()` 返回 dict 重复键

**现象**

返回 dict 中 `action/speaker_raw/applied` 重复。

**影响**

- 行为无影响；
- 代码卫生与静态检查问题；
- 容易让后续维护者误以为有不同语义。

**修复建议**

- 删除重复键；
- 加一条 lint/测试防止回归。

### BUG-53 知识库首次打开时“全部工程”实体查询 500

**现象**

打开知识库即提示“服务内部错误”。日志显示 `/api/knowledge/entities` 抛出
`sqlite3.OperationalError: no such column: ue.utterance_id`。

**根因**

`repo_knowledge.list_entities()` 的 SELECT 与 COUNT 始终使用
`ue.utterance_id`、`ue.project_id`，但只有指定 `project_id` 时才 JOIN
`utterance_entities`。知识库首屏走的是“全部工程”，因此查询必然引用不存在的别名列。

**影响**

- 知识库首屏直接 500，用户无法进入检索、问答或实体视图；
- 单元测试只覆盖了“指定工程”，漏掉了真正的首屏路径；
- 这是 B 迭代验收时才暴露的阻断级回归。

**本轮修复**

- “全部工程”与“指定工程”都先 `LEFT JOIN utterance_entities`；
- 指定工程时把过滤条件放到 JOIN 条件中；
- 增加 `HAVING COUNT(DISTINCT ue.utterance_id)>0`，不返回无证据的零散实体；
- 在原 B4 回归中增加无 `project_id` 的实体查询，确保首屏路径永久覆盖。

**产品说明同步**

知识库页面新增“解决什么问题”说明：找回历史原话、追溯结论依据、串联人物与主题，
并明确它不是无依据聊天的聊天框。具体价值见 §8.3.1。

### BUG-54 后台任务坞看不到已执行的章节/纪要/画像任务

**现象**

章节整理已成功创建任务，但顶栏任务坞仍显示“空闲”；打开任务坞看不到任务记录。
健康检查同时出现另一处矛盾：任务已经结束，`queue.running` 仍残留项目到任务的映射。

**根因**

- `/api/tasks/active` 只返回 `running`、最近 10 分钟 `failed` 和成功后 **12 秒**
  的 `succeeded`。章节任务可能在这个窗口之外完成，用户稍后打开时就只剩空列表；
- 任务结束路径没有清理编排器内存中的 `_running_tasks`，导致健康检查显示幽灵运行态；
- 入队成功后没有立即触发全局任务坞刷新，只能等下一次 2.5 秒轮询。

**本轮修复**

- 统一任务接口按“运行中优先 + 最近 50 条所有状态”返回，覆盖 pipeline、翻译、纪要、
  画像、复核和章节；
- 任务坞显示“任务记录 · N 项”，抽屉内保留已完成、失败、取消和中断任务；
- 所有非 GET API 成功后广播 `vs:tasks-changed`，任务坞立即刷新；
- 编排器在任务 finally 中清理对应的 `_running_tasks`，并用 task id 防止误删同工程新任务；
- 回归覆盖章节任务完成后仍可查、健康检查无幽灵运行态，以及前端历史/即时刷新契约。

**明确边界**

当前是最近 50 条任务记录，不新增第二套队列或独立任务数据库；更久的历史筛选、导出和
跨工程批量操作仍属于 FEAT-03 完整版。

### BUG-55 任务坞只有空按钮，抽屉与任务记录不显示

**现象**

接口已返回任务，顶栏也能看到“后台任务”按钮，但按钮显示空闲、点击无反应、抽屉不存在。

**根因**

`taskdock.js` 构建抽屉头部时调用了 `el("div", null, [...])`。`el()` 的默认参数只处理
`undefined`，收到 `null` 后执行 `Object.entries(null)` 抛出 `TypeError`；动态导入的
`.catch()` 又静默吞掉异常，于是按钮已经插入、抽屉和事件监听却没有完成初始化。

**本轮修复**

- `el()` 将 `null` 规范化为空属性对象，兼容合法的“无属性”占位；
- 动态导入失败改为 `console.error` 输出，不再留下难以诊断的空按钮；
- 前端契约测试增加 `attrs = attrs || {}` 保护；
- 使用 Headless Chrome 实际加载页面，确认抽屉 DOM、50 条任务、章节/纪要/画像/翻译/
  流水线/复核记录和点击展开都真实存在。

**边界**

静态文本测试无法证明 DOM 一定可执行，因此真实浏览器冒烟必须保留在发布门禁中；
后续新增全站组件时也应至少做一次真实页面加载。

### BUG-56 任务坞轮询整块重绘，历史完成项挤占主视图

**现象**

任务坞每 2.5 秒出现一次明显闪烁；收起/展开时像页面在持续刷新。抽屉里大量已完成任务
占据主视图，但用户真正关心的是“现在正在跑什么”。没有运行任务时也不是清晰空态。

**根因**

- 每轮轮询都 `body.replaceChildren(...items.map(taskCard))`，所有卡片被销毁后重建；
- 卡片自带 `taskdock-card-in` 入场动画，运行点还有无限脉冲动画；
- “运行中”和“最近 50 条”混在同一个列表，历史成功项数量远大于当前任务。

**本轮修复**

- 顶栏只按运行中任务计算数量、平均百分比和进度条；无任务时显示“后台任务 · 空闲”；
- 抽屉默认页签为“正在执行”，无运行任务时显示明确空态和“查看最近记录”入口；
- 完成、失败、取消、中断任务移到“最近记录”页签，按需查看；
- 轮询使用 `state.cardViews` keyed 增量更新：已有卡片不重建，只改变化的文本、百分比、
  状态与动作；移除卡片入场和运行脉冲动画；
- 真实 Chrome 在桌面与 394px 下复核，无列表闪烁或页面级横向溢出。

**边界**

仍复用 `/api/tasks/active`，未引入第二套任务系统；只保留最近 50 条历史，不宣称无限归档。

### BUG-57 历史失败在每次切页后重复弹出

**现象**

切换任意页面或刷新后，都会再次出现“双语翻译失败……”“人物画像失败……”等旧 toast，
用户误以为任务刚刚再次失败。

**根因**

任务坞每次初始化都会拉取最近 50 条历史；旧的失败任务此前从未进入 `failuresSeen`，
因此每轮首次刷新都被当成“新失败”逐条弹出。

**本轮修复**

- 新增 `state.firstSnapshot`：首次快照只把已有失败 id 写入 `failuresSeen`，不弹 toast；
- 首次快照结束后才调用 `noteNewFailures()`，只提示真正新出现的失败；
- 历史失败仍完整保留在“最近记录”，不隐藏、不删除、不自动重试；
- 真实 Chrome 连续切页复核，不再重复出现旧失败提示。

**边界**

“首次快照”的取舍是：如果页面加载瞬间恰好有新任务失败，它会被视为历史基线而不弹 toast，
但仍可在“最近记录”中看到；这优先保护用户不被旧错误反复打扰。

### BUG-58 “知识库”信息架构不符合任务路径

**现象**

页面名为“知识库”，首屏以大 Hero、三张解释卡和长段产品说明为主；用户看不清应该先搜原话、
再问 AI，还是先看图谱。低频的 Viking 配置边界占据首屏，像介绍页而不是工作台。

**本轮修复**

- 页面从“知识库”改为面向任务的工作台，路由保留 `/knowledge.html` 兼容旧链接；
- 删除大 Hero、“解决什么问题”卡片和重复说明；
- `0.20.2` 进一步拆为「AI 检索 / 知识图谱」同页双页签：检索只保留一个查询入口，
  搜索结果按工程渐进展开，右侧 AI 回答必须由用户基于已有证据显式触发；
- 图谱页签独占完整三栏工作台，首次打开才加载；切换页签不销毁查询、证据、AI 回答或图谱选中状态；
- 页面与导航统一命名为“会议知识”，命中的是“跨会议知识复用”而不是某个后端模块；
- Viking 状态与调用边界收进可折叠 `details`，默认不干扰主任务；
- 修复 `replaceChildren(..., null)` 把 `null` 渲染成文本的问题；
- 桌面与 394px Chromium 实测无页面级横向溢出。

**边界**

设置页中的“知识库连接”仍描述 Viking 资源本身，不随页面改名；图谱关系仍只是逐字稿证据
共现/同章关联，不升级为人物亲疏、因果或影响力结论。

## 6. UI / UX / UE 评估

### 6.1 总体评价

**优点**

1. 桌面工程列表的信息层次清楚：标题、状态、时长、费用、标签、动作可快速扫描；
2. 工程详情页的“播放器 + 逐字稿 + 说话人栏”布局符合审校任务；
3. 说话人卡区分“已认名 / 未认名 / 混组”，并提供“逐句处理”“独立成新说话人”等操作，说明产品理解真实工作流；
4. 设置页按“用户为什么来改”分组，而不是按后端参数分类，方向正确；
5. 深色主题、状态色、波形、色块等视觉语言有统一感，不是模板化后台。
6. `0.20.2` 已将“会议知识”拆为「AI 检索 / 知识图谱」两个页签：前者只保留一个查询入口，
   先免费找原话，再由用户显式触发引用问答；后者独占完整关系工作台并按需加载。
   两种任务心智不再互相争抢注意力，工程范围与各自工作现场保持连续。

**本轮已修复、待完整浏览器验收**

1. 394px 级窄屏已补页头换行、工具区与 grid 子项收缩规则，代码层不再依赖固定宽度；
2. 可点击 chip / 标签 / 色板已改为 `button` 语义，并补 `:focus-visible`；
3. 弹窗已补 `role=dialog`、`aria-modal`、焦点陷阱与关闭后焦点恢复；
4. sticky 顶栏偏移已改为读取真实顶栏高度，并监听 `ResizeObserver`；
5. 深色语义色已调整，关键按钮与强调块的前景/背景组合更可读；
6. 长内容已有 6,000 句降级与工程列表加载更多路径。

**仍需保留的 UX 风险**

1. 尚未做 Chromium / Safari / Firefox 的完整视觉走查；
2. 尚无全量自动对比度测试，个别低频状态色仍可能不达标；
3. 纪要费用仍是创建后给出区间，不是付费前精确报价；
4. 上传有进度、取消、超时，但没有真正断点续传；
5. IndexedDB v2 录音恢复尚缺真实浏览器保存/恢复冒烟。

### 6.2 桌面端

| 维度 | 评价 | 建议 |
|---|---|---|
| 信息架构 | 工程列表与详情页职责清楚 | 保持；新增能力不要挤进页头 |
| 视觉层级 | 标题、状态、费用、动作有层次 | 费用胶囊在窄屏应折叠 |
| 操作效率 | 常用动作可达，低频动作收进“更多” | 已补 Cmd/Ctrl+K 命令面板；J/K、Space、U、E 快捷键继续保留 |
| 反馈 | 上传/处理有进度，但缺字节进度 | 增加分阶段/分文件进度 |
| 错误恢复 | 有 toast，但缺少“下一步动作” | 错误文案带重试/清理入口 |

### 6.3 窄屏（394px）

审计初稿确认的问题，本轮代码已逐项处理：

- 顶栏换行后高度约 96px，sticky 仍按 56/66px → 已改为读取真实顶栏高度；
- 工程详情页信息行、费用胶囊、待确认胶囊右侧被裁切 → 已补窄屏收缩与单列规则；
- 筛选条与“批量改派”右侧被裁切 → 工具区已改为可收缩、筛选条可横向滚动；
- 页面存在横向溢出 → 已补 `min-width:0` 与 520px 以下布局规则。

以上仍需在 394px 真实浏览器中截图验收，静态规则通过不等于视觉已经完美。

建议：

1. 页头窄屏改为单列，状态与费用换行；
2. 筛选条允许两行，或把“批量改派”收进工具菜单；
3. 用 `--topbar-h` 统一 sticky 偏移；
4. 在 CI 中加入 394px 截图/溢出断言。

### 6.4 可访问性

| 问题 | 影响 | 建议 |
|---|---|---|
| 弹窗无 ARIA/焦点陷阱 | 键盘与读屏用户迷失 | 补 dialog 语义与焦点管理 |
| chip 非按钮 | 无法 Tab/Enter 操作 | 改为 button 或补 role/tabindex |
| 对比度不足 | 低视力用户难读 | 调整语义色/文字色 |
| 动效无 reduced-motion | 晕动症用户不适 | 尊重 `prefers-reduced-motion` |
| 状态色单独承载信息 | 色盲用户难辨 | 同时提供文字/图标 |

注：弹窗 ARIA/焦点管理、chip 键盘语义、深色强调色对比度与 sticky 偏移已在本轮修复；
上表保留的是完整验收前仍需复核的残余项。`prefers-reduced-motion` 与状态色非颜色提示
尚未作为本轮修复承诺。

### 6.5 交互细节建议

| 编号 | 建议 | 价值 | 成本 |
|---|---|---|---|
| UX-01 | 全局命令面板（Cmd+K）：跳工程、找人、搜索逐字稿、执行动作 | 高频效率 | 中 |
| UX-02 | 工程详情快捷键：J/K 上下句、空格播放、Enter 编辑、U 撤销认名 | 审校效率 | 低 |
| UX-03 | 说话人卡固定“上一张/下一张”导航 | 长列表审校 | 低 |
| UX-04 | 批量操作前显示影响范围与可撤销提示 | 防误操作 | 低 |
| UX-05 | 错误 toast 带“查看详情/重试/清理”动作 | 可恢复性 | 低 |
| UX-06 | 上传队列显示每文件字节进度与失败原因 | 大文件体验 | 中 |
| UX-07 | 费用胶囊点击展开“本次/本月/预估” | 费用透明 | 低 |
| UX-08 | 设置项修改后显示“已生效/需重启/仅新任务生效” | 减少困惑 | 低 |
| UX-09 | 长任务统一任务中心（转写/纪要/画像/导出） | 可观测性 | 已落地轻量全站任务坞；完整历史/导出任务化后置 |
| UX-10 | 空状态提供“导入示例/查看手册”而非只有文字 | 上手效率 | 低 |
| UX-11 | 翻译/纪要/画像按任务所在页面展示真实进度，完成后自动收敛 | 降低等待焦虑与误操作 | A2 后续已落地 |

### 6.6 产品想法评估：后台任务分区进度

**结论：方案合理，适合 VoiceScribe，但需要坚持“进度真实、位置就近、完成后收敛”三条原则。**

1. **双语翻译挂在工程详情页**：翻译的输入与结果都属于当前工程，用户在工程页发起、
   在工程页等待最自然；进度以 `已完成句数 / 全部句数` 计算，不按批次或时间伪造。
2. **纪要挂在工程详情页**：纪要是单工程产物，和逐字稿位于同一上下文；任务卡与纪要弹窗
   共享同一任务状态，弹窗打开时由弹窗刷新，弹窗关闭时完成后重拉工程页。
3. **画像挂在声纹库页**：画像属于“人”而不是某一个工程，且会跨工程汇总语料；把进度挂在
   任一 anchor 工程会让用户误以为它只处理那场会议，声纹库页才是稳定归属。
4. **翻译运行中不刷新逐字稿**：避免长列表重排、播放位置丢失和用户误以为旧译文逐句闪现；
   到 100% 后短暂停留、任务卡自动消失，再一次性刷新。纪要/画像在各自弹窗已打开时由弹窗
   局部刷新，没有打开的宿主页面才在完成后重拉一次。
5. **翻译不可取消是正确边界**：模型调用已经发生或已进入队列后，中途取消只会制造
   “部分句子付费、部分句子未处理”的不可解释状态。关闭双语只关闭展示，不删除译文；
   重新生成采用显式确认和逐句覆盖，旧正文在新结果成功前保留。
6. **失败不能按成功路径自动消失**：失败卡保留错误码、原因和重试入口；自动重试或重新
   打开页面时，服务端 `tasks.progress` 只允许单调前进，避免百分比倒退。

**落地反馈（`0.17.0` 起，`0.19.2` 收口）**：用户验收时明确表示“看不到任何进度条和百分比”。
这说明只在所属页面挂进度卡仍不够，任务反馈必须跨页面持续可见。因此已补顶栏任务胶囊
（运行数 + 真实平均百分比 + 迷你进度条）和全站任务坞；任务开始后无需刷新即可看到，
点击可查看阶段、工程、已用时间、失败原因与重试。`0.19.2` 进一步统一“运行中优先 +
最近 50 条所有状态”的任务记录，章节、纪要、画像、翻译、复核和流水线均可回看；
更久的历史筛选、导出任务化与完整审计仍归 FEAT-03 完整版。

## 7. 同类产品调研

> 以下“官方说明”来自各产品公开页面；“分析”是结合 VoiceScribe 定位的判断，不代表竞品内部实现。

### 7.1 对照表

| 产品 | 官方公开能力（摘要） | 对 VoiceScribe 的启示 | 不建议照搬 |
|---|---|---|---|
| **Otter** | 转写、会前简报、实时教练、自动跟进；Ask Otter 跨会议搜索与问答；自动行动项并分配；Slack/Zoom/Salesforce/Claude/Google Drive/Notion 集成；Business `$19.99/用户/月`，6000 分钟/月，单次最长 4 小时 | 跨会议知识检索、行动项闭环、会前简报是高价值方向 | 云端多租户、会议机器人 |
| **Fireflies** | 转写、说话人识别、AI 摘要、行动项；Meeting Search 可定位到句子与时间戳；AskFred 跨会议问答；Live Assist；说话时长/情绪/主题追踪；200+ AI Skills；100+ 语言；CRM/ATS 集成；MCP Server | 逐句时间戳检索、说话时长分析、MCP 连接器值得借鉴 | 情绪分析若涉及人格推断需谨慎 |
| **Granola** | 不用会议机器人，使用电脑音频；会前 Brief；会中辅助笔记；会后 notes/action items/follow-ups；Granola Chat 跨会议记忆；日历同步；移动端/Apple Watch；MCP Connector；private by default | “不打扰会议”的采集方式、会前简报、跨会议记忆 | 硬件/移动端不是当前优先级 |
| **Notta** | 转写、总结、协作、搜索；58 种语言；Notta Brain/AI Chat；生成 PPT/信息图；Google Drive/Notion/Slack/Salesforce/Zoom/Teams/Meet 集成；Free 120 分钟/月，Pro 起 `$8.17/月`（年付） | 多语言、导出生态、AI Chat | 通用办公套件式扩张会稀释本地声纹优势 |
| **通义听悟** | 实时转写、多语言同步翻译；1 小时音视频约 5 分钟转写；说话人区分；章节速览、待办；企业/API/私有化部署 | 章节速览、待办、私有化叙事 | 大厂生态绑定 |
| **飞书妙记** | 音视频转文字；AI 总结、结构化章节纪要、待办识别；评论/@同事/分享；会后自动生成纪要文档；飞书生态、硬件录音豆 | 纪要文档化、协作评论、生态导出 | 多用户协作不是当前定位 |
| **讯飞听见** | 1 小时音频最快 5 分钟出稿、边录边转；多语种转写翻译；实时重点/待办/纪要；图文结构化纪要；企业 API/SDK、私有化部署、数据安全 | 转写速度、结构化纪要、私有化 | 以准确率宣传替代可验证证据 |
| **Plaud** | AI note-taking 硬件与 App；多设备形态；AI Notes、Plaud Agent、Skills、Connectors；长期记忆与上下文积累；官方提示录音前取得同意 | 长期记忆、Skills/Connectors、录音合规提示 | 硬件投入与多设备形态 |

### 7.2 官方链接

- Otter：https://otter.ai/
- Fireflies：https://fireflies.ai/
- Granola：https://www.granola.ai/
- Notta：https://www.notta.ai/
- 通义听悟：https://tingwu.aliyun.com/
- 飞书妙记：https://www.feishu.cn/product/minutes
- 讯飞听见：https://www.iflyrec.com/
- Plaud：https://www.plaud.ai/

### 7.3 竞品结论

1. **通用会议助手的主战场是“会前-会中-会后闭环”**：简报、实时辅助、行动项、跨会议问答、集成；
2. **VoiceScribe 的差异化不在“也能总结”**，而在“本地声纹身份 + 人工治理 + 证据链”；
3. 因此功能扩展应优先增强“身份与证据”的复用价值，而不是盲目增加通用 AI 功能；
4. 竞品的“跨会议搜索/问答”值得做，但必须带引用、可回溯到句子与时间戳；
5. 竞品的“情绪/人格”类能力应谨慎，避免超出 VoiceScribe 的可验证边界。

## 8. 功能扩展建议

> 所有建议编号 `FEAT-xx`，在决策表中可逐项选择。优先级是“相对 VoiceScribe 当前阶段”的判断，不是竞品功能清单的简单排序。

### 8.1 快速收益（0–1 个迭代）

| ID | 建议 | 用户价值 | 实现要点 | 风险 |
|---|---|---|---|---|
| FEAT-01 | 上传字节进度、取消、超时、失败重试 | 大文件可用性 | XHR/流式读取；服务端清理半成品 | 低 |
| FEAT-02 | 工程列表分页/无限滚动 | 数据增长后不“消失” | 远程分页 + 搜索 + 保持滚动位置 | 低 |
| FEAT-03 | 全局任务中心 | 转写/纪要/画像/导出可观测 | 复用 tasks 表与 SSE；统一状态 | 中 |
| FEAT-04 | 费用预估与确认 | 付费前可预期 | 字符数/分段数 × Provider 单价；批量总览 | 中 |
| FEAT-05 | 键盘快捷键与命令面板 | 审校效率 | Cmd+K、J/K、空格、U、E | 低 |
| FEAT-06 | 弹窗焦点管理与 ARIA | 可访问性 | dialog 语义、焦点陷阱、恢复 | 低 |
| FEAT-07 | 窄屏布局修复 | 分屏/移动可用 | `--topbar-h`、单列页头、筛选两行 | 低 |
| FEAT-08 | 录制分块落盘 | 长录音可靠性 | IndexedDB/OPFS + 恢复 | 中 |
| FEAT-09 | 设置项生效提示 | 减少“设置了没用” | 每项标注生效范围 | 低 |
| FEAT-10 | 错误恢复动作化 | 降低支持成本 | toast 带重试/清理/查看详情 | 低 |

### 8.2 中期能力（1–3 个迭代）

| ID | 建议 | 用户价值 | 实现要点 | 风险 |
|---|---|---|---|---|
| FEAT-11 | 跨工程全文/语义检索 | 找回历史结论 | 先做 SQLite FTS5，再评估向量；结果带时间戳 | 中 |
| FEAT-12 | 带引用的会议问答 | 可信问答 | 只基于逐字稿；回答必须带句子引用；无引用则拒答 | 中 |
| FEAT-13 | 行动项/负责人/截止日期 | 会后闭环 | 结构化提取 + 人工确认 + 导出 | 中 |
| FEAT-14 | 章节分段与章节摘要 | 长会议导航 | 整篇语义理解；章节标题/概述/明细可编辑；完成后触发 | 中 |
| FEAT-15 | 人物会前简报 | 复用人物资产 | 基于历史工程生成“上次讨论/待办/关注点” | 中 |
| FEAT-16 | 双语逐字稿/翻译 | 跨语言会议 | 保留原文时间轴，译文独立层 | 中 |
| FEAT-17 | 本地 ASR fallback | 断网/隐私场景 | 可选本地模型；与云端结果可切换 | 高 |
| FEAT-18 | 多样本声纹治理 | 提升识别质量 | 样本分层、场景权重、异常样本标记 | 中 |
| FEAT-19 | 标签/实体/轻量知识图谱 | 人物与主题关联 | 先做标签与实体，不急于图数据库 | 中 |
| FEAT-20 | 飞书/Notion/Obsidian 导出 | 生态衔接 | Markdown 优先；保留引用与时间戳 | 低 |

### 8.3 20 条扩展建议与取舍

> **20 条作为独立产品扩展尚未全部立项。** A1/A2/B 已落地与缺陷重叠的基础能力、
> 双语、Markdown、检索、引用问答、章节、样本治理与轻量任务坞；`0.20.0` 已补
> FEAT-05 命令面板并增强 FEAT-19 证据关系图；`0.20.1` 修正任务坞稳定性与历史失败提示，
> `0.20.2` 重做 FEAT-11/12/19 的呈现方式，不新增 FEAT 范围。FEAT-13/15/17 明确不做，团队协作不做；
> FEAT-01、FEAT-03、FEAT-20 的剩余范围与第三方连接器继续观察。不能把已落地子集等同于
> “20 条全部完成”。

| ID | 建议 | 是否建议扩展 | 建议阶段 | 理由与边界 |
|---|---|---|---|---|
| FEAT-01 | 上传字节进度、取消、超时、失败重试 | 建议做；A1 已落地基础能力 | A1 已完成 | 分片/断点续传仍需单独立项 |
| FEAT-02 | 工程列表分页/加载更多 | 建议做；A1 已落地 | A1 已完成 | 数据增长后不再静默隐藏 |
| FEAT-03 | 全局任务中心 | 轻量任务坞已做；完整版暂缓 | B + v0.20.1 已完成运行态主视图与历史分离 | 顶栏只突出运行中任务；抽屉默认“正在执行”，最近记录按需查看；完整筛选/导出任务化后置 |
| FEAT-04 | 费用预估与确认 | 建议做；A1 已落地纪要预检 | A1 已完成 | 付费前可见是信任基础 |
| FEAT-05 | 键盘快捷键与命令面板 | 建议做；已完成 | `0.20.0` 完成 | J/K、Space、U、E 保留；Cmd/Ctrl+K 可跳页、找工程、找人、图谱检索与打开任务坞 |
| FEAT-06 | 弹窗焦点管理与 ARIA | 建议做；A1 已落地基础能力 | A1 已完成 | 嵌套弹窗只让最上层响应键盘 |
| FEAT-07 | 窄屏布局修复 | 建议做；A1 已完成静态/浏览器验收 | A1 已完成 | Safari/Firefox 仍需实机走查 |
| FEAT-08 | 录制分块落盘 | 建议做；A1 已落地 IndexedDB 分块/恢复契约 | A1 已完成基础 | 真实长录音/崩溃恢复仍需人工冒烟 |
| FEAT-09 | 设置项生效提示 | 建议做；A1 已落地 | A1 已完成 | 减少“设置了没用”的支持成本 |
| FEAT-10 | 错误恢复动作化 | 建议做；A1 已落地 | A1 已完成 | 上传失败可当前页重试 |
| FEAT-11 | 跨工程全文/语义检索 | 建议先做 SQLite FTS5，语义检索按需接入 | B1 + Viking 可选连接已完成 | FTS5 + 短词 LIKE 保底；Viking 仅作补充证据源，未配置时完全本地可用 |
| FEAT-12 | 带引用的会议问答 | 检索稳定后做 | B3 已完成 | 必须带句子引用，无依据/引用不合格则拒答 |
| FEAT-13 | 行动项/负责人/截止日期 | 不做 | 用户已确认 | 当前系统没有连接人，单人行动追踪价值不足 |
| FEAT-14 | 章节分段与章节摘要 | 建议中期做 | B2 / v0.19 语义化完成 | 完成工程由用户触发；全篇理解后分章，标题/概述/明细可编辑、可回听 |
| FEAT-15 | 人物会前简报 | 不做 | 用户已确认 | 暂无这类使用需要 |
| FEAT-16 | 双语逐字稿/翻译 | 建议做，已按用户要求落地 | A2 已完成 | 默认英语；费用预检；双语对照/仅第二语言；导出跟随显示模式 |
| FEAT-17 | 本地 ASR fallback | 不做 | 用户已确认 | 暂无断网/本地 ASR 需求，成本高 |
| FEAT-18 | 多样本声纹治理 | 建议做 | B5 已完成 | 样本筛选、异常提示、撤销/恢复后立即重算中心 |
| FEAT-19 | 标签/实体/轻量知识图谱 | 建议做；已增强 | B4 + `0.20.0` 增强 | 人物/组织/日期/数字/主题；同句实线、同章虚线、节点拖拽/缩放、点击关系查看原句或章节证据；仍不引入图数据库 |
| FEAT-20 | Markdown/Obsidian 导出 | 建议先做 Markdown | A2 已完成 Markdown 子集 | 第三方连接器后置，需授权与维护 |

不建议优先扩展的方向：

| 方向 | 结论 | 原因 |
|---|---|---|
| 实时认名 | 不做优先项 | 声纹证据不足时实时给名字会放大误认 |
| 声音推断人格/健康/欺骗 | 不做 | 科学证据不足，伦理与合规风险高 |
| 声音克隆 | 不做 | 与本地隐私定位冲突 |
| Redis/Celery/全量向量库重构 | 不做优先项 | 破坏单进程单端口优势；Viking 只作为可选外部证据源，不替代本地索引 |
| 复杂人物关系图谱 | 暂缓 | 身份准确率与证据链未稳定前投入产出低 |
| 多租户 SaaS | 不做 | 会重写安全模型，偏离本机单人定位 |

### 8.3.1 B 迭代落地记录（`0.17.0`）

| 包 | 能力 | 已落地范围 | 明确边界 |
|---|---|---|---|
| B1 / FEAT-11 | 跨工程全文检索 | SQLite FTS5 trigram；多词 AND；3 字以上走 FTS，短词回退 LIKE；工程/人物过滤；会议知识页按工程分组并高亮 | 本地索引不依赖云端；Viking 语义检索作为可选补充 |
| B2 / FEAT-14 | 章节分段与摘要 | v0.19 起改为整篇语义整理：仅完成/定稿工程可触发；长稿 map-reduce；显示标题、概述、2–5 条明细与起止时间；右栏纵向时间线；任务真实进度；失败保留旧章节 | 仍需人工复核模型归纳；边界与覆盖由本地校验，语义正确性不等于逐条事实审计 |
| B3 / FEAT-12 | 带引用会议问答 | 先本地检索证据，再调用一次模型；引用必须是原文连续子串；无证据不调用模型；引用不合格整次拒答；调用写 `llm_calls` | 不保证模型归纳在语义上绝对正确，只保证引用可核验 |
| B4 / FEAT-19 | 标签、实体、轻量知识图谱 | B4 提供人物、组织、日期、数字指标、术语/标签主题、逐句证据与证据跳转；`0.20.0` 增加同句实线、同章虚线、证据解释、原生 SVG 拖拽/缩放 | 不引入图数据库；抽取是确定性规则，复杂实体、别名与跨句指代仍需后续增强 |
| B5 / FEAT-18 | 多样本声纹治理 | 按场景/来源筛选、异常提示、撤销/恢复样本、最后一条有效样本保护、变更后立即重算中心 | 不改变“实时比对只读 center_embedding”的 H4 契约 |
| FEAT-03 子集 | 全站统一任务可见性 | 顶栏只显示运行数、平均百分比与迷你进度条；抽屉默认“正在执行”，无任务时为空状态；完成/失败任务放“最近记录”按需回看；2.5 秒 keyed 增量轮询，卡片不重建、不重播动画；首次快照不弹历史失败 toast | 更久历史检索、复杂筛选、导出任务化与完整任务审计仍后置 |

会议知识主要解决四类用户问题：

1. **“我记得说过，但找不到在哪”**：用关键词或原话片段跨工程定位到具体句子和时间点；
2. **“这个结论是谁在什么上下文说的”**：引用问答必须附原文短句，点击即可回到工程与录音；
3. **“同一个人/主题之前讨论过什么”**：实体与共现把人物、组织、日期、数字和主题连起来；
4. **“我不想让模型凭空编”**：无证据直接拒答，引用校验失败整次作废，不把模型常识混进会议结论。

它适合旧决策复盘、跨会议查找结论、访谈资料回顾和写材料前核对原话。它不替代完整的
行动项管理、人物会前简报或团队协作，这些仍属于后续候选能力。

团队协作、账号权限与多人共享仍明确不做。

### 8.3.2 知识库连接器产品化（`0.18.0`–`0.18.3`）

用户的核心诉求不是“多一个配置框”，而是让外部知识库在真实产品里**可发现、可验证、可降级**：

| 用户问题 | 产品化处理 |
|---|---|
| 不知道 API Key 能做什么 | 设置页明确区分：库级 API Key 只访问绑定知识库；AK/SK 才具备账号级列库能力 |
| 应该先加载知识库吗 | 两条路径都支持：已有 Key 直接填 Key + 真实库名；只有 AK/SK 时可先保存管理凭据、加载列表、选择库，再补绑定该库的 Key |
| 为什么固定一个知识库名 | 不再写死。`voicescribe_knowledge` 只作为输入示例；实际值必须来自用户选择或 Key 绑定关系 |
| 填完 Key 不知道对不对 | “保存并测试”发起一次最小真实检索，记录 connected / auth_failed / collection_not_found 等状态、延迟与 request_id |
| 不想手抄知识库名称 | 配置有权限的 AK/SK 后可真实“加载知识库”并下拉选择；输入 AK/SK 后即可直接加载，不要求先有一套成功检索配置 |
| 不知道库属于哪个项目 | 库级 API Key 也能查询它可见的绑定库；新增“用 API Key 识别库与项目”，自动填入选中的 `project`，连接测试时也会在项目为空时自动补齐 |
| 不同用户地域不确定 | 设置页可配置地域 ID 与 API Endpoint；官方域名白名单校验，默认北京只是初始值，不是代码硬编码事实 |
| 不知道如何启用 / 是否必须配置 | 未配置 Key 时会议知识页仍保留“本地检索与引用问答”；只把 Viking 标为可选的“语义增强”，按钮直达 `/settings.html#knowledge`。页面明确说明 Viking 不自动上传逐字稿、空库语义召回为 0 |
| 担心云端故障拖垮本地使用 | FTS5、实体图谱与本地引用问答始终可用；Viking 召回失败只显示“已降级”，不返回页面级 500 |
| 担心密钥泄露 | API Key/AK/SK 使用现有 AES-GCM 加密；GET 只返回存在性和掩码；不进日志或普通设置白名单 |
| 换 Key/坏密文如何恢复 | 密文无法解密时显示明确配置错误、禁止假装“已配置”，可重新填写覆盖；保存后旧测试结果失效 |
| 鉴权失败到底错在哪 | 分开提示“知识库 API Key”与“AK/SK 签名”两类失败，并展示脱敏的 HTTP 状态、火山错误码和 request_id；不再把所有失败笼统解释成“未绑定知识库” |

连接稳定性还必须守住两条边界：Viking 只补充召回，不替代本地原文；所有外部证据仍要通过本地
引用子串校验才能展示。`0.18.2` 已用真实 Key 验证：该 Key 可读取绑定库，库所属项目为
`volcengine_standalone_project_…`；此前空 `project` 导致 `1000001`，带入项目后检索返回 200。
这说明“Key 无效”和“项目未填”必须分开诊断。离线测试新增项目自动识别、API Key 可见库、
地域/Endpoint 配置三条契约；真实库名不存在、网络超时、rerank 计费和真实延迟仍需继续验收。

`0.18.3` 当时的边界是**只连接、不自动同步**。该历史限制已在 `0.21.0` 被显式索引闭环替代：
稳定会议必须由用户确认后同步，关键词检索仍完全本地；AI 问答在本轮改为需要知识库已配置且
当前范围存在活动索引。把“连接成功”误当成“逐字稿已进入云端”的问题，通过覆盖状态、同步
确认、任务进度和空索引引导解决。

### 8.3.3 命令面板与证据关系图增强（`0.20.0`）

本轮按用户确认实施 FEAT-05 和 FEAT-19；FEAT-07/08/11/12 先做验收。

| 能力 | 实现 | 用户价值 | 明确边界 |
|---|---|---|---|
| 全站命令面板（FEAT-05） | 所有页面自动挂载；Cmd/Ctrl+K 打开；支持页面跳转、工程/人物搜索、全文检索入口、引用问答入口、打开任务坞、切换主题；↑/↓/Enter/Esc 与输入法组合态完整避让 | 高频用户不再需要先找页面或按钮；任务进度与全局检索都能从一个键盘入口到达 | 不在每次键入时请求全文检索；搜索动作跳到知识库后由用户主动执行，避免误触发模型费用 |
| 证据关系图（FEAT-19） | 后端新增 `GET /api/knowledge/graph`；节点来自实体索引，边区分“同句共现”（实线）与“同章关联”（虚线）；返回强度、工程、章节及可回跳原句；前端使用原生 SVG 力导向布局，支持拖拽、缩放、重置、键盘聚焦 | 用户不仅看到“谁和谁有关”，还能追问“因为哪句话/哪个议题有关”；人物、主题、日期、数字形成可核验的会议记忆网络 | 关系是证据聚合，不是模型推断的社交关系；别名与跨句指代仍可能漏召回；不引入图数据库 |
| 章节主题入图 | 章节标题作为该章节内所有句子的议题实体；同章关系不再是空泛共现 | 解决“章节标题没被原话说出口，所以图谱看不到议题”的漏召回 | 章节标题修改后需重建实体索引才会更新图谱 |
| 多页面验收（FEAT-07/08/11/12） | 复核 394px 窄屏、IndexedDB 录音落盘/自愈、FTS5 + LIKE 检索、引用问答拒答路径 | 在继续扩面之前确认基础能力没有回退 | 真实 Safari/Firefox、真实长录音崩溃恢复和真实 Provider 召回质量仍需人工冒烟 |

命令面板是“导航与动作入口”，不是第二个全局搜索实现：工程/人物先本地过滤，全文检索和
引用问答通过带查询参数的跳转交给会议知识页；因此仍只有一个检索事实源、一个付费确认闸门。
关系图同样是“证据视图”而不是自动生成的人际关系结论，任何连线都应能回到原句或章节。

### 8.3.4 任务坞稳定性与图谱检索重设计（`0.20.1`）

本轮不是新增功能数量，而是修正两个高频体验断点：

| 问题 | 用户感受 | 本轮处理 | 产品边界 |
|---|---|---|---|
| 任务坞每 2.5 秒整块重绘，并带入场/脉冲动画 | 列表闪烁，像页面在反复刷新；已完成记录挤压当前任务 | 改为主视图只显示“正在执行”；历史记录独立页签；keyed 增量更新只改变化节点；移除卡片入场与运行脉冲动画 | 仍复用 `/api/tasks/active` 单一事实源；不引入第二套任务系统 |
| 历史翻译/画像失败在每次切页或刷新后重复 toast | 用户被已经处理过的旧错误反复打断，误以为任务刚刚再次失败 | 首次快照只建立 `failuresSeen` 基线并静默；首次快照之后新出现的失败才 toast；历史失败仍可在“最近记录”查看 | 不隐藏失败证据，也不自动重试或删除历史 |
| “知识库”命名与页面像产品说明页，Banner/解释多、操作路径散 | 用户不知道先搜原话、再问 AI，还是先看图谱 | 统一改名为“图谱检索”；删除大 Hero 与“解决什么问题”卡片；按真实任务顺序组织为搜索命令栏、原话检索/引用问答、实体/关系图/证据工作台 | 路由仍保留 `/knowledge.html`，避免破坏命令面板和历史链接；设置中的“知识库连接”仍指 Viking 资源，不强行改名 |

页面设计以三个连续动作组织，而不是按后端模块堆卡片：

1. **找原话**：顶部一条搜索命令栏，结果直接给工程、句子和播放时间；
2. **问结论**：右侧引用问答只基于本次证据回答，每条结论可回链；
3. **看关系**：下方左侧选实体，中间看关系图，右侧看实体证据、关系依据与最强关联。

Viking 的配置状态、是否自动上传、空库行为等低频信息收进可折叠“数据源与调用边界”，
不再占据首屏。桌面与 394px Chromium 实机复核均无页面级横向溢出。

### 8.3.5 会议知识双页签重设计（`0.20.2`）

**设计判断：同页双页签，不拆两个独立路由。**

用户在同一页面里实际有两种不同心智：

- “我有明确关键词，想找原话在哪里” → AI 检索；
- “我没有明确关键词，想沿人物、组织和议题看看” → 知识图谱。

如果拆成两个路由，导航会变重，工程范围、查询和实体选择需要重复维护，检索结果也无法自然
过渡到关系探索。继续把搜索、问答与图谱堆在同一屏，则两个输入框、两个空状态和三套解释
会互相争抢注意力。因此保留 `/knowledge.html`，用标准 `tablist / tab / tabpanel` 分离任务，
同时共享工程范围；两个面板分别保留自己的结果与选中状态，切换不销毁工作现场。

| 区域 | 用户任务 | 产品处理 |
|---|---|---|
| AI 检索 | 先确认“原话说过没有”，再决定是否花模型费用归纳 | 只保留一个查询框；首次检索只走本地 FTS5/LIKE，不调用模型；有证据后才启用“用 AI 回答”；执行前仍需费用确认 |
| 证据结果 | 快速判断相关性与出处 | 按工程分组，默认每组显示 5 句，渐进展开；关键词高亮；显示句号、说话人和播放时间；点击直接回原录音 |
| AI 回答 | 得到可核验的跨会议结论 | 固定在右侧证据视图；回答逐条引用；无证据、查询已修改或引用不合格时不可回答/整次拒答 |
| 知识图谱 | 从实体出发发现跨会议关联 | 独占完整三栏空间；首次切到页签才加载；节点、连线、实体证据和最强关联保持原交互 |
| 工程范围 | 控制分析边界 | 两个页签共享同一个范围选择器；范围变化后，当前视图立即重查/重载，另一视图数据标记为待重载 |

**兼容与可访问性**

- URL 使用 `?view=search` / `?view=graph`，保留 `?q=`、`?ask=`、`#search`、`#ask`、`#graph`
  旧入口；命令面板进入 `ask` 时只预填问题并完成本地证据检索，不自动产生模型费用。
- 页签支持 `aria-selected`、`aria-controls`、`tabindex`、左右方向键、Home/End；面板有
  `role=tabpanel` 与可读名称。
- 桌面为“证据列表 + 粘性 AI 回答”双栏；900px 以下转单列，650px 以下按“查询 → 证据 → 回答”
  纵向排列，并在结果头部提供“用 AI 回答”快捷跳转，避免长结果把回答入口推到很远。
- 页面不增加 Banner、营销式解释或装饰卡片；低频数据源边界继续折叠。

**验收口径**

- 静态契约覆盖双页签 ARIA、键盘切换、单一查询入口、无结果禁止回答、搜索函数不调用模型、
  旧 URL 兼容、5 条渐进展开、图谱延后加载与 394px 单列规则；
- 真实 Chrome 桌面验证图谱加载、检索结果、费用确认弹窗；394px 验证查询、结果、AI 回答纵向
  排列与无横向溢出；
- 离线测试仍不调用真实 Viking 或 LLM，生产质量与费用必须另做真实 Provider 小样本验收。

### 8.3.6 会议知识闭环与图谱检索工作台（`0.21.0`）

本轮解决的不是“再加一个搜索框”，而是补齐一个真实可用的知识闭环：

```text
稳定会议（已完成说话人确认 / 已定稿）
  → 用户显式确认同步
  → 本机 TOS 临时中转
  → Viking 文档解析与活动版本切换
  → FTS5 原句命中 + Viking 语义召回
  → 回链本地 utterance / speaker / timestamp
  → LLM 生成带引用回答
  → 引用逐条原文校验，不合格整次拒答
```

| 用户问题 | 本轮产品处理 | 技术边界 |
|---|---|---|
| “知识库是空的，AI 怎么可能回答？” | 新增索引覆盖条与索引管理抽屉；未同步时 AI 区明确引导“先同步稳定会议” | 不静默上传历史逐字稿；首次同步必须确认数据与费用 |
| “同步后怎么知道哪些会议可查？” | 显示已同步、待更新、未同步、处理中、失败五类状态与句数/字符量 | 只有 `completed_named` / `finalized` 进入候选 |
| “同一会议改过逐字稿怎么办？” | 内容 hash 变化标为待更新；新版本成功后才切换活动文档 | 失败保留旧索引，不破坏已有问答能力 |
| “我只想关键词找原话” | “定位原话”始终本地、免费，按会议分组并直接回录音 | 不因云端不可用而阻断 FTS5/LIKE |
| “AI 的回答凭什么可信？” | 本地原句 + 语义命中回链 + LLM；每条引用必须是原句连续子串 | 没有证据不调用模型；任一引用不合格整次拒答 |
| “是不是所有同步都看不见进度？” | 每场会议生成 `knowledge_index` 后台任务，进入全站任务坞 | 云端只给处理状态，界面把阶段估计明确标注为任务进度，不伪造上游百分比 |
| “图谱为什么不是关系黑盒？” | 边包含关系类型、方向、置信度、原句/章节证据；箭头表示方向 | 规则抽取，不宣称推断亲疏、影响力或因果 |

页面设计以“检索问答 / 关系图谱”两个页签组织，不把两种任务塞进同一屏：

- **检索问答**：一条命令栏有两个明确动作，“定位原话”不产生模型费用，“问 AI”才进入
  费用确认；回答区会说明本地证据数、语义状态和索引覆盖。
- **关系图谱**：左侧实体筛选、中间 SVG 关系图、右侧实体/关系证据检查器；关系类型图例
  与置信度常驻，点击边可回到原句或章节。
- **索引管理**：点击顶部覆盖条打开右侧抽屉；支持待同步多选、最近 N 场、全部稳定会议，
  同步前显示句数/字符量、隐私说明与明确勾选确认。

本轮实现新增 `knowledge_index_state` / `knowledge_index_docs` 与迁移 `M-30a`～`M-30e`；
协议使用 Viking `doc/add`、`doc/info`、`doc/delete` 与本机 TOS 预签名 URL。检索端不依赖
用户知识库是否把 `doc_id` 加入索引字段，而是扩大召回后在本地按活动文档映射过滤，避免
“用户已有库配置不同就失效”。

### 8.3.7 VoiceScribe 后续价值地图与场景研究

> 以下是产品研究方向，不是新增范围的开工承诺。判断依据来自本项目的数据模型与真实使用链路，
> 并结合 §7 中 Otter、Fireflies、Granola、Notta、飞书妙记等公开产品能力做交叉验证。
> 它刻意不把“功能更多”当作价值，而是追问：用户下一次打开历史会议时，能否更快找回、
> 核实、连接并复用当时的决策与上下文。

**市场空位**

通用会议助手已把转写、摘要、行动项、跨会议问答和办公生态连接做成标配。VoiceScribe 不应在
同一维度拼数量，真正可积累的差异是：

1. **长期记忆属于用户**：逐字稿、人物身份、章节、实体与索引留在本机 SQLite；
2. **结论必须可核验**：每个回答能回到原句、时间点、工程与章节，而不是只给一段流畅摘要；
3. **人物身份可治理**：跨工程声纹、人工认名、样本撤销与中心重算形成长期资产；
4. **费用和调用边界透明**：本地检索零模型费用，只有用户明确升级时才调用外部服务；
5. **双语资料可复用**：原文时间轴不被翻译改写，跨语言会议仍能检索、引用和导出。

因此产品应从“录完这一场”升级为“把每一次会议沉淀成可查询、可追溯、可复用的个人会议记忆”。
这条主线比实时助手、多人协作或泛办公套件更符合当前架构。

**价值阶梯**

| 层级 | 用户结果 | 当前状态 | 下一步判断 |
|---|---|---|---|
| L1 捕获 | 录得到、转得准、能校正 | 已成熟 | 继续守住稳定性，不扩采集硬件 |
| L2 整理 | 谁说的、分几段、重点是什么 | 已有说话人、章节、纪要与双语 | 提升长会议和专名质量 |
| L3 找回与核实 | 记得说过，能立刻找到原话和依据 | FTS5、引用问答、实体关系已起步 | 最值得继续加深 |
| L4 连接与复用 | 跨时间发现变化、形成个人知识资产 | 尚未形成完整体验 | 选择性探索，不做泛协作 |

**机会地图**

| 机会 | 典型场景与痛点 | 产品价值 | 依赖能力 | 粗略成本 | 建议 |
|---|---|---|---|---|---|
| M1 会议记忆时间线 | 三个月后只记得“讨论过某方案”，却忘了哪次会议、谁提出、后来怎么改 | 把同一主题跨会议的提出、变化、结论串成可回放时间线 | 检索、章节、实体别名、引用问答 | 6–10 人日 | **优先**；比再做通用摘要更贴合历史资料复用 |
| M2 周期性会议变化追踪 | 周会/月会反复讨论同一议题，用户要手动翻旧纪要才能知道“这次和上次有何不同” | 自动标出新增、延续、关闭和反复出现的议题，并可点回证据 | 主题归一、会议序列定义、章节比对 | 8–12 人日 | **建议**；先只做只读对比，不做自动结论 |
| M3 可核验的会议简报 | 写材料或准备下一次沟通时，要快速回顾一整套会议，而不是单场纪要 | 按主题生成 1 页简报，每条结论带工程、日期与原句引用 | 会议知识、引用问答、导出 | 5–8 人日 | **建议**；必须允许自定义时间范围与工程范围 |
| M4 实体别名与跨会议消歧 | “王总/王明/客户王总”可能是同一人，产品名也有中英文和简称 | 同一对象跨会议聚合成稳定主题，关系和检索不再漏召回 | 人工确认、别名词典、声纹/人物治理 | 5–8 人日 | **优先**；这是知识图谱从“演示”变“可信资产”的关键 |
| M5 双语术语记忆 | 同一专名、产品名在不同会议被译成不同版本，检索和引用失真 | 建立工程/全局术语表，翻译时保持一致，并支持双语检索 | 现有翻译层、术语表、FTS | 4–7 人日 | **建议**；先做术语一致性与人工维护，不重做翻译引擎 |
| M6 访谈与调研洞察板 | 多份访谈资料要提炼主题、反例与原话，手工贴标签耗时且容易丢上下文 | 按主题聚类证据、保留反对意见、生成可核验的调研摘要 | 实体、章节、引用问答、人工标签 | 8–12 人日 | **可试点**；如果用户常处理访谈，这会比会议摘要更有差异化 |
| M7 个人会议知识包 | 用户想把某段时期的会议结论带到 Obsidian、Notion、飞书或写作工具 | 一键导出保留引用的 Markdown 知识包，而不是复制一堆纯文本 | Markdown 导出、目录结构、附件引用 | 3–6 人日 | **建议**；第三方 API 连接仍观察，先做稳定的文件交换 |
| M8 本地 MCP / 只读知识接口 | 用户希望让 Claude、其他本地 Agent 查询会议记忆，但不想把整库上传 | 把检索、章节、实体和引用问答暴露成只读本地工具，权限与费用边界清晰 | API 稳定、引用校验、访问控制 | 6–10 人日 | **建议研究**；高杠杆，但必须先定义只读、作用域与审计 |
| M9 混合语义检索 | 关键词能搜到原句，但“换一种说法”或跨句指代经常漏召回 | 本地 FTS5 与可选向量召回融合，仍以原文证据和引用校验收口 | 本地 embedding、召回评估集、索引生命周期 | 8–14 人日 | **先评估**；先用 20–50 个真实问题证明 FTS5 缺口，再决定是否引入 |
| M10 会议到汇报材料 | 会议结束还要手工把结论、分歧和引用整理成汇报页 | 从已确认章节与引用生成汇报提纲/初稿，减少重复搬运 | 章节、引用、模板与人工确认 | 8–15 人日 | **可探索**；适合与现有 MakePPT 场景协同，但应作为独立产品能力 |
| M11 证据保留与删除策略 | 长期积累后，用户不知道哪些原文支撑过哪些结论，删除工程会担心断链 | 展示证据依赖、按时间/工程清理、导出前完整性检查 | 章节、实体、问答记录、引用索引 | 4–7 人日 | **建议**；本地长期记忆必须先有可解释的生命周期 |
| M12 非人格化的会议质量指标 | 用户想知道会议是否偏题、是否总是少数人发言，但反感“性格/情绪判断” | 展示发言占比、议题覆盖、未决问题与证据，不推断人格 | 说话人、章节、实体、时间统计 | 3–6 人日 | **可做轻量版**；团队看板暂不做，仅个人复盘 |

**场景优先级**

1. **写材料/复盘前找回决策**：先做 M1、M3、M11。用户需要的是“哪场会议、哪句话、前后怎么变”，
   而不是再生成一段无法核验的摘要。
2. **长期人物与主题资产**：再做 M4、M5。人物别名和术语一致性能直接改善检索、图谱和翻译质量，
   并为后续所有知识能力提供更可靠底座。
3. **个人知识资产外流**：M7、M8 优先于重型第三方连接器。Markdown 与只读 MCP 能带来生态价值，
   同时不破坏本地优先和单进程架构。
4. **高价值垂直场景**：M6、M10 更适合先做小范围验证。只有用户确实存在访谈研究或会议汇报需求时，
   才值得投入更长的产品化周期。
5. **暂不扩展**：多人协作、权限体系、团队知识库、实时会议机器人、人格/情绪推断、声音克隆。
   这些会改写安全模型或偏离当前可信证据边界。

**建议验收指标**

- 用 20–50 个真实历史问题建立固定评估集，记录命中率、首条正确率、引用可回链率和耗时；
- 对同一批问题比较“仅 FTS5 / FTS5 + 章节 / FTS5 + 实体 / 可选语义召回”的实际收益；
- 每次新增知识能力都必须验证：无证据拒答、伪造引用拒答、删除工程后索引无残留、费用可解释；
- 不以“回答看起来更聪明”作为上线标准，以“用户能更快找到并核实原始依据”作为标准。

**研究结论**

VoiceScribe 最值得继续投资的是“长期、可核验、本地优先的会议记忆”，而不是继续堆叠通用会议助手
功能。近期最合理的顺序是 **M1/M4/M11 → M3/M5/M7 → M8/M6/M9/M10**；团队协作与高风险推断保持不做。

### 8.4 不建议优先

| 建议 | 原因 |
|---|---|
| 实时认名 | 声纹证据不足时实时给名字会放大误认；先做好会后治理 |
| 声音推断人格/健康/欺骗 | 科学证据不足，伦理与合规风险高 |
| 声音克隆 | 与隐私定位冲突，安全风险高 |
| 为功能全量引入 Redis/Celery/向量库 | 破坏单进程单端口优势；Viking 只按用户配置做外部语义召回 |
| 无证据的复杂人物社交关系推断 | 本轮已完成有原句/章节依据的关系图；进一步推断亲疏、影响力或未验证关系仍不优先 |
| 多租户 SaaS 化 | 与“本机单人”定位冲突，会重写安全模型 |

### 8.5 暂缓四项专项设计与决策依据

用户已明确 FEAT-13、15、17 不做；完整 FEAT-03 继续观察。B 验收时用户明确反馈“看不到任务进度”，
因此分阶段落地 FEAT-03 的轻量可见性子集：顶栏百分比、全站任务坞、失败重试，并在
`0.19.2` 补齐“运行中优先 + 最近 50 条所有状态”的统一任务记录；这仍**不等于完整全局任务中心**。
本节保留四项的完整范围、价值、成本、依赖与风险，供后续单独决定；
**本节不是剩余范围的开工承诺**。人日只用于相对比较，默认按现有单人本地架构、
离线测试与一轮真实浏览器/Provider 验收估算。

#### FEAT-03 全局任务中心

**内容范围**

- 在一个页面查看转写、纪要、画像、双语翻译及可登记导出的任务；
- 按工程、任务类型、状态筛选，展示排队位置、阶段进度、开始/结束时间、错误与重试入口；
- 任务详情可跳到对应工程或日志摘要；支持取消、重试与“只看需要我处理的”；
- 数据仍复用现有 `tasks` 表、SSE 与单进程编排器，不新增 Redis/Celery 或第二个常驻服务。

**价值**

- 当任务类型少且页面内有进度时，价值有限；当同时使用纪要、画像、翻译和批量操作后，
  “哪个任务在跑、为什么失败、下一步点哪里”会成为明显的可观测性缺口；
- 可减少刷新页面、反复试错和支持成本，但不直接提升转写/认名准确率。

**成本**

| 工作 | 估算 |
|---|---:|
| `tasks` 查询/筛选 API、统一状态口径、取消/重试契约 | 1.5–2 人日 |
| 任务中心页面、任务详情、工程跳转与 SSE 增量更新 | 2–3 人日 |
| 历史/空状态/失败恢复、测试与浏览器验收 | 1–1.5 人日 |
| **MVP 合计** | **4–6 人日** |
| 若把同步导出也完整任务化 | 追加 4–6 人日 |

**依赖与风险**

- 先统一 `running / succeeded / failed / cancelled / interrupted` 的展示语义；
- SSE 断线后必须可从 `tasks` 表重建，不能只依赖内存事件；
- “取消”对本地阶段与云端已提交任务的含义不同，不能承诺所有取消都立即止损；
- 不建议为了任务中心把同步导出强行改成异步，除非导出规模已经造成明显阻塞。

**建议**：暂缓。等 B 组检索/问答落地、任务种类或批量操作继续增加后再做；优先做只读
任务中心和失败重试，不先做通用作业平台。

#### FEAT-13 行动项、负责人、截止日期

**内容范围**

- 从逐字稿或纪要中提取行动项、负责人、截止时间、优先级与证据句；
- 每条必须能跳回原句与时间戳，人工确认后才进入“已确认行动项”；
- 支持编辑、状态流转、Markdown/CSV 导出，不自动替用户分配没有证据的人；
- 可与未来 FEAT-12 的带引用问答共享证据模型，但不先引入复杂项目管理系统。

**价值**

- 把“会开完了”推进到“谁在什么时候做什么”，是会后闭环中价值最高的一类能力；
- 与通用会议助手相比，VoiceScribe 的差异化机会是“行动项必须带逐句证据”，而不是
  再做一个自由发挥的摘要框；
- 只有用户确实需要会后跟踪时才有高价值；若主要用途是归档逐字稿，优先级会下降。

**成本**

| 工作 | 估算 |
|---|---:|
| 结构化行动项 schema、提取 Prompt、证据句校验 | 1.5–2 人日 |
| 数据表/迁移、repo、API 与人工确认状态机 | 1.5–2 人日 |
| 逐字稿/纪要侧边界面、编辑与状态流转 | 2–3 人日 |
| 导出、离线 mock、真实 Provider 质量调优与回归 | 1.5–2 人日 |
| **MVP 合计** | **5–8 人日** |

**依赖与风险**

- 依赖纪要质量、一句一引用能力与稳定的人名解析；
- 最大风险是模型幻觉负责人和日期，必须默认“待确认”，不能直接生成已分配任务；
- 中文相对时间（“下周五前”）需要明确基准日期和时区；
- 日历同步、通知和多人协作不在 MVP 内，避免把本地单人工具扩成项目管理系统。

**建议**：暂缓。若用户首要目标是会后执行闭环，可在 B 的检索/引用能力稳定后优先评估；
否则先完成 B 的检索与章节导航。

#### FEAT-15 人物会前简报

**内容范围**

- 针对某位人物，从历史工程中汇总“上次讨论了什么、承诺过什么、未决问题、近期变化”；
- 每条结论带工程、日期、句子与时间戳引用，并明确资料截止时间；
- 默认按需生成、只在本机查看，不自动发送，不把推断写成人格或意图判断；
- 依赖人物身份确认、跨工程检索、画像新鲜度与行动项语义。

**价值**

- 直接复用 VoiceScribe 最独特的人物身份资产，能把“历史录音库”变成“见面前准备”；
- 对高频一对一、客户/候选人/合作伙伴会议价值高；
- 但若身份误合并、历史资料过期或引用能力不稳定，错误简报会放大不信任，因此不能先做。

**成本**

| 工作 | 估算 |
|---|---:|
| 跨工程人物资料查询、时间窗口与引用聚合 | 2–3 人日 |
| 简报 Prompt、结构化证据、缓存/版本与失效规则 | 2–3 人日 |
| 人物页入口、简报阅读、引用跳转与反馈 | 2–2.5 人日 |
| 隐私边界、离线测试、真实语料质量评估 | 1–1.5 人日 |
| **MVP 合计** | **7–10 人日** |
| 若要求多轮追问与手工编辑版本 | 再加 3–5 人日 |

**依赖与风险**

- 必须先完成 FEAT-11 检索，最好再完成 FEAT-13 行动项；
- 依赖人物合并准确率与画像 stale 判定，错误身份会把别人的历史带入简报；
- 涉及跨工程敏感信息，必须默认本地、最小上下文、可删除、可查看引用；
- 成本会随历史工程数量增长，需要限制时间窗口与调用预算。

**建议**：暂缓。它的产品价值高，但依赖链最长；应在检索、行动项和人物治理稳定后单独立项。

#### FEAT-17 本地 ASR fallback

**内容范围**

- 在云端火山 ASR 不可用或用户明确选择离线时，使用本地模型完成文件转写；
- 输出仍需归一化为现有 `transcript.json` / `utterances` 契约与时间轴；
- 包含模型下载、磁盘占用提示、设备能力检查、语言/模型选择、失败回退与结果标识；
- 不自动在云端和本地之间静默切换，避免同一工程出现不可解释的混合结果。

**价值**

- 断网、隐私敏感或云端限额时仍可完成核心流程，和“本地优先”定位高度一致；
- 但它是成本最高、维护面最广的一项，不应仅为了宣传“完全离线”而仓促接入；
- 只有当离线/隐私是不可妥协的核心需求时，投入才合理。

**成本**

| 工作 | 估算 |
|---|---:|
| 本地引擎选型、许可证核验、Apple Silicon 性能基准 | 3–5 人日 |
| 引擎适配、时间轴/说话人结果归一化、长音频分块 | 4–6 人日 |
| 模型下载/校验/磁盘管理/设置与能力检测 | 2–3 人日 |
| UI、失败回退、打包体积、安装文档与跨机器验收 | 3–5 人日 |
| 质量基线、回归测试与支持矩阵 | 2–4 人日 |
| **MVP 合计** | **约 2–4 周** |

**依赖与风险**

- 模型文件可能达到数百 MB 至数 GB，需额外内存和磁盘；
- 准确率、中文标点、热词、时间戳与说话人能力都可能弱于云端，必须公开基线；
- 许可证、商用限制、模型升级与打包分发都要重新审查；
- 不同 Mac 芯片/系统版本表现不一致，支持成本远高于纯 API 接入；
- 本地转写不等于全流程离线：纪要、画像、翻译仍依赖用户配置的本地或远程 LLM。

**建议**：暂缓。除非“无网络也能转写”成为硬性产品要求，否则优先保持云端 ASR + 本地声纹
治理；如启动，先做技术验证和许可证审查，不直接承诺产品级支持。

**四项综合排序建议**：若未来从四项中选一个，先看用户是否真需要会后闭环（FEAT-13）；
若任务种类继续增长再做 FEAT-03；FEAT-15 必须等检索与人物治理成熟；FEAT-17 只在离线
成为核心卖点时启动。

## 9. 路线图建议

### 9.1 第一阶段：信任与边界（建议立即）

目标：让用户敢把重要会议交给它。

- BUG-01、BUG-02、BUG-03、BUG-04、BUG-05；
- BUG-06、BUG-07、BUG-08、BUG-09、BUG-10、BUG-11；
- BUG-14、BUG-15；
- 补对应回归测试；
- 修完后做一次真实库备份/恢复演练（不写生产库）。

### 9.2 第二阶段：长内容与窄屏可用性

目标：数据增长后仍可用。

- BUG-12、BUG-13、BUG-22、BUG-23、BUG-24；
- FEAT-01、FEAT-02、FEAT-07、FEAT-08；
- 394px 自动化截图/溢出断言。

### 9.3 第三阶段：审校效率与可访问性

目标：高频用户更快、更少误操作。

- BUG-16、BUG-17、BUG-18、BUG-19、BUG-20、BUG-21；
- FEAT-05、FEAT-06、FEAT-09、FEAT-10；
- 键盘走查与 AX 树检查。

### 9.4 第四阶段：差异化能力

目标：把“人物身份与证据链”变成可复用资产。

- 已完成：FEAT-05、FEAT-11、FEAT-12、FEAT-14、FEAT-18、FEAT-19；
- 明确不做：FEAT-13、FEAT-15、FEAT-17；
- 先做可验证的引用与人工确认，再做自动化；团队协作不做。

## 10. 用户决策表

> 请在“选择”列填写：`立即做` / `下一版` / `观察` / `不做`。同一行可补充备注。  
> 建议先决定 P0/P1，再决定功能扩展；不要同时启动过多高成本项。

### 10.1 缺陷处理结果

当前原 52 条不是“全部完全修复”，真实状态见 §4.3：36 条有测试、12 条测试待补、
3 条部分修复、1 条需决策。验收补记 BUG-53～58 另计，不改变原始统计口径。
当前保留的范围边界如下：

| ID | 当前状态 | 是否还需用户决定 | 后续 |
|---|---|---|---|
| BUG-14 | 部分修复：纪要预检/确认已完成，画像批量费用总览仍缺 | 是 | 是否把画像批量预估纳入下一迭代 |
| BUG-24 | 部分修复：进度/取消/超时/重试已完成，分片续传未做 | 是 | 是否将真正断点续传单独立项 |
| BUG-42 | 部分修复：风险提示和受保护头拦截已完成，命名白名单未做 | 是 | 是否继续收窄允许的额外 HTTP 头 |
| BUG-43 | 需决策：默认无密钥与二次确认已完成，包本身是否加密未定 | 是 | 在 A/B/C 三种备份加密方案中选择 |

### 10.2 功能扩展决策

> **20 条作为独立产品扩展尚未全部立项。** A1/A2/B 已落地与缺陷重叠或用户确认的基础能力；
> `0.20.0` 完成 FEAT-05 与类型化证据图；`0.21.0` 又把 FEAT-11/12/19 从“本地可用”推进到
> “稳定会议云端索引 + 混合召回 + 引用回链 + 索引管理”的完整闭环，并让索引任务进入
> FEAT-03 的轻量任务坞。用户已明确 FEAT-13/15/17 不做、团队协作不做；FEAT-01/03/20
> 仍观察。尚未列出的扩展范围继续由用户决定，不能宣称 20 条全部完成。

| ID | 建议 | 是否建议扩展 | 建议阶段 | 选择 | 备注 |
|---|---|---|---|---|---|
| FEAT-01 | 上传进度/取消/超时/重试 | 建议扩展；基础已做 | A1 已完成 |  | 真正续传需另立子项 |
| FEAT-02 | 工程列表分页/加载更多 | 建议扩展；已完成 | A1 已完成 |  |  |
| FEAT-03 | 全局任务中心 | 轻量版已完成；完整版暂缓 | B + `0.21.0` 云端索引任务接入 |  | 顶栏实时百分比+全站任务坞+统一任务记录已做；更久历史/复杂筛选/导出任务化后置 |
| FEAT-04 | 费用预估与确认 | 建议扩展；纪要已完成 | A1 已完成 |  |  |
| FEAT-05 | 快捷键与命令面板 | 建议做；已完成 | `0.20.0` 完成 |  | J/K、Space、U、E + Cmd/Ctrl+K 命令面板；命令面板不替代全文检索 |
| FEAT-06 | 弹窗焦点管理与 ARIA | 建议扩展；基础已完成 | A1 已完成 |  |  |
| FEAT-07 | 窄屏布局修复 | 建议扩展；已完成 | A1 已完成 |  | Safari/Firefox 待验收 |
| FEAT-08 | 录制分块落盘 | 建议扩展；基础已完成 | A1 已完成 |  | 真实长录音待冒烟 |
| FEAT-09 | 设置项生效提示 | 建议扩展；已完成 | A1 已完成 |  |  |
| FEAT-10 | 错误恢复动作化 | 建议扩展；已完成 | A1 已完成 |  |  |
| FEAT-11 | 跨工程全文/语义检索 | 建议做；本轮完成闭环 | B1 + `0.21.0` |  | 关键词纯本地；Viking 语料由稳定会议显式同步，索引覆盖可见 |
| FEAT-12 | 带引用的会议问答 | 建议做；本轮完成闭环 | B3 + `0.21.0` |  | 混合召回后仍必须回链本地原句；无引用/引用不合格拒答 |
| FEAT-13 | 行动项/负责人/截止日期 | 不做 | 用户已确认 | 不做 | 当前系统没有连接人，单人行动追踪价值不足 |
| FEAT-14 | 章节分段与章节摘要 | 建议后续做 | B2 / v0.19 已完成 |  | 仅完成工程可触发；整篇语义 map-reduce；右栏时间线；可编辑/回听 |
| FEAT-15 | 人物会前简报 | 不做 | 用户已确认 | 不做 | 暂无这类使用需要 |
| FEAT-16 | 双语逐字稿/翻译 | 按用户要求扩展 | A2 已完成 |  | 默认英语；费用预检；双语对照/仅第二语言；导出跟随模式 |
| FEAT-17 | 本地 ASR fallback | 不做 | 用户已确认 | 不做 | 暂无断网/本地 ASR 需求，成本高 |
| FEAT-18 | 多样本声纹治理 | 建议后续做 | B5 已完成 |  | 撤销/恢复后立即重算中心 |
| FEAT-19 | 标签/实体/轻量知识图谱 | 建议做；本轮完成增强 | B4 + `0.20.0` + `0.21.0` |  | 类型、方向、置信度、箭头、证据检查器与关系图例已落地；别名和指代仍待后续 |
| FEAT-20 | Markdown/Obsidian 导出 | 优先 Markdown | A2 已完成 Markdown 子集 |  | 第三方连接器后续 |

### 10.3 当前决策与仍需观察项

1. **已明确不做**：FEAT-13、FEAT-15、FEAT-17；团队协作、账号权限与多人共享也不做。
2. **已完成本轮范围**：FEAT-05、FEAT-07、FEAT-08、FEAT-11、FEAT-12、FEAT-14、FEAT-16、
   FEAT-18、FEAT-19；其中 FEAT-11/12/19 已在 `0.21.0` 形成真实知识闭环。
3. **继续观察**：FEAT-01 的续传能力、FEAT-03 的完整任务中心、FEAT-20 的第三方连接器。
   当前已有基础子集不被视为这三项的完整立项。
4. **20 条 FEAT 未全部作为独立产品扩展实施。** 已落地的是经用户确认的子集；未列出的
   剩余范围继续等待用户后续选择，不能宣称 20 条全部完成。

## 11. 测试缺口与残余风险

### 11.1 必补回归测试

| 主题 | 测试 |
|---|---|
| 撤销作用域 | 已补：`only_unnamed` 撤销只影响未认名句子 |
| 单句 resolve | 已补：`raw` 与 `utterance_id` 不匹配返回 400 |
| 云端错误 | 已补：鉴权失败只调用一次；永久错误不重试 |
| 恢复 | 已补：使用包内 keyfile 而不是当前钥匙串 |
| 录制 | 已补：`?id=` 目标工程、IndexedDB 分块恢复、结构损坏自愈、保存失败复用工程契约 |
| 导入状态 | 已补：candidate/new 导入后重算为 `completed_need_review` |
| 列表 | 已补：分页、无重复、加载更多与轮询保持已加载行 |
| 逐字稿 | 已补：6,001 句工程降级可打开 |
| 样本 | 已补：并发幂等、迁移清理工程/句子孤儿、唯一约束均有测试 |
| 设置 | 已补：`karaoke_enabled` 实际生效的静态契约 |
| 撤销定位 | 已补：Cmd+Z 后能恢复定位所需 `speaker_raw` |
| 诊断 | 已补：只读连接不改库，且断言不产生 `.bak` |
| 迁移备份 | 已补：已有 `.bak` 时另存时间戳文件，不覆盖用户原备份 |
| 费用 | 已补：画像 dry-run；纪要预检只读、Provider 选择、确认与取消路径 |
| 窄屏 | 已补：394px CSS 契约与 Chrome 实测无页面级横向溢出 |
| 压缩包 | 已补：实际解压字节累计与半截文件清理 |
| 健康检查/TOS 分页 | 已补：表检查只跑一次；清理遍历全部工程分页 |
| 全局 LLM 裁剪 | 已补：`project_id=None` 的画像/连通性记录同样受限 |
| 导入坏行/模型版本 | 已补：两类 JSONL 行号回滚、跨模型版本拒绝、probe 失败全回滚 |
| 翻译数据层 | 已补：新库/老库迁移、`(utterance_id, lang)` 幂等、级联删除、逐句 stale |
| 翻译作业 | 已补：只补 missing/stale/failed、成功项不重复调用、部分失败可重试 |
| 翻译费用/API | 已补：预检只读、未确认不入队、确认后才开启并提交 |
| 双语展示/导出 | 已补：`bilingual` 上下对照、`second_only` 缺译回退、TXT/Markdown/PDF/DOCX/SRT/VTT 同口径 |
| 键盘审校 | 已补：J/K、Space、U、E 与输入框/弹窗避让的静态契约 |
| 后台任务进度 | 已补：翻译按句进度、语气词计入完成、任务按 id 查询、`jobs` 分区快照、画像活动作业、进度单调、翻译重生成只读预检/确认覆盖、关闭展示不取消作业 |
| 全站任务坞 | 已补：`test_active_tasks_endpoint_lists_cross_project_progress`、`test_global_task_dock_is_visible_on_every_page`、章节任务完成后的健康检查断言；验证运行/失败/历史记录、即时刷新、2.5 秒轮询、幽灵运行态清理、运行态空视图、keyed 增量更新与历史失败静默 |
| 全站命令面板 | 已补：`test_command_palette_is_global_and_accessible`；验证所有页面自动挂载、Cmd/Ctrl+K、工程/人物过滤、检索与问答跳转、任务坞打开、键盘导航和输入法组合态 |
| 证据关系图 | 已补：`test_relation_graph_has_typed_evidence_backed_edges` 与 `test_knowledge_graph_has_evidence_backed_interactions`；验证同句/同章关系、证据回跳、图谱筛选、拖拽/缩放及节点/边键盘操作 |
| 全文检索 | 已补：`test_fts5_triggers_keep_search_index_in_sync`；覆盖插改删同步、短词 LIKE 回退、工程过滤与删除清理 |
| 章节/实体 | 已补：`test_chapters_are_generated_editable_and_index_entities`；覆盖完成态门禁、mock LLM 后台任务、编辑、连续覆盖与证据实体抽取 |
| 引用问答 | 已补：`test_knowledge_ask_accepts_only_verifiable_citations`；覆盖有效引用、伪造引用拒答、无证据零模型调用 |
| 样本治理 | 已补：`test_sample_governance_revokes_restores_and_rebuilds_center`；覆盖异常提示、撤销/恢复、中心重算与最后样本保护 |
| Viking 连接器 | 已补：`tests/test_knowledge_connector.py`；覆盖密文/打码、留空保留、连接成功与鉴权失败状态、AK/SK HMAC 签名列库、API Key 自动识别库与项目、地域/Endpoint 配置、非法 Endpoint 拒绝、清空管理凭据、坏密文恢复、语义失败降级与 Viking 引用不伪造逐字稿回链 |
| 图谱检索配置门禁 | 已补：`test_knowledge_ai_qa_is_gated_until_connector_is_ready`；关键词检索始终可用，AI 问答在未配置/无索引时直达设置或索引管理，不静默上传 |
| 任务坞稳定性 | 已补：`test_global_task_dock_is_visible_on_every_page` 覆盖 `state.firstSnapshot`、`noteNewFailures`、`syncCards`、`paintTaskView`、默认“正在执行”空态与“最近记录”页签；断言不再整块 `replaceChildren(...items.map(taskCard))` |
| 图谱检索双页签信息架构 | 已补：`test_knowledge_page_separates_search_and_graph_workflows` 覆盖“检索问答 / 关系图谱”ARIA、键盘切换、独立免费检索与付费问答入口、图谱延后加载、旧 URL 兼容、渐进展开与窄屏单列 |
| 云端索引闭环 | 已补：`tests/test_knowledge_index.py` 覆盖一会议一 Markdown、定位标记、内容 hash、稳定态门禁、显式确认、`knowledge_index` 后台任务、TOS 上传/预签名、Viking add/info、活动版本切换、失败保留旧索引、临时对象清理与不重复同步 |
| 索引覆盖管理 | 已补：`/api/knowledge/index/status`、`/estimate`、`/sync`、`DELETE` 与前端索引抽屉契约；验证已同步/待更新/未同步/处理中/失败、句数/字符量、隐私说明与确认勾选 |
| 混合语义回链 | 已补：`test_knowledge_connector.py` 验证有 `[U:<id>]` 时语义命中必须回链本地原句；无活动索引不发起空检索；云端失败只降级，不返回页面级 500 |
| 类型化证据图 | 已补：后端断言 `relation_type / label / directed / confidence / scope_label`；前端契约断言关系类型、方向箭头、置信度和证据检查器 |
| 录音缓存自愈 | 已补：`test_recording_db_self_heals_missing_object_stores`；覆盖半成品 v2 库、`db.version + 1` 修复和可执行错误提示 |

### 11.2 残余风险

| 风险 | 说明 | 建议 |
|---|---|---|
| 真实库历史孤儿 | 审计时 24 + 36 条 | 启动迁移 M-23a/b 会清理；上线前仍应备份并做迁移前后对账 |
| 迁移备份覆盖 | 原实现会删除并重建固定 `.bak` | 已改为保留原 `.bak` 并另存时间戳副本；重启前仍建议确认磁盘空间 |
| 真实库有 1 个定稿但带错误 | 状态与错误文案不一致 | 明确“定稿后错误是否保留”的语义 |
| 全量门禁 | 本轮已重跑 `ruff / mypy / node --check / 凭据扫描 / pytest` | 以 §13 的最终输出为准 |
| 竞品信息时效 | 官方页面可能变化 | 采购/对标前复核 |
| 浏览器检查覆盖有限 | 未覆盖 Safari/Firefox | 至少补 Chromium + Safari 冒烟 |
| IndexedDB 录音恢复 | 分块逻辑已有静态契约，未做真实浏览器崩溃恢复 | 补“录制中断 → 刷新 → 保存”冒烟 |
| 纪要费用 | 已有付费前只读预估与确认，但金额仍是保守区间 | 以 `llm_calls` 实际 usage/费用为准，不把估算写成报价 |
| 上传续传 | 有进度/取消/超时/失败重试，无分片与断点续传 | 需要时单独立项，先设计幂等键、分片协议与清理规则 |
| Provider 高级头 | 已开放并做前后端拦截，但值是本地明文 | 不填敏感凭据；若后续要加强，可做命名白名单与加密存储 |
| 备份包加密 | 已采用 A 方案，默认无密钥且带密钥需确认 | 包本身不加密；带 `.keyfile` 的包必须与包分开保管 |
| 双语翻译质量 | 模型译文可能误译专名、数字或语气 | 原文始终保留；关键内容人工复核；失败/stale 不展示 |
| 双语翻译费用 | 预估按字符与批次数保守估算，不是 Provider 报价 | 付费前确认；以 `llm_calls` 的实际 usage/费用为准 |
| 第二语言词级高亮 | 译文没有独立词级时间轴 | `second_only` 诚实地退回整句高亮；不改原文时间轴 |
| FTS5 运行环境 | 个别极老 SQLite 构建可能不带 FTS5/trigram | 服务启动健康检查与测试均覆盖；若部署环境不支持，检索自动回退 LIKE |
| 语义检索真实质量 | FTS5 保底，Viking 是可选外部召回；离线测试只验证协议与降级，不证明真实召回质量 | 用真实 Key 做连接测试；用 20–50 个历史问题比较本地 FTS5 与 Viking 的命中、延迟和费用 |
| 章节质量 | v0.19 已改为整篇语义 map-reduce；边界、序号和连续覆盖由本地校验 | 模型仍可能对主旨判断偏差；标题/概述/明细必须可编辑，关键章节需人工复核 |
| 引用问答 | 只能验证引用可定位，不能证明模型归纳的语义完全正确 | 每条结论回链原文；高风险结论仍需人工复核 |
| 实体抽取 | B4 是规则抽取，复杂别名/指代可能漏召回 | 先积累误例；无明确需求不引入图数据库 |
| 证据关系图 | 关系是“同句/同章证据聚合”，不是经模型验证的人际关系；章节标题修改后需重建实体索引，节点筛选也要求实体名包含查询词 | 关键关系点开证据再判断；把别名、指代和索引失效场景加入真实语料验收 |
| 样本治理 | 撤销/恢复立即重算中心，但历史已匹配结果不会自动回写 | 中心影响后续认名；历史工程如需重判仍需显式重跑匹配 |
| 全站任务坞 | 运行中优先并保留最近 50 条所有状态记录，不是无限/可复杂检索的任务中心 | 更久历史筛选、导出任务化与完整审计留给 FEAT-03 完整版 |

## 12. 附录

### 12.1 关键文件索引

| 主题 | 文件 |
|---|---|
| 接管手册 | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/docs/09-AI接管手册.md` |
| 说话人治理 | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/src/api/routes_speakers.py` |
| 转写路由 | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/src/api/routes_transcript.py` |
| 工程路由 | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/src/api/routes_projects.py` |
| 云端错误 | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/src/pipeline/errors.py` |
| 编排器 | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/src/pipeline/orchestrator.py` |
| 录音前端 | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/web/js/record.js` |
| 工程详情前端 | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/web/js/project.js` |
| 列表前端 | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/web/js/list.js` |
| 样式 | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/web/css/style.css` |
| Schema | `/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/src/storage/schema.sql` |

### 12.2 本次只读数据查询口径

```sql
SELECT 'projects', count(*) FROM projects
UNION ALL SELECT 'utterances', count(*) FROM utterances
UNION ALL SELECT 'speakers', count(*) FROM speakers
UNION ALL SELECT 'samples', count(*) FROM speaker_samples;

SELECT count(*)
FROM speaker_samples s
LEFT JOIN projects p ON p.id = s.project_id
WHERE s.project_id IS NOT NULL AND p.id IS NULL;

SELECT count(*)
FROM speaker_samples s
LEFT JOIN utterances u ON u.id = s.utterance_id
WHERE s.utterance_id IS NOT NULL AND u.id IS NULL;
```

### 12.3 本轮已完成、剩余决策与后续验收

**A1 已完成**

1. 52 条缺陷已逐条定位并记录真实修复状态，不把“代码已改”写成“全部验证完成”；
2. 52 条的当前真实状态是 36 条有测试、12 条代码已修复但测试待补、3 条部分修复、
   1 条需用户决策；不得再写成“全部完成”；
3. 修复迁移前备份覆盖风险，保留用户已有 `data/voicescribe.db.bak`；
4. 完成 A1 的备份保护、纪要费用预检、上传失败恢复、分页、设置生效提示、
   弹窗可访问性、394px 窄屏与 Provider 高级请求头入口；
5. 完成 UI/UX、可访问性、窄屏与同类产品调研，并给出 20 条扩展建议；
6. 已按用户要求给出 A1/A2/B 分组；FEAT-03 仅落地用户明确要求的全站可见性与最近 50 条
   统一任务记录，13/15/17 已明确不做，团队协作不做。

**A2 已完成**

1. FEAT-05：完成 `J/K` 上下句、`Space` 播放/暂停、`U` 撤销、`E` 编辑当前句；
   `0.20.0` 进一步补齐 Cmd/Ctrl+K 全站命令面板；
2. FEAT-16：工程页可开启/关闭双语，默认英语，支持 11 种目标语言；只读费用预检，
   确认后才入队；已有成功译文不重复计费；原文修改只让对应句译文 stale；
   设置页可选择“双语对照 / 仅展示第二语言”与默认目标语言；
3. FEAT-20：完成 Markdown 导出；TXT/PDF/DOCX/SRT/VTT 同步遵循双语展示模式，
   第三方 Obsidian/飞书/Notion 连接器未做；
4. 双语回退契约：工程未开启、缺译、失败、stale 或原文指纹不匹配时永不隐藏原句；
5. 翻译链路显式关闭思考、温度降至 `0.1`，提示词改为紧凑数字编号并注入命中术语；
6. 纯语气词保留原句和时间轴，状态记为 `skipped`，不调用模型并在逐字稿中弱化展示；
7. A2 全量门禁与离线测试通过，具体数字见 §13。

**后台任务进度增量（`0.16.18`）已完成**

1. 翻译、纪要统一挂工程详情页任务卡；画像统一挂声纹库页，并在画像弹窗内同步显示；
2. 翻译进度按“已完成句数 / 全部句数”计算，语气词本地跳过也计入完成；SSE 负责推送，
   4 秒快照兜底，前端只做 `requestAnimationFrame` 平滑，不自行伪造增长；
3. 翻译运行中不刷新逐字稿；成功后到 100%、短暂停留、任务卡自动消失，再刷新一次；
4. 翻译任务不提供取消；关闭双语只关闭展示，已入队作业仍会跑完，已有译文保留；
5. “重新生成”先做只读预检，二次确认后把旧状态标为待覆盖并逐句覆盖；
   旧正文在新译文成功前不删除，其他语言译文不受影响；
6. 纪要任务按任务 id 查询，避免同工程并行作业时把 `latest_task` 误当成自己的任务；
   画像总览返回活动作业，跨工程刷新页面后仍能恢复进度卡；
7. 失败任务保留错误与重试入口；服务端作业进度只允许前进，自动重试不会让百分比回退。

**B 迭代（`0.17.0`）已完成**

1. B1：SQLite FTS5 trigram 跨工程检索；短词 LIKE 回退；多词 AND；工程/人物过滤；
2. B2：v0.17 先落地章节基础能力；v0.19 升级为整篇语义归纳、右栏时间线与真实后台进度；
3. B3：检索增强的引用问答；无证据不调用模型，引用必须是原文连续子串；
4. B4：人物、组织、日期、数字/指标、主题实体与共现证据；不引入图数据库；
5. B5：多样本声纹治理，异常提示、场景/来源筛选、撤销/恢复与立即重算中心；
6. 用户反馈“看不到任务进度”后，补齐全站顶栏任务胶囊：运行数、真实平均百分比、
   迷你进度条、2.5 秒轮询、失败通知与重试，所有页面共用；
7. 新增图谱检索页（早期称“知识库”），并在工程页、声纹库页补齐章节与样本治理入口；
8. 全量离线门禁通过，具体数字见 §13；团队协作仍不做。

**验收修复（`0.17.1`）已完成**

1. 修复 BUG-53：知识库“全部工程”实体查询未 JOIN mention 表导致首次打开 500；
2. 知识库首屏新增“解决什么问题”说明，直接解释历史原话、结论依据、人物/主题关联三类任务；
3. 明确知识库的适用场景与边界：基于逐字稿证据，不用模型常识补结论，不替代行动项或团队协作；
4. B4 回归增加“无 `project_id`”查询断言，覆盖真实首屏路径。

**知识库连接器（`0.18.0`）已完成**

1. 设置页新增“知识库连接”：Viking API Key、知识库名称、语义/rerank 开关；
2. 支持保存、保存并测试、测试已保存连接、移除连接；测试结果写回 connected / auth_failed /
   permission_denied / collection_not_found / network_timeout / provider_error 等状态；
3. 库级 API Key 与账号级 AK/SK 严格分层：前者不能枚举知识库，后者才可“加载知识库”并选择；
4. API Key、AK、SK 使用 AES-GCM 加密落库；GET 只返回存在性与打码摘要；密码框留空保留原密文；
5. 0.18.0 初版曾把未配置 API Key 的语义问答区灰显；0.18.3 已改为本地问答始终可用，Viking 仅作为可选语义增强；
6. Viking 召回失败降级为本地证据；Viking 引用标记来源文档/切片，不伪造工程句子回链；
7. 旧测试结果在凭据或库名变化后自动失效；损坏密文可识别并重新录入；
8. 新增 `tests/test_knowledge_connector.py` 的 6 条离线测试，测试总数从 639 增至 645。

**知识库鉴权与配置流程修正（`0.18.1`）已完成**

1. 不再固定知识库名；`voicescribe_knowledge` 改为示例占位，实际库名必须由用户填写或从列表选择；
2. 支持“先保存 AK/SK → 加载知识库 → 选择 → 再填 API Key”的合法顺序，也保留“API Key + 真实库名”的快捷路径；
3. 输入 AK/SK 后即可直接触发加载，不再要求先拥有一套可用的 API Key 与库名配置；
4. 检索请求同时携带可选 `project`，修复非默认项目下“凭据正确但目标库定位错误”的风险；
5. API Key 与 AK/SK 鉴权失败分开诊断，并展示脱敏的 HTTP 状态、火山错误码和 request_id；
6. 设置页直达 Viking 知识库 API Key、火山 AK/SK 与检索 API 文档：前端只使用同源白名单跳转，不破坏离线扫描；
7. `tests/test_knowledge_connector.py` 增加先列库、管理凭据鉴权失败与帮助跳转测试，
   前端契约增加“库名不写死、输入 AK/SK 后可加载”断言；测试总数从 645 增至 649。

**知识库项目识别与地域配置修正（`0.18.2`）已完成**

1. 新增“用 API Key 识别库与项目”：库级 API Key 查询其授权可见的绑定库，展示库名、项目和描述；
2. `project` 为空时，“保存并测试”先自动识别绑定库项目，再发起检索；只有一个同名库时才自动回填，避免猜测；
3. 设置页新增地域 ID 与 API Endpoint；Endpoint 留空时按地域生成，并限制为火山 / BytePlus 官方域名，避免 SSRF；AK/SK 列库的签名 region 也随地域配置映射；
4. 修复真实上游 `HTTP 400 + 1000001` 的根因定位：Key 本身可通过库列表校验，但空项目下检索鉴权失败；带入项目后返回 200；
5. `GET/PUT /api/knowledge/config` 返回并保存地域、Endpoint 与项目；凭据、项目或地域变化后旧测试状态失效；
6. 新增三条离线测试，覆盖项目自动回填、API Key 可见库、地域/Endpoint 配置与非法 Endpoint 拒绝；
   测试总数从 649 增至 652。

**本地问答边界与录音缓存自愈（`0.18.3`）已完成**

1. 知识库页不再在未配置 Viking 时灰掉问答区；本地 FTS5、实体和引用问答始终可用，
   配置 Viking 只是可选的语义召回增强；
2. 页面明确区分“本地会议记忆”和“Viking 语义增强”，并直接说明 Viking **不会自动上传
   本机逐字稿**、空库时语义召回为 0，避免把“库没有变化却得到回答”误判成上传或异常；
3. 未配置时状态改为“仅本地知识”，并提供可选配置入口；连接异常时单独显示“Viking 连接异常”；
4. 实时录音 IndexedDB 打开逻辑增加自愈：无版本打开 → 检查 `sessions`、`chunks` 与
   `sessionId` 索引 → 结构不完整时以 `db.version + 1` 触发一次修复升级；仍失败才降级内存；
5. 对 `objectStore was not found` 等已知浏览器异常改为可执行的用户提示（关闭其他
   VoiceScribe 标签页后刷新），不再只展示底层异常；
6. 新增前端契约测试：`test_knowledge_local_qa_does_not_require_viking` 与录音缓存自愈断言；
   测试总数从 652 增至 654。

**整篇语义章节与会议侧栏（`0.19.0`–`0.19.1`）已完成**

1. 章节移入右侧“会议导航”，说话人与章节均可展开/收起；说话人支持按姓名或编号即时筛选；
2. 章节只在 `completed_named` / `finalized` 后由用户确认触发，打开工程不再自动生成或产生模型费用；
3. 短会议一次通读全篇，长会议先逐段识别议题、再做全篇 reduce；模型只提出结构，真实句号、时间与连续覆盖由本地校验；
4. 每章展示凝练标题、整章概述、2–5 条明细、起止时间、句号范围与 `01 → 02` 纵向连线；点击可定位播放并编辑；
5. 生成走 `TaskKind.CHAPTERS` 后台任务与全站任务坞；成功后原子覆盖旧章节，失败保留上一版；
6. 筛选、搜索和批量改派固定在 sticky 播放器下方；逐字稿高度按窗口与播放器实际高度计算；
7. 新增 `M-29a` 章节明细字段迁移；补章节状态门禁、失败保留、序号缺号覆盖与前端侧栏契约测试，测试总数从 654 增至 659。
8. `0.19.1` 对真实库中的旧版 `local-v1` 章节加明确标记和说明，避免把旧版按停顿切分结果误认为新版语义章节；重新整理成功后才覆盖。

**后台任务统一清单（`0.19.2`–`0.19.4`）已完成**

1. `/api/tasks/active` 改为“运行中优先 + 最近 50 条所有状态”，章节、纪要、画像、翻译、复核和流水线统一可出现；
2. 顶栏无运行任务但存在历史时显示“任务记录 · N 项”，不再误报完全空闲；
3. 任务完成后仍可在抽屉查看状态、工程、耗时与错误，不再因成功 12 秒后过期而消失；
4. 入队、取消、重试等非 GET 请求成功后广播 `vs:tasks-changed`，任务坞立即刷新；
5. 编排器在任务结束时清理 `_running_tasks`，修复健康检查残留幽灵运行态；
6. 回归覆盖完成任务可回看、章节任务完成后的运行态清理、前端即时刷新与历史视图契约。
7. `0.19.3` 修复任务坞抽屉因 `null` 属性参数导致的浏览器初始化异常，并用真实 Headless
   Chrome 验证点击展开后能看到 50 条任务记录，而不是只有空按钮。
8. `0.19.4` 将无运行任务时的顶栏主文案统一为“任务记录 · N 项”，历史失败只在标题提示
   并保留红点，不再让旧失败长期掩盖“已有任务收纳”这一主信息。

**命令面板与证据关系图增强（`0.20.0`）已完成**

1. FEAT-05：所有页面自动挂载命令面板，支持 Cmd/Ctrl+K、页面跳转、工程/人物过滤、
   知识库检索与引用问答入口、打开任务坞、主题切换和完整键盘焦点管理；
2. FEAT-19：新增 `GET /api/knowledge/graph`，同一句出现为强关系实线，同一章节出现为弱关系虚线；
   每条边携带工程、句子或章节证据、强度与计数，点击可解释并回跳原句或章节；
3. 图谱使用原生 SVG 力导向布局，支持拖拽、平移、缩放、重置和键盘操作，不引入 CDN、D3 或图数据库；
4. FEAT-07/08/11/12 完成定向验收：394px 窄屏、录音分块与 IndexedDB 自愈、FTS5/LIKE 检索、
   引用问答拒答路径均有回归；真实 Safari/Firefox 与真实长录音仍需人工冒烟；
5. 新增命令面板、关系图和前端交互契约测试，测试总数从 659 增至 662。

**任务坞稳定性与图谱检索重设计（`0.20.1`）已完成**

1. 顶栏只显示正在执行任务的数量/平均百分比；无运行任务显示“后台任务 · 空闲”，
   完成与失败记录不再挤占主视图；
2. 任务坞默认打开“正在执行”页签，空态给出明确说明和“查看最近记录 · N”入口；
   “最近记录”独立承载最近 50 条完成/失败/取消/中断任务；
3. 2.5 秒轮询改为 keyed 增量更新，只修改变化节点；移除卡片入场与运行脉冲动画，
   消除列表闪烁；
4. 首次任务快照只建立失败基线，历史翻译/画像失败不再在切页或刷新时重复 toast；
   首次快照之后的新失败仍提示；
5. “知识库”页面、导航和命令面板统一更名为“图谱检索”；删除大 Hero、三张解释卡和
   长段说明，按“搜索 → 原文检索/引用问答 → 实体/关系/证据”重组工作台；
6. Viking 连接状态与数据边界收进可折叠说明；修正 `replaceChildren(..., null)` 产生
   `null` 文本的渲染问题；
7. 前端契约补强后测试总数仍为 662；桌面与 394px Chromium 实测通过，未新增测试函数。

**会议知识双页签重设计（`0.20.2`）已完成**

1. 保留 `/knowledge.html`，把“AI 检索”和“知识图谱”拆为同页双页签；共享工程范围，
   分别保留检索结果、AI 回答与图谱选中状态，不重复维护页面与导航；
2. AI 检索只保留一个查询框；首次检索仅走本地 FTS5/LIKE，不调用模型、不产生费用；
   有证据后才启用“用 AI 回答”，执行前仍保留费用确认；
3. 证据按工程分组，默认每组显示 5 句并渐进展开，关键词高亮，展示说话人、句号与播放时间，
   点击可直接回原录音；查询变化后禁止用旧问题或旧证据发起回答；
4. 知识图谱首次切到页签时才加载，独占完整三栏空间；保留实体筛选、关系图、证据解释和回跳；
5. 桌面采用证据与粘性回答双栏，900px 以下单列，650px 以下按“查询 → 证据 → 回答”排列，
   并在结果头部提供回答快捷入口；
6. 支持 `?view=search` / `?view=graph`，兼容旧 `?q=`、`?ask=` 与 `#search` / `#ask` / `#graph`
   入口；页签具备标准 ARIA 语义和左右方向键、Home/End 操作；
7. 新增双页签信息架构契约测试，全量测试从 662 增至 663；桌面与 394px Chrome 实测通过。

**会议知识闭环与图谱检索重设计（`0.21.0`）已完成**

1. 新增稳定会议逐字稿同步：一会议一 Markdown 文档，逐句保留
   `[U:<utterance_id>][起止时间][说话人] 原文`，章节作为标题/概述/明细写入；
2. 同步只接受 `completed_named` / `finalized`；必须显式确认数据边界和费用；内容 hash
   未变化不重复上传；新版本在 Viking 处理成功后才切换活动文档，失败保留旧索引；
3. TOS 只做临时中转，任务结束删除临时对象；音频永不上传；
4. Viking 协议接入 `doc/add`、`doc/info`、`doc/delete`；云端只暴露排队/处理状态，
   任务百分比按阶段估计且明确不冒充上游真实比例；
5. 每场会议同步生成独立 `knowledge_index` 后台任务，进入全站任务坞；索引覆盖分为
   已同步、待更新、未同步、处理中、失败；
6. AI 问答改为“本地 FTS5 + 活动文档语义召回 + LLM + 原文引用回链”：语义命中必须带
   utterance 标记并回到本地句；无活动索引不发空请求；命中不可回链时丢弃；
7. `web/knowledge.html` 全面重写：导航/页面统一为“图谱检索”，页签为“检索问答 / 关系图谱”；
   顶部只保留紧凑覆盖条，点击打开索引管理抽屉；未配置/无索引分别给设置与同步入口；
8. 图谱边新增 `relation_type`、`label`、`directed`、`confidence`、`scope_label`；
   前端新增方向箭头、关系名称、置信度、类型图例与证据检查器；
9. 新增 `tests/test_knowledge_index.py`，并扩展连接器、前端 DOM/交互与任务坞契约；
10. 新增迁移 `M-30a`～`M-30e`。重启前只读核对待应用迁移，已有 `.bak` 会另存时间戳副本，
    不覆盖 `data/voicescribe.db.bak`。

**当前剩余决策**

1. FEAT-01 的真正分片/断点续传、FEAT-03 的完整任务中心、FEAT-20 的第三方连接器继续观察；
2. 20 条 FEAT 未全部作为独立产品扩展实施，后续范围由用户继续选择；
3. FEAT-13、FEAT-15、FEAT-17 与团队协作已明确不做。
4. BUG-43 仍需在“默认无密钥 / 包本身加密 / 密钥托管”中选择；BUG-14/24/42 的剩余范围
   也需用户决定是否继续。

**后续验收**

1. 完成真实麦克风 `?id=`、长录音崩溃恢复、Safari/Firefox 与读屏软件人工冒烟；
2. 用真实 Provider 小样本验证费用预检与实际 `llm_calls` 的偏差；
3. 每次发版仍用 `./release.sh`，发版后重启服务并提示前端 `Cmd + Shift + R`；
4. B 的 M-25a～M-27e、连接器 M-28a、章节明细 M-29a 与云端索引 M-30a～M-30e 在重启时执行；发版重启前已只读确认待应用迁移，且备份逻辑
   在已有 `.bak` 时另存时间戳副本，不覆盖用户原备份；
5. 知识库配置先用真实 Key 验证：已有 Key 时核对它确实来自「Viking 知识库 → API Key」；
   走 AK/SK 路径时先加载列表并确认项目，再选择库名；
6. 用真实 Provider 小样本验收双语专名、数字、长句与费用偏差，不把自动测试当成翻译质量验收。
7. 专用翻译引擎（如 `qwen-mt-flash`）仍需先做 30–50 句真实盲测，未经质量、延迟和费用实测不切换默认路径。
8. 用 20–50 个真实历史问题对比 FTS5 与 Viking 混合召回；重点记录真命中、噪声、延迟与费用。
9. 对 1 小时以上会议检查章节粒度、章节标题可读性与引用问答的原文回链。
10. 真实浏览器验收顶栏任务百分比：启动任务后无需刷新即可看到；打开任务坞可看阶段、
   工程、已用时间；失败保留重试；完成后自动收敛。
11. 用 2～3 场稳定会议做首次小样本同步，核对 Viking 文档列表、处理状态、问答引用回链、
    旧版本删除与重新同步；确认后再扩大到全部稳定会议。

## 13. 最终门禁与验证记录

### 13.1 验证命令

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

### 13.2 最终结果

| 检查 | 结果 | 说明 |
|---|---|---|
| `git diff --check` | 通过 | 无空白/冲突标记问题 |
| Ruff | 通过 | `src tests scripts` 无告警 |
| mypy | 通过 | `src` 无类型错误 |
| 前端语法 | 通过 | `web/js/*.js` 全部通过 `node --check` |
| 凭据扫描 | 通过 | 未发现提交凭据 |
| 测试收集 | 667 条 | 修复前 548；A1 后 597；A2 后 613；翻译优化后 618；任务进度后 632；B 后 639；连接器后 645；鉴权修复后 649；项目自动识别后 652；边界澄清与录音自愈后 654；语义章节后 659；命令面板与关系图增强后 662；双页签后 663；`0.21.0` 知识闭环后 666；旧活动索引失败保留回归后 667 |
| 全量测试 | 667 passed, 1 warning | 离线执行，不调用云端或 LLM；警告为现有 StarletteDeprecationWarning |

已知非阻塞告警：FastAPI `TestClient` 使用 `httpx` 时出现
`StarletteDeprecationWarning`，不影响本轮功能与测试结果，后续升级依赖时处理。

### 13.3 残余风险

自动化测试不能替代真实麦克风、真实长录音、真实云端限流/鉴权失败、真实 Provider 翻译质量、
真实 Viking 召回质量、Safari/Firefox 布局与读屏软件验收。B 新增 M-25a～M-27e（FTS5、章节、实体），
连接器新增 M-28a（Viking 配置表），语义章节新增 M-29a（章节明细），知识闭环新增
M-30a～M-30e（云端索引状态与文档版本）；发版重启前
必须只读确认迁移状态、确认不会覆盖用户已有 `data/voicescribe.db.bak`，并在迁移前后记录聚合数量。
迁移后 FTS5 会重建现有逐字稿索引；真实库体量下仍需观察首次重建耗时与磁盘占用。
任务进度增量还必须在浏览器中人工验收：翻译百分比单调增加、运行中逐字稿不抖动、
100% 后卡片消失并只刷新一次、失败卡保留重试入口，以及声纹库页与画像弹窗的进度同步。
全站任务坞需真实任务验收顶栏迷你进度条与平均百分比；引用问答需用真实 Provider 小样本
检查拒答率、引用回链与费用，不把离线 mock 结果当成生产质量结论。
任务坞当前只保留最近 50 条记录；仍需在真实浏览器中验收任务入队后立即出现、完成后仍可回看、
失败/取消/中断状态文案，以及多工程并行时运行中任务始终排在历史记录之前。
知识库连接器已用真实 Key 做一次只读验证：Key 可查询绑定库，项目为空时检索返回 `1000001`，
带入绑定项目后返回 200；仍需继续验收真实召回内容、rerank 计费、限流与延迟，离线测试
只验证协议、错误分类、项目自动识别与配置顺序，不能证明所有用户 Key 的权限边界。
`0.19.x` 的章节语义质量仍需用真实长会议验收：章节数量、阶段边界、标题凝练度与明细事实
不能只靠 mock 测试证明；本地校验只保证序号真实、连续覆盖与结构合格。模型仍可能选错议题边界，
关键章节必须人工修订并回听原文。筛选器固定与逐字稿动态高度已做静态契约和计算路径回归，
仍需在真实 Chrome/Safari 窗口缩放、分屏与 394px 窄屏下检查 sticky 层叠和页面级溢出。
`0.18.3` 的录音自愈只做静态契约验证；仍需在真实 Chromium/Safari 中复现“旧库缺对象存储
→ 刷新后自动修复 → 开始录制且落盘”的完整链路。
`0.21.0` 已补齐 Viking 写入与同步接口，但离线测试只验证协议和版本切换；首次生产使用必须
先用 2～3 场稳定会议小样本确认文档解析、引用回链、旧版删除和重新同步，不能把
“连接成功”误解为“历史逐字稿已全量进入云端”。
离线回归已额外验证：新版本索引失败时，旧活动文档仍参与语义召回，并返回旧文档自己的
content hash 与 generation；但真实 Viking 处理失败、旧文档删除失败和跨地域限流仍需小样本验收。
`0.20.0` 的命令面板与关系图已通过离线契约和全量回归，但真实浏览器键盘/输入法、读屏软件、
大量实体下图谱性能，以及章节标题修改后实体索引重建仍需要人工验收；关系边只能证明同句或
同章共现，不能自动升级为人物亲疏、影响力或因果结论。
`0.20.1` 已在真实 Chrome 桌面与 394px 视口复核任务坞、历史任务页签与图谱检索页面，
但 Safari/Firefox、读屏软件、50 条历史卡片的长时间轮询性能，以及“首次快照恰好遇到新失败”
的提示取舍仍需继续人工验收；历史失败静默的前提是页面首次拉取完成后没有再次错过新失败。
`0.20.2` 已在真实 Chrome 桌面与 394px 视口复核双页签切换、工程范围、检索结果、AI 费用确认
与图谱加载；Safari/Firefox、读屏软件、超长证据列表与大规模图谱性能仍需人工验收。
AI 检索的本地召回率也不是自动测试能证明的，后续应以真实历史问题建立固定评估集，再决定是否
投入混合语义检索或复杂别名消歧。

