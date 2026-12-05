import runpy
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


@pytest.mark.parametrize("legacy_index", [False, True])
def test_review_hardening_preserves_tickets_from_fresh_and_existing_0006(legacy_index):
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("CREATE TABLE approval_requests (id INTEGER PRIMARY KEY, status VARCHAR)")
        for name in ("0003_m3_hitl_approvals", "0005_m5_eval_tables"):
            runpy.run_path(str(VERSIONS / f"{name}.py"))["upgrade"]()

        def insert_ticket(number, title, key=None):
            columns = "ticket_no, client_id, alert_type, severity, title, detail, created_by_user_id, approval_request_id, created_at"
            values = [number, "client", "margin_warning", "high", title, "detail", 1, 42, "2026-01-01"]
            if key is not None:
                columns += ", approval_task_key"
                values.append(key)
            placeholders = ", ".join("?" for _ in values)
            conn.exec_driver_sql(f"INSERT INTO risk_alert_tickets ({columns}) VALUES ({placeholders})", tuple(values))

        insert_ticket("old", "First")
        if not legacy_index:
            insert_ticket("exact-duplicate", "First")
            insert_ticket("distinct", "Second")
        runpy.run_path(str(VERSIONS / "0006_approval_async_idempotency.py"))["upgrade"]()
        assert ("uq_risk_alert_tickets_approval_request_id" in {
            index["name"] for index in sa.inspect(conn).get_indexes("risk_alert_tickets")
        }) is legacy_index
        for name in ("0007_eval_async_progress", "0008_review_hardening"):
            runpy.run_path(str(VERSIONS / f"{name}.py"))["upgrade"]()

        tickets = dict(conn.execute(sa.text(
            "SELECT ticket_no, approval_task_key FROM risk_alert_tickets"
        )).all())
        assert set(tickets) == ({"old"} if legacy_index else {"old", "distinct"})
        assert len(set(tickets.values())) == len(tickets) and all(tickets.values())
        insert_ticket("new-task", "First", "approved-task")
        with pytest.raises(IntegrityError):
            insert_ticket("replay", "First", "approved-task")
    engine.dispose()
