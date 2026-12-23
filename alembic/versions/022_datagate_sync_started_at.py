"""Add datagate_integrations.last_sync_started_at for background sync tracking.

Revision ID: 022
Revises: 021
Create Date: 2026-12-24

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "022"
down_revision: str | Sequence[str] | None = "021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "datagate_integrations",
        sa.Column("last_sync_started_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("datagate_integrations", "last_sync_started_at")
