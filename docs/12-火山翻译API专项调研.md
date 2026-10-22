# 火山引擎翻译 API 专项调研

> 调研日期：2026-10-22  
> VoiceScribe 基线：`0.16.17`  
> 当前状态：火山机器翻译已接入，默认引擎为 `auto`；本轮未执行真实付费调用。  
> 价格口径：火山引擎公开价；账号合同折扣未查询成功，最终以控制台账单为准。

## 1. 结论先行

1. 火山引擎确实提供可用的文本翻译 API，且有三条不同路线。
2. VoiceScribe 已接入最适合逐字稿批处理的 **豆包机器翻译大模型**：
   - 接口：`POST https://openspeech.bytedance.com/api/v3/machine_translation/matx_translate`
   - 资源 ID：`volc.speech.mt`
   - 一次最多 16 条，单条不超过 1024 tokens
   - `translation_list` 与请求 `text_list` 一一对应
   - 支持自动识别源语言、32 种语言
   - 返回每条译文的 token usage
3. 不需要新凭据：直接复用现有 `VS_SPEECH_API_KEY`，但该 Key 所属项目必须已开通
   `volc.speech.mt`；若 Key 配置了资源白名单，也要把该资源加入允许列表。
4. 这条路线不需要重新处理音频，不替代现有 ASR，只翻译已有的逐字稿句子。
5. 现有通用 LLM 路径仍然保留。默认 `auto` 下成功句由专用引擎直接落库，只有失败句才回退 LLM。
6. 不建议接入语音翻译 AST 或视频翻译工作流：它们会重新处理音频/视频，成本更高，且难以映射到现有逐句时间轴。

## 2. 三条火山路线

| 路线 | 产品/API | 适合场景 | 关键限制 | 接入复杂度 | 建议 |
|---|---|---|---|---|---|
| A. 豆包机器翻译大模型 | `matx_translate`，资源 `volc.speech.mt` | 现有逐字稿批量翻译、需要逐句对齐 | 每次最多 16 条，单条 1024 tokens | 中 | **已接入，默认首选** |
| B. 方舟翻译模型 | `doubao-seed-translation-250915`，Responses API | 高质量通用翻译、单条短文本 | 4K 上下文，最大输入 1K tokens，输出 3K tokens | 中低 | **质量对照** |
| C. 传统文本翻译 | `TranslateText`，`translate.volcengineapi.com` | 大批量、规则明确、成本敏感 | 每次最多 16 条，总文本不超过 5000 字符；AK/SK V4 签名 | 中高 | 免费额度/成本对照 |

### 2.1 A：豆包机器翻译大模型（首选）

官方接口：

- 文档：<https://docs.volcengine.com/docs/DoubaoVoice/MachineTranslationLargeModel-APIAccessDocumentation?lang=zh>
- 产品介绍：<https://docs.volcengine.com/docs/DoubaoVoice/ProductOverview-9?lang=zh>
- 计费：<https://docs.volcengine.com/docs/DoubaoVoice/Billinginstructions-21?lang=zh>

请求特征：

```json
{
  "source_language": "zh",
  "target_language": "en",
  "text_list": ["第一句", "第二句"],
  "corpus": {
    "glossary_list": {
      "四定表": "Four-Fix Table"
    }
  }
}
```

响应特征：

```json
{
  "code": 20000000,
  "message": "ok",
  "data": {
    "translation_list": [
      {
        "translation": "First sentence",
        "usage": {
          "prompt_tokens": 31,
          "completion_tokens": 20,
          "total_tokens": 51
        }
      }
    ]
  }
}
```

关键优点：

- 输出是数组，和输入逐条对应，不需要模型生成 JSON 编号，也不会出现“模型漏写逗号导致整批失败”。
- `corpus.glossary_list` 可直接传 `{"原词":"译词"}`，比在 prompt 里塞术语更稳定。
- `usage` 可直接写进 VoiceScribe 的用量记录，做真实成本归因。
- 自动检测源语言，适合中英夹杂和多说话人会议。
- 32 种语言覆盖当前 VoiceScribe 的 11 种目标语言，并有余量。

需要实测的风险：

- 官方称“上下文感知”，但 `text_list` 中各项是否互相作为上下文使用，文档没有给出可依赖的跨句保证。
- 官方页面没有公开固定的 QPS 数值；开通后需看账号配额，不能先假定可以无限并发。
- 如果单句超过 1024 tokens，需要单独降级到 LLM 路径或人工拆分，不能破坏句子 ID 与时间轴映射。

### 2.2 B：方舟 `doubao-seed-translation`

官方模型卡显示：

- 模型：`doubao-seed-translation-250915`
- 能力：文本生成、翻译增强
- 上下文窗口：4K
- 最大输入：1K tokens
- 最大回答：3K tokens
- 限流参考：最大 5000 RPM / 500000 TPM
- 调用方式：Responses API 的 `input_text.translation_options`

示例结构：

```json
{
  "model": "doubao-seed-translation-250915",
  "input": [
    {
      "role": "user",
      "content": [
        {
          "type": "input_text",
          "text": "待翻译文本",
          "translation_options": {
            "source_language": "zh",
            "target_language": "en"
          }
        }
      ]
    }
  ]
}
```

优点：

- 专用翻译模型，官方定位为高质量、低“翻译腔”。
- 支持 28 种语言。
- 5K RPM 对单句请求的吞吐上限较高。

限制：

- 1K 输入 tokens 的限制不适合当前 5000 字符的大批次，必须缩小批次。
- Responses API 与当前 `chat/completions` 适配层不同，不能只改模型名。
- 如果逐句调用，请求数量会显著增加；需要实测网络开销和端到端耗时。

### 2.3 C：传统 `TranslateText`

官方文档：

- API：<https://docs.volcengine.com/docs/MachineTranslation/TextTranslationAPI?lang=zh>
- 计费：<https://docs.volcengine.com/docs/MachineTranslation/Productbilling?lang=zh>

能力：

- `Action=TranslateText`
- `Version=2020-06-01`
- `Region=cn-north-1`
- `Service=translate`
- 每次最多 16 条，总文本不超过 5000 字符
- 返回 `TranslationList`，与输入逐条对应
- 支持自动检测源语言

成本：

- 每月前 200 万字符免费
- 超出后 49 元 / 百万字符
- 按字符计费，不按 token

判断：

- 如果我们只是想把当前约 25.8 万字符的存量逐字稿翻译一次，且当月免费额度未使用，成本可能为 0。
- 但传统机器翻译对会议省略、反问、内部术语和上下文指代，通常不如大模型翻译。
- 需要 AK/SK 与火山 V4 签名，安全和接入成本高于 A、B。

## 3. 成本估算

以当前本地库的只读统计为基准：

| 指标 | 数值 |
|---|---:|
| 逐字稿句数 | 8,948 |
| 总字符数 | 258,209 |
| 已有译文行 | 0 |
| 当前默认 Provider | DeepSeek Flash |

以下按中文约 1.6 字符/token、译文约为原文 1.25 倍 token 估算，仅用于量级判断：

| 路线 | 公开单价（输入/输出） | 估算费用 | 说明 |
|---|---:|---:|---|
| A. 豆包机器翻译大模型 | 1.8 / 5.4 元/百万 token | 约 1.38 元 | 不含账号折扣，直接翻译列表 |
| B1. Seed Translation 常规在线 | 1.2 / 3.6 元/百万 token | 约 0.92 元 | 需小批次或逐句 |
| B2. Seed Translation 低优 | 0.6 / 1.8 元/百万 token | 约 0.46 元 | 低优可能排队，不适合追求即时完成 |
| C. 传统文本翻译 | 0/2M 字符，之后 49 元/百万字符 | 0 元（未超 2M）或约 12.65 元 | 免费额度内最便宜，超出后明显更贵 |
| 当前通用 LLM | 按 DeepSeek 公开价估算 | 约 1.18–2.36 元 | 受峰谷、输入输出、提示词开销影响 |

费用不是当前主要痛点。当前 25.8 万字符的全量翻译，各路线都在几元以内；真正影响体验的是：

- 调用次数与串行等待；
- 模型是否严格保持句数和句序；
- 术语、数字、人名是否稳定；
- 失败后能否只补失败句而不重复计费。

## 4. 质量、速度、接入成本判断

| 路线 | 质量预期 | 速度预期 | 成本 | 接入复杂度 | 建议 |
|---|---|---|---|---|---|
| 当前通用 LLM | 术语和复杂上下文可塑性强，但依赖提示词，可能改写或输出坏 JSON | 448 批串行，通常最慢 | 中 | 已完成 | 保留为回退/对照 |
| A. 豆包机器翻译大模型 | 官方定位会议/办公/口语；逐条对齐最好 | 16 句/请求，无思考模式，预期最快 | 中低 | 中 | **已接入，默认首选** |
| B. Seed Translation | 专用翻译质量高 | 单句快、总请求多，端到端待测 | 低 | 中 | 质量对照 |
| C. 传统 TranslateText | 规则翻译稳定，上下文较弱 | 快 | 免费额度内最低 | 中高 | 成本对照 |
| 语音翻译 AST | 不适用 | 需重新处理音频 | 可能重复 ASR/翻译费用 | 高 | 不接当前功能 |

结论不是“A 一定在所有维度胜出”，而是：

- 以“逐字稿一一对应 + 术语可控 + 无思考模式 + 批量调用”为目标，A 的结构最合适。
- 以“最低边际成本 + 可接受后台等待”为目标，B2 值得做离线补译。
- 以“免费额度优先”为目标，C 只在质量盲测不落后时才采用。
- 现有通用 LLM 不应删除，必须在盲测中作为基准。

## 5. 当前工程接入方式

没有替换现有 `chat()`，也没有增加第二套常驻服务。新增的是翻译执行计划与一个独立
HTTP 客户端：

```text
src/translation/engine.py   # 入队时固化 auto / volc_mt / llm 计划
src/translation/volc_mt.py  # matx_translate 唯一 HTTP 出口
src/translation/runner.py   # 成功句落库；失败句按计划回退 LLM
```

`TranslationPlan` 在**入队时**固化到 `tasks.ref_id`，因此用户在任务运行中修改设置，
不会让同一次翻译作业前后切换引擎。`ref_id` 约定：

- `volc_mt`：只用专用引擎；
- `auto:<provider_id>`：优先专用引擎，失败句回退该 Provider；
- `<provider_id>`：兼容历史任务，只用大模型 Provider。

### 5.1 设置项与默认值

设置页新增“双语翻译引擎”，默认 `auto`：

1. `auto`：有 `VS_SPEECH_API_KEY` 时优先火山机器翻译；有默认 Provider 时只对失败句回退。
2. `volc_mt`：只用火山机器翻译；没有 Provider 也能估价和入队。
3. `llm`：只用现有大模型 Provider，保留术语提示与上下文能力。

不需要新增翻译 Key，也不在设置页显示或要求填写 Key 明文。`GET /api/settings` 的
`engine_status` 只返回 `volc_mt_configured`、`llm_configured` 和默认 Provider 名称。

### 5.2 A 路线已落实规则

- 每批最多 16 条；请求头使用 `X-Api-Key`、`X-Api-Resource-Id: volc.speech.mt`
  和随机 `X-Api-Request-Id`。
- `translation_list` 长度必须与 `text_list` 严格一致；不一致时整批拒绝，避免把译文错配。
- 单句空译文只标记该句失败，其他成功句正常落库，随后只把失败句交给 LLM。
- 单条超过 1024 tokens 触发 `45000130` 时递归拆批；拆到单句仍失败才回退。
- `55000001` 做有限指数退避；每次 HTTP 尝试都写 `llm_calls`。
- 成功句立刻写入 `utterance_translations`，下次补译只处理 missing / stale / failed。
- 当前术语表只有原文词条，不会凭空生成 `glossary_list` 的目标语译词；专用引擎暂时
  只接收逐字稿原文。LLM 回退仍会把命中的原文术语作为提示。
- 并发保持现有单任务模型，不额外提高厂商 QPS。

### 5.3 语气词

当前项目已经有本地纯语气词识别：

- `src/translation/fillers.py`
- 识别整句只有“嗯、呃、啊、哦、哈哈”等的句子
- 标记为 `skipped`，不调用模型
- 保留原句、时间轴和播放能力
- 前端仅降低视觉权重，不删除

因此这不是“是否能用模型简单处理”的问题，而是“展示策略”的问题。建议保留当前弱化显示，并后续增加：

- 正常显示
- 弱化显示（当前默认）
- 不显示但仍保留原句（可选）

不建议物理删除，因为会破坏逐句播放、时间轴和审计证据链。

## 6. 开通与配置

用户已开通 **豆包语音 → 机器翻译大模型**，开发侧无需再要求新凭据：

1. 继续使用现有 `VS_SPEECH_API_KEY`。
2. 确认该 Key 所属项目已开通机器翻译，资源 ID 为 `volc.speech.mt`。
3. 如果该 Key 设置了资源白名单，把 `volc.speech.mt` 加入允许列表。
4. VoiceScribe 设置页选择“双语翻译引擎”，默认 `auto` 即可。
5. 不需要在设置页重新填写 Key；Key 仍只从 `.env` 读取。

控制台入口：

- 产品总览：<https://console.volcengine.com/speech/new/overview?projectName=default>
- API Key：<https://console.volcengine.com/speech/new/setting/apikeys?projectName=default>
- 机器翻译文档：<https://docs.volcengine.com/docs/DoubaoVoice/MachineTranslationLargeModel-APIAccessDocumentation?lang=zh>
- 计费说明：<https://docs.volcengine.com/docs/DoubaoVoice/Billinginstructions-21?lang=zh>

可选，等 A 路线盲测后再开通：

- 方舟 `doubao-seed-translation-250915`：用于质量/成本对照。
- 传统机器翻译 `TranslateText`：用于免费额度和传统引擎对照。

## 7. 验收盲测

从真实会议抽取 50 句，覆盖：

- 人名、公司名、产品名、内部术语；
- 数字、日期、金额、比例；
- 否定、反问、指代、省略；
- 中英夹杂、多人交接、长句；
- 纯语气词与短确认词。

每条比较：

- 语义完整；
- 术语一致；
- 数字/日期正确；
- 目标语言自然度；
- 句序与句数严格一致；
- p50/p95 延迟；
- 实际 token/字符用量；
- 实际账单。

通过标准：

- 不允许漏句、重排或合并句子；
- 人名、数字、术语错误不得高于当前通用 LLM；
- 端到端耗时必须优于当前串行 LLM 路径；
- 费用不得高于当前路径的 1.5 倍；
- 失败项可以只重试失败句，不重复成功句。

## 8. 当前状态与验收

已接入：

- `src/translation/volc_mt.py`：`matx_translate` 客户端、16 句切批、请求 ID、token 审计、
  `45000130` 递归拆批、`55000001` 有限退避、严格长度校验。
- `src/translation/engine.py`：`auto` / `volc_mt` / `llm` 执行计划，入队后不受设置变更影响。
- `src/translation/runner.py`：成功句直接落库；`auto` 只回退失败句，不重复翻译成功句。
- `src/api/routes_translation.py`：无 Provider 也可用专用引擎估价和入队；估价展示主引擎与回退来源。
- `src/api/routes_settings.py` 与设置页：显示语音 Key 是否可用于 `volc.speech.mt`，
  不返回 Key 明文；设置脚本版本已抬到 `settings.js?v=7`。
- 纯语气词继续由本地规则标记 `skipped`，不调用任何模型，保留时间轴并弱化展示。

自动化验证覆盖：

- Header、16 句切批、返回顺序映射、审计记录与 Key 不泄露；
- `45000130` 拆批、`55000001` 退避、响应长度不一致整批拒绝；
- 单句空译文只回退该句；
- 无 LLM Provider 时专用引擎仍可估价和入队；
- `auto` 二次运行不重复翻译已成功句。

尚未完成或仍有风险：

- 本轮没有执行真实火山翻译付费调用；第一次实际翻译才会验证账号是否已把
  `volc.speech.mt` 授权给现有 Key。
- 尚未做真实会议 50 句盲测，账号 QPM/TPM、真实 p50/p95 延迟与实际账单需上线后核对。
- 术语表目前只有原文词条，专用引擎尚未收到目标语 `glossary_list`。
- 回退路径会增加少量 LLM 调用，但只针对失败句；估价上限已把“全部回退”作为最坏情况。
