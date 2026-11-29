from pathlib import Path

from app.core.rbac import PolicyDecision, authorize
from app.services.knowledge import KnowledgeService


def test_rbac_matrix():
    assert authorize("admin", "manage:eval", "any").decision == PolicyDecision.ALLOW
    assert authorize("compliance", "read:margin_account", "syn-user-9999").decision == PolicyDecision.ALLOW
    assert authorize("advisor", "read:market_data").decision == PolicyDecision.ALLOW
    assert authorize("advisor", "read:customer_context", "syn-user-0001", ["syn-user-0001"]).decision == PolicyDecision.ALLOW
    result = authorize("advisor", "read:customer_context", "syn-user-9999", ["syn-user-0001"])
    assert result.decision == PolicyDecision.REQUIRE_APPROVAL
    assert result.reason == "privilege_escalation"
    assert authorize("advisor", "write:risk_alert").reason == "risk_action"


def test_knowledge_bm25_real_manifest():
    service = KnowledgeService(Path(__file__).parents[2] / "data" / "knowledge" / "manifest.json")
    results = service.search("融资保证金比例", source_type="regulatory_knowledge")
    assert results
    assert all(item.metadata["source_type"] == "announcement_policy" for item in results)
    assert results[0].id
