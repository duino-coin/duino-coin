"""Offline validation of the rig verification metadata migration."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config


def test_rig_verified_metadata_migration_emits_sql(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    command.upgrade(config, "head", sql=True)
    sql = capsys.readouterr().out
    assert "ALTER TABLE users ADD COLUMN rig_verified_at TIMESTAMPTZ" in sql
    assert "ALTER TABLE users ADD COLUMN rig_verified_by TEXT" in sql
    assert "WHERE alembic_version.version_num = '0002_missing_sqlite_tables'" in sql
