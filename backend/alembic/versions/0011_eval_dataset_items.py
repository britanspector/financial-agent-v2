"""Persist the editable evaluation dataset."""

import sqlalchemy as sa
from alembic import op

revision = "0011_eval_dataset_items"
down_revision = "0010_local_observability_traces"
branch_labels = None
depends_on = None

TABLE = "eval_dataset_items"


def upgrade():
    if not sa.inspect(op.get_bind()).has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("case_id", sa.String(100), nullable=False),
            sa.Column("domain", sa.String(100), nullable=False),
            sa.Column("role", sa.String(30), nullable=False),
            sa.Column("query", sa.Text(), nullable=False),
            sa.Column("query_timestamp", sa.String(50), nullable=False),
            sa.Column("expected_tools_json", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("expected_route", sa.String(100), nullable=False),
            sa.Column("gold_key_points_json", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("human_labels_json", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("replay_baseline_json", sa.JSON(none_as_null=True)),
            sa.Column("replay_v2_json", sa.JSON(none_as_null=True)),
            sa.Column("source", sa.String(32), nullable=False, server_default="golden_file"),
            sa.Column("source_trace_id", sa.String(64)),
            sa.Column("source_session_id", sa.Integer()),
            sa.Column("notes", sa.Text(), nullable=False, server_default=""),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_by_user_id", sa.Integer()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    existing = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(TABLE)}
    for column in ("case_id", "domain", "source", "source_trace_id", "is_active"):
        name = f"ix_{TABLE}_{column}"
        if name not in existing:
            op.create_index(name, TABLE, [column], unique=column == "case_id")
    name = "idx_eval_dataset_items_active_domain"
    if name not in existing:
        op.create_index(name, TABLE, ["is_active", "domain"])


def downgrade():
    if sa.inspect(op.get_bind()).has_table(TABLE):
        op.drop_table(TABLE)
