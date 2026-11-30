"""add M4 cross-session user memories

Revision ID: 0004_m4_user_memories
Revises: 0003_m3_hitl_approvals
"""

from alembic import op
import sqlalchemy as sa

revision = "0004_m4_user_memories"
down_revision = "0003_m3_hitl_approvals"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if "user_memories" not in inspector.get_table_names():
        op.create_table(
            "user_memories",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("category", sa.String(length=50), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("source_session_id", sa.Integer(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_user_memories_user_id", "user_memories", ["user_id"])


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if "user_memories" in inspector.get_table_names():
        indexes = {index["name"] for index in inspector.get_indexes("user_memories")}
        if "ix_user_memories_user_id" in indexes:
            op.drop_index("ix_user_memories_user_id", table_name="user_memories")
        op.drop_table("user_memories")
