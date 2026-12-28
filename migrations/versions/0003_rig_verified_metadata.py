"""Preserve rig verification audit metadata from legacy SQLite values.

Revision ID: 0003_rig_verified_metadata
Revises: 0002_missing_sqlite_tables
Create Date: 2026-12-27
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003_rig_verified_metadata"
down_revision: str | None = "0002_missing_sqlite_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Store the actor and timestamp embedded in legacy rig_verified strings."""
    op.execute("ALTER TABLE users ADD COLUMN rig_verified_at TIMESTAMPTZ")
    op.execute("ALTER TABLE users ADD COLUMN rig_verified_by TEXT")


def downgrade() -> None:
    """Drop the rig verification metadata columns."""
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS rig_verified_by")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS rig_verified_at")
