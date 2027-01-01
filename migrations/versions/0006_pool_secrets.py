"""Add per-pool secret hashes and one-time settlement nonces.

Revision ID: 0006_pool_secrets
Revises: 0005_pool_memo_names
Create Date: 2027-01-02
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006_pool_secrets"
down_revision: str | None = "0005_pool_memo_names"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add hashed pool secrets; NULL keeps legacy identifier authentication."""
    op.execute("ALTER TABLE pools ADD COLUMN secret_hash TEXT")
    op.execute(
        """
        CREATE TABLE pool_settlement_nonces (
            pool_identifier TEXT NOT NULL REFERENCES pools(identifier) ON DELETE CASCADE,
            nonce           TEXT NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (pool_identifier, nonce)
        )
        """
    )
    op.execute(
        "CREATE INDEX pool_settlement_nonces_created_idx ON pool_settlement_nonces (created_at)"
    )


def downgrade() -> None:
    """Drop settlement nonce storage and the pool secret hash column."""
    op.execute("DROP TABLE IF EXISTS pool_settlement_nonces")
    op.execute("ALTER TABLE pools DROP COLUMN IF EXISTS secret_hash")
