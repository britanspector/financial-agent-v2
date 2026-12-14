from dataclasses import dataclass
from enum import StrEnum


class PolicyDecision(StrEnum):
    ALLOW = "ALLOW"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"
    DENY = "DENY"


ROLES = {"advisor", "compliance", "admin"}
READ_CLIENT_SCOPES = {"read:customer_context", "read:margin_account", "read:portfolio_positions", "read:portfolio_analytics"}
ALL_SCOPES = READ_CLIENT_SCOPES | {"read:market_data", "read:knowledge", "write:risk_alert", "approve:requests", "manage:eval"}
ADVISOR_PUBLIC_SCOPES = {"read:market_data", "read:knowledge"}
ADMIN_ONLY_SCOPES = {"view:observability"}


@dataclass(frozen=True)
class PolicyResult:
    decision: PolicyDecision
    reason: str | None = None


def authorize(role: str, scope: str, client_id: str | None = None, allowed_client_ids: list[str] | None = None) -> PolicyResult:
    if role == "admin":
        return PolicyResult(PolicyDecision.ALLOW)
    if scope in ADMIN_ONLY_SCOPES:
        return PolicyResult(PolicyDecision.DENY, "insufficient_scope")
    if role == "compliance" and (scope in ALL_SCOPES):
        return PolicyResult(PolicyDecision.ALLOW)
    if role == "advisor":
        if scope in ADVISOR_PUBLIC_SCOPES:
            return PolicyResult(PolicyDecision.ALLOW)
        if scope in READ_CLIENT_SCOPES:
            if client_id and client_id in (allowed_client_ids or []):
                return PolicyResult(PolicyDecision.ALLOW)
            if client_id and client_id.startswith("syn-user-"):
                return PolicyResult(PolicyDecision.REQUIRE_APPROVAL, "privilege_escalation")
        if scope == "write:risk_alert":
            return PolicyResult(PolicyDecision.REQUIRE_APPROVAL, "risk_action")
    return PolicyResult(PolicyDecision.DENY, "insufficient_scope")


PLATFORM_GOVERNANCE_SUMMARY = (
    "Platform RBAC: admin is allowed all scopes. "
    f"compliance is allowed {', '.join(sorted(ALL_SCOPES))}, including direct eval run reads and "
    "updates to human labels/root cause under manage:eval, with no advisor approval. "
    f"advisor can use {', '.join(sorted(ADVISOR_PUBLIC_SCOPES))} and assigned-client reads "
    f"({', '.join(sorted(READ_CLIENT_SCOPES))}); unassigned named synthetic-client reads require "
    "privilege_escalation approval, and write:risk_alert requires risk_action approval. "
    "Advisors lack approve:requests and manage:eval. Platform operations require JWT authentication "
    "and authorization. Tool access decisions, approval decisions, and eval attribution updates "
    "are recorded in audit logs."
)
