"""add chat message metadata

Revision ID: 0002_chat_message_metadata
Revises: 0001_initial_schema
"""

from alembic import op
import sqlalchemy as sa

revision = "0002_chat_message_metadata"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade():
    # Revision 0001 used metadata.create_all, so a brand-new database may
    # already contain this current-model column when it reaches revision 0002.
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("chat_messages")}
    if "metadata_json" not in columns:
        op.add_column(
            "chat_messages",
            sa.Column("metadata_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        )


def downgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("chat_messages")}
    if "metadata_json" in columns:
        op.drop_column("chat_messages", "metadata_json")
