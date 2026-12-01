"""add shipment edits to the timeline

Revision ID: b5d2e8f41c07
Revises: a8e4f2c6b913
Create Date: 2026-12-01 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b5d2e8f41c07"
down_revision: str | Sequence[str] | None = "a8e4f2c6b913"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Every existing timeline entry is a status change. The server default fills them in and stays:
    # the release before edits doesn't know this column, and it keeps serving while this migration
    # runs and again after a rollback, so its rows must still get "status".
    op.add_column(
        "shipment_events",
        sa.Column(
            "kind",
            sa.Enum("status", "edit", name="kind", native_enum=False, length=16),
            server_default="status",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_shipment_events_kind"), "shipment_events", "kind IN ('status', 'edit')"
    )
    # An edit's detail holds the old and new consignee and destination.
    op.alter_column(
        "shipment_events",
        "detail",
        existing_type=sa.String(length=200),
        type_=sa.String(length=1000),
        existing_nullable=True,
    )


def downgrade() -> None:
    # The older schema has no way to tell an edit from a status change, so edits are removed;
    # the shipments keep their edited values. Their outbox rows stay (no foreign key).
    op.execute("DELETE FROM shipment_events WHERE kind = 'edit'")
    op.alter_column(
        "shipment_events",
        "detail",
        existing_type=sa.String(length=1000),
        type_=sa.String(length=200),
        existing_nullable=True,
    )
    op.drop_constraint(op.f("ck_shipment_events_kind"), "shipment_events", type_="check")
    op.drop_column("shipment_events", "kind")
