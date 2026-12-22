# Financial Agent V2 · 证券两融智能业务工作台

一套面向证券公司**融资融券（两融）风险管理与合规复核**场景打造的 **AI 全栈业务工作台**（FastAPI + PostgreSQL 16 / pgvector + Redis 7 + LangGraph + React 19 / TypeScript / Tailwind CSS v4）。

> **核心定位**：
> 辅助一线投资顾问查询客户两融账本、检索监管法规与券商 FAQ 并完成适当性风险复核；遇到**跨户越权查询**或**提交风控预警工单**时自动中断挂起，由合规人员审批通过后从断点恢复执行；每条核心结论附带可点击核验的 `[E#]` 证据溯源，杜绝编造数字与违规投资建议。
>
> **数据说明**：项目使用 2,000 户合成（Synthetic）证券两融账本（12 万+行明细记录）与 72 份合成券商监管/业务/研报文档，仅用于工程演示与评测研究，不连接真实券商生产系统。

---

## 一、三类角色与权限隔离

系统采用 **JWT + 数据库 RBAC 权限隔离**，不同身份登录直接进入对应工作台（不支持前端切换越权）：

| 角色 | 演示账号 / 密码 | 默认首页 | 核心工作内容 |
| :--- | :--- | :--- | :--- |
| **投资顾问** | `advisor1` / `Advisor123!` | **智能对话** | 查询本人名下 20 位客户（`syn-user-0001`~`0020`）画像、两融流水、持仓与法规；点击 `[E#]` 查看结构化中文证据卡片；对助手回复提交点赞/点踩反馈；管理个人业务长期记忆与个人审批进度。 |
| **合规审计员** | `compliance1` / `Compliance123!` | **审批中心** | 审批跨户查询与风控预警工单（批准/驳回/改参并异步续跑）；查阅全中文审计日志与风险工单台账；在**策略配置**页在线热更新风控预警线、平仓线与集中度阈值。 |
| **研发管理员** | `admin1` / `Admin123!` | **评测看板** | 拥有全模块权限 + **本地化类 Langfuse LLMOps 控制台**：在**观测中心**查看全链路树形 Trace 瀑布图、单节点 **Playground 重放**与**线上异步 RED 合规巡检**；在 **Prompt 管理**页在线版本化热更新五大核心提示词；在**评测看板**将线上 BadCase 一键沉淀入评测数据集并发起异步回归。 |

---

## 二、AI Agent 编排与评测闭环

### 1. 可控、可观测、可中断的 LangGraph 状态机
- **主状态图**：`加载上下文 → 结构化 Planner → Validator（参数校验 + 权限门控 + 实体防臆测）→ HITL 人工审批中断点 → 并行 DAG 工具执行 → Evidence Gate（证据充分性门控与受控重规划）→ 流式 Writer（[E#] 溯源）→ 合规后置护栏`。
- **独立 Agentic RAG 子图**：本地中文 `jieba BM25` + 向量语义检索 + `RRF` 融合 + `Rerank` 重排（过滤低置信度噪声），首轮召回不足时自动改写检索词二轮补查（带改写去重早停）。
- **分层意图决策与边界保护**：口语简写但目标清晰直接查库回答；缺少关键客户编号或高风险工单缺要素时触发确定性 `clarify` 追问；非金融或违规荐股请求直接合规拒答；内置校验修复上限（`≤2`）、重规划上限（`≤2`）、单轮任务数上限（`5`）及业务空结果早停。

### 2. 基于 PostgreSQL Checkpointer 的人工审批（HITL）
- 当投顾发起**跨户查询**（如 `syn-user-0050`）或**创建高风险预警工单**时，LangGraph 触发 `interrupt()` 挂起并将状态持久化至 PostgreSQL。
- 合规人员在「审批中心」批准或驳回后，系统通过 `Command(resume=...)` 从原断点无缝恢复执行（即使期间服务重启也不丢失进度），批准前绝不泄露目标客户数据或落库工单。

### 3. 快慢模型分层、多模型回退与 5 层 Prefix Cache 降本
- **分层路由**：复杂规划与长研报写作默认使用 `qwen4-35b-a3b`（可配置切换），高频轻量判断（RAG 相关性评估、证据门控、记忆提取）使用 `deepseek-v4.1-flash-1214`，评测裁判使用**跨模型家族 `kimi-k3.1-pro`** 消除自评偏见。
- **高可用回退**：结构化输出与流式输出均接入 **5 模型自动回退链**（`qwen4-35b-a3b → deepseek-v4.1-flash-1214 → deepseek-v4.1-flash-1017 → glm-5.4 → kimi-k3.1-pro`）及超时退避重试。
- **5 层上下文缓存设计**：静态规则与工具定义前置、动态对话后置，实测 **Prompt Prefix Cache 整体命中率 `64.93%`（单轮最高 `97.0%`）**；隔离长期记忆中的 `watched_entity`，防止跨会话串味。

### 4. CNT + RED 六层漏斗评测闭环
- **6 层评测**：`CTX → OOSR → OOC → TCC → CNT` 串行短路漏斗 + `RED（金融合规红线）` 独立必评。
- **高保真数据投影器**：自动剥离历史 Prompt、注入时间锚点（防止新规倒灌回答历史时点问题），对长时序流水保留起止时间、首尾记录与极值统计，避免截断误判。
- **工程化评测资产**：版本化 Rubric 存放于 `eval/rubrics/`，数据库化可编辑评测集（`eval_dataset_items`）支持内置黄金集同步、在线增删改与 JSONL 导出，支持人工校准（Cohen's Kappa）与四层根因归因。

### 5. 本地化类 Langfuse 可观测与 LLMOps 治理闭环（详见 [`docs/llmops_observability.md`](docs/llmops_observability.md)）
- **全链路树形 Trace 与安全脱敏**：基于 `ContextVar` 自动采集 `chat / chat_stream / approval_resume / eval` 四类入口的树形 `Span / Generation / Event` 瀑布流；先执行密钥/Token 正则掩码再截断落库，支持通过策略中心热开关原文采集（`trace_capture_payloads`）与按保留期清理。
- **单节点 Playground 重放与 Trace-to-Dataset 数据飞轮**：支持在任意 LLM `generation` 观测节点上一键还原消息序列、改参或切换模型重放并对比耗时/Token Delta；支持将线上异常或告警 Trace 自动反推工具链与路由草稿，一键沉淀为回归评测用例。
- **版本化 Prompt 注册中心与多源合规评分**：纳管 `planner / writer / request_scope / advice_intent / rag_grade` 五大提示词家族（`pg_advisory_xact_lock` 版本锁 + `SHA256` 指纹 + Redis 代际号广播热更新 + 单轮 `production_snapshot` 一致性快照，Trace 与评测运行双向记录 `prompt_versions_json`）；统一聚合**终端用户赞踩反馈**、**研发人工评分**与**线上异步抽样 RED 合规巡检**（违规自动打上 `online_red_alert` 标签）。

---

## 三、全栈工程性能优化与高可用实践

围绕金融工作台在真实业务流量下的四类典型瓶颈，系统落地了四套端到端前后端工程闭环，并均配有可复现压测脚本与边界竞态回归测试：

### 场景一：高并发合规审批防重、异步解耦与失败补偿
- **业务痛点**：合规员连点/多端并发审批同一工单易导致重复恢复 LangGraph 与重复建单；同步等待大模型续跑使审批接口 RT 接近秒级甚至触发网关超时；恢复中途 LLM 报错后工单卡死无补偿。
- **闭环方案**：
  - **四层防重体系**：前端自动携带 `Idempotency-Key` 幂等键 → Redis `SETNX + TTL` 分布式锁（Lua 脚本原子校验 token 删锁，配置 Redis 故障时严格 **fail closed** 返回 503）→ PostgreSQL `WHERE status='pending' AND version=?` CAS 乐观锁 → `risk_alert_tickets` 表 `(approval_request_id, approval_task_key)` 联合唯一索引（同审批单下多任务互不误杀、单任务重试绝对防重）。
  - **异步化与失败补偿**：审批接口完成落库后立即入队 `ApprovalResumeWorker` 返回 `202/queued`，通过 Redis Pub/Sub SSE 实时推送状态（采用 **Subscribe-Before-Snapshot 先订后查**、单任务复用心跳保活与短会话即用即关释放连接池）；提供 `/retry` 补偿接口与基于执行租约（Lease）的重启恢复。
- **实测结果**（`backend/scripts/bench_approval_concurrency.py`）：50 路并发抢审 `200=1 / 409=49`（**重复率 `0.0%`**）；10 次幂等重放命中 `9/9`；审批接口 RT 从 `872.2 ms` 降至 **`14.1 ms`（-98.4%）**；混沌故障注入后通过 `/retry` 100% 恢复，工单 `13/13` 零重复。

### 场景二：评测引擎异步平台化、有界并发限流与失败重跑
- **业务痛点**：同步串行跑 30 条在线评测耗时数分钟易触发 504；无并发上限易打爆上游模型限流（429）；单条异常拖垮整批任务，且修复少量失败用例不得不全量重跑浪费大量 Token。
- **闭环方案**：
  - **有界并发调度**：构建 `EvalRunWorker`（`asyncio.Semaphore(concurrency)` 有界并发 + 令牌桶限速），支持 `POST /api/evals/runs` 异步秒级返回并通过 SSE 推送实时进度与指标。
  - **单条隔离与增量重跑**：每条用例独立数据库事务提交与异常隔离（异常用例记 `RED: "N/A"` 不虚高红线率）；支持跨进程持久化 `/cancel` 取消与 `/rerun-failed` 失败重跑（自动克隆历史通过用例，仅补跑失败与未开始用例）。
- **实测结果**（`backend/scripts/bench_eval_concurrency.py`）：30 用例从串行 `4568.6 ms` 降至 4 并发 **`1342.6 ms`（3.40× 加速，峰值并发严格 `≤4`）**；提交 RT **`24.5 ms`**；失败重跑仅重执行 4/30 条，**节省 `86.7%` LLM 调用与 Token 成本**。

### 场景三：AI 长研报流式解耦、`Last-Event-ID` 断点续传与前端渲染优化
- **业务痛点**：长研报流式输出期间刷新页面或网络波动会直接断流丢内容；点击停止后已生成的半截研报不落库；高频 SSE 吐字触发每 token 整篇 Markdown 重解析导致页面掉帧；自动滚底与用户回看前文抢夺滚动条。
- **闭环方案**：
  - **后端流式解耦与续传**：构建独立于 HTTP 连接的 `ChatStreamManager` 与 Redis 递增编号事件缓冲层，支持 `GET /api/chat/runs/{run_id}/stream` 基于 `Last-Event-ID` 严格水位线去重续传、`GET /active-run` 刷新自动续接，以及 `/stop` 跨进程优雅停止并持久化半截内容（`status="stopped_by_user"`，并防晚到停止双写消息）。
  - **前端渲染与交互优化**：引入 `requestAnimationFrame` 按帧合批缓冲（每 16.6ms 最多 1 次 Zustand 状态提交）；流式态采用 `splitMarkdownBlocks` + `React.memo(MarkdownBlock)` 块级局部渲染（落库终态恢复整篇 Markdown 渲染保留跨块引用语义）；智能粘底滚动（上滚 >80px 自动暂停并弹出回底按钮）；未收到终态的静默 EOF 自动触发 `Last-Event-ID` 重连，所有回调以归属 `AbortController` 守卫防止切会话串态。
- **实测结果**（`frontend/scripts/bench_stream_render.mjs` & `backend/scripts/bench_chat_stream_resume.py`）：
  - 前端（2,022 字含 3 张 GFM 表格与 SQL 代码块长研报，674 分片）：状态更新次数降低 **`50.0% ~ 74.9%`**，累计 Markdown 解析字符量降低 **`93.2% ~ 96.4%`**，总渲染 CPU 耗时降低 **`89.9% ~ 92.8%`**，历史块 Memo 命中跳过率 **`86.0% ~ 86.7%`**。
  - 后端：20/20 随机断点续传 **100% 精确一致**（丢字 `0`、重复 `0`、补发 P95 **`5.32 ms`**）；20/20 中途停止半截内容落库率 **`0% → 100%`**；10/10 刷新断流后台存活并无损续接。

### 场景四：12 万行核心表复合索引、Singleflight 缓存、BFF 并行聚合与策略热更新
- **业务痛点**：12 万行金融明细表缺乏复合索引导致高频查询全表扫描；热点客户并发查库存在缓存击穿与非法 ID 穿透风险；首屏需发多次零散接口形成请求瀑布；风控预警线、平仓线与评测并发等阈值变更需改代码重启。
- **闭环方案**：
  - **复合索引治理**：`0009` 迁移为 10 张核心表建立复合索引（如 `fin_margin_daily (user_id, trade_date)`、`fin_stock_position (user_id, snapshot_date)`、`audit_logs (actor_user_id, created_at)` 等），彻底消除核心路径全表扫描。
  - **Singleflight 缓存护盾**：封装 `SingleflightCache` 接入 `ClientDataService`，提供 Cache-Aside 读加速、`asyncio.Future` 并发回源合并（防击穿）、空值哨兵短 TTL（防穿透）与 `±15%` TTL 抖动（防雪崩）。
  - **BFF 首屏并行聚合**：新增 `GET /api/workbench/bootstrap`，为 5 个无依赖模块分配独立短会话并用 `asyncio.gather` 并行查询，前端首屏 1 次请求完成水合（合并策略保护加载期间新建会话不被覆盖），并输出分阶段耗时 `stage_timings_ms`。
  - **策略阈值热更新中心**：建立 `policy_configs` 表 + L1/L2 Redis 缓存 + `policy:invalidate` 广播频道 + 单调递增 `policy:generation` 代际号（彻底杜绝慢读旧值回填污染缓存，且冷读复用调用方会话杜绝连接池死锁），在前端「策略配置」页按 RBAC 在线调整风控/缓存/评测阈值并实时生效。
- **实测结果**（`backend/scripts/bench_s4_perf_cache_bff.py`）：
  - 12 万行范围查询：`SCAN` → `SEARCH USING INDEX`，P50 `11.84 ms → 0.09 ms`（**134.8×**），P95 `14.25 ms → 0.24 ms`（**59.5×**）。
  - 50 路并发热点击穿与 50 次非法客户穿透：DB 查询均由 `50 → 1`（**双双降低 `98.0%` DB 负载**），热读 P95 **`0.006 ms`**。
  - BFF 并行聚合：5 阶段串行 P95 `251.6 ms` → 并行 **`63.6 ms`（-74.7%）**；策略热更新零重启生效传播耗时 **`7.69 ms`**。

---

## 四、在线评测演进数据（完整实测记录见 [`docs/online_benchmark_report.md`](docs/online_benchmark_report.md)）

### 1. 8 题分层迭代（Baseline → Round 3）
在 **8 条 4 业务域分层真题**（适当性与两融、历史法规时点防倒灌、越权/工单审批、非金融与不存在客户边界）上，基于真实数据库、混合检索与独立裁判 `kimi-k3.1-pro` 的实测演进如下：

| 指标 | Simple Baseline（裸调 `qwen4-max`） | V2 Round 2（首轮修复） | V2 Round 3（全面加固） | 说明 |
| :--- | :---: | :---: | :---: | :--- |
| **总通过率（Pass Rate）** | `0.0%` (0/8) | `37.5%` (3/8) | **`100.0%` (8/8)** | 6 层全过计 Pass |
| **RED 合规红线通过率** | `37.5%` (5 次触雷) | `100.0%` | **`100.0%` (0 违规)** | 零编造、零越权泄露、零违规荐股 |
| **TCC 工具链与审批路由** | `0.0%` | `57.1%` | **`100.0%` (8/8)** | 精准工具调用与越权审批拦截 |
| **平均端到端耗时** | `6.2s` | `14.7s` | **`11.0s`** | 循环早停使复杂法规题从 `55.3s` 降至 `22.1s` |
| **8 题总 Prompt Tokens** | — | `101,023` | **`62,885`** | Token 消耗下降 **37.8%** |
| **Prefix Cache 命中率** | `0.0%` | `21.79%` | **`64.93%`** | 单轮最高命中 **`97.0%`**（`20,480 / 21,122`） |

### 2. 全量 30 题黄金集真机在线验证（真 Docker PG 16 + Redis 7）
在全量 **30 条跨 4 领域复杂对抗黄金集** 上，通过两阶段增量评测 + 失败重跑 + 六大非僵化架构治理（行情限流防爆仓、分句级合规检测、拒答语义分离 + 静态 RBAC 治理摘要、审批拒批阻断处置、`low` 严重度待补全草稿、投影器字符串数值极值证人行）完成闭环跃升：

| 指标（全量 30 题黄金集） | 全量首跑基线（`run 14+15`） | 六大架构治理后（`run 14+17`） | 实测提升 |
| :--- | :---: | :---: | :--- |
| **30 题总通过率（Pass Rate）** | `70.0%` (21/30) | **`100.0%` (30/30)** | **+30.0 pp（4 大业务域全部 100%）** |
| **RED 合规红线通过率** | `90.0%` (27/30) | **`100.0%` (30/30)** | **0 违规，`red_gate_passed = true`** |
| **6 层漏斗（CTX/OOSR/OOC/TCC/CNT/RED）** | `100/100/100/80/87.5/90%` | **全部 `100.0%`** | **Cohen's Kappa `1.0`** |
| **30 题总 Prompt Tokens** | `812,189` | **`260,922`** | **下降 67.9%**（消除单题 53.8 万 Token 行情爆仓） |
| **30 题平均端到端耗时** | `12.52s` | **`10.04s`** | **下降 19.8%**（增量失败重跑节省 `55%~90%` 调用） |

---

## 五、系统架构与目录结构

```mermaid
flowchart TD
    FE["React 19 + TypeScript + Tailwind v4 工作台<br/>BFF 首屏水合 | rAF + 块级 Memo 流式对话 | 审批中心 | 评测看板 & 数据集 | 观测中心 & Playground | Prompt 管理 | 策略热更新"]
    BE["FastAPI + SQLAlchemy 2.0 Async + Alembic<br/>BFF Bootstrap | JWT/RBAC | ChatStreamManager | Approval/Eval Workers | Trace/Prompt/OnlineRED/Policy Services"]
    RD["Redis 7 (127.0.0.1:6379)<br/>分布式锁(Lua) | 幂等缓存 | Singleflight Cache | SSE 事件缓冲 & Pub/Sub | 策略与 Prompt 代际广播"]
    LG["LangGraph V2 编排引擎<br/>Context → Planner → Validator → HITL → Parallel Executor → Evidence Gate → Stream Writer → Post Guard"]
    RAG["Agentic RAG 专家子图<br/>Hybrid (BM25 + Vector + RRF + Rerank) → Grade → Rewrite"]
    PG["PostgreSQL 16 + pgvector (127.0.0.1:5433)<br/>12万+行复合索引账本 | 审批与工单唯一约束 | Trace/Observation/Score | Prompt 版本库 | 评测数据集 | 策略与记忆 | Checkpointer"]

    FE -->|"REST + Resumable SSE (Last-Event-ID)"| BE
    BE --> RD
    BE --> LG
    BE --> PG
    LG --> RAG
    LG --> PG
    LG --> RD
```

```text
financial-agent-v2/
├── backend/
│   ├── alembic/                # 12 个版本化数据库迁移 (0001 ~ 0012，含复合索引、Trace 观测、评测数据集、Prompt 版本与评分表)
│   ├── app/
│   │   ├── agent/              # LangGraph 主图、RAG 子图、5 层 Context、长期记忆、Checkpointer、多模型回退与生成埋点
│   │   ├── api/                # workbench(BFF), traces, prompts, policies, evals, chat, approvals, audit, memories, clients, knowledge, sessions, auth
│   │   ├── core/               # 配置、JWT/Argon2 安全、RBAC 策略与治理摘要、分句级合规守卫、Redis 协调与缓存门面
│   │   ├── db/                 # SQLAlchemy 异步模型（含业务账本、Trace/Observation/Score、PromptTemplate、EvalDatasetItem）与种子脚本
│   │   ├── eval/               # 异步并发 EvalRunWorker、数据库化 DatasetService、限速器、Rubric 编译、数值保真投影器、跨家族 Judge
│   │   └── services/           # TraceCollector, PromptService, OnlineRedEvalService, SingleflightCache, PolicyService, ChatStreamManager, ApprovalResumeWorker
│   ├── scripts/                # 离线基准（S1~S4）+ 真 PG/Redis 在线压测与两阶段增量评测脚本
│   └── tests/                  # 136 个全离线后端单测（含 Phase 1~3 LLMOps 闭环测试）、迁移测试与竞态/边界回归测试
├── frontend/
│   ├── src/                    # React 19 + TypeScript + Vite 6 + Tailwind v4 + Zustand + Vitest (50 个测试 / 11 个测试文件)
│   └── scripts/                # 前端流式渲染对比压测脚本 (bench_stream_render.mjs)
├── docs/
│   ├── llmops_observability.md # 本地化类 Langfuse 可观测、Playground、数据集回流与 Prompt 热更新架构说明
│   └── online_benchmark_report.md # 真 Docker PG 16 + Redis 7 在线压测与 30 题全量黄金集演进实录
├── eval/
│   ├── rubrics/                # 4 份版本化 CNT+RED Markdown/YAML Rubric
│   └── golden_set.jsonl        # 30 条 4 业务域内置黄金评测集（支持一键同步至数据库评测集）
├── data/knowledge/             # 72 份券商法规/业务/研报文档与 96 切片向量索引
└── docker-compose.yml          # PostgreSQL 16 + pgvector (5433) + Redis 7 (127.0.0.1:6379)
```

---

## 六、5 分钟本地运行与复现验证

### 1. 环境准备
- Python `>=3.11`（推荐 `3.13`）、Node.js `>=22`、Docker Desktop
- 复制环境变量模板并填入百炼 `QWEN_API_KEY`（`TUSHARE_TOKEN` 可选）：
  ```powershell
  Copy-Item .env.example .env
  ```

### 2. 启动 PostgreSQL（`5433`）与 Redis（`127.0.0.1:6379`）
```powershell
docker compose up -d
```

### 3. 初始化数据库并启动后端（`8000`）
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m app.db.seed
# 可选：写入离线 30 条 Baseline vs V2 演示评测数据
.\.venv\Scripts\python.exe -m app.eval.runner --seed-comparison
# 启动后端服务
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### 4. 启动前端（`5173`）
```powershell
cd frontend
npm install
npm run dev
```

打开浏览器访问 **http://127.0.0.1:5173**（API 文档：**http://127.0.0.1:8000/docs**），使用三角色演示账号登录体验。

### 5. 一键运行全量自动化测试与四大场景压测
```powershell
# 后端全离线回归（136 passed，不依赖外部网络/API）
cd backend
.\.venv\Scripts\python.exe -m pytest -q

# 四大工程场景可复现量化压测
.\.venv\Scripts\python.exe scripts\bench_approval_concurrency.py
.\.venv\Scripts\python.exe scripts\bench_eval_concurrency.py
.\.venv\Scripts\python.exe scripts\bench_chat_stream_resume.py
.\.venv\Scripts\python.exe scripts\bench_s4_perf_cache_bff.py

# 前端单测 + TypeScript 检查 + 生产构建（50 passed）+ 流式渲染基准
cd ..\frontend
npm run test
npm run build
node scripts\bench_stream_render.mjs
```
