"""Add the versioned prompt registry and trace scores."""

import sqlalchemy as sa
from alembic import op

revision = "0012_prompts_and_trace_scores"
down_revision = "0011_eval_dataset_items"
branch_labels = None
depends_on = None

VERSIONED_TABLES = ("agent_traces", "eval_runs")


def _has_column(table, column):
    return any(item["name"] == column for item in sa.inspect(op.get_bind()).get_columns(table))


def _ensure_indexes(table, columns, composites):
    existing = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    indexes = [(f"ix_{table}_{column}", [column], False) for column in columns]
    for name, fields, unique in [*indexes, *composites]:
        if name not in existing:
            op.create_index(name, table, fields, unique=unique)


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("prompt_templates"):
        op.create_table(
            "prompt_templates",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("label", sa.String(32), nullable=False, server_default="draft"),
            sa.Column("description", sa.String(255), nullable=False, server_default=""),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("model_config_json", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("created_by", sa.String(100)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_indexes("prompt_templates", ("name", "label"), [
        ("uq_prompt_templates_name_version", ["name", "version"], True),
        ("idx_prompt_templates_name_label", ["name", "label"], False),
    ])
    if not inspector.has_table("trace_scores"):
        op.create_table(
            "trace_scores",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("trace_id", sa.String(64)),
            sa.Column("observation_id", sa.String(64)),
            sa.Column("message_id", sa.Integer()),
            sa.Column("name", sa.String(80), nullable=False),
            sa.Column("source", sa.String(32), nullable=False),
            sa.Column("value", sa.Float()),
            sa.Column("string_value", sa.String(64)),
            sa.Column("comment", sa.Text(), nullable=False, server_default=""),
            sa.Column("metadata_json", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("created_by_user_id", sa.Integer()),
            sa.Column("created_by_username", sa.String(100)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_indexes("trace_scores", (
        "trace_id", "observation_id", "message_id", "name", "source", "created_by_user_id", "created_at",
    ), [
        ("idx_trace_scores_trace_name", ["trace_id", "name"], False),
        ("idx_trace_scores_source_created", ["source", "created_at"], False),
    ])
    for table in VERSIONED_TABLES:
        if not _has_column(table, "prompt_versions_json"):
            op.add_column(table, sa.Column("prompt_versions_json", sa.JSON(), nullable=False, server_default="{}"))


def downgrade():
    for table in VERSIONED_TABLES:
        if _has_column(table, "prompt_versions_json"):
            with op.batch_alter_table(table) as batch:
                batch.drop_column("prompt_versions_json")
    for table in ("trace_scores", "prompt_templates"):
        if sa.inspect(op.get_bind()).has_table(table):
            op.drop_table(table)
