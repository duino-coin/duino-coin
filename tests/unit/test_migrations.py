"""Offline validation of the Alembic migration chain."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config


def test_initial_migration_emits_sql(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    command.upgrade(config, "head", sql=True)
    sql = capsys.readouterr().out
    for table in (
        "users",
        "transactions",
        "blocks",
        "chain_state",
        "pools",
        "miner_sessions",
        "alt_accounts",
        "chain_accounts",
        "gift_cards",
        "limits",
        "price_history",
        "audit_log",
    ):
        assert f"CREATE TABLE {table}" in sql
    assert "INSERT INTO chain_state" in sql
    assert "ALTER TABLE pools ADD COLUMN host TEXT" in sql


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql://duco@localhost:5432/duco",
        "postgresql://duco:@localhost:5432/duco",
    ],
)
def test_migrations_reject_database_url_without_password(
    monkeypatch: pytest.MonkeyPatch,
    database_url: str,
) -> None:
    monkeypatch.setenv("DATABASE_URL", database_url)
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    with pytest.raises(RuntimeError, match="non-empty database password"):
        command.upgrade(config, "head", sql=True)
