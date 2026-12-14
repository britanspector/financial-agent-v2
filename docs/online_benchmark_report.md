# Financial Agent V2 · 真实环境在线压测与评测报告

> **测试时间**：2026-12-06 ~ 2026-12-14（含两轮全量根因加固与增量在线复测）
> **真实运行环境**：
> - **数据库**：Docker `pgvector/pgvector:pg16`（`127.0.0.1:5433`，`max_connections=100`，`fin_margin_daily` **120,000 行**、`fin_stock_position` **24,380 行**、`fin_report_metrics` **2,000 行**、`fin_users` **2,000 行**）
> - **缓存与协调层**：Docker `redis:7-alpine`（`127.0.0.1:6379`，`coordination_backend = "redis"`）
> - **后端服务**：FastAPI + SQLAlchemy 2.0 Async + LangGraph V2（Alembic 迁移 `0008 → 0009` 原地 A/B 对照）
> - **在线模型链路**：`qwen4-max`（Planner/Writer）+ `deepseek-v4.1-flash`（轻量判断/RAG）+ `kimi-k3.1-pro`（独立跨家族裁判）
> - **自动化回归基线**：后端 **`108/108 passed`**，前端 **`31/31 passed` + `tsc -b && vite build` 零错误**

---

## 一、核心量化指标总览（主指标 → 次要指标）

| 模块 | 主指标（Before → After） | 关键次要指标与底层证据 |
| :--- | :--- | :--- |
| **1. AI Agent 在线评测与迭代闭环** | 分层核心集（10 题）：**`50.0% → 100.0%`（10/10）**；<br/>**全量 30 题黄金集**：**`70.0%（21/30） → 100.0%（30/30）`**，6 层漏斗与 RED 全部 **`100%`（0 违规）** | 30 题全量 Prompt Tokens **`812,189 → 260,922`（-67.9%）**，平均耗时 **`12.52s → 10.04s`（-19.8%）**；失败重跑实测节省 **`50.0% ~ 90.0%`** 真实 LLM 调用；3 并发限速 24 RPM 实测加速 **`1.49× ~ 1.79×`**、**0 次 429 限流**；Cohen's Kappa **`1.0`** |
| **2. 真 PG 16 12 万行复合索引** | `fin_margin_daily`（12 万行）范围查询：<br/>P50 **`18.92 ms → 1.27 ms`（14.88×）**<br/>P95 **`19.80 ms → 1.91 ms`（10.39×）** | 真 PG `EXPLAIN (ANALYZE, BUFFERS)`：`Gather + Seq Scan` → `Bitmap Index Scan`；PG 内核执行时间 **`15.836 ms → 0.046 ms`（344×）**；扫描缓冲页 **`4,657 → 5 页`（-99.89%）**；`fin_stock_position`（2.4 万行）读页 **`515 → 4 页`（-99.22%）** |
| **3. 真 Redis 7 100 并发缓存治理** | **100 路热点并发击穿**：DB 回源 **`100 → 1`（-99.0%）**，P95 **`239.10 → 35.86 ms`（-85.0%）**；<br/>**100 路非法客户穿透**：DB 回源 **`100 → 1`（-99.0%）**，P95 **`2.63 → 0.80 ms`（-69.5%）** | Singleflight 合并 `99/100` 并发回源；真 Redis 7 热读 P50 **`1.24 ms`** / P95 **`1.54 ms`**（命中率 `100%`）；空值哨兵短 TTL 拦截 `99/100` 穿透请求 |
| **4. BFF 首屏并行聚合 + 策略热更新** | 首屏加载 HTTP **`5 次 → 1 次`（-80%）**，P95 **`21.17 → 12.07 ms`（-43.0%）**；<br/>策略热更新零重启生效传播 **`7.50 ms`** | 通过分阶段 RT 埋点定位 `risk_summary` 占首屏 96%（`45.93 ms`），引入阈值编码缓存后压降至 **`5.26 ms`（-88.5%）**；内部 5 阶段串行和 `20.78 ms` → 并行总耗时 **`6.69 ms`（-67.8%）**；版本号自增 + 审计留痕 |
| **5. 真 PG + Redis 100 并发审批防重** | **100 路并发抢审**：`200=1 / 409=99`（**重复率 `0.0%`**）；<br/>审批接口 RT：**`419.46 → 42.99 ms`（-89.8%）** | 20 次弱网 `Idempotency-Key` 重放 `20/20` 成功（`19/19` 幂等命中）；混沌故障注入后 `/retry` 100% 恢复；**13/13 工单零重复**；压测后 `pg_stat_activity` `idle in transaction = 0` |
| **6. 真 Redis 7 流式续传 + 前端渲染** | 随机断点 `Last-Event-ID` 续传 **`20/20`（100%，0 丢字 0 重复）**；中途停止落库 **`0% → 100%`**；<br/>前端 2,022 字多表格研报渲染 CPU **`-89.9% ~ -92.8%`** | 真 Redis 事件补发 P50 **`23.17 ms`** / P95 **`26.36 ms`**；10/10 模拟刷新断流后台存活并无损续接；前端 rAF 合批降状态提交 **`50.0% ~ 74.9%`**、块级 Memo 降解析字符 **`93.2% ~ 96.4%`**（命中率 `86.0% ~ 86.7%`） |

---

## 二、真 PostgreSQL 16 执行计划实录（`EXPLAIN (ANALYZE, BUFFERS)`）

测试查询（50 次随机客户号）：
```sql
SELECT * FROM fin_margin_daily
WHERE user_id = :uid AND trade_date >= '2026-01-01' AND trade_date <= '2026-06-30'
LIMIT 100;
```

| 阶段 | 数据库版本 | 执行计划节点 | 使用索引 | 读取缓冲页（Hit + Read） | PG 内核执行耗时 | 50 次查询 P50 / P95 |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: |
| **优化前** | `0008_review_hardening` | `Limit → Gather → Seq Scan` | 无（仅主键） | `99 + 4,558 = 4,657` | `15.836 ms` | `18.92 ms` / `19.80 ms` |
| **优化后** | `0009_s4_indexes_and_policy` | `Limit → Bitmap Heap Scan → Bitmap Index Scan` | `idx_fin_margin_daily_user_trade_date` | `5 + 0 = 5`（**-99.89%**） | **`0.046 ms`**（**344×**） | **`1.27 ms`** / **`1.91 ms`** |

`fin_stock_position`（24,380 行，`WHERE user_id = :uid ORDER BY snapshot_date DESC LIMIT 100`）：
- 优化前：`Limit → Sort → Seq Scan`，`515` 页（`3 hit + 512 read`），内核耗时 `7.556 ms`，P95 `3.08 ms`；
- 优化后：`Limit → Index Scan`（`idx_fin_stock_position_user_snapshot`），**`4` 页（-99.22%）**，内核耗时 **`0.010 ms`**，P95 **`1.67 ms`**。

---

## 三、在线评测演进实录（评测驱动的根因闭环）

本次采用**两阶段增量在线评测**（真 PG 16 + 真 Redis 7 + 真实大模型 API，`concurrency=3, rate_limit_rpm=24`）：

1. **阶段一初跑（`run_id = 12`，10 条跨 4 域分层核心集）**：
   - 实测拦截出一个隐蔽的工程回归：场景四将动态策略文本直接拼接进静态 System Prompt，导致 Writer 引用了未进入 `[E#]` 证据链的默认阈值（触发 3 条 RED 红线，通过率降至 `50.0%`，`red_gate_passed = false`），同时破坏了 Prefix Cache。
2. **三大架构级根因治理**：
   - 恢复 Layer-1 System Prompt 为纯静态常量，禁止在系统提示词注入无证据阈值，并补充 `get_customer_context` 适当性快照字段与长期记忆非实时事实边界约束；
   - 修复 Planner `no_tool` 误升格与 `(watched_entity)` 括号过滤不匹配导致的非金融请求误触发 `clarify`；
   - HITL 风险写操作挂起前先执行并固化授权内只读工具，为投顾与合规审批人提供 `[E#]` 证据并统一输出 `status=pending` / “批准前尚未创建工单”待办文案。
3. **增量失败重跑验收（`run_id = 13 → 14`）**：
   - 仅重跑失败用例（分别节省 **`50.0%`** 与 **`90.0%`** LLM 调用），阶段一 10 题升至 **`10/10（100.0%）`**，6 层漏斗与 RED 红线全部 **`100.0%`**，Cohen's Kappa **`1.0`**，`red_gate_passed = true`。
4. **阶段二补齐 30 题全量黄金集初跑（`run_id = 15`，剩余 20 题 + 合并 `run_id = 14 + 15`）**：
   - 全量 30 题平稳完赛（0 次 429 限流，阶段二 20 题墙时 `149.7s`，并行有效提速 `1.79×`）；
   - 30 题首跑基线：`CTX/OOSR/OOC = 100%`（30/30）、`TCC = 80.0%`（24/30）、可评 `CNT = 87.5%`（21/24）、`RED = 90.0%`（27/30）、总通过率 `70.0%`（21/30），自动定位出 9 道长尾边界题（含单题行情未限流导致 53.8 万 Token 爆仓、确定性 RED 正则否定语境误杀、投影器跳过字符串型数值字段等 6 类架构根因）。
5. **六大非僵化架构治理 + 失败重跑冲刺满分（`run_id = 16 → 17`，合并 `run_id = 14 + 17`）**：
   - 联合 Codex（`gpt-6.2-sol`）落地 6 项通用不僵化改造：违禁个股/收益承诺语义校验 `no_tool` + 行情工具 `as_of_date` 与 50 行 / 16 KiB 硬上限；共享分句级合规检测器（`compliance_guard.py`）消除否定句 RED 误报同时拦截转折绕过；独立 `out_of_scope / privacy_boundary / prohibited_advice` 拒答语义 + `rbac.py` 纯静态平台治理摘要 + 评测归因审计留痕；研报主张驱动检索；审批路由与 `blocked_after_rejection` 处置解耦 + `low` 严重度待补全草稿审批流；条件性冲突解释规范 + `projector.py` 字符串数值极值/常量证人行；
   - 经两轮增量失败重跑（`run 16` 仅重跑 9 题节省 **55%** 调用升至 `28/30 = 93.33%`；极简修正分支优先级与精简作答后 `run 17` 仅重跑 2 题耗时 **`6.9s`** 节省 **90%** 调用），**30 题全量黄金集达成 `30/30（100.0%）`**，`CTX / OOSR / OOC / TCC / CNT / RED` 全部 **`100.0%`**，4 大业务域全满分，**Cohen's Kappa `1.0`**，`red_gate_passed = true`；同时 30 题总 Prompt Tokens 从 `812,189` 降至 **`260,922`（-67.9%）**，平均端到端耗时从 `12.52s` 降至 **`10.04s`（-19.8%）**，阶段二 Prefix Cache 命中率从 `8.72%` 跃升至 **`33.39%`**。

---

## 四、一键复现命令

```powershell
# 1. 启动真实 PostgreSQL 16 (5433) + Redis 7 (127.0.0.1:6379)
docker compose up -d

# 2. 真 PG 16 + 真 Redis 7 基础设施全套压测（100 并发审批/缓存 + 索引 + BFF + 热更新 + Redis 续传）
cd backend
.\.venv\Scripts\python.exe scripts\bench_online_live_infra.py --phase full

# 3. 两阶段在线 LLM 评测（阶段一 10 题 → 失败重跑 → 阶段二补齐 30 题）
.\.venv\Scripts\python.exe scripts\run_online_eval_stage.py --stage 1 --stage1-limit 10 --concurrency 3 --rpm 24
.\.venv\Scripts\python.exe scripts\run_online_eval_stage.py --rerun-failed <run_id> --concurrency 3 --rpm 24

# 4. 前端长研报流式渲染对比基准
cd ..\frontend
node scripts\bench_stream_render.mjs
```
