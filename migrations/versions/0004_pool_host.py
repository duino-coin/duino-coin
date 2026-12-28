"""Add the original pool hostname reported by pool login.

Revision ID: 0004_pool_host
Revises: 0003_rig_verified_metadata
Create Date: 2026-12-28
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004_pool_host"
down_revision: str | None = "0003_rig_verified_metadata"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Store hostnames that cannot be represented by the INET column."""
    op.execute("ALTER TABLE pools ADD COLUMN host TEXT")


def downgrade() -> None:
    """Drop the original pool hostname column."""
    op.execute("ALTER TABLE pools DROP COLUMN IF EXISTS host")
