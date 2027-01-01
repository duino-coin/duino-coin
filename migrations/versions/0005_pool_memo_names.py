"""Replace pool identifiers with pool names in stored reward memos.

Revision ID: 0005_pool_memo_names
Revises: 0004_pool_host
Create Date: 2027-01-01
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005_pool_memo_names"
down_revision: str | None = "0004_pool_host"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Rewrite historical `pool reward <identifier> batch <id>` memos to use names."""
    op.execute(
        """
        UPDATE transactions AS t
        SET memo = 'pool reward ' || p.name || ' batch ' || split_part(t.memo, ' batch ', 2)
        FROM pools AS p
        WHERE left(t.memo, length('pool reward ' || p.identifier || ' batch '))
              = 'pool reward ' || p.identifier || ' batch '
          AND t.memo LIKE 'pool reward % batch %'
        """
    )


def downgrade() -> None:
    """No-op: restoring identifiers into public memos would reintroduce the leak."""
    return None
