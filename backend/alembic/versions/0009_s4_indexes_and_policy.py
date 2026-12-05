"""Index workbench queries and persist dynamic policy configuration."""

import sqlalchemy as sa
from alembic import op

revision = "0009_s4_indexes_and_policy"
down_revision = "0008_review_hardening"
branch_labels = None
depends_on = None

INDEXES = (
    ("audit_logs", "idx_audit_logs_user_created", ("actor_user_id", "created_at")),
    ("approval_requests", "idx_approval_requests_status_created", ("status", "created_at")),
    ("chat_sessions", "idx_chat_sessions_user_updated", ("user_id", "updated_at")),
    ("fin_margin_daily", "idx_fin_margin_daily_user_trade_date", ("user_id", "trade_date")),
    ("fin_stock_position", "idx_fin_stock_position_user_snapshot", ("user_id", "snapshot_date")),
    ("fin_report_metrics", "idx_fin_report_metrics_user_report_date", ("user_id", "report_date")),
    ("fin_industry_position", "idx_fin_industry_position_user_snapshot", ("user_id", "snapshot_date")),
    ("fin_factors", "idx_fin_factors_user_snapshot", ("user_id", "snapshot_date")),
    ("fin_user_return_rank", "idx_fin_user_return_rank_user_date", ("user_id", "rank_date")),
    ("fin_users", "idx_fin_users_user_id", ("user_id",)),
)


def upgrade():
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "policy_configs" not in tables:
        op.create_table(
            "policy_configs",
            sa.Column("key", sa.String(100), primary_key=True),
            sa.Column("value_json", sa.JSON(), nullable=False),
            sa.Column("category", sa.String(50), nullable=False, server_default="risk"),
            sa.Column("description", sa.String(255), nullable=False, server_default=""),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("updated_by", sa.String(100)),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    for table, name, columns in INDEXES:
        if table in tables and name not in {index["name"] for index in inspector.get_indexes(table)}:
            op.create_index(name, table, list(columns))


def downgrade():
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    for table, name, _ in reversed(INDEXES):
        if table in tables and name in {index["name"] for index in inspector.get_indexes(table)}:
            op.drop_index(name, table_name=table)
    if "policy_configs" in tables:
        op.drop_table("policy_configs")
