import { describe, expect, it } from "vitest";
import { formatAuditLog, formatEvidenceBusinessSummary, formatToolName } from "@/lib/formatters";
import type { AuditLogItem, Evidence } from "@/types/api";

describe("Chinese business formatters", () => {
  it("translates an approval-required margin audit into business Chinese", () => {
    const log: AuditLogItem = {
      id: 1, actor_user_id: 2, actor_username: "advisor1", actor_role: "advisor",
      action: "agent_tool_validate", resource: "get_margin_account:syn-user-0050",
      policy_decision: "REQUIRE_APPROVAL", details: { reason: "privilege_escalation" }, created_at: "2026-01-01T00:00:00Z",
    };
    expect(formatAuditLog(log)).toEqual({
      actorLabel: "投资顾问 advisor1",
      actionLabel: "智能体调用两融账户查询",
      targetLabel: "客户 syn-user-0050",
      decisionLabel: "需审批拦截",
      decisionVariant: "warning",
      reasonLabel: "跨户查看客户数据提权",
    });
  });

  it("formats margin evidence as readable label-value rows", () => {
    const item: Evidence = { kind: "tool_result", tool_name: "get_margin_account", content: {
      client_id: "syn-user-0001", total: 1, records: [{ trade_date: "2026-11-30", maintenance_margin_ratio: 1.25, margin_call_flag: 1 }],
    } };
    const summary = formatEvidenceBusinessSummary(item);
    expect(summary.title).toBe("两融账户与历史");
    expect(summary.rows).toContainEqual({ label: "维持担保比例", value: "125.00%" });
    expect(summary.rows).toContainEqual({ label: "追保标记", value: "是" });
  });

  it("formats RAG metadata and readable excerpts", () => {
    const item: Evidence = { kind: "rag_chunk", title: "两融预警规则", content: " 维持担保比例低于预警线时，应及时通知客户。 ", metadata: { source_type: "regulatory_knowledge", issuer: "中国证监会", effective_date: "2026-01-01" } };
    expect(formatEvidenceBusinessSummary(item)).toMatchObject({ title: "两融预警规则", sourceLabel: "监管规则", excerpt: "维持担保比例低于预警线时，应及时通知客户。" });
  });

  it("contains all required tool labels", () => {
    expect({
      get_customer_context: formatToolName("get_customer_context"),
      get_margin_account: formatToolName("get_margin_account"),
      get_portfolio_positions: formatToolName("get_portfolio_positions"),
      get_portfolio_analytics: formatToolName("get_portfolio_analytics"),
      search_regulatory_knowledge: formatToolName("search_regulatory_knowledge"),
      search_business_knowledge: formatToolName("search_business_knowledge"),
      search_research_reports: formatToolName("search_research_reports"),
      get_market_snapshot: formatToolName("get_market_snapshot"),
      get_market_history: formatToolName("get_market_history"),
      create_risk_alert_ticket: formatToolName("create_risk_alert_ticket"),
    }).toEqual({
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
    });
  });
});
