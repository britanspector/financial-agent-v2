"""add async execution status, progress counters, concurrency, and parent_run_id to eval_runs

Revision ID: 0007_eval_async_progress
Revises: 0006_approval_async_idempotency
"""

from alembic import op
import sqlalchemy as sa

revision = "0007_eval_async_progress"
down_revision = "0006_approval_async_idempotency"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {col["name"] for col in inspector.get_columns("eval_runs")}

    if "status" not in cols:
        op.add_column("eval_runs", sa.Column("status", sa.String(length=30), nullable=False, server_default="completed"))
    if "completed_cases" not in cols:
        op.add_column("eval_runs", sa.Column("completed_cases", sa.Integer(), nullable=False, server_default="0"))
    if "failed_cases" not in cols:
        op.add_column("eval_runs", sa.Column("failed_cases", sa.Integer(), nullable=False, server_default="0"))
    if "concurrency" not in cols:
        op.add_column("eval_runs", sa.Column("concurrency", sa.Integer(), nullable=False, server_default="1"))
    if "parent_run_id" not in cols:
        op.add_column("eval_runs", sa.Column("parent_run_id", sa.Integer(), nullable=True))
    if "error_message" not in cols:
        op.add_column("eval_runs", sa.Column("error_message", sa.Text(), nullable=True))
    if "started_at" not in cols:
        op.add_column("eval_runs", sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
    if "finished_at" not in cols:
        op.add_column("eval_runs", sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True))

    # Backfill completed_cases on legacy finished eval_runs.
    op.execute(
        sa.text(
            "UPDATE eval_runs SET completed_cases = total_cases, finished_at = created_at "
            "WHERE status = 'completed' AND completed_cases = 0 AND total_cases > 0"
        )
    )

    indexes = {idx["name"] for idx in inspector.get_indexes("eval_runs")}
    if "ix_eval_runs_status" not in indexes:
        op.create_index("ix_eval_runs_status", "eval_runs", ["status"])
    if "ix_eval_runs_parent_run_id" not in indexes:
        op.create_index("ix_eval_runs_parent_run_id", "eval_runs", ["parent_run_id"])


def downgrade():
    op.drop_index("ix_eval_runs_parent_run_id", table_name="eval_runs")
    op.drop_index("ix_eval_runs_status", table_name="eval_runs")
    for col in (
        "finished_at",
        "started_at",
        "error_message",
        "parent_run_id",
        "concurrency",
        "failed_cases",
        "completed_cases",
        "status",
    ):
        op.drop_column("eval_runs", col)
