"""add the receiving dock to shipments

Revision ID: c3f9a7e2d1b4
Revises: b5d2e8f41c07
Create Date: 2026-12-01 13:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3f9a7e2d1b4"
down_revision: str | Sequence[str] | None = "b5d2e8f41c07"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Nullable: shipments received before this was recorded have none, and the release before it
    # keeps working (during the rollout and after a rollback). The receive page requires it.
    op.add_column("shipments", sa.Column("receiving_dock_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_shipments_receiving_dock_id_locations"),
        "shipments",
        "locations",
        ["receiving_dock_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_shipments_receiving_dock_id_locations"), "shipments", type_="foreignkey"
    )
    op.drop_column("shipments", "receiving_dock_id")
