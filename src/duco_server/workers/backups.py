"""PITR backup orchestration with pgBackRest or WAL-G."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol
from urllib.parse import unquote, urlsplit, urlunsplit

from duco_server.config import get_backup_settings

logger = logging.getLogger(__name__)

DEFAULT_BACKUP_INTERVAL_SECONDS: Final = 24 * 60 * 60.0
DEFAULT_BACKUP_TIMEOUT_SECONDS: Final = 60 * 60.0


class BackupTool(StrEnum):
    """Supported PostgreSQL backup tools."""

    PGBACKREST = "pgbackrest"
    WALG = "wal-g"
    PGDUMP = "pg_dump"


class BackupKind(StrEnum):
    """Backup type passed to pgBackRest; WAL-G derives deltas from configuration."""

    FULL = "full"
    INCREMENTAL = "incr"


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Captured output of one backup subprocess."""

    returncode: int
    stdout: str
    stderr: str


class BackupRunner(Protocol):
    """Executes a backup command without invoking a shell."""

    async def run(self, command: Sequence[str]) -> CommandResult: ...


@dataclass(frozen=True, slots=True)
class SubprocessBackupRunner:
    """Run backup binaries with asyncio subprocess exec and a timeout."""

    timeout_seconds: float = DEFAULT_BACKUP_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("backup timeout must be positive")

    async def run(self, command: Sequence[str]) -> CommandResult:
        """Execute the command argument vector, killing it after the timeout."""
        return await self.run_with_env(command, None)

    async def run_with_env(
        self,
        command: Sequence[str],
        env: Mapping[str, str] | None,
    ) -> CommandResult:
        """Execute the command with optional extra environment variables."""
        merged_env = None
        if env:
            merged_env = dict(os.environ)
            merged_env.update(env)
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=merged_env,
        )
        try:
            raw_stdout, raw_stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=self.timeout_seconds,
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
        returncode = process.returncode if process.returncode is not None else 1
        return CommandResult(
            returncode=returncode,
            stdout=(raw_stdout or b"").decode("utf-8", errors="replace"),
            stderr=(raw_stderr or b"").decode("utf-8", errors="replace"),
        )


@dataclass(frozen=True, slots=True)
class BackupOutcome:
    """Result of one scheduled or manual backup run."""

    kind: BackupKind
    command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def succeeded(self) -> bool:
        """Return whether the backup command exited successfully."""
        return self.returncode == 0


@dataclass(frozen=True, slots=True)
class RestoreCheckOutcome:
    """Result of restoring the latest backup into a scratch target directory."""

    command: tuple[str, ...]
    target_dir: Path
    returncode: int
    stdout: str
    stderr: str
    pg_version_found: bool

    @property
    def succeeded(self) -> bool:
        """Return whether restore exited cleanly and produced a PostgreSQL data dir."""
        return self.returncode == 0 and self.pg_version_found


@dataclass(frozen=True, slots=True)
class BackupWorker:
    """Plan weekly full/daily incremental PITR backups and run the tool."""

    tool: BackupTool
    runner: BackupRunner
    stanza: str = "duco"
    pgdata: str | None = None
    binary: str | None = None
    interval_seconds: float = DEFAULT_BACKUP_INTERVAL_SECONDS
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    database_url: str | None = None
    backup_dir: Path = Path("/backups")
    retention_days: int = 14

    def __post_init__(self) -> None:
        _validate_single_line(self.stanza, "stanza")
        if self.binary is not None:
            _validate_single_line(self.binary, "binary")
        if self.pgdata is not None and not self.pgdata.strip():
            raise ValueError("pgdata must not be empty")
        if self.interval_seconds <= 0:
            raise ValueError("backup interval must be positive")
        if self.retention_days <= 0:
            raise ValueError("backup retention days must be positive")

    def plan_kind(self, now: datetime | None = None) -> BackupKind:
        """Choose a full backup on Sundays and an incremental backup otherwise."""
        current = self.clock() if now is None else now
        return BackupKind.FULL if current.weekday() == 6 else BackupKind.INCREMENTAL

    def build_command(self, kind: BackupKind) -> tuple[str, ...]:
        """Build the argv tuple for the configured backup tool."""
        binary = self.binary or self.tool.value
        if self.tool is BackupTool.PGBACKREST:
            return (
                binary,
                f"--stanza={self.stanza}",
                f"--type={kind.value}",
                "backup",
            )
        if self.tool is BackupTool.PGDUMP:
            if not self.database_url:
                raise ValueError("database_url is required for pg_dump backups")
            timestamp = self.clock().astimezone(UTC).strftime("%Y%m%d-%H%M%S")
            target = self.backup_dir / f"duco-{timestamp}.dump"
            safe_url, _ = _database_url_without_password(self.database_url)
            return (
                self.binary or "pg_dump",
                "--format=custom",
                f"--file={target}",
                safe_url,
            )
        if self.pgdata is None:
            raise ValueError("pgdata is required for wal-g backups")
        return (binary, "backup-push", self.pgdata)

    def build_restore_command(self, target_dir: Path) -> tuple[str, ...]:
        """Build the argv tuple to restore the latest backup into target_dir."""
        if self.pgdata is not None and not self.pgdata.strip():
            raise ValueError("pgdata must not be empty")
        binary = self.binary or self.tool.value
        if self.tool is BackupTool.PGBACKREST:
            return (
                binary,
                f"--stanza={self.stanza}",
                f"--pg1-path={target_dir}",
                "restore",
            )
        if self.tool is BackupTool.PGDUMP:
            return (self.binary or "pg_restore", "--list", str(target_dir))
        return (binary, "backup-fetch", str(target_dir), "LATEST")

    def _redacted_command(self, command: tuple[str, ...]) -> str:
        return " ".join(command)

    def _pg_dump_env(self) -> Mapping[str, str] | None:
        if self.tool is not BackupTool.PGDUMP or not self.database_url:
            return None
        _, password = _database_url_without_password(self.database_url)
        if not password:
            return None
        return {"PGPASSWORD": password}

    async def _run_command(self, command: tuple[str, ...]) -> CommandResult:
        env = self._pg_dump_env()
        run_with_env = getattr(self.runner, "run_with_env", None)
        if env is not None and callable(run_with_env):
            result: CommandResult = await run_with_env(command, env)
            return result
        return await self.runner.run(command)

    async def _prune_old_dumps(self) -> int:
        if self.tool is not BackupTool.PGDUMP or not self.backup_dir.is_dir():
            return 0
        cutoff = time.time() - self.retention_days * 86400
        removed = 0
        for path in self.backup_dir.glob("duco-*.dump"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                logger.warning("failed to prune old dump %s", path, exc_info=True)
        if removed:
            logger.info("pruned %d old pg_dump file(s)", removed)
        return removed

    async def verify_restore(
        self,
        *,
        target_dir: Path | None = None,
    ) -> RestoreCheckOutcome | None:
        """Restore the latest backup to a scratch dir and verify PG_VERSION exists."""
        if self.tool is BackupTool.PGDUMP:
            return await self._verify_pg_dump()
        cleanup = target_dir is None
        if target_dir is None:
            target = Path(tempfile.mkdtemp(prefix="duco-restore-check-"))
        else:
            target = target_dir
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError:
                logger.exception("failed to create restore target %s", target)
                return None
            if any(target.iterdir()):
                logger.warning("restore target %s is not empty", target)
                return None
        try:
            command = self.build_restore_command(target)
            result = await self.runner.run(command)
            pg_version_found = (target / "PG_VERSION").is_file()
        except Exception:
            logger.exception("restore verification failed")
            return None
        finally:
            if cleanup:
                shutil.rmtree(target, ignore_errors=True)
        outcome = RestoreCheckOutcome(
            command=command,
            target_dir=target,
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            pg_version_found=pg_version_found,
        )
        if outcome.succeeded:
            logger.info("restore verification succeeded: %s", self._redacted_command(command))
        else:
            logger.error(
                "restore verification failed (exit=%d, pg_version=%s): %s",
                result.returncode,
                pg_version_found,
                result.stderr.strip(),
            )
        return outcome

    async def _verify_pg_dump(self) -> RestoreCheckOutcome | None:
        files = sorted(self.backup_dir.glob("*.dump")) if self.backup_dir.is_dir() else []
        if not files:
            logger.error("pg_dump restore verification failed: no dump files found")
            return None
        latest = files[-1]
        command = (self.binary or "pg_restore", "--list", str(latest))
        try:
            result = await self.runner.run(command)
        except Exception:
            logger.exception("pg_dump restore verification failed")
            return None
        pg_version_found = result.returncode == 0 and bool(result.stdout.strip())
        outcome = RestoreCheckOutcome(
            command=command,
            target_dir=self.backup_dir,
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            pg_version_found=pg_version_found,
        )
        if outcome.succeeded:
            logger.info("restore verification succeeded: %s", " ".join(command))
        else:
            logger.error(
                "restore verification failed (exit=%d): %s",
                result.returncode,
                result.stderr.strip(),
            )
        return outcome

    async def run_once(self, *, kind: BackupKind | None = None) -> BackupOutcome | None:
        """Run one backup, returning None when execution could not be started."""
        selected = self.plan_kind() if kind is None else kind
        try:
            command = self.build_command(selected)
            result = await self._run_command(command)
        except Exception:
            logger.exception("backup execution failed")
            return None
        outcome = BackupOutcome(
            kind=selected,
            command=command,
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
        )
        if outcome.succeeded:
            logger.info("backup succeeded: %s", self._redacted_command(command))
            await self._prune_old_dumps()
        else:
            logger.error(
                "backup failed with exit code %d: %s: %s",
                result.returncode,
                self._redacted_command(command),
                result.stderr.strip(),
            )
        return outcome

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Run backups periodically until the stop event is set."""
        stop = stop_event or asyncio.Event()
        while not stop.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval_seconds)
            except TimeoutError:
                continue


def _database_url_without_password(url: str) -> tuple[str, str | None]:
    """Return a connection URL with the password removed plus the raw password."""
    parsed = urlsplit(url)
    if parsed.password is None:
        return url, None
    userinfo, separator, hostpart = parsed.netloc.rpartition("@")
    if not separator:
        return url, None
    username = userinfo.split(":", 1)[0] if ":" in userinfo else userinfo
    safe_netloc = f"{username}@{hostpart}"
    safe_url = urlunsplit((parsed.scheme, safe_netloc, parsed.path, parsed.query, parsed.fragment))
    return safe_url, unquote(parsed.password)


def _validate_single_line(value: str, name: str) -> None:
    if (
        not value
        or value.strip() != value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError(f"{name} must be a non-empty single line")


def build_parser() -> argparse.ArgumentParser:
    """Build the backup worker argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m duco_server.workers.backups",
        description="Run weekly full and daily incremental PostgreSQL PITR backups.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run one backup cycle and exit",
    )
    parser.add_argument(
        "--restore-check",
        action="store_true",
        help="restore the latest backup into a scratch directory and verify it",
    )
    parser.add_argument(
        "--restore-target",
        type=Path,
        default=None,
        help="optional empty target directory for --restore-check",
    )
    parser.add_argument(
        "--kind",
        choices=("auto", "full", "incr"),
        default="auto",
        help="backup type (auto: full on Sunday, incremental otherwise)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_BACKUP_INTERVAL_SECONDS,
        help="seconds between backup cycles in continuous mode",
    )
    parser.add_argument(
        "--tool",
        choices=("pgbackrest", "wal-g", "pg_dump"),
        default=None,
        help="backup tool (overrides BACKUP_TOOL)",
    )
    parser.add_argument(
        "--stanza",
        default=None,
        help="pgBackRest stanza (overrides BACKUP_STANZA)",
    )
    parser.add_argument(
        "--pgdata",
        default=None,
        help="PostgreSQL data directory for wal-g (overrides BACKUP_PGDATA)",
    )
    parser.add_argument(
        "--binary",
        default=None,
        help="path to the backup binary (overrides BACKUP_BINARY)",
    )
    return parser


async def run_backup_worker(args: argparse.Namespace) -> int:
    """Run one backup or the periodic scheduler using environment defaults."""
    from duco_server.config import get_admin_settings

    settings = get_backup_settings()
    admin_settings = get_admin_settings()
    tool = BackupTool(args.tool) if args.tool is not None else BackupTool(settings.backup_tool)
    worker = BackupWorker(
        tool=tool,
        runner=SubprocessBackupRunner(),
        stanza=args.stanza if args.stanza is not None else settings.backup_stanza,
        pgdata=args.pgdata if args.pgdata is not None else settings.backup_pgdata,
        binary=args.binary if args.binary is not None else settings.backup_binary,
        interval_seconds=args.interval,
        database_url=admin_settings.database_url,
        backup_dir=Path(settings.backup_dir),
        retention_days=settings.backup_retention_days,
    )
    if args.restore_check:
        restore_outcome = await worker.verify_restore(
            target_dir=args.restore_target,
        )
        return 0 if restore_outcome is not None and restore_outcome.succeeded else 1
    if args.once:
        kind = None if args.kind == "auto" else BackupKind(args.kind)
        outcome = await worker.run_once(kind=kind)
        return 0 if outcome is not None and outcome.succeeded else 1
    await worker.run_forever()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and run the backup worker."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(run_backup_worker(args))


if __name__ == "__main__":
    raise SystemExit(main())
