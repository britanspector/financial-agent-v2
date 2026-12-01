# Financial Agent V2 · 证券两融智能业务全栈工作台

面向证券公司**融资融券与适当性合规**复杂业务场景打造的 **AI 全栈智能体应用**（FastAPI + PostgreSQL/pgvector + LangGraph V2 + React 19 / TypeScript / Tailwind CSS v4）。

> **说明**：项目采用 2,000 户 synthetic 合成证券账本数据与 72 份 synthetic 券商合规/业务/研报知识库，不连接任何真实机构内部生产系统。

---

## 一、核心工程亮点

1. **全链路 LangGraph V2 状态机 + Specialist Sub-Agent（多智能体协作）**
   - 主状态图涵盖 `load_context → 单次结构化 Planner → Validator（Schema 自愈 + DB RBAC 权限校验 + Policy Gate）→ human_approval（interrupt/resume）→ 并行 DAG Executor → 前置 Evidence Gate（不足即 Replan 并复用结果）→ SSE 流式 Writer（[E#] 编号溯源）→ 确定性合规护栏 post_guard`。
   - 知识库检索封装为独立 **Agentic RAG 专家子图**：`混合检索（中文 jieba BM25 + Qwen Embedding + RRF 融合 + Qwen Rerank）→ 相关性评估 → 不足则自动 Query 改写重检（≤2 轮）`。
2. **统一策略门控与 HITL 人工审批闭环（支持服务重启断点续跑）**
   - 接入 PostgreSQL `Checkpointer`（含 Windows `ProactorEventLoop` 跨平台桥接），实现 **LangGraph `interrupt()` 挂起 → `approval_requests` 持久化 → 合规审批员批准/驳回 → `Command(resume=...)` 无缝续跑**。
   - 一套机制统一覆盖两类真实金融合规场景：**跨户数据提权审批**（投顾查询非名下客户）与 **高风险写操作审批**（创建 `risk_alert_tickets` 两融风险预警工单）。
3. **5 层 Context 预算分层 + 跨 Session 长期记忆 + 实测 Prompt Prefix Cache**
   - Prompt 严格遵循「静态在前、动态在后」5 层组织：`[固定 System + 静态工具 Schema] → [跨会话长期记忆] → [LRU 缓存增量稳定摘要] → [BM25 历史按需召回] → [最近 N 轮 + 当前问题]`，在 DashScope `qwen3.8-max-0902` 多轮实测中实现 **47%–84% 的真实 `cached_tokens` 命中率**。
   - 后台异步提炼跨会话长期记忆（含全局合规基线过滤与客户 ID 作用域绑定防串味），支持全角色在前端自助增删改停用。
4. **基于 RBAC 的三角色全栈工作台（B 端业务视图与研发观测隔离）**
   - **投顾业务视图（`advisor`）**：极简清爽界面、自然中文进度条、中文结构化业务证据卡片（点击 `[E1]` 直达原文/账本卡片）、内联审批卡片。
   - **合规审计视图（`compliance`）**：审批中心（红点待办、批准续跑预览）、全中文业务审计日志、风险预警工单台账、评测看板。
   - **开发者控制台（`admin`）**：支持「研发模式 / 业务视角」切换、检索模式切换（`auto / hybrid / bm25`）、**可视化执行状态图**、**全环节耗时瀑布图 + 逐次模型调用 Token/Prefix Cache 明细 + 5 层 Context 分布**、原始 JSON 证据对照。
5. **工业级 CNT + RED 六层漏斗评测体系**
   - `CTX → OOSR → OOC → TCC → CNT` 串行短路漏斗 + `RED`（金融合规红线）并联恒评，版本化 Markdown/YAML Rubric 存于 Git（`eval/rubrics/`）直接编译为 Judge Prompt。
   - 数据投影器执行跨轮信息隔离与时间戳锚点注入；确定性规则与反向引用验证 LLM-as-a-Judge（`temperature=0.1`）分层；支持 **Cohen's Kappa** Judge-Human 一致性实时校准与四层根因归因（数据/Trace 层、Prompt 层、Rubric 层、Agent 真实缺陷）。

---

## 二、总体架构图

```mermaid
flowchart TD
    subgraph FE["前端全栈工作台 (React 19 + TypeScript + Vite + Tailwind v4)"]
        UI_Adv["投顾业务视图: 流式对话 / 中文证据卡片 / 长期记忆"]
        UI_Comp["合规审计视图: 审批中心 / 中文业务审计日志 / 风险工单"]
        UI_Dev["开发者控制台: 执行状态图 / 预算与耗时分析 / CNT+RED 评测看板"]
    end

    subgraph BE["后端服务层 (FastAPI + SQLAlchemy 2.0 Async + Alembic)"]
        API["REST + SSE (POST+Bearer) / JWT 认证 / DB RBAC / 审计服务"]
    end

    subgraph LG["LangGraph V2 编排引擎"]
        Main["StateGraph: Context → Planner → Validator → HITL → Parallel Executor → Evidence Gate → Stream Writer → Post Guard"]
        RAG["Specialist Subgraph: Hybrid RAG → Grade → Rewrite"]
    end

    subgraph PG["PostgreSQL 16 + pgvector"]
        Biz["业务表 (2,000 户两融账本 / 会话 / 审批单 / 工单 / 审计 / 记忆 / 评测)"]
        CP["LangGraph Checkpoint 表 (中断恢复 & 重启续跑)"]
    end

    FE -->|"REST + SSE"| BE
    BE --> LG
    BE --> PG
    Main --> RAG
    LG --> CP
```

---

## 三、仓库目录结构

```text
financial-agent-v2/
├── backend/
│   ├── alembic/                # 5 个版本化数据库迁移 (0001 ~ 0005)
│   ├── app/
│   │   ├── agent/              # LangGraph 主图、RAG 子图、Context Manager、长期记忆、Checkpointer、LLM 封装
│   │   ├── api/                # auth, clients, knowledge, sessions, chat(SSE), approvals, audit, memories, evals
│   │   ├── core/               # 配置、JWT/Argon2 安全、RBAC 策略引擎
│   │   ├── db/                 # SQLAlchemy 异步模型、会话与 2,000 户导入种子脚本
│   │   ├── eval/               # Rubric 加载、跨轮隔离投影、确定性规则、Judge、Kappa 指标与 Runner
│   │   └── services/           # 客户账本查询、混合检索+重排知识库、Tushare 行情、审计服务
│   ├── tests/                  # 全离线自动化单测与 API 集成测试
│   └── pyproject.toml
├── frontend/                   # React 19 + TypeScript + Vite 6 + Tailwind v4 + Zustand + Vitest
├── eval/
│   ├── rubrics/                # 版本化 CNT+RED Markdown/YAML Rubric (4 份)
│   └── golden_set.jsonl        # 30 条涵盖 4 大业务域与边界红线的 Golden Eval Set
├── data/knowledge/             # 72 份券商监管/业务/研报文档与 96 切片向量索引
└── docker-compose.yml          # PostgreSQL 16 + pgvector (默认映射宿主机 5433 端口防冲突)
```

---

## 四、一键本地启动

### 1. 环境准备
- Python `>=3.11`（推荐 `3.13`）、Node.js `>=22`、Docker Desktop
- 复制环境变量模板并按需填入 `QWEN_API_KEY`（可选 `TUSHARE_TOKEN`）：
  ```powershell
  Copy-Item .env.example .env
  ```

### 2. 启动 PostgreSQL + pgvector（端口 `5433`）
```powershell
docker compose up -d
```

### 3. 初始化数据库、导入数据与启动后端（端口 `8000`）
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m alembic upgrade head
# 初始化演示账号（如已有 V1 SQLite 可附加 --from-sqlite <路径> 导入 2,000 户）
.\.venv\Scripts\python.exe -m app.db.seed
# 生成默认 30 条 Baseline vs V2 评测对比数据（可选）
.\.venv\Scripts\python.exe -m app.eval.runner --seed-comparison
# 启动 FastAPI
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### 4. 启动前端工作台（端口 `5173`）
```powershell
cd frontend
npm install
npm run dev
```

打开浏览器访问 **http://127.0.0.1:5173**（后端接口文档：**http://127.0.0.1:8000/docs**）。

### 演示角色账号
| 账号 | 密码 | 角色 | 权限与视图特点 |
| :--- | :--- | :--- | :--- |
| `advisor1` | `Advisor123!` | 投资顾问 | 极简业务视图；名下客户 `syn-user-0001`~`0020`；跨户查 `syn-user-0050` 或建风险工单触发 HITL 审批 |
| `compliance1` | `Compliance123!` | 合规审计员 | 审批中心（批准/驳回并断点续跑）、全中文业务审计日志、风险工单、评测看板 |
| `admin1` | `Admin123!` | 管理员 / 开发者 | 全局权限 + 「研发模式 / 业务视角」切换、执行状态图、预算耗时与 Prefix Cache 面板、评测看板 |

---

## 五、自动化测试
```powershell
# 后端全离线测试（无需外部 LLM/行情网络）
cd backend && .\.venv\Scripts\python.exe -m pytest -q

# 前端单元测试 + TypeScript 严格类型检查与生产构建
cd frontend && npm run test && npm run build
```
