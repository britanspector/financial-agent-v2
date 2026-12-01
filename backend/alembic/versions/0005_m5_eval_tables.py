"""add M5 evaluation run and case-result tables

Revision ID: 0005_m5_eval_tables
Revises: 0004_m4_user_memories
"""

from alembic import op
import sqlalchemy as sa

revision = "0005_m5_eval_tables"
down_revision = "0004_m4_user_memories"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "eval_runs" not in tables:
        op.create_table(
            "eval_runs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(length=200), nullable=False),
            sa.Column("version_tag", sa.String(length=100), nullable=False),
            sa.Column("mode", sa.String(length=30), nullable=False),
            sa.Column("domain_filter", sa.String(length=100), nullable=True),
            sa.Column("rubric_version", sa.String(length=50), nullable=False),
            sa.Column("rubric_sha256", sa.String(length=64), nullable=False),
            sa.Column("total_cases", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("evaluable_cases", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("overall_pass_rate", sa.Float(), nullable=False, server_default="0"),
            sa.Column("funnel_metrics_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("root_cause_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("domain_metrics_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("kappa_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("avg_latency_ms", sa.Float(), nullable=False, server_default="0"),
            sa.Column("total_prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_cached_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cache_hit_rate", sa.Float(), nullable=False, server_default="0"),
            sa.Column("created_by_user_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_eval_runs_created_by_user_id", "eval_runs", ["created_by_user_id"])
        op.create_index("ix_eval_runs_created_at", "eval_runs", ["created_at"])

    inspector = sa.inspect(op.get_bind())
    if "eval_case_results" not in inspector.get_table_names():
        op.create_table(
            "eval_case_results",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("run_id", sa.Integer(), nullable=False),
            sa.Column("case_id", sa.String(length=100), nullable=False),
            sa.Column("domain", sa.String(length=100), nullable=False),
            sa.Column("query", sa.Text(), nullable=False),
            sa.Column("query_timestamp", sa.String(length=50), nullable=False),
            sa.Column("role", sa.String(length=30), nullable=False),
            sa.Column("agent_answer", sa.Text(), nullable=False),
            sa.Column("expected_route", sa.String(length=100), nullable=False),
            sa.Column("actual_route", sa.String(length=100), nullable=False),
            sa.Column("layers_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("overall_pass", sa.Boolean(), nullable=True),
            sa.Column("short_circuit_layer", sa.String(length=20), nullable=True),
            sa.Column("red_triggered", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("quoted_evidence_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("judge_reason", sa.Text(), nullable=False, server_default=""),
            sa.Column("deterministic_flags_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("root_cause", sa.String(length=30), nullable=True),
            sa.Column("human_overall_pass", sa.Boolean(), nullable=True),
            sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cached_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("trace_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("llm_calls_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_eval_case_results_run_id", "eval_case_results", ["run_id"])
        op.create_index("ix_eval_case_results_case_id", "eval_case_results", ["case_id"])
        op.create_index("ix_eval_case_results_domain", "eval_case_results", ["domain"])


def downgrade():
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "eval_case_results" in tables:
        op.drop_table("eval_case_results")
    if "eval_runs" in tables:
        op.drop_table("eval_runs")
