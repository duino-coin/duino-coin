"""Tests for the PITR backup worker."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from duco_server.config import BackupSettings
from duco_server.workers.backups import (
    BackupKind,
    BackupOutcome,
    BackupTool,
    BackupWorker,
    CommandResult,
    SubprocessBackupRunner,
    build_parser,
)

SUNDAY = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
TUESDAY = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


@dataclass
class FakeRunner:
    """Backup runner fake recording argv tuples and returning configured results."""

    result: CommandResult = field(
        default_factory=lambda: CommandResult(returncode=0, stdout="ok", stderr="")
    )
    error: Exception | None = None
    commands: list[tuple[str, ...]] = field(default_factory=list)
    on_run: Callable[[Sequence[str]], None] | None = None

    async def run(self, command: Sequence[str]) -> CommandResult:
        self.commands.append(tuple(command))
        if self.on_run is not None:
            self.on_run(command)
        if self.error is not None:
            raise self.error
        return self.result


def tasks_tempfile() -> object:
    from duco_server.workers import backups as backups_module

    return backups_module.tempfile


def _worker(
    runner: FakeRunner,
    *,
    tool: BackupTool = BackupTool.PGBACKREST,
    stanza: str = "duco",
    pgdata: str | None = None,
    binary: str | None = None,
    interval_seconds: float = 86400.0,
    now: datetime = TUESDAY,
) -> BackupWorker:
    return BackupWorker(
        tool=tool,
        runner=runner,
        stanza=stanza,
        pgdata=pgdata,
        binary=binary,
        interval_seconds=interval_seconds,
        clock=lambda: now,
    )


def test_backup_plan_selects_weekly_full_and_daily_incremental() -> None:
    worker = _worker(FakeRunner(), now=TUESDAY)

    assert worker.plan_kind(SUNDAY) is BackupKind.FULL
    assert worker.plan_kind(TUESDAY) is BackupKind.INCREMENTAL
    assert worker.plan_kind() is BackupKind.INCREMENTAL


def test_backup_builds_tool_specific_argument_vectors() -> None:
    pgbackrest = _worker(FakeRunner(), stanza="main")
    assert pgbackrest.build_command(BackupKind.FULL) == (
        "pgbackrest",
        "--stanza=main",
        "--type=full",
        "backup",
    )
    assert pgbackrest.build_command(BackupKind.INCREMENTAL) == (
        "pgbackrest",
        "--stanza=main",
        "--type=incr",
        "backup",
    )

    walg = _worker(
        FakeRunner(),
        tool=BackupTool.WALG,
        pgdata="/var/lib/postgresql/data",
        binary="/usr/local/bin/wal-g",
    )
    assert walg.build_command(BackupKind.INCREMENTAL) == (
        "/usr/local/bin/wal-g",
        "backup-push",
        "/var/lib/postgresql/data",
    )
    assert walg.build_command(BackupKind.FULL) == (
        "/usr/local/bin/wal-g",
        "backup-push",
        "/var/lib/postgresql/data",
    )


def test_pg_dump_builds_command_and_verifies_latest_dump(tmp_path: Path) -> None:
    import asyncio

    dump_dir = tmp_path / "backups"
    dump_dir.mkdir()
    (dump_dir / "duco-20261229-120000.dump").write_bytes(b"dump")
    runner = FakeRunner(
        result=CommandResult(returncode=0, stdout="Table public.users", stderr="\n")
    )
    worker = BackupWorker(
        tool=BackupTool.PGDUMP,
        runner=runner,
        database_url="postgresql://duco:secret@db/duco",
        backup_dir=dump_dir,
        clock=lambda: TUESDAY,
    )
    command = worker.build_command(BackupKind.FULL)
    assert command[:3] == (
        "pg_dump",
        "--format=custom",
        f"--file={dump_dir / 'duco-20261229-120000.dump'}",
    )
    assert "postgresql://duco:secret@db/duco" not in worker._redacted_command(command)

    outcome = asyncio.run(worker.verify_restore())
    assert outcome is not None
    assert outcome.succeeded is True
    assert runner.commands[-1] == (
        "pg_restore",
        "--list",
        str(dump_dir / "duco-20261229-120000.dump"),
    )


def test_pg_dump_keeps_password_out_of_command_and_outcome(tmp_path: Path) -> None:
    import asyncio

    captured_env: list[dict[str, str] | None] = []

    class EnvRunner:
        async def run(self, command: Sequence[str]) -> CommandResult:
            return CommandResult(returncode=0, stdout="", stderr="")

        async def run_with_env(
            self,
            command: Sequence[str],
            env: object,
        ) -> CommandResult:
            del command
            captured_env.append(dict(env))  # type: ignore[arg-type]
            return CommandResult(returncode=0, stdout="", stderr="")

    worker = BackupWorker(
        tool=BackupTool.PGDUMP,
        runner=EnvRunner(),
        database_url="postgresql://duco:supersecret@db/duco",
        backup_dir=tmp_path,
        clock=lambda: TUESDAY,
    )
    command = worker.build_command(BackupKind.FULL)
    assert "supersecret" not in " ".join(command)
    outcome = asyncio.run(worker.run_once(kind=BackupKind.FULL))
    assert outcome is not None
    assert outcome.succeeded is True
    assert "supersecret" not in " ".join(outcome.command)
    assert captured_env == [{"PGPASSWORD": "supersecret"}]


def test_walg_requires_pgdata_before_running() -> None:
    worker = _worker(FakeRunner(), tool=BackupTool.WALG)

    with pytest.raises(ValueError, match="pgdata"):
        worker.build_command(BackupKind.FULL)


async def test_backup_run_once_uses_planned_kind_and_returns_outcome() -> None:
    runner = FakeRunner()
    worker = _worker(runner, now=SUNDAY)

    outcome = await worker.run_once()

    assert isinstance(outcome, BackupOutcome)
    assert outcome.kind is BackupKind.FULL
    assert outcome.succeeded is True
    assert runner.commands == [("pgbackrest", "--stanza=duco", "--type=full", "backup")]


async def test_backup_run_once_allows_explicit_kind_and_reports_failure() -> None:
    runner = FakeRunner(result=CommandResult(returncode=2, stdout="", stderr="repo unavailable"))
    worker = _worker(runner, now=SUNDAY)

    outcome = await worker.run_once(kind=BackupKind.INCREMENTAL)

    assert outcome is not None
    assert outcome.kind is BackupKind.INCREMENTAL
    assert outcome.succeeded is False
    assert outcome.returncode == 2
    assert outcome.stderr == "repo unavailable"
    assert runner.commands == [("pgbackrest", "--stanza=duco", "--type=incr", "backup")]


async def test_backup_run_once_returns_none_when_runner_raises() -> None:
    worker = _worker(FakeRunner(error=OSError("binary missing")))

    assert await worker.run_once() is None


def test_backup_worker_validates_configuration() -> None:
    with pytest.raises(ValueError, match="stanza"):
        _worker(FakeRunner(), stanza="")
    with pytest.raises(ValueError, match="stanza"):
        _worker(FakeRunner(), stanza="bad\nstanza")
    with pytest.raises(ValueError, match="binary"):
        _worker(FakeRunner(), binary=" ")
    with pytest.raises(ValueError, match="pgdata"):
        _worker(FakeRunner(), pgdata=" ")
    with pytest.raises(ValueError, match="interval"):
        _worker(FakeRunner(), interval_seconds=0)
    with pytest.raises(ValueError, match="timeout"):
        SubprocessBackupRunner(timeout_seconds=0)


async def test_backup_worker_stops_immediately_when_event_is_set() -> None:
    runner = FakeRunner()
    worker = _worker(runner, interval_seconds=0.01)
    stop = asyncio.Event()
    stop.set()

    await worker.run_forever(stop)

    assert runner.commands == []


async def test_subprocess_runner_captures_output_and_exit_code() -> None:
    runner = SubprocessBackupRunner(timeout_seconds=5)

    success = await runner.run(
        [sys.executable, "-c", "import sys; print('ok'); sys.stderr.write('warn')"]
    )
    failure = await runner.run([sys.executable, "-c", "raise SystemExit(3)"])

    assert success.returncode == 0
    assert success.stdout.strip() == "ok"
    assert success.stderr == "warn"
    assert failure.returncode == 3


def test_backup_settings_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = BackupSettings(_env_file=None)
    assert defaults.backup_tool == "pgbackrest"
    assert defaults.backup_stanza == "duco"
    assert defaults.backup_pgdata is None
    assert defaults.backup_binary is None

    monkeypatch.setenv("BACKUP_TOOL", "wal-g")
    monkeypatch.setenv("BACKUP_STANZA", "prod")
    monkeypatch.setenv("BACKUP_PGDATA", "/var/lib/postgresql/data")
    monkeypatch.setenv("BACKUP_BINARY", "/usr/local/bin/wal-g")
    configured = BackupSettings(_env_file=None)
    assert configured.backup_tool == "wal-g"
    assert configured.backup_stanza == "prod"
    assert configured.backup_pgdata == "/var/lib/postgresql/data"
    assert configured.backup_binary == "/usr/local/bin/wal-g"


def test_backup_settings_reject_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKUP_STANZA", " bad ")
    with pytest.raises(ValueError, match="BACKUP_STANZA"):
        BackupSettings(_env_file=None)

    monkeypatch.setenv("BACKUP_STANZA", "duco")
    monkeypatch.setenv("BACKUP_PGDATA", " ")
    with pytest.raises(ValueError, match="backup paths"):
        BackupSettings(_env_file=None)


def test_restore_command_builders() -> None:
    target = Path("restore-target")
    pgbackrest = _worker(FakeRunner(), stanza="main")
    assert pgbackrest.build_restore_command(target) == (
        "pgbackrest",
        "--stanza=main",
        "--pg1-path=restore-target",
        "restore",
    )
    walg = _worker(FakeRunner(), tool=BackupTool.WALG, binary="/bin/wal-g")
    assert walg.build_restore_command(target) == (
        "/bin/wal-g",
        "backup-fetch",
        "restore-target",
        "LATEST",
    )


async def test_verify_restore_succeeds_when_restore_produces_pg_version(
    tmp_path: Path,
) -> None:
    target = tmp_path / "restore"
    runner = FakeRunner(
        on_run=lambda command: (target / "PG_VERSION").write_text(
            "17\n",
            encoding="utf-8",
        )
    )
    worker = _worker(runner)

    outcome = await worker.verify_restore(target_dir=target)

    assert outcome is not None
    assert outcome.succeeded is True
    assert outcome.pg_version_found is True
    assert outcome.target_dir == target
    assert runner.commands == [("pgbackrest", "--stanza=duco", f"--pg1-path={target}", "restore")]


async def test_verify_restore_rejects_failed_or_nonempty_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "empty"
    runner = FakeRunner(result=CommandResult(returncode=1, stdout="", stderr="restore failed"))
    worker = _worker(runner)

    outcome = await worker.verify_restore(target_dir=target)
    assert outcome is not None
    assert outcome.succeeded is False
    assert outcome.pg_version_found is False

    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "file").write_text("x", encoding="utf-8")
    assert await worker.verify_restore(target_dir=nonempty) is None
    assert (
        await _worker(FakeRunner(error=OSError("binary missing"))).verify_restore(
            target_dir=tmp_path / "new"
        )
        is None
    )


async def test_verify_restore_cleans_up_temporary_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    temp_target = tmp_path / "scratch"
    monkeypatch.setattr(tasks_tempfile(), "mkdtemp", lambda **kwargs: str(temp_target))
    temp_target.mkdir()
    runner = FakeRunner(
        on_run=lambda command: (temp_target / "PG_VERSION").write_text(
            "17\n",
            encoding="utf-8",
        )
    )
    worker = _worker(runner)

    outcome = await worker.verify_restore()

    assert outcome is not None
    assert outcome.succeeded is True
    assert not temp_target.exists()


def test_backup_parser_defaults_and_kind_choices() -> None:
    parser = build_parser()
    args = parser.parse_args([])
    assert args.once is False
    assert args.kind == "auto"
    assert args.interval == 86400.0
    assert args.tool is None
    assert args.restore_check is False
    assert args.restore_target is None

    selected = parser.parse_args(["--tool", "wal-g", "--kind", "full"])
    assert selected.tool == "wal-g"
    assert selected.kind == "full"
