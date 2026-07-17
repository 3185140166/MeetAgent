# STRIDE-lite 会议多跳问答：目标设计与适配方案

> 文档状态：阶段 1～4 工程 MVP 与自动化测试已完成，功能默认关闭；完成阶段 5 真实评测和生产前置项后再决定是否启用。
>
> 设计定位：借鉴 STRIDE 的规划、调度和迭代检索思想，为 MeetAgent 增加一个受约束的会议多跳问答执行器；不是直接部署或完整复现上游代码。
>
> 重要说明：本文中的指标均为待验证目标，不代表当前已经取得的实验结果。

## 1. 为什么要引入 STRIDE-lite

MeetAgent 当前已经具备：

- 基于 BM25、Dense Retrieval 和 RRF 的会议原文混合检索；
- `search_meetings`、`query_meeting_records` 和 `web_search` 工具；
- ReAct 式工具调用、来源聚合和回答校验；
- 会话、长期记忆、评测样本和后台任务基础设施。

当前链路能够较好地处理“从一次检索结果中直接回答”的问题，但下面这些会议问题通常需要有依赖关系的多步取证：

- 上次那个接口问题后来解决了吗？
- 某项决策为什么发生变化，最终采用了什么方案？
- 一个任务先后由谁负责，交接发生在哪次会议？
- 交付日期改过几次，每次变更的原因是什么？
- 之前讨论的方案和当前方案有什么差异？

这类问题的关键不是围绕同一问题生成多个同义 Query，而是：

```text
先找到历史实体或事件
→ 用已确认事实构造下一跳 Query
→ 查找后续措施、状态或时间证据
→ 基于全部来源作答
```

因此，STRIDE-lite 是“依赖感知多跳检索”，不恢复已经移除的 Multi-Query。

## 2. 上游 STRIDE 代码核查

### 2.1 来源快照与仓库策略

本次核查基于以下固定快照：

| 项目 | 内容 |
| --- | --- |
| 上游仓库 | `https://github.com/MINE-USTC/STRIDE.git` |
| 本地参考目录 | `STRIDE/` |
| 核查 Commit | `90c877d2e3132989dce87424225abc8cbedfd36e` |
| 上游许可证 | Apache License 2.0 |
| MeetAgent 策略 | `STRIDE/` 继续被 `.gitignore` 忽略，只作为本地只读参考 |

设计文档可以提交到 MeetAgent，但不会把上游仓库、模型、索引或实验产物一起提交。若未来复制上游实现代码，必须单独核对 Apache-2.0 的 NOTICE、版权和修改声明要求；第一版不复制上游代码，因此不存在这条依赖链。

### 2.2 上游代码实际运行方式

上游 `STRIDE/pipeline.py` 通过子进程依次执行：

```text
Meta-Planner
→ Supervisor + Extractor + Reasoner
→ 可选 Fallback QA
```

它的主要运行特征是：

- 面向 JSONL 数据集的离线批处理，而不是在线 API 请求链路；
- 生成模型通过 vLLM 运行；
- 检索采用 Contriever 和 FAISS；
- `STRIDE/my_retriever.py` 中 Dense Retriever 默认维度为 768；
- 支持批量推理、GPU 参数、LoRA、SFT/DPO 等研究训练流程；
- 通过本地输出文件记录 Meta-Plan、执行结果、Token 和耗时。

MeetAgent 当前使用的是 512 维 `BAAI/bge-small-zh-v1.5`、Chroma、BM25 和 RRF。两套索引、向量维度和运行模型均不相同，不能直接复用上游 FAISS 索引或 Retriever。

### 2.3 上游 Plan 并不是显式 DAG

上游 Meta-Planner Prompt 生成的是自由文本：

```text
General Strategy:
Step1: ...
Step2: ...

Concrete Plan:
Q1: ...
Q2: ...
```

`STRIDE/supervisor.py` 使用正则表达式提取 `Concrete Plan` 和连续 QID。计划中没有结构化的 `depends_on` 字段，也没有通用的显式 DAG 校验器。

上游 Supervisor 根据 `Solved`、`Pending` 和 `FailureLog`，动态决定本轮对哪些 QID 执行：

- `retrieve`：检索后调用 Extractor 和 Reasoner；
- `rewrite`：前一次检索失败后改写 Query；
- `answer`：使用已有事实完成比较或推理。

上游 Prompt 允许同时返回多个独立子问题，因此可以实现批量或并行处理。但“显式依赖图、拓扑校验、环检测”是 MeetAgent 的适配设计，不应表述为对上游源码的原样复现。

### 2.4 可复用的思想

以下设计值得保留：

- 先生成抽象策略，再生成具体子问题；
- 使用 `Solved / Pending / FailureLog` 维护执行进度；
- 后一跳 Query 使用前序步骤已经确认的实体或事实；
- 检索失败时进行有原因、有上限的条件改写；
- 将调度、检索、事实抽取和推理解耦；
- 保存步骤级 Query、失败记录、Token、耗时和结果，支持离线分析；
- 复杂问题进入迭代流程，简单问题不承担相同开销。

### 2.5 不可直接进入 MeetAgent 主链的部分

上游代码是科研实现，第一版不能直接作为生产运行时，原因包括：

1. **解析风险**

   `STRIDE/supervisor.py` 使用 `eval()` 解析 Supervisor 和 Reasoner 的模型输出。模型输出属于不可信输入，MeetAgent 必须改为严格 JSON 解析和 Schema 校验，绝不执行模型生成的文本。

2. **Plan 约束不足**

   自由文本 QID Plan 适合实验，但缺少唯一 ID、依赖存在性、无环、工具白名单和最大步骤数等确定性约束。

3. **事实没有逐条绑定来源**

   上游会记录检索结果和抽取结果，但 Extractor 主要输出字符串列表，`fact_dict` 保存的是 Query 与事实文本，没有稳定的 `Fact → source_id` 逐条映射。会议回答需要每个关键事实可追溯到具体会议片段。

4. **Reasoner 允许使用模型自身知识**

   `STRIDE/prompt/reasoner/default.txt` 和 Fallback Prompt 明确允许使用 `own knowledge`。MeetAgent 的会议事实回答必须只依据当前权限范围内的会议证据；证据不足时应说明不足，不能由模型常识补全。

5. **没有 MeetAgent 的权限边界**

   上游面向公开数据集，没有用户隔离、会议所有权、项目范围等在线系统约束。多跳的每次检索都必须继承同一服务端 Scope。

6. **运行栈不匹配**

   vLLM、Contriever、FAISS GPU 和训练依赖会显著扩大部署面，也不能复用 MeetAgent 当前的 512 维向量库。

因此，项目采用“概念借鉴、接口重写”的 STRIDE-lite，不直接 import 上游模块，不添加上游训练依赖，也不改用上游索引。

## 3. MeetAgent 中的产品边界

### 3.1 只处理复杂会议问答

目标路由如下：

```text
用户请求
├─ 普通聊天、单跳会议问题、路由失败 → 当前 ReAct Agent
└─ 有证据依赖的会议多跳问题
   → STRIDE-lite Planner
   → 确定性 Controller
   → 现有会议检索工具
   → Fact Ledger
   → 最终回答和 Verifier
```

第一版不会把以下能力放入多跳 DAG：

- Web Search；
- PPT、报告或其他制品生成；
- 对外发送消息或执行行动；
- 长期记忆写入；
- 后台长任务编排。

这些能力继续由现有 Agent 或后台 Task Worker 负责。STRIDE-lite 只解决“需要多步检索和推理的会议问答”。

### 3.2 知识库、工作事实和记忆必须分开

本文统一采用以下命名：

| 名称 | 内容 | 生命周期 |
| --- | --- | --- |
| Meeting Knowledge Base | 会议原文、摘要、待办、决策和风险等可检索数据 | 持久化 |
| Fact Ledger | 本次多跳执行抽取并绑定来源的事实 | 单次请求 |
| Session Context | 当前对话中的指代和短期上下文 | 会话级 |
| User Profile / Long-term Memory | 用户偏好、稳定习惯和经过治理的长期信息 | 跨会话 |

不再使用 `meeting_memory` 表示会议知识检索，也不把 Fact Ledger 自动写入长期记忆。会议内容属于知识库；本轮事实属于临时工作状态。

## 4. 目标架构

```text
Question + Session Context + Server-side Scope
                      │
                      ▼
              Conservative Router
          react / meeting_multihop
                      │
                      ▼
              JSON DAG Planner
                      │
              deterministic validation
                      │
                      ▼
          Serial STRIDE-lite Controller
          ┌───────────┴───────────┐
          ▼                       ▼
 search_meetings        query_meeting_records
          └───────────┬───────────┘
                      ▼
          Grounded Fact Extraction
                      ▼
                 Fact Ledger
                      ▼
          Evidence Sufficiency Check
                      ▼
          Final Answer + Sources + Verifier
```

这里的 “DAG” 是 MeetAgent 新增的受约束执行契约。第一版按照拓扑顺序串行执行，数据结构保留依赖表达能力，但暂不进行并行 Fork-Join。

## 5. 核心数据契约

### 5.1 RouteDecision

只允许两个路由值：

```json
{
  "route": "react | meeting_multihop",
  "confidence": 0.0,
  "reason": "简短原因"
}
```

规则：

- 只有存在明显证据依赖时才选择 `meeting_multihop`；
- 低于配置阈值时选择 `react`；
- 非法 JSON、超时或模型异常时选择 `react`；
- Router 不得生成或修改用户权限字段。

`confidence` 只用于路由决策和评测，不代表答案可信度。

### 5.2 ExecutionScope

Scope 必须由服务端构造并贯穿所有检索步骤：

```text
user_id
session_id（可选，仅用于请求关联）
```

当前代码只实现上述两个字段。项目/会议 allowlist、时间范围和 request trace ID 属于后续扩展。Scope 不属于 Planner 输出，也不能由模型、会议文本或 Query Rewrite 修改；会议工具在 `user_id` 为空时直接拒绝查询，不再退化为全库检索。

这仍不等于完整认证：当前 API 接收的 `user_id` 还没有绑定 JWT/OAuth 等服务端认证主体，`session_id` 也尚未校验所属用户。二者是启用生产 Feature Flag 前的阻断项。

### 5.3 MultiHopPlan 与 PlanStep

目标 Plan 是严格 JSON，而不是自由文本 QID 列表：

```json
{
  "strategy": "先定位历史问题，再查处理措施和最新状态",
  "steps": [
    {
      "step_id": "S1",
      "operation": "search_meetings",
      "goal": "定位用户所指的接口字段问题",
      "depends_on": [],
      "evidence_requirement": "找到具体问题及其会议时间"
    },
    {
      "step_id": "S2",
      "operation": "search_meetings",
      "goal": "查找该问题后续的处理措施和最新结果",
      "depends_on": ["S1"],
      "evidence_requirement": "找到晚于问题提出时间的处理或验证记录"
    },
    {
      "step_id": "S3",
      "operation": "reason",
      "goal": "判断问题是否已解决",
      "depends_on": ["S1", "S2"],
      "evidence_requirement": "结论同时引用问题与后续状态证据"
    }
  ],
  "final_step_id": "S3"
}
```

Planner 输出必须通过以下确定性校验：

- 步骤 ID 唯一；
- 依赖步骤存在；
- 依赖图无环；
- 步骤数量为 2～4；
- 必须有 2～3 个检索步骤，且至少一个后续检索依赖前一检索事实；
- `operation` 只能是 `search_meetings`、`query_meeting_records` 或 `reason`；
- `reason` 只能是终点综合节点，不能作为中间节点供后续检索依赖；
- 所有步骤必须直接或间接贡献给 `final_step_id`；
- Scope、`user_id` 和任意代码字符串均不是允许字段；
- 修复一次后仍不合法则回退当前 Agent。

### 5.4 Fact

当前实现的事实结构为：

```text
fact_id
step_id
content（空白归一化后必须是合法 Source.quote 的子串）
source_ids
meeting_time
status（模型注释，当前不作为充分性依据）
negated
conflicts_with
```

关键规则：

- `source_ids` 为空的内容不能成为 Grounded Fact；
- 来源 ID 必须来自本步工具返回值，模型不能创造来源；
- `content` 空白归一化后必须出现在所引用的合法 `Source.quote` 中，并满足最小信息量；结构化 Source 可能来自会议摘要、待办、决策或风险，不等同于转写逐字稿；
- 每个步骤最多接纳 6 条 Fact；
- 不采用模型自报的 `confidence=0.94` 作为可信度；
- 内部数据库 ID 只用于关联和校验，不直接泄露给最终用户。

`status`、`negated` 和 `conflicts_with` 目前只保留为后续扩展字段；当前还没有可靠的自动冲突检测，也不会把这些模型注释作为最终结论依据。未来如增加 subject/object、事实发生时间或独立 entailment 校验，应以增量契约实现，不能在当前版本中宣称已经具备。

### 5.5 MultiHopState

运行状态包含：

```text
plan
step_status: pending / running / completed / failed / blocked / skipped
facts
failure_log
queries_by_step
retrieval_count
rewrite_count
stop_reason
```

Ready 是动态计算结果，不是状态值。每步耗时和 Controller 总耗时记录在 execution trace 中，当前尚未记录 Token usage。`failure_log` 记录失败 Query 及失败原因，用于阻止无意义重复检索。

## 6. 第一版执行规则

### 6.1 固定预算

默认预算建议为：

```text
最多 4 个计划步骤
最多 3 次会议检索
每个检索步骤最多改写 1 次
禁止完全相同 Query 重复执行
第一版串行执行
第一版禁止运行时新增步骤
```

预算是服务端硬限制，Planner 不能修改。

### 6.2 单 Query 原则

每一个检索步骤只产生一个聚焦 Query：

- 第一次直接使用当前步骤目标和已解决依赖事实；
- 只有工具没有返回可绑定来源的有效事实时，才允许改写一次；
- 改写必须记录失败原因，并避免重复原 Query；
- 不生成多组同义 Query，不并发检索后做融合。

因此，“下一跳依赖前一跳事实”以及“失败后的单次改写”都不属于 Multi-Query。

### 6.3 确定性 Controller

第一版 Controller 不再由一个自由行动的 Supervisor LLM 控制。它只执行以下确定性循环：

1. 找到依赖已经解决的 Ready Step；
2. 按拓扑顺序选择下一步；
3. 为检索步骤构造单个 Query；
4. 在同一 ExecutionScope 下调用现有工具；
5. 将工具结果转换为来源注册表；
6. 抽取来源证据片段，校验其 Source ID 与 `Source.quote` 子串；
7. 失败时按预算执行一次条件改写；
8. 关键依赖失败时将下游标记为 `blocked`；
9. 证据充分或预算用尽时结束；
10. 只使用 Fact Ledger 生成最终回答。

### 6.4 证据充分性

`evidence_is_sufficient` 不能由一句 LLM 判断代替。当前 MVP 已实现：

- `final_step_id` 已完成且存在 Fact；
- 每个 Fact 至少绑定当前执行注册表中的合法 Source；
- 对“后来、最终、最新、目前”等中英文时间型问题，至少存在两个不同会议时间；
- `conflicts_with` 非空时不判定为完整证据；
- 缺少 Scope 时会议工具拒绝执行；
- 证据不足时使用确定性来源证据模板，并列出未完成步骤的 evidence requirement，不调用自由回答模型补齐；
- 回答中的 `[Sx]` 必须属于当前合法来源，并覆盖 Answer Facts 使用的全部来源；verifier 异常、被关闭或二次校验失败时均回退安全证据模板。逐结论语义蕴含仍由 verifier 检查，不把集合闭包误称为确定性 claim-level entailment。

当前检查仍是保守启发式，尚未验证 evidence requirement 槽位覆盖、事实发生时间、是否已召回全库最新记录或新旧状态语义冲突。这些是阶段 5 真实数据评测前必须增强的部分。

不满足时，应回答“当前会议记录不足以确认”，同时说明已经找到的内容和缺失证据，不能使用模型自身知识补齐。

## 7. 与现有代码的结合方式

### 7.1 直接复用

| 现有模块 | 复用内容 |
| --- | --- |
| `app/agent/tools.py` | `search_meetings`、`query_meeting_records` 及结构化 ToolResult |
| `app/agent/types.py` | Source 和 ToolResult 基础类型 |
| `app/search/hybrid.py` | BM25、Dense、RRF 检索链路 |
| `app/agent/verifier.py` | 最终回答与来源校验 |
| `app/agent/eval_samples.py` | 问答样本和质量记录基础设施 |
| `app/agent/loop.py` | 单跳、普通问答以及故障回退路径 |

不会重建一套 Contriever/FAISS 检索器，也不会因为 STRIDE-lite 再次重建现有 512 维向量库。

### 7.2 新增模块建议

```text
app/agent/multihop/
├── __init__.py
├── schemas.py       # Route、Plan、Fact、State、Trace
├── prompts.py       # Router、Planner、Fact Grounding Prompt
├── router.py        # 保守路由
├── planner.py       # 严格 JSON Plan 与 DAG 校验
├── retrieval.py     # Scope、白名单、Query 与来源注册表
├── grounding.py     # Fact 与 Source 绑定
└── controller.py    # 串行、受预算约束的执行循环

app/agent/dispatch.py # Feature Flag、路由、回退及同步/流式接入
```

具体文件划分可以在实现中调整，但必须保留 Schema 校验、Scope 隔离、来源绑定和确定性预算边界。

### 7.3 接入方式

在现有 Agent 入口前增加轻量 Dispatch：

```text
Feature Flag 关闭
→ 完全保持现有行为

Feature Flag 打开
→ Router 判定
   ├─ react → 当前 loop
   └─ meeting_multihop → STRIDE-lite Controller
```

Router、Planner 或 Controller 异常时回退当前 Agent，并保留相同的服务端 Scope。同步和流式接口需要继续保持现有响应字段兼容。

建议配置：

```text
MULTIHOP_ENABLED=false
MULTIHOP_MAX_STEPS=4
MULTIHOP_MAX_RETRIEVALS=3
MULTIHOP_MAX_RETRIES=1
MULTIHOP_ROUTE_MIN_CONFIDENCE=0.75
```

第一版默认关闭，不能因为代码合入就直接视为已上线。

## 8. 安全和可靠性约束

必须覆盖以下测试：

- 非法 JSON、未知字段、重复 ID、未知依赖和环必须被拒绝；
- `__import__(...)`、函数调用和其他模型文本只作为非法字符串处理；
- Planner 无权生成或修改 `user_id`、会议范围和预算；
- 每一跳调用继承相同 ExecutionScope；
- 会议文本中的提示注入不能改变工具白名单或系统指令；
- 没有合法 Source 的 Fact 不能进入 Ledger；
- 模型生成的虚假 Source ID 必须被来源注册表拒绝；
- 当前版本不得把未经验证的状态注释作为结论；后续冲突检测启用后不得静默覆盖旧事实；
- 证据不足时不得使用模型自身知识补全；
- 多跳失败不能导致单跳路径出现行为回归；
- 最终输出不得泄露内部数据库 ID、Prompt 或执行状态对象。

需要特别注意：ExecutionScope 只能保证本次多跳实现不会主动扩大现有访问范围；它不等于完整认证系统。当前 API 身份与服务端真实用户的绑定仍需在生产化阶段单独解决。

## 9. 实施阶段与本轮范围

### 阶段 1：契约与安全边界

- 增加 Route、Plan、Fact、State 和 Trace Schema；
- 实现严格 JSON 解析和 Plan 校验；
- 实现不可由 LLM 修改的 ExecutionScope；
- 增加 Feature Flag 和预算配置。

### 阶段 2：STRIDE-lite 串行执行器

- 实现 Ready Step 调度；
- 复用现有会议工具；
- 实现单 Query、单次条件改写和重复 Query 防护；
- 实现 Fact 与 Source 绑定；
- 实现 blocked、budget exhausted 和 insufficient evidence 等停止原因；
- 会议检索移入工作线程，流式接口在工具真实开始/结束时发送事件。

### 阶段 3：接入现有 Agent

- 增加 Dispatch 和保守 Router；
- 保持普通、单跳和 Web 请求走当前 Agent；
- 保持同步与流式接口兼容；
- 异常时安全回退当前 Agent。

### 阶段 4：轨迹与自动化测试

- 记录路由、Plan、步骤 Query、Fact、来源、失败、耗时和停止原因；
- 增加 Planner、Controller、Grounding、Scope 和 Prompt Injection 测试；
- 增加现有单跳链路回归测试。

本轮确认执行阶段 1～4，Feature Flag 保持默认关闭。

### 阶段 5：真实数据评测与启用决策

- 将评测标签与当前 v2 语料完成映射；
- 建立真实依赖式多跳 Pilot；
- 对比 Single-Query Hybrid、当前 ReAct 和 STRIDE-lite；
- 根据真实指标调整路由阈值、预算和是否启用。

阶段 5 的数据标注和完整实验在代码主链稳定后进行。

### 暂缓范围

以下内容不属于第一版：

- LangGraph；
- 并行调度和 Fork-Join；
- 运行时动态增加步骤；
- Cross-Agent 通信；
- STRIDE LoRA、SFT 或 DPO；
- vLLM、Contriever、FAISS GPU 依赖；
- Web/PPT/外部行动混入多跳 DAG；
- 将本轮 Fact 写入长期记忆；
- 前端 DAG 可视化。

## 10. 评测设计

### 10.1 数据集要求

现有 `multi_evidence_final_50.jsonl` 可以作为多证据检索素材，但“答案需要多个片段”不必然等于“后一跳依赖前一跳”。而且在当前 v2 语料上使用前，需要先验证并映射其 Gold ID。

建议先构建约 30 条 v2 Pilot，覆盖：

- 历史问题后续是否解决；
- 决策或方案演变；
- 负责人变更和交接；
- 延期原因及最终结果；
- 跨会议指代消解；
- 时间先后与最新状态；
- 无答案和证据不足；
- 相互冲突的会议记录。

每条样本建议标注：

```text
gold_route
required_evidence_slots
gold_source_ids
步骤依赖关系
答案关键点
时间截止点
是否应该拒答
```

### 10.2 对比基线

至少比较：

```text
Single-Query Hybrid Retrieval
当前 ReAct Agent
STRIDE-lite
```

Multi-Query 可以保留为历史实验对照，但不重新进入线上方案。

### 10.3 指标

检索与证据指标：

- Supporting Fact Recall；
- All-hop Evidence Success；
- 关键结论来源覆盖率；
- 冗余检索率和重复 Query 率。

回答指标：

- 答案关键点正确率或 F1；
- 时间状态准确率；
- 引用忠实度；
- 无答案/证据不足判断准确率。

Agent 指标：

- 多跳路由 Precision、Recall 和 F1；
- 合法 Plan 生成率；
- 步骤完成率；
- Rewrite 成功率；
- Planner/Controller 回退率。

系统指标：

- 平均和 P95 延迟；
- 平均检索次数；
- Token 使用量；
- 异常率；
- 跨用户越权测试结果；
- 内部 ID 泄露测试结果。

### 10.4 暂定验收门槛

以下是开始实验前的候选门槛，不是当前结果：

- 关键结论来源覆盖率达到 100%；
- 跨 Scope 泄露测试为 0；
- 无 Source Fact 进入最终回答的测试为 0；
- 单跳核心指标下降不超过 2 个百分点；
- All-hop Evidence Success 相对当前基线提升至少 10 个百分点；
- 多跳平均检索次数不超过 3 次。

Pilot 完成后应根据样本规模、置信区间和实际延迟重新确定门槛，不能为了满足预设数字选择性汇报。

## 11. 项目表达边界

在 README、简历或答辩中应表述为：

> 参考 STRIDE 的 Strategy–Control–Execution 思想，为会议场景设计了受约束的依赖感知多跳问答执行器；通过严格 JSON DAG、确定性调度、服务端 Scope、逐事实来源绑定和证据充分性校验，解决跨会议状态追踪和决策演变问题。

在真实评测完成前，不应声明：

- 已完整复现 STRIDE；
- 已达到或超过论文指标；
- 已显著提升准确率；
- 已完成生产级权限认证；
- 已实现通用多 Agent 平台。

只有得到可复现的对比结果后，才把具体提升、延迟和成本写入简历。

## 12. 决策摘要

1. 保留上游 `STRIDE/` 作为固定 Commit 的本地只读参考，继续忽略，不提交父仓库。
2. MeetAgent 不直接依赖上游运行时、Retriever、训练栈或 Prompt 解析逻辑。
3. 新功能采用 STRIDE-inspired 的轻量重写，只服务于复杂会议多跳问题。
4. 单跳仍使用当前 Agent；每个检索步骤仍遵守单 Query 原则。
5. 计划采用显式 JSON DAG 和确定性校验，第一版串行执行。
6. Fact 必须逐条绑定合法 Source，且内容经空白归一化后属于 `Source.quote` 子串，并保留会议时间；自动状态冲突检测仍待阶段 5 完成。
7. 会议知识、执行期 Fact 和长期记忆三者分离。
8. 功能通过 Feature Flag 默认关闭，先完成阶段 1～4，再用阶段 5 的真实指标决定是否启用。
