"""Store local agent traces and observations."""

import sqlalchemy as sa
from alembic import op

revision = "0010_local_observability_traces"
down_revision = "0009_s4_indexes_and_policy"
branch_labels = None
depends_on = None

TRACE_INDEXES = {
    "trace_id", "source", "status", "session_id", "message_id", "eval_run_id",
    "eval_case_result_id", "approval_request_id", "thread_id", "user_id", "user_role",
    "started_at", "created_at",
}
OBS_INDEXES = {"observation_id", "trace_id", "parent_observation_id", "obs_type"}
COUNTERS = ("prompt_tokens", "completion_tokens", "cached_tokens")


def _counters(*names):
    return [sa.Column(name, sa.Integer(), nullable=False, server_default="0") for name in names]


def _indexes(table, columns, unique, composites=()):
    existing = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    for column in sorted(columns):
        name = f"ix_{table}_{column}"
        if name not in existing:
            op.create_index(name, table, [column], unique=column == unique)
    for name, keys in composites:
        if name not in existing:
            op.create_index(name, table, list(keys))


def upgrade():
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "agent_traces" not in tables:
        op.create_table(
            "agent_traces",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("trace_id", sa.String(64), nullable=False),
            sa.Column("source", sa.String(32), nullable=False),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("name", sa.String(120), nullable=False),
            *[sa.Column(name, sa.Integer()) for name in (
                "session_id", "message_id", "eval_run_id", "eval_case_result_id", "approval_request_id", "user_id",
            )],
            sa.Column("thread_id", sa.String(120)),
            sa.Column("username", sa.String(100)),
            sa.Column("user_role", sa.String(30)),
            sa.Column("input_preview", sa.Text(), nullable=False, server_default=""),
            sa.Column("output_preview", sa.Text(), nullable=False, server_default=""),
            *_counters("total_latency_ms", "llm_latency_ms", "llm_call_count", "fallback_count", "guard_flag_count", *COUNTERS),
            sa.Column("cache_hit_rate", sa.Float(), nullable=False, server_default="0"),
            sa.Column("models_used_json", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("tags_json", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("metadata_json", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("error_message", sa.Text()),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("ended_at", sa.DateTime(timezone=True)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    _indexes("agent_traces", TRACE_INDEXES, "trace_id", (
        ("idx_agent_traces_source_created", ("source", "created_at")),
        ("idx_agent_traces_status_created", ("status", "created_at")),
        ("idx_agent_traces_user_created", ("user_id", "created_at")),
    ))
    if "agent_observations" not in tables:
        op.create_table(
            "agent_observations",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("observation_id", sa.String(64), nullable=False),
            sa.Column("trace_id", sa.String(64), nullable=False),
            sa.Column("parent_observation_id", sa.String(64)),
            sa.Column("obs_type", sa.String(20), nullable=False),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("stage", sa.String(80)),
            sa.Column("level", sa.String(20), nullable=False, server_default="DEFAULT"),
            sa.Column("status", sa.String(20), nullable=False, server_default="ok"),
            *_counters("sequence", "start_offset_ms", "duration_ms"),
            sa.Column("model", sa.String(100)),
            sa.Column("requested_model", sa.String(100)),
            sa.Column("is_fallback", sa.Boolean(), nullable=False, server_default=sa.false()),
            *_counters("attempt_index", *COUNTERS),
            sa.Column("input_json", sa.JSON(none_as_null=True)),
            sa.Column("output_json", sa.JSON(none_as_null=True)),
            sa.Column("metadata_json", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("error_message", sa.Text()),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("ended_at", sa.DateTime(timezone=True)),
        )
    _indexes("agent_observations", OBS_INDEXES, "observation_id", (
        ("idx_agent_obs_trace_seq", ("trace_id", "sequence")),
        ("idx_agent_obs_trace_parent", ("trace_id", "parent_observation_id")),
    ))
    if "trace_id" not in {column["name"] for column in inspector.get_columns("eval_case_results")}:
        op.add_column("eval_case_results", sa.Column("trace_id", sa.String(64)))
    _indexes("eval_case_results", {"trace_id"}, None)


def downgrade():
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "eval_case_results" in tables and "trace_id" in {
        column["name"] for column in inspector.get_columns("eval_case_results")
    }:
        if "ix_eval_case_results_trace_id" in {index["name"] for index in inspector.get_indexes("eval_case_results")}:
            op.drop_index("ix_eval_case_results_trace_id", table_name="eval_case_results")
        with op.batch_alter_table("eval_case_results") as batch:
            batch.drop_column("trace_id")
    for table in ("agent_observations", "agent_traces"):
        if table in tables:
            op.drop_table(table)
