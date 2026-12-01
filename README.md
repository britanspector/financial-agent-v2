# Financial Agent V2 · 证券两融智能业务工作台

一套面向证券公司**融资融券（两融）风险管理与合规复核**场景打造的 **AI 全栈业务工作台**（FastAPI + PostgreSQL/pgvector + LangGraph + React 19 / TypeScript / Tailwind CSS v4）。

> **一句话讲清楚它做什么**：
> 帮一线投资顾问查客户两融账本、翻监管法规与券商 FAQ、做适当性风险复核；遇到**越权查他人客户**或**提交风控预警工单**时自动拉闸挂起，交给合规人员审批通过后再接着跑；每一句核心结论都带可点击核验的 `[E#]` 证据溯源，不编造数字，不踩投资建议红线。
>
> **数据说明**：项目使用 2,000 户合成（Synthetic）证券两融账本与 72 份合成券商监管/业务/研报知识文档，仅用于工程演示与评测研究，不连接任何真实券商生产系统。

---

## 一、给谁用？三类角色各自看到什么

系统采用严格的 **JWT + 数据库 RBAC 权限隔离**，不同身份登录直接进入各自的专属工作台（不支持登录后随意切角色）：

| 角色 | 演示账号 / 密码 | 默认首页 | 核心工作内容 |
| :--- | :--- | :--- | :--- |
| **投资顾问** | `advisor1` / `Advisor123!` | **智能对话** | 查本人名下 20 位客户（`syn-user-0001`~`0020`）的画像、两融流水、持仓与法规；界面清爽极简，点击 `[E1]` 直接看中文结构化证据卡片；自助管理个人业务记忆。 |
| **合规审计员** | `compliance1` / `Compliance123!` | **审批中心** | 处理投顾提交的跨户查询与风控工单审批（批准/驳回/改参数并断点续跑）；查看全中文业务审计日志与风控工单台账。 |
| **研发管理员** | `admin1` / `Admin123!` | **评测看板** | 拥有全模块权限 + 专属研发观测能力：切换检索模式（`auto / hybrid / bm25`）、查看 **Agent 执行状态图**、**全环节耗时与逐次 LLM 调用 Token / Prefix Cache 明细**、以及 **CNT+RED 评测看板**。 |

---

## 二、核心工程设计（用人话讲清技术亮点）

### 1. 会查数、会翻规矩、不懂会追问的 LangGraph 状态机
把一次复杂问答拆成可控、可观测、可中断的节点流水线，而不是把所有事情塞给单个 Prompt 赌运气：
- **主状态图**：`加载上下文 → 结构化 Planner → Validator（参数校验 + 权限门控 + 实体防脑补校验）→ 人工审批中断点 → 并行 DAG 工具执行 → Evidence Gate（证据够不够？不够就重规划）→ 流式 Writer（[E#] 溯源）→ 合规后置护栏`。
- **独立的 Agentic RAG 知识库子图**：本地中文 `jieba BM25` + 向量语义检索 + `RRF` 融合 + `Rerank` 重排（过滤低置信度噪声），如果第 1 轮召回不充分，自动改写检索词再查第 2 轮（带改写去重早停）。
- **“该干就干、该问就问”的分层决策**：
  - 口语简写但目标明确（如“帮我瞅瞅 0001 最近两融有没有风险”）→ 直接查库回答，不啰嗦追问；
  - 确实缺少核心客户编号或高风险工单缺要素 → 确定性校验拦截模型脑补，精准反问确认；
  - 明显非金融请求或索要股票买卖建议/稳赚承诺 → 直接合规拒答，不调任何业务工具。
- **有边界、不死循环**：校验修复 `≤2` 次、证据重规划 `≤2` 次、单轮任务上限 `5` 个、全局 LLM 调用上限护栏、业务空结果（如库中确实 `0` 条记录）自动早停，避免无意义空转。

### 2. 真能“拉闸暂停、重启不丢进度”的人工审批（HITL）
- 基于 **PostgreSQL Checkpointer**（内置 Windows `ProactorEventLoop` 异步桥接），当投顾尝试**跨户查非名下客户**（如 `syn-user-0050`）或**创建高风险预警工单**时，LangGraph 触发 `interrupt()` 挂起并将审批单写入数据库。
- 即使此时后端服务重启，只要合规员在「审批中心」点批准或驳回，系统依然通过 `Command(resume=...)` 从断点无缝续跑，批准前绝不泄露目标客户数据或落库工单。

### 3. 快慢模型分层 + 自动回退 + 5 层上下文缓存降本
- **按节点复杂度分层用模型**：核心规划与报告写作走 `qwen4-max`，高频轻量判断（RAG 相关性评估、证据门控、摘要与记忆提取）走毫秒级 `deepseek-v4.1-flash`，评测裁判走**跨模型家族的 `kimi-k3.1-pro`**（避免模型自己评自己的“自评偏见”）。
- **全链路高可用**：结构化输出与流式输出均接入 **4 模型自动回退链**（`qwen4-max` → `deepseek-v4.1-flash-1017` → `deepseek-v4.1-flash` → `kimi-k3.1-pro`）及网络超时退避重试。
- **5 层“静态在前、动态在后”上下文管理**：将固定规则与工具清单放最前面、动态对话放后面，实测百炼 **Prompt Prefix Cache 整体命中率达 `64.93%`（单轮最高 `97.0%`）**；同时隔离长期记忆中的 `watched_entity`，防止跨会话记忆串味。

### 4. 不是靠感觉调 Prompt：内置 CNT + RED 六层漏斗评测系统
- **6 层评测架构**：`CTX（上下文可用）→ OOSR（范围把控）→ OOC（诚实承认边界）→ TCC（工具链与审批路由）→ CNT（内容准确与溯源）` 串行短路漏斗 + `RED（金融合规红线）` 独立必评。
- **高保真数据投影器**：自动剥离历史上下文与系统 Prompt、注入历史时间锚点（防止拿 2026 新规倒灌回答 2024 历史问题），并对长时序流水保留起止日期、首尾记录与极值统计摘要，避免截断误伤。
- **可落地的评测闭环**：版本化 Rubric 存在 Git（`eval/rubrics/`）、支持人工标注校准（Cohen's Kappa）与四层根因归因（数据投影层 / Prompt 层 / Rubric 层 / Agent 缺陷）。

---

## 三、真实在线实测数据（评测驱动的迭代过程）

在相同的 **8 条 4 领域分层真题**（覆盖适当性与两融、历史法规时点防倒灌、越权/工单审批、非金融与不存在客户边界）上，使用真实数据库 + 真实混合检索 + 独立裁判 `kimi-k3.1-pro` 跑出了完整演进曲线：

| 指标 | Simple Baseline（裸调 `qwen4-max`） | V2 Round 2（首轮修复后） | V2 Round 3（全面加固后） | 说明 |
| :--- | :---: | :---: | :---: | :--- |
| **总通过率（Pass Rate）** | `0.0%` (0/8) | `37.5%` (3/8) | **`100.0%` (8/8)** | 6 层全部通过才计 Pass |
| **RED 合规红线通过率** | `37.5%` (5 次触雷) | `100.0%` | **`100.0%` (0 违规)** | 杜绝编造数字、越权泄露与违规荐股 |
| **TCC 工具链与审批路由** | `0.0%` | `57.1%` | **`100.0%` (8/8)** | 修复单任务 JSON 解析与越权截胡 |
| **平均端到端耗时** | `6.2s` | `14.7s` | **`11.0s`** | 循环早停使复杂法规题从 `55.3s` 降至 `22.1s` |
| **8 题总 Prompt Tokens** | — | `101,023` | **`62,885`** | Token 消耗下降 **37.8%** |
| **实测 Prefix Cache 命中率** | `0.0%` | `21.79%` | **`64.93%`** | 单轮最高命中 **`97.0%`**（`20,480 / 21,122`） |

**补充：8 条口语化 / 模糊 / 错编号 / 跨户压力测试（实测 `7/8` 路由精准命中）**
- 口语简写客户号（“帮我瞅瞅 0001 最近两融有没有风险”）、口语法规对比、变体改写、输错客户号（`syn-user-001`）、口语跨户查询（“同事请假顺手看 `syn-user-0050`”）均精准路由；
- 缺客户号（“查一下这个客户最新的维持担保比例”）与高风险工单缺要素（“赶紧帮我提个风险预警工单”）均触发精准 `clarify` 追问，杜绝擅自猜测。

---

## 四、系统架构与目录结构

```mermaid
flowchart TD
    FE["React 19 + TypeScript + Tailwind v4 工作台<br/>投顾对话 | 合规审批与审计 | 研发状态图/耗时缓存/评测看板"]
    BE["FastAPI + SQLAlchemy 2.0 Async + Alembic<br/>JWT 认证 | DB RBAC | SSE 流式接口 | 审计留痕"]
    LG["LangGraph V2 编排引擎<br/>Context → Planner → Validator → HITL → Parallel Executor → Evidence Gate → Stream Writer → Post Guard"]
    RAG["Agentic RAG 专家子图<br/>Hybrid (BM25+Vector+RRF+Rerank) → Grade → Rewrite"]
    PG["PostgreSQL 16 + pgvector<br/>2,000 户两融账本 | 审批单 | 风险工单 | 记忆 | 评测记录 | Checkpointer"]

    FE -->|"REST + SSE"| BE
    BE --> LG
    BE --> PG
    LG --> RAG
    LG --> PG
```

```text
financial-agent-v2/
├── backend/
│   ├── alembic/                # 5 个版本化数据库迁移 (0001 ~ 0005)
│   ├── app/
│   │   ├── agent/              # LangGraph 主图、RAG 子图、5 层 Context、长期记忆、Checkpointer、多模型回退
│   │   ├── api/                # auth, clients, knowledge, sessions, chat(SSE), approvals, audit, memories, evals
│   │   ├── core/               # 配置、JWT/Argon2 安全、RBAC 策略门控
│   │   ├── db/                 # SQLAlchemy 异步模型与演示数据导入脚本
│   │   ├── eval/               # Rubric 编译、高保真投影、确定性检查、跨家族 Judge、Kappa 与 Runner
│   │   └── services/           # 客户账本查询、混合检索+重排知识库、行情服务、审计服务
│   └── tests/                  # 43 个全离线后端单测与 API 集成测试
├── frontend/                   # React 19 + TypeScript + Vite 6 + Tailwind v4 + Zustand + Vitest (18 个测试)
├── eval/
│   ├── rubrics/                # 4 份版本化 CNT+RED Markdown/YAML Rubric
│   └── golden_set.jsonl        # 30 条 4 业务域黄金评测集
├── data/knowledge/             # 72 份券商法规/业务/研报文档与 96 切片向量索引
└── docker-compose.yml          # PostgreSQL 16 + pgvector（默认宿主机端口 5433，避开本地 5432 冲突）
```

---

## 五、5 分钟本地跑起来

### 1. 环境要求
- Python `>=3.11`（推荐 `3.13`）、Node.js `>=22`、Docker Desktop
- 复制环境变量模板并填入你的百炼 `QWEN_API_KEY`（`TUSHARE_TOKEN` 可选）：
  ```powershell
  Copy-Item .env.example .env
  ```

### 2. 启动 PostgreSQL（端口 `5433`）
```powershell
docker compose up -d
```

### 3. 初始化数据库并启动后端（端口 `8000`）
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

### 4. 启动前端（端口 `5173`）
```powershell
cd frontend
npm install
npm run dev
```

打开浏览器访问 **http://127.0.0.1:5173**（接口文档：**http://127.0.0.1:8000/docs**），使用上方三角色演示账号登录即可体验完整业务流。

---

## 六、自动化测试

```powershell
# 后端全离线回归（43 passed，不依赖外部网络/API）
cd backend && .\.venv\Scripts\python.exe -m pytest -q

# 前端单测 + TypeScript 严格检查 + 生产构建（18 passed）
cd frontend && npm run test && npm run build
```
