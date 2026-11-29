# Financial Agent V2

面向证券两融业务场景的 **AI 全栈智能工作台**（FastAPI + PostgreSQL/pgvector + LangGraph V2 + React/TypeScript/Tailwind）。

## 核心特性（规划与进展）
- **M0（当前）**：全栈 Monorepo 底座、PostgreSQL + Alembic 迁移、JWT + DB RBAC 权限管理、2,000 户两融合成数据入库、72 份券商知识库与 Tushare 行情封装。
- **M1**：LangGraph V2 全链路状态图（单次结构化 Planner + Validator 三路分流 + 并行执行 + Agentic RAG 子图 + 前置 Evidence Gate + SSE 流式输出 & `[E1]` 编号引用 + `AsyncPostgresSaver`）。
- **M2**：React + TypeScript + Tailwind + shadcn/ui 全栈工作台（登录/角色切换、多会话持久化、步骤时间轴、可点击引用抽屉）。
- **M3**：统一 HITL 策略审批引擎（两融风险预警工单审批 + 跨户数据提权审批）与中断/重启恢复。
- **M4**：Context 预算分层（实测 Prefix Reuse）与 `AsyncPostgresStore` 跨 Session 长期记忆管理。
- **M5**：工业级 CNT + RED 六层漏斗评测体系、Judge-Human 一致性校准、四层归因与前端 Eval 看板。

## 快速启动
```powershell
# 1. 启动 PostgreSQL (+ pgvector)
docker compose up -d

# 2. 启动后端（详见 backend/）
cd backend
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```
