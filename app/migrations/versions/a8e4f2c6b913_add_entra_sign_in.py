"""add Entra ID sign-in

Revision ID: a8e4f2c6b913
Revises: d7a3f1b2c845
Create Date: 2026-11-29 16:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a8e4f2c6b913"
down_revision: str | Sequence[str] | None = "d7a3f1b2c845"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Empty for every existing user: they keep signing in with their password until their
    # first Entra sign-in links them.
    op.add_column("users", sa.Column("entra_object_id", sa.Uuid(), nullable=True))
    op.create_unique_constraint(op.f("uq_users_entra_object_id"), "users", ["entra_object_id"])
    op.create_table(
        "entra_sign_ins",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("nonce", sa.String(length=64), nullable=False),
        sa.Column("code_verifier", sa.String(length=128), nullable=False),
        sa.Column("next_page", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_entra_sign_ins")),
        sa.UniqueConstraint("state_hash", name=op.f("uq_entra_sign_ins_state_hash")),
    )
    op.create_index(
        op.f("ix_entra_sign_ins_created_at"), "entra_sign_ins", ["created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_entra_sign_ins_created_at"), table_name="entra_sign_ins")
    op.drop_table("entra_sign_ins")
    op.drop_constraint(op.f("uq_users_entra_object_id"), "users", type_="unique")
    op.drop_column("users", "entra_object_id")
