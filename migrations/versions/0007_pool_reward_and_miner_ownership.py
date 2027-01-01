"""Repair pool memos and add indexed reward/miner pool ownership.

Revision ID: 0007_pool_reward_and_miner_ownership
Revises: 0006_pool_secrets
Create Date: 2027-01-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007_pool_reward_and_miner_ownership"
down_revision: str | None = "0006_pool_secrets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Repair memos idempotently and add pool ownership indexes."""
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
    op.execute("ALTER TABLE transactions ADD COLUMN pool_id TEXT")
    op.execute(
        """
        UPDATE transactions
        SET pool_id = split_part(idempotency_key, ':', 1)
        WHERE kind = 'reward' AND idempotency_key IS NOT NULL AND pool_id IS NULL
        """
    )
    op.execute(
        "CREATE INDEX transactions_pool_reward_ts_idx "
        "ON transactions (pool_id, ts) WHERE kind = 'reward'"
    )
    op.execute("ALTER TABLE miner_sessions ADD COLUMN pool_id TEXT")
    op.execute(
        "CREATE INDEX miner_sessions_pool_expires_idx ON miner_sessions (pool_id, expires_at)"
    )


def downgrade() -> None:
    """Drop pool ownership columns and indexes."""
    op.execute("DROP INDEX IF EXISTS miner_sessions_pool_expires_idx")
    op.execute("ALTER TABLE miner_sessions DROP COLUMN IF EXISTS pool_id")
    op.execute("DROP INDEX IF EXISTS transactions_pool_reward_ts_idx")
    op.execute("ALTER TABLE transactions DROP COLUMN IF EXISTS pool_id")
