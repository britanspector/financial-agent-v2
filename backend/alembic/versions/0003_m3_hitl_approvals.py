"""add M3 HITL approvals and risk alert tickets

Revision ID: 0003_m3_hitl_approvals
Revises: 0002_chat_message_metadata
"""

from alembic import op
import sqlalchemy as sa

revision = "0003_m3_hitl_approvals"
down_revision = "0002_chat_message_metadata"
branch_labels = None
depends_on = None


APPROVAL_COLUMNS = [
    sa.Column("thread_id", sa.String(length=120), nullable=True),
    sa.Column("session_id", sa.Integer(), nullable=True),
    sa.Column("approval_type", sa.String(length=50), nullable=False, server_default="privilege_escalation"),
    sa.Column("tool_name", sa.String(length=120), nullable=False, server_default=""),
    sa.Column("arguments_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
    sa.Column("summary", sa.Text(), nullable=False, server_default=""),
    sa.Column("approver_id", sa.Integer(), nullable=True),
    sa.Column("decision_note", sa.Text(), nullable=True),
    sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
]


def upgrade():
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("approval_requests")}
    for column in APPROVAL_COLUMNS:
        if column.name not in columns:
            op.add_column("approval_requests", column)

    inspector = sa.inspect(op.get_bind())
    indexes = {index["name"] for index in inspector.get_indexes("approval_requests")}
    if "ix_approval_requests_thread_id" not in indexes:
        op.create_index("ix_approval_requests_thread_id", "approval_requests", ["thread_id"])
    if "ix_approval_requests_session_id" not in indexes:
        op.create_index("ix_approval_requests_session_id", "approval_requests", ["session_id"])

    if "risk_alert_tickets" not in inspector.get_table_names():
        op.create_table(
            "risk_alert_tickets",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("ticket_no", sa.String(length=40), nullable=False, unique=True),
            sa.Column("client_id", sa.String(length=100), nullable=False),
            sa.Column("alert_type", sa.String(length=50), nullable=False),
            sa.Column("severity", sa.String(length=30), nullable=False),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("detail", sa.Text(), nullable=False),
            sa.Column("created_by_user_id", sa.Integer(), nullable=False),
            sa.Column("approval_request_id", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="open"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_risk_alert_tickets_client_id", "risk_alert_tickets", ["client_id"])
        op.create_index("ix_risk_alert_tickets_created_by_user_id", "risk_alert_tickets", ["created_by_user_id"])


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if "risk_alert_tickets" in inspector.get_table_names():
        op.drop_table("risk_alert_tickets")

    indexes = {index["name"] for index in inspector.get_indexes("approval_requests")}
    for index_name in ("ix_approval_requests_session_id", "ix_approval_requests_thread_id"):
        if index_name in indexes:
            op.drop_index(index_name, table_name="approval_requests")
    columns = {column["name"] for column in inspector.get_columns("approval_requests")}
    for column in reversed(APPROVAL_COLUMNS):
        if column.name in columns:
            op.drop_column("approval_requests", column.name)
