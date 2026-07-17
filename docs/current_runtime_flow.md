# MeetAgent 当前运行流程

本文档概述当前 MeetAgent 的主流程，重点说明记忆系统在问答链路中的位置和职责。

## 1. 数据准备

会议 JSON 先通过 `app.ingest.import_meetings` 导入 SQLite。

导入时会做三件事：

- 写入 `meetings`。
- 用 `CHUNK_TOKENIZER_MODEL` 指定的 tokenizer 将会议转写切成句界优先的 token-aware `chunks`；当前它与本地 BGE embedding 模型一致。当前目标 384 tokens、源 transcript offset 窗口正文上限 448 tokens、重叠 64 tokens，并保存最终文本加特殊 token 后的真实 token 数、字符偏移和分块版本；边界重新编码可能使审计值达到 451，但有效模型上限始终是 512。
- 将分词后的 `search_text` 写入 `fts_chunks`，供 SQLite FTS/BM25 检索使用。

导入后可以离线执行结构化抽取，把会议摘要、待办、决策、风险和实体写入结构化表：

- `meeting_summaries`
- `action_items`
- `decisions`
- `risks`
- `entities`

如果启用向量检索，再把 `chunks.text` 编码后写入 `data/chroma/`，metadata 同步保存 `chunking_version`。首次为空库构建可以使用 `scripts/build_index.py`；修改分块策略或 embedding 模型时必须使用 `scripts/rebuild_retrieval_stores.py` 在新目录 staging，避免旧 Chroma ID 残留。该脚本在切换前备份并核验会议知识、长期记忆、Agent operational state、SQLite/FTS 和 Chroma。

正式重建必须先停后端、完成后重启。API 进程持有 runtime service lock，重建脚本持有 maintenance lock 并检查所有 service locks；两者不能并行，从机制上避免 SQLite/Chroma 在线切换后的旧句柄 split-brain。

## 2. 在线问答主链路

用户调用 `/agent/qa` 或 `/agent/qa/stream` 后，流程如下：

1. 读取或创建 `session_id`。
2. 加载压缩后的会话历史：`session_summary + 最近若干条原始消息`。
3. 根据当前问题和 `user_id` 召回长期记忆，构造成一条 meta message。
4. 调用 `run_agent_auto` / `run_agent_stream_auto` 进入 Dispatch。
5. `MULTIHOP_ENABLED=false` 时直接走现有 ReAct；开启时由 Router 在 `react` 与 `meeting_multihop` 之间保守选择。
6. 普通、单跳、Web 和动作类请求继续走 ReAct；真正需要“后一检索依赖前一检索事实”的会议问题才进入 STRIDE-lite。
7. Agent 基于工具结果生成答案，verifier 校验；失败时尝试重写后再校验。
8. 保存本轮消息、工具日志、来源、校验结果和 `execution_trace`。
9. 后台异步执行 memory stop hooks。

STRIDE-lite 当前路径为：

```text
Router
→ 严格 JSON DAG Planner（非法时最多修复一次）
→ 串行 Controller（2～4 steps、2～3 retrievals、最多 1 次条件改写）
→ 每跳单 Query + 服务端 ExecutionScope
→ Source.quote 子串 Fact / Source 绑定
→ 证据充分性与引用集合闭包检查
→ Answer 或确定性证据不足模板
```

Feature Flag 默认关闭。缺少 `user_id` 时会议工具会 fail-closed，不再执行无范围查询；但当前 `user_id` 仍来自客户端请求，尚未绑定真实认证主体，因此不能视为生产级权限体系。

同步和流式 API 新增 `execution_mode` 与 `execution_trace`。流式多跳路径会在工具真实开始/结束时发送 `tool_start/tool_done`，长步骤每 15 秒可发送 `progress`；最终 Answer 仍使用当前非流式 LLM 调用，生成完成后再按 `token/done` 契约发送。

当前主要工具分工：

- `search_meetings`：单 query 原文检索。
- `query_meeting_records`：统一查询结构化会议记录、会议详情、主题历史、时间范围记录、周报素材等。
- `web_search`：外部联网信息。

STRIDE-lite 只允许前两个会议只读工具，不会把 Web、PPT、消息发送或其他副作用动作放进同一多跳 DAG。

## 3. 检索链路

会议原文检索有三类能力：

- BM25/FTS：基于 `fts_chunks`，适合关键词、人名、术语明确的问题。
- Dense：基于 Chroma 向量索引，适合语义相近但词面不同的问题。
- Hybrid RRF：BM25 和 Dense 各取候选，再用 RRF 融合排序。

当前项目更依赖 BM25 和 Hybrid。Dense 的效果受 chunk 粒度、embedding 模型和会议口语长文本影响较大。

线上原文检索统一使用单 query。Agent 默认保留用户原问题中的人名、项目名、时间和关键概念；只有首轮证据明确缺少关键方向时，才允许再用一个更聚焦的 query 补充一次。项目不再向线上 Agent 暴露多 query 融合工具。STRIDE-lite 的后一跳 Query 会加入已通过原文校验的前序 Fact，这是依赖感知检索，不是生成多组同义 Query 后融合。

当前本机与默认配置均为 `ENABLE_LLM_SPARSE_QUERY=false`，Hybrid 的 BM25 路径不调用 LLM Query Rewrite；是否开启必须先做独立实验。

## 4. 记忆系统总览

MeetAgent 的记忆不是第二个会议知识库。会议事实、决策、风险、待办仍放在会议库和结构化表里。

当前记忆分三层：

- Session Memory：单个会话内的压缩摘要。
- User Profile：跨会话的稳定用户偏好。
- Reflection Memory：Agent 从失败、纠错或成功模式中沉淀的可复用策略。

长期记忆表只主动使用两类：

- `preference`：用户画像，`subject=user_profile`。
- `reflection`：Agent 反思经验，`subject` 表示经验类别。

对应 SQLite 表：

- `chat_sessions`
- `chat_messages`
- `session_summaries`
- `memories`
- `memory_fts`

## 5. Session Memory

Session Memory 解决的是长会话上下文膨胀，不是永久记忆。

每轮回答保存后，后台 hook 调用 `maybe_update_summary(session_id)`：

- 如果 `SESSION_SUMMARY_ENABLED=false`，跳过。
- 如果消息数未达到 `SESSION_SUMMARY_TRIGGER_MESSAGES`，跳过。
- 如果当前消息数没有超过已有摘要对应的消息数，跳过。
- 否则调用 LLM 把完整会话压缩成摘要，写入 `session_summaries`。

下一轮同一 session 问答时，`get_or_create_compacted()` 会构造：

```text
<session_memory>
当前会话摘要
</session_memory>

最近 N 条原始消息
```

其中最近消息数量由 `SESSION_SUMMARY_RECENT_MESSAGES` 控制，摘要长度由 `SESSION_SUMMARY_MAX_CHARS` 控制。

删除 session 时，会同步删除该 session 的消息和摘要。

## 6. User Profile

User Profile 用来保存用户长期稳定偏好，例如回答风格、解释深度、交互约定、长期关注方向。

它不是会议事实，也不会把会议内容批量复制进长期记忆。

每轮回答后，后台 hook 调用 `extract_and_store_memories()`：

1. 先看 `MEMORY_EXTRACTION_ENABLED`。
2. 再用规则判断本轮是否值得抽取，只在出现“记住、以后、偏好、约定、remember、preference”等触发词时继续。
3. 调 LLM 生成候选用户画像。
4. 过滤低于 `MEMORY_EXTRACTION_MIN_CONFIDENCE` 的候选。
5. 只写入 `scope=user, memory_type=preference, subject=user_profile`。

写入前会查已有 user profile，并让 LLM 判断：

- `ADD`：新增。
- `UPDATE`：更新旧 profile。
- `REPLACE`：旧 profile 标记为 `deprecated`，再新增。
- `IGNORE`：忽略。

因此当前设计倾向于维护一条紧凑用户画像，而不是无限追加偏好碎片。

## 7. Reflection Memory

Reflection Memory 保存的是 Agent 行为经验，不保存一次性事实。

它主要来自两类 hook。

第一类是系统反思：`store_reflections()`。

触发条件包括：

- verifier 未通过。
- 工具调用失败。
- 同一轮连续多次单 query 搜索。
- 用户问题明显需要会议证据但没有 sources。
- 工具轮次超限。

触发后，LLM 根据问题、答案、工具日志、sources、verification 生成可复用经验，例如：

- 工具选择策略。
- 检索 query 组织方式。
- 首轮证据不足时如何组织一次更聚焦的补充 query。
- 回答结构和引用方式。

第二类是用户反馈反思：`store_feedback_reflections()`。

它检测当前用户消息是否包含负反馈或正反馈标记：

- 负反馈：不对、错了、不是、来源不对、重新等。
- 正反馈：这样可以、就按这个、对的等。

如果命中，会读取上一轮问答和当前反馈，让 LLM 总结可复用经验。

Reflection 写入前会用 `find_similar_memories()` 查相似经验：

- 如果相似，更新旧 memory 的 trust 和 evidence。
- 如果不相似，新增一条 `memory_type=reflection`。

## 8. 记忆召回与注入

每轮 Agent 开始前，`build_memory_message(question, user_id)` 负责召回长期记忆。

如果 `MEMORY_RETRIEVAL_ENABLED=false`，不注入任何长期记忆。

启用后：

1. 召回一条 user profile。
2. 召回若干 reflection。
3. 通过 trust 和简单 token overlap 做 gate。
4. 格式化成 meta message，插入当前用户问题之前。

注入格式包括：

```text
<user_profile>
稳定用户画像
</user_profile>

<agent_reflection_memory>
历史失败或成功后总结出的工具选择和回答策略
</agent_reflection_memory>
```

Agent 系统提示明确要求：

- 这些记忆不是当前用户输入。
- 如果和当前用户指令冲突，以当前用户指令为准。
- reflection 只能用于改进工具选择、检索和回答方式，不要在最终答案里直接暴露。

当前长期记忆 meta message 只传给 ReAct 路径。STRIDE-lite 的 Router/Planner 使用 session history，Controller 只接受会议 Source 作为事实证据，不把 User Profile 或 Reflection 当成会议事实；多跳回答结束后仍复用现有异步 memory stop hooks。

## 9. 训练闭环

每轮 Agent 回答后，还会记录评测/训练样本到 `agent_eval_samples`。

保存内容包括：

- 用户问题。
- 工具调用日志。
- sources。
- draft answer。
- final answer。
- verifier 结果。
- 路由、Plan、步骤状态、Query、Fact、失败原因和耗时组成的 `execution_trace`。

这些样本后续由 `training_loop/` 工具人工审核、导出 JSONL，再用于工具调用、答案生成、偏好或 verifier 相关训练。

## 10. 当前流程特点

当前架构的核心取舍是：

- 会议事实走会议库和结构化表，不进长期记忆。
- 会话连续性靠 Session Memory。
- 用户长期偏好靠 User Profile。
- Agent 行为改进靠 Reflection Memory。
- 会议问答可信度靠工具检索、sources 和 verifier。

这样可以避免长期记忆膨胀成混乱知识库，同时保留跨 session 的协作偏好和 Agent 自我改进能力。
