"""Add monitored_components.datagate_config_warning (config refresh failed, stale config kept).

Revision ID: 023
Revises: 022
Create Date: 2026-12-24

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "023"
down_revision: str | Sequence[str] | None = "022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "monitored_components",
        sa.Column("datagate_config_warning", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("monitored_components", "datagate_config_warning")
