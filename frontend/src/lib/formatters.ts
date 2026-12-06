import type { AuditLogItem, Evidence, JsonValue, UserRole } from "@/types/api";

export type DecisionVariant = "success" | "warning" | "danger" | "default";
export interface BusinessEvidenceRow { label: string; value: string }
export interface BusinessEvidenceSummary {
  title: string;
  sourceLabel: string;
  rows: BusinessEvidenceRow[];
  excerpt?: string;
  metadata?: string[];
}

const toolNames: Record<string, string> = {
  get_customer_context: "客户画像与适当性",
  get_margin_account: "两融账户与历史",
  get_portfolio_positions: "组合持仓明细",
  get_portfolio_analytics: "收益与风险归因",
  search_regulatory_knowledge: "监管规则知识库",
  search_business_knowledge: "业务流程知识库",
  search_research_reports: "机构研究报告库",
  get_market_snapshot: "A股最新行情",
  get_market_history: "A股历史行情",
  create_risk_alert_ticket: "两融风险预警工单",
};

export function formatRole(role: UserRole | string | null | undefined): string {
  return ({ advisor: "投资顾问", compliance: "合规审计员", admin: "系统管理员 / 开发者" } as Record<string, string>)[role ?? ""] ?? "业务人员";
}

export function formatToolName(toolName: string | null | undefined): string {
  return toolNames[toolName ?? ""] ?? "业务工具";
}

export function formatApprovalType(type: string): string {
  if (type === "privilege_escalation") return "跨户数据提权申请";
  if (type === "risk_action") return "高风险业务工单审批";
  return "业务审批申请";
}

export function formatApprovalSummary(type: string, summary: string, clientId?: string | null, requester?: string | null): string {
  const client = clientId ? `客户 ${clientId}` : "相关客户";
  const prefix = requester ? `${requester} 申请` : "申请";
  if (type === "privilege_escalation") return `${prefix}跨户查看${client}的客户画像、两融或持仓数据，需合规复核后继续。`;
  if (type === "risk_action") return `${prefix}为${client}创建高风险业务预警工单，需合规复核后落单。`;
  return summary.trim() || `${prefix}处理${client}的受控业务。`;
}

const reasonLabels: Record<string, string> = {
  privilege_escalation: "跨户查看客户数据提权",
  risk_action: "创建高风险业务工单需合规复核",
  audit_access: "当前角色无权查看审计记录",
  role_denied: "当前角色无此业务权限",
  client_scope_denied: "客户不在顾问名下范围内",
};

function stringDetail(value: JsonValue | undefined): string | undefined {
  return typeof value === "string" && value.trim() ? value : undefined;
}

function toolFromLog(log: AuditLogItem): string | undefined {
  const detailTool = stringDetail(log.details.tool_name);
  if (detailTool) return detailTool;
  return Object.keys(toolNames).find((name) => log.resource.includes(name));
}

function clientFromLog(log: AuditLogItem): string | undefined {
  const detailClient = stringDetail(log.details.client_id);
  if (detailClient) return detailClient;
  return log.resource.match(/syn-user-\d+/)?.[0];
}

export function formatAuditLog(log: AuditLogItem) {
  const tool = toolFromLog(log);
  const client = clientFromLog(log);
  const decision = stringDetail(log.details.decision)?.toUpperCase() ?? log.policy_decision?.toUpperCase() ?? "";
  const reason = stringDetail(log.details.reason) ?? stringDetail(log.details.policy_reason) ?? stringDetail(log.details.approval_type);
  const actionLabels: Record<string, string> = {
    approval_requested: "提交合规审批申请",
    approval_decided: decision === "APPROVED" ? "批准审批并派发异步续跑" : "驳回业务审批申请",
    approval_resume_completed: "后台断点续跑完成并写回结果",
    approval_resume_failed: "后台断点续跑异常（待补偿重试）",
    approval_retry_requested: "发起审批续跑失败补偿重试",
    agent_tool_validate: tool ? `智能体调用${formatToolName(tool).replace("与历史", "查询").replace("与适当性", "查询")}` : "智能体业务权限核查",
    agent_tool_execute: tool ? `执行${formatToolName(tool)}` : "执行智能体业务任务",
    login: "登录业务工作台",
  };
  let decisionLabel = "已记录";
  let decisionVariant: DecisionVariant = "default";
  if (decision === "REQUIRE_APPROVAL") { decisionLabel = "需审批拦截"; decisionVariant = "warning"; }
  else if (decision === "ALLOW") { decisionLabel = "已放行"; decisionVariant = "success"; }
  else if (decision === "APPROVED") { decisionLabel = "已批准"; decisionVariant = "success"; }
  else if (decision === "REJECTED") { decisionLabel = "已驳回"; decisionVariant = "danger"; }
  else if (decision === "DENY") { decisionLabel = "已拒绝"; decisionVariant = "danger"; }
  else if (decision === "FAILED") { decisionLabel = "续跑失败"; decisionVariant = "danger"; }
  else if (decision === "RETRY") { decisionLabel = "补偿重试"; decisionVariant = "warning"; }

  return {
    actorLabel: log.actor_username ? `${formatRole(log.actor_role).replace(" / 开发者", "")} ${log.actor_username}` : "系统自动任务",
    actionLabel: actionLabels[log.action] ?? (tool ? `处理${formatToolName(tool)}业务` : "记录业务操作"),
    targetLabel: client ? `客户 ${client}` : log.resource.startsWith("approval_request:") ? `审批单 #${log.resource.split(":")[1]}` : "业务资源",
    decisionLabel,
    decisionVariant,
    reasonLabel: reasonLabels[reason ?? ""] ?? (reason ? "业务权限或合规策略校验" : "系统按业务规则完成处理"),
  };
}

function record(value: JsonValue | undefined): Record<string, JsonValue> {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

function display(value: JsonValue | undefined, kind?: "percent" | "money" | "flag"): string {
  if (value === undefined || value === null || value === "") return "—";
  if (kind === "flag") return value === true || value === 1 || value === "1" ? "是" : "否";
  const number = typeof value === "number" ? value : Number(value);
  if (kind === "percent" && Number.isFinite(number)) return `${(number * (Math.abs(number) <= 3 ? 100 : 1)).toFixed(2)}%`;
  if (kind === "money" && Number.isFinite(number)) return `¥${number.toLocaleString("zh-CN", { maximumFractionDigits: 2 })}`;
  const localized: Record<string, string> = {
    low: "低", medium: "中等", high: "高", critical: "严重", open: "待处置",
    margin_warning: "两融维保预警", suitability_mismatch: "适当性错配", concentration_risk: "集中度风险",
    active: "正常", approved: "已批准", rejected: "已驳回", pending: "待审批",
  };
  return localized[String(value)] ?? String(value);
}

function row(data: Record<string, JsonValue>, label: string, keys: string[], kind?: "percent" | "money" | "flag"): BusinessEvidenceRow | null {
  const key = keys.find((candidate) => data[candidate] !== undefined && data[candidate] !== null);
  if (key === "pct_chg") {
    const number = Number(data[key]);
    return { label, value: Number.isFinite(number) ? `${number.toFixed(2)}%` : display(data[key]) };
  }
  return key ? { label, value: display(data[key], kind) } : null;
}

function rowsFor(tool: string, data: Record<string, JsonValue>): BusinessEvidenceRow[] {
  const records = Array.isArray(data.records) ? data.records.map(record) : [];
  const tushareData = record(data.data);
  const fields = Array.isArray(tushareData.fields) ? tushareData.fields.map(String) : [];
  const firstMarketItem = Array.isArray(tushareData.items) && Array.isArray(tushareData.items[0]) ? tushareData.items[0] as JsonValue[] : [];
  const marketRecord = Object.fromEntries(fields.map((field, index) => [field, firstMarketItem[index] ?? null])) as Record<string, JsonValue>;
  const latest = records[0] ?? (fields.length ? marketRecord : data);
  const definitions: Array<[string, string[], ("percent" | "money" | "flag")?]> = tool === "get_customer_context" ? [
    ["客户编号", ["client_id", "user_id"]], ["客户代称", ["name_alias"]], ["风险等级", ["risk_level"]],
    ["客户层级", ["customer_tier"]], ["投资经验", ["investment_experience_years"]], ["最高适配产品风险", ["max_allowed_product_risk_level"]],
    ["画像快照日期", ["snapshot_date"]], ["风险承受能力评分", ["risk_tolerance_score"]],
    ["投资期限", ["investment_horizon"]], ["流动性需求评分", ["liquidity_need_score"]],
    ["两融权限", ["margin_enabled"], "flag"],
  ] : tool === "get_margin_account" ? [
    ["客户编号", ["client_id", "user_id"]], ["数据日期", ["trade_date", "snapshot_date"]], ["维持担保比例", ["maintenance_margin_ratio"], "percent"],
    ["预警线", ["warning_line"], "percent"], ["平仓线", ["liquidation_line"], "percent"], ["授信使用率", ["credit_utilization"], "percent"],
    ["融资余额", ["financing_balance"], "money"], ["追保标记", ["margin_call_flag"], "flag"],
  ] : tool === "get_portfolio_positions" ? [
    ["客户编号", ["client_id", "user_id"]], ["持仓日期", ["snapshot_date"]], ["证券代码", ["stock_code", "ts_code"]],
    ["持仓市值", ["market_value"], "money"], ["组合权重", ["weight"], "percent"], ["持仓盈亏", ["profit_loss"], "money"],
    ["持仓记录数", ["total"]],
  ] : tool === "get_portfolio_analytics" ? [
    ["客户编号", ["client_id", "user_id"]], ["报告日期", ["report_date"]], ["组合收益率", ["portfolio_return"], "percent"],
    ["年化收益率", ["annualized_return"], "percent"], ["波动率", ["volatility"], "percent"], ["最大回撤", ["max_drawdown"], "percent"],
    ["夏普比率", ["sharpe_ratio"]], ["超额收益", ["benchmark_excess_return"], "percent"],
  ] : tool === "create_risk_alert_ticket" ? [
    ["工单编号", ["ticket_no"]], ["客户编号", ["client_id"]], ["预警类型", ["alert_type"]], ["风险等级", ["severity"]],
    ["工单标题", ["title"]], ["风险说明", ["detail"]], ["工单状态", ["status"]], ["创建时间", ["created_at"]],
  ] : tool === "get_market_snapshot" || tool === "get_market_history" ? [
    ["证券代码", ["ts_code", "symbol"]], ["交易日期", ["trade_date"]], ["收盘价", ["close"]], ["涨跌幅", ["pct_chg"], "percent"], ["成交额", ["amount"]],
  ] : [["记录数量", ["total"]]];
  const merged = { ...data, ...latest, ...record(latest.suitability_snapshot) };
  return definitions.map(([label, keys, kind]) => row(merged, label, keys, kind)).filter((item): item is BusinessEvidenceRow => item !== null);
}

function sourceLabel(metadata: Record<string, JsonValue>): string {
  const type = String(metadata.source_type ?? "");
  if (["regulatory_knowledge", "announcement_policy", "regulation"].includes(type)) return "监管规则";
  if (["business_knowledge", "faq", "business_guide"].includes(type)) return "业务指南";
  if (type === "research_report") return "研究报告";
  return "知识依据";
}

export function formatEvidenceBusinessSummary(item: Evidence): BusinessEvidenceSummary {
  if (item.kind === "rag_chunk") {
    const metadata = item.metadata ?? {};
    const meta = [
      metadata.issuer ? `发布机构：${metadata.issuer}` : null,
      metadata.broker ? `研究机构：${metadata.broker}` : null,
      metadata.effective_date ? `生效日期：${metadata.effective_date}` : null,
      metadata.publish_date ? `发布日期：${metadata.publish_date}` : null,
    ].filter((value): value is string => Boolean(value));
    const clean = (item.content ?? "暂无正文摘要").replace(/\s+/g, " ").trim();
    return {
      title: item.title || "知识依据",
      sourceLabel: sourceLabel(metadata),
      rows: [],
      excerpt: clean.length > 220 ? `${clean.slice(0, 220)}…` : clean,
      metadata: meta,
    };
  }
  const data = record(item.content);
  return {
    title: formatToolName(item.tool_name),
    sourceLabel: "业务系统数据",
    rows: rowsFor(item.tool_name ?? "", data),
  };
}
