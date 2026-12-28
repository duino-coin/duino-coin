"""Offline validation of the migration adding missing SQLite tables."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config


def test_missing_tables_migration_emits_sql(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    command.upgrade(config, "head", sql=True)
    sql = capsys.readouterr().out
    for table in (
        "network_stats",
        "balance_history",
        "iot_readings",
        "ducocube_daily_profits",
        "ducocube_users",
        "temporary_tokens",
        "alt_addresses",
    ):
        assert f"CREATE TABLE {table}" in sql
    assert "WHERE alembic_version.version_num = '0001_initial_schema'" in sql
