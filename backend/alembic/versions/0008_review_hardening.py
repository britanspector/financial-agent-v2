"""Add per-task approval ticket keys and evaluation selection metadata."""

import hashlib
import json

import sqlalchemy as sa
from alembic import op

revision = "0008_review_hardening"
down_revision = "0007_eval_async_progress"
branch_labels = None
depends_on = None

_TABLE = "risk_alert_tickets"
_OLD_INDEX = "uq_risk_alert_tickets_approval_request_id"
_NEW_INDEX = "uq_risk_alert_tickets_approval_task"
_PAYLOAD_FIELDS = ("client_id", "alert_type", "title", "severity", "detail")


def _matching_task(ticket):
    tasks = (ticket.arguments_json or {}).get("tasks") or []
    edited = ticket.edited_arguments_json or {}
    matches = []
    for task in tasks:
        task_id = task.get("task_id")
        if task.get("tool_name") != "create_risk_alert_ticket" or not isinstance(task_id, str):
            continue
        args = edited.get(task_id)
        if not isinstance(args, dict):
            args = edited if edited and len(tasks) == 1 else {}
        args = {**task.get("arguments", {}), **args}
        if all(args.get(field) == getattr(ticket, field) for field in _PAYLOAD_FIELDS):
            matches.append(task_id if len(task_id) <= 128 else hashlib.sha256(task_id.encode()).hexdigest())
    return matches[0] if len(matches) == 1 else None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    # The initial revision creates current metadata on a fresh database.
    if "approval_task_key" not in {column["name"] for column in inspector.get_columns(_TABLE)}:
        op.add_column(_TABLE, sa.Column("approval_task_key", sa.String(128), nullable=True))
    if "metrics_json" not in {column["name"] for column in inspector.get_columns("eval_runs")}:
        op.add_column("eval_runs", sa.Column("metrics_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))

    unique_constraints = [
        item for item in inspector.get_unique_constraints(_TABLE)
        if item["column_names"] == ["approval_request_id"]
    ]
    for item in unique_constraints:
        if bind.dialect.name == "sqlite":
            with op.batch_alter_table(_TABLE, naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"}) as batch:
                batch.drop_constraint(item["name"] or _OLD_INDEX, type_="unique")
        else:
            op.drop_constraint(item["name"], _TABLE, type_="unique")
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes(_TABLE)}
    if _OLD_INDEX in indexes:
        op.drop_index(_OLD_INDEX, table_name=_TABLE)
    if _NEW_INDEX in indexes:
        return

    metadata = sa.MetaData()
    tickets = sa.Table(_TABLE, metadata, autoload_with=bind)
    approvals = sa.Table("approval_requests", metadata, autoload_with=bind)
    rows = bind.execute(
        sa.select(tickets, approvals.c.arguments_json, approvals.c.edited_arguments_json)
        .outerjoin(approvals, approvals.c.id == tickets.c.approval_request_id)
        .where(tickets.c.approval_request_id.is_not(None))
        .order_by(tickets.c.id)
    ).all()
    matched = [(row, _matching_task(row)) for row in rows]
    reserved = {(row.approval_request_id, key) for row, key in matched if key is not None}
    used = set()
    for row, key in matched:
        approval_id = row.approval_request_id
        if key is None or (approval_id, key) in used:
            identity = json.dumps([row.client_id, row.alert_type, row.title], ensure_ascii=False)
            key = hashlib.sha256(identity.encode()).hexdigest()[:32]
            if (approval_id, key) in reserved or (approval_id, key) in used:
                key = f"legacy:{row.id}"
                while (approval_id, key) in reserved or (approval_id, key) in used:
                    key += ":"
        used.add((approval_id, key))
        bind.execute(tickets.update().where(tickets.c.id == row.id).values(approval_task_key=key))

    condition = sa.text("approval_request_id IS NOT NULL AND approval_task_key IS NOT NULL")
    op.create_index(
        _NEW_INDEX, _TABLE, ["approval_request_id", "approval_task_key"],
        unique=True, postgresql_where=condition, sqlite_where=condition,
    )


def downgrade():
    op.drop_index(_NEW_INDEX, table_name=_TABLE)
    op.drop_column(_TABLE, "approval_task_key")
    op.drop_column("eval_runs", "metrics_json")
    # Multi-task approvals cannot fit the old unique index. Preserve their tickets.
    if not op.get_bind().execute(sa.text("""
        SELECT approval_request_id FROM risk_alert_tickets
        WHERE approval_request_id IS NOT NULL
        GROUP BY approval_request_id HAVING COUNT(*) > 1 LIMIT 1
    """)).first():
        op.create_index(_OLD_INDEX, _TABLE, ["approval_request_id"], unique=True)
