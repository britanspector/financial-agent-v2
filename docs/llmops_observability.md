# Financial Agent V2 · 本地化类 Langfuse 可观测与 LLMOps 治理闭环

> **建设背景**：在金融证券场景中，大模型调用涉及客户账户数据与合规审查边界，直接将完整 Prompt 与响应外发至第三方 SaaS 观测平台存在数据出境与隐私合规风险。为此，系统基于现有 **PostgreSQL 16 + Redis 7 + FastAPI + React 19** 底座，内建了一套零外部依赖、支持敏感凭据脱敏与 RBAC 隔离的**本地化类 Langfuse 可观测与 LLMOps 迭代闭环**（Alembic 迁移 `0010 ~ 0012`）。

---

## 一、核心闭环架构

系统围绕“**线上观测 → 单步重放调试 → BadCase 沉淀入集 → Prompt 版本化热更新 → 评测与线上抽样巡检**”构建完整工程闭环：

```mermaid
flowchart LR
    RUN["线上对话 / 审批恢复 / 异步评测<br/>TraceCollector (ContextVar)"]
    DB[("PostgreSQL 16<br/>agent_traces / agent_observations<br/>trace_scores / prompt_templates<br/>eval_dataset_items")]
    UI["研发观测中心 (TracesPage)<br/>7 维指标 + 多维检索 + 嵌套瀑布图"]
    PG["生成 Playground<br/>单次 LLM 节点改参/换模型重放对比"]
    DS["数据库化评测数据集<br/>Trace 一键预填沉淀 + JSONL 导出"]
    PR["版本化 Prompt 注册中心<br/>SHA256 + Redis 代际号广播热更新"]
    RED["反馈与线上 RED 巡检<br/>用户赞踩 + 人工评分 + 异步合规抽样"]

    RUN -->|"自动脱敏 & 落库"| DB
    DB --> UI
    UI -->|"任意 Generation 节点"| PG
    UI -->|"BadCase 回流"| DS
    PR -->|"production 快照注入"| RUN
    PR -->|"按 planner:2 联动反查"| UI
    RED -->|"写入 TraceScore & RED 告警标签"| DB
    DS -->|"驱动离线/在线回归"| RUN
```

---

## 二、三阶段能力拆解

### Phase 1：全链路树形 Trace 采集与研发观测中心（`0010_local_observability_traces`）

1. **零侵入异步上下文传播（`backend/app/services/observability.py`）**：
   - 基于 Python `ContextVar` 实现进程内跨异步调用栈的 `TraceCollector` 激活与父子 `Observation` 自动继承（覆盖 `chat`、`chat_stream`、`approval_resume`、`eval` 四类流量入口）。
   - 精细区分三类观测节点：`span`（LangGraph 图节点、工具调用、RAG 检索改写子图）、`generation`（逐次底层 LLM 请求、请求模型与实际命中模型、Fallback 重试序号、Prompt/Completion/Cached Token 与耗时）、`event`（关键状态事件）。
2. **安全脱敏、容量防爆与动态采集开关**：
   - **先脱敏后截断**：内置正则对 `Authorization`、`Cookie`、`Bearer/Basic`、`api_key`、`sk-*`、`password/secret` 等凭据先掩码为 `[redacted]` 再执行长度裁剪（单字段 `16 KB`、单负载 `96 KB` 上限），避免截断边界泄露半截密钥。
   - **策略热开关**：接入 `PolicyService` 在线控制 `trace_capture_payloads`（关闭后仅记录指标与耗时，不落库 Prompt 与输出原文）及 `trace_retention_days`（支持一键按保留期清理过期 Trace 与 Observation 并记录审计日志）。
3. **研发观测中心（`frontend/src/pages/TracesPage.tsx`）**：
   - 顶部汇总 7 项核心运行指标（总 Trace 数、报错率、Fallback 命中率、P50/P95 耗时、总 Token 与 Prefix Cache 命中率、用户赞踩统计、线上 RED 巡检通过/告警数）。
   - 支持按来源、状态、模型、时间窗、报错、Fallback、`RED 告警`、用户反馈、`prompt_version`（如 `planner:2`）及全文关键词筛选；右侧提供树形缩进**执行瀑布图**与逐条 Prompt/JSON 载荷检查器，并支持与聊天会话、评测运行双向跳转。

### Phase 2：Generation Playground 单步重放与 Trace-to-Dataset 数据飞轮（`0011_eval_dataset_items`）

1. **单节点 Generation Playground（`POST /api/traces/playground/run` & `TracePlaygroundModal.tsx`）**：
   - 在任意 `generation` 观测节点上一键拉起 Playground，自动还原当时的 `system / user / assistant` 消息序列、模型、Temperature 与 `text / json_object` 响应格式。
   - 支持在线增删改消息、切换候选模型或开关 Fallback 并执行实时对比，自动计算新结果相对于原始基线在**耗时、Prompt/Completion/Cached Token** 上的带符号差值（Delta），每次重放均写入 `AuditLog`。
2. **可编辑评测数据集与 BadCase 回流（`backend/app/eval/dataset_service.py` & `EvalDatasetManager.tsx`）**：
   - 将原本静态的 `eval/golden_set.jsonl` 升级为数据库持久化的 `eval_dataset_items` 表（支持首次自动幂等同步内置 30 题黄金集、在线新建/编辑/启停/删除用例，以及一键导出标准 `JSONL`）。
   - **Trace 一键转评测用例（`GET /api/evals/dataset/draft-from-trace/{trace_id}`）**：从聊天侧边栏 `Inspector` 或 `TracesPage` 点击「加入评测集」，后端自动从该 Trace 的 `planner / load_context` 输入与 `tool:*` 子 Span 中反推原始提问、触发角色、时间锚点、实际工具链、期望路由与所属业务域，经研发补充 `gold_key_points` 后即刻纳入回归评测集。

### Phase 3：版本化 Prompt 注册中心、多源 Trace 评分与线上 RED 抽样巡检（`0012_prompts_and_trace_scores`）

1. **版本化 Prompt 注册中心与多进程热更新（`backend/app/services/prompt_service.py` & `PromptsPage.tsx`）**：
   - 统一纳管五大核心系统提示词家族：`planner`、`writer`、`request_scope`、`advice_intent`、`rag_grade`。每个版本计算 `SHA256` 指纹，支持 `draft`、`staging`、`production`、`archived` 四态流转。
   - **并发一致性保障**：新版本创建与 `production` 晋升使用 PostgreSQL 事务级咨询锁 `pg_advisory_xact_lock` 串行化同家族版本号分配并自动归档旧线上版本；缓存层采用与 `PolicyService` 一致的 **Redis 单调递增代际号 `prompt:generation` + `prompt:invalidate` Pub/Sub 广播**，防止慢读旧快照回填污染缓存。
   - **单轮执行一致性与版本溯源**：`FinancialAgentGraph` 在单次运行入口通过 `production_snapshot` 锁定本次执行全链路使用的 Prompt 快照（防止同一轮对话中途跨版本漂移），并将实际命中的 `{prompt_name: version}` 写入 `agent_traces.prompt_versions_json` 与 `eval_runs.prompt_versions_json`，支持在「Prompt 管理」页查看行级 Diff、回滚历史版本及一键反查该版本产生的全部线上 Trace。
2. **三源统一评分模型（`trace_scores` 表）**：
   - **终端用户反馈（`source="user"`）**：对话界面每条助手回复支持点赞/点踩与文字备注（`POST /api/chat/messages/{message_id}/feedback`），按消息与用户幂等更新并双向同步至 `ChatMessage.metadata_json` 与 `trace_scores`。
   - **研发人工评分（`source="admin"`）**：管理员可在 Trace 详情页针对整条 Trace 或单个 Observation 录入定量分值、标签与复核评语。
   - **线上异步 RED 合规抽样巡检（`source="online_eval"`，`backend/app/services/online_eval_service.py`）**：
     - 由热更新策略 `online_red_eval_enabled` 与 `online_red_eval_sample_rate`（`0.0 ~ 1.0`）动态控制抽样率，也可在 Trace 详情页点击「立即 RED 巡检」手动触发。
     - 异步独立会话执行**确定性分句合规检查（`run_deterministic_checks`）+ 跨家族裁判模型（`kimi-k3.1-pro`）金融红线审查**（零阻塞主对话响应）；一旦检出收益承诺、违规荐股、跨户隐私泄露或凭空编造，自动记录 `RED_FAIL` 评分并在 `FOR UPDATE` 行锁保护下为该 Trace 打上 `online_red_alert` 告警标签，供研发一键筛选并沉淀进回归评测集。

---

## 三、核心接口与自动化测试覆盖

| 模块 | 代表接口 | 权限要求 |
| :--- | :--- | :--- |
| **Trace 观测与清理** | `GET /api/traces/summary`、`GET /api/traces`、`GET /api/traces/{trace_id}`、`POST /api/traces/cleanup` | `view:observability`（`admin`） |
| **Playground 与评分** | `GET /api/traces/playground/models`、`POST /api/traces/playground/run`、`POST /api/traces/{trace_id}/scores`、`POST /api/traces/{trace_id}/online-red-check` | `view:observability`（`admin`） |
| **用户对话反馈** | `POST /api/chat/messages/{message_id}/feedback` | 当前会话归属用户或 `admin` |
| **评测数据集治理** | `GET /api/evals/dataset`、`GET /api/evals/dataset/draft-from-trace/{trace_id}`、`POST/PATCH/DELETE /api/evals/dataset/items`、`POST /api/evals/dataset/sync-golden`、`GET /api/evals/dataset/export` | `manage:eval` / `view:observability` |
| **Prompt 版本中心** | `GET /api/prompts`、`GET /api/prompts/{name}/versions`、`POST /api/prompts/{name}/versions`、`POST /api/prompts/{name}/versions/{version}/promote` | `view:observability`（`admin`） |

**全离线自动化回归覆盖**：
- 后端新增 [test_phase1_observability.py](file:///E:/my_repo/financial-agent-v2/backend/tests/test_phase1_observability.py)、[test_phase2_playground_dataset.py](file:///E:/my_repo/financial-agent-v2/backend/tests/test_phase2_playground_dataset.py)、[test_phase3_prompts_scores.py](file:///E:/my_repo/financial-agent-v2/backend/tests/test_phase3_prompts_scores.py)，全量后端测试扩展至 **`136` 项**；
- 前端新增 [traceTree.test.ts](file:///E:/my_repo/financial-agent-v2/frontend/src/lib/traceTree.test.ts)、[playgroundHelpers.test.ts](file:///E:/my_repo/financial-agent-v2/frontend/src/lib/playgroundHelpers.test.ts)、[governanceHelpers.test.ts](file:///E:/my_repo/financial-agent-v2/frontend/src/lib/governanceHelpers.test.ts) 及 Store 状态测试，全量前端测试扩展至 **`50` 项（11 个测试文件）**。
