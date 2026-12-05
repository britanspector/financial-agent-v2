"""add approval CAS version, async execution state, idempotency key, and unique ticket constraint

Revision ID: 0006_approval_async_idempotency
Revises: 0005_m5_eval_tables
"""

from alembic import op
import sqlalchemy as sa

revision = "0006_approval_async_idempotency"
down_revision = "0005_m5_eval_tables"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    approval_cols = {col["name"] for col in inspector.get_columns("approval_requests")}
    if "version" not in approval_cols:
        op.add_column("approval_requests", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    if "execution_status" not in approval_cols:
        op.add_column("approval_requests", sa.Column("execution_status", sa.String(length=30), nullable=False, server_default="idle"))
    if "execution_error" not in approval_cols:
        op.add_column("approval_requests", sa.Column("execution_error", sa.Text(), nullable=True))
    if "retry_count" not in approval_cols:
        op.add_column("approval_requests", sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"))
    if "idempotency_key" not in approval_cols:
        op.add_column("approval_requests", sa.Column("idempotency_key", sa.String(length=128), nullable=True))
    if "edited_arguments_json" not in approval_cols:
        op.add_column("approval_requests", sa.Column("edited_arguments_json", sa.JSON(), nullable=True))
    if "result_message_id" not in approval_cols:
        op.add_column("approval_requests", sa.Column("result_message_id", sa.Integer(), nullable=True))

    # Backfill already-decided legacy rows as completed so UI displays accurate state.
    op.execute(
        sa.text(
            "UPDATE approval_requests SET execution_status = 'completed' "
            "WHERE status IN ('approved', 'rejected') AND execution_status = 'idle'"
        )
    )

    approval_indexes = {idx["name"] for idx in inspector.get_indexes("approval_requests")}
    if "ix_approval_requests_execution_status" not in approval_indexes:
        op.create_index("ix_approval_requests_execution_status", "approval_requests", ["execution_status"])
    if "ix_approval_requests_idempotency_key" not in approval_indexes:
        op.create_index("ix_approval_requests_idempotency_key", "approval_requests", ["idempotency_key"])

    # Keep distinct legacy tickets. Where the old index cannot represent them,
    # 0008 will enforce uniqueness after assigning per-task keys.
    op.execute(sa.text("""
        DELETE FROM risk_alert_tickets WHERE id IN (
            SELECT id FROM (
                SELECT id, ROW_NUMBER() OVER (
                    PARTITION BY approval_request_id, client_id, alert_type, severity,
                                 title, detail, created_by_user_id, status, created_at
                    ORDER BY id
                ) AS duplicate_number
                FROM risk_alert_tickets WHERE approval_request_id IS NOT NULL
            ) AS ranked WHERE duplicate_number > 1
        )
    """))
    repeated_approval = bind.execute(sa.text("""
        SELECT approval_request_id FROM risk_alert_tickets
        WHERE approval_request_id IS NOT NULL
        GROUP BY approval_request_id HAVING COUNT(*) > 1 LIMIT 1
    """)).first()
    index_name = "uq_risk_alert_tickets_approval_request_id"
    if repeated_approval is None and not any(
        item["column_names"] == ["approval_request_id"]
        for item in [*inspector.get_indexes("risk_alert_tickets"), *inspector.get_unique_constraints("risk_alert_tickets")]
        if item.get("unique", True)
    ):
        op.create_index(index_name, "risk_alert_tickets", ["approval_request_id"], unique=True)


def downgrade():
    index_name = "uq_risk_alert_tickets_approval_request_id"
    if any(index["name"] == index_name for index in sa.inspect(op.get_bind()).get_indexes("risk_alert_tickets")):
        op.drop_index(index_name, table_name="risk_alert_tickets")
    op.drop_index("ix_approval_requests_idempotency_key", table_name="approval_requests")
    op.drop_index("ix_approval_requests_execution_status", table_name="approval_requests")
    for col in (
        "result_message_id",
        "edited_arguments_json",
        "idempotency_key",
        "retry_count",
        "execution_error",
        "execution_status",
        "version",
    ):
        op.drop_column("approval_requests", col)
