"""csf-compatible firewall backend for legacy IP ban hooks (argv only, no shell)."""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from pathlib import Path
from typing import Final, Literal, Protocol

from duco_server.config import FirewallSettings, get_firewall_settings

logger = logging.getLogger(__name__)
IPAddress = IPv4Address | IPv6Address
BanKind = Literal["permanent", "temporary"]

DEFAULT_FIREWALL_TIMEOUT_SECONDS: Final = 10.0
DEFAULT_CSF_DENY_PATH: Final = Path("/etc/csf/csf.deny")
DEFAULT_CSF_TEMPBAN_PATH: Final = Path("/var/lib/csf/csf.tempban")
_TEMPBAN_COLON_RE: Final = re.compile(r"^(\d+):([^:]+)(?::(.*))?$")


class FirewallError(RuntimeError):
    """Firewall command failed or could not be started."""


class InvalidIPAddressError(FirewallError, ValueError):
    """The supplied firewall target is not a valid IP address."""


@dataclass(frozen=True, slots=True)
class FirewallCommandResult:
    """Captured output of one firewall subprocess."""

    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True, slots=True)
class FirewallBan:
    """One permanent or temporary csf ban entry."""

    target: str
    kind: BanKind
    reason: str = ""
    expires_at: datetime | None = None


class FirewallRunner(Protocol):
    """Executes one firewall argument vector without a shell."""

    def run(self, command: Sequence[str]) -> FirewallCommandResult: ...


@dataclass(frozen=True, slots=True)
class SubprocessFirewallRunner:
    """Run the firewall binary directly with subprocess.run (shell=False)."""

    timeout_seconds: float = DEFAULT_FIREWALL_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("firewall timeout must be positive")

    def run(self, command: Sequence[str]) -> FirewallCommandResult:
        """Execute the argument vector, capturing stdout/stderr with a timeout."""
        try:
            completed = subprocess.run(  # noqa: S603 - validated argv, shell=False
                list(command),
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise FirewallError(f"failed to execute firewall command: {exc}") from exc
        return FirewallCommandResult(
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
        )


class Firewall:
    """Ban/unban IPs through csf-compatible argv commands with IP validation."""

    def __init__(
        self,
        *,
        binary: str = "csf",
        whitelist_path: Path | str | None = None,
        deny_path: Path | str | None = None,
        tempban_path: Path | str | None = None,
        runner: FirewallRunner | None = None,
    ) -> None:
        if (
            not binary
            or binary.strip() != binary
            or any(ord(char) < 32 or ord(char) == 127 for char in binary)
        ):
            raise ValueError("firewall binary must be a non-empty single line")
        self._binary = binary
        self._whitelist_path = Path(whitelist_path) if whitelist_path is not None else None
        self._deny_path = Path(deny_path) if deny_path is not None else DEFAULT_CSF_DENY_PATH
        self._tempban_path = (
            Path(tempban_path) if tempban_path is not None else DEFAULT_CSF_TEMPBAN_PATH
        )
        self._runner = runner if runner is not None else SubprocessFirewallRunner()

    @classmethod
    def from_settings(cls, settings: FirewallSettings) -> Firewall:
        """Build a firewall backend from environment-backed settings."""
        return cls(
            binary=settings.firewall_binary,
            whitelist_path=settings.firewall_whitelist_path,
            deny_path=settings.firewall_deny_path,
            tempban_path=settings.firewall_tempban_path,
            runner=SubprocessFirewallRunner(settings.firewall_timeout_seconds),
        )

    @classmethod
    def from_environment(cls) -> Firewall:
        """Build a firewall backend from cached process settings."""
        return cls.from_settings(get_firewall_settings())

    def temporary_ban(self, ip: str) -> bool:
        """Temporarily ban an IP (`csf -td`), returning False for whitelisted IPs."""
        return self._ban(ip, flag="-td", description="temporarily banned")

    def perm_ban(self, ip: str) -> bool:
        """Permanently ban an IP (`csf -d`), returning False for whitelisted IPs."""
        return self._ban(ip, flag="-d", description="permanently banned")

    def unban(self, ip: str) -> bool:
        """Remove an IP/CIDR from both csf deny and temporary deny lists."""
        target = _parse_target(ip)
        results = [
            self._runner.run((self._binary, "--denyrm", target)),
            self._runner.run((self._binary, "--temprm", target)),
        ]
        successes = [result for result in results if result.returncode == 0]
        if not successes:
            detail = next(
                (
                    result.stderr.strip() or result.stdout.strip()
                    for result in results
                    if result.stderr.strip() or result.stdout.strip()
                ),
                "no output",
            )
            raise FirewallError(f"firewall unban failed: {detail}")
        for result in results:
            if result.returncode != 0:
                logger.warning(
                    "partial firewall unban for %s: exit code %s",
                    target,
                    result.returncode,
                )
        logger.info("IP %s unbanned", target)
        return True

    def list_bans(self) -> tuple[FirewallBan, ...]:
        """Read permanent and temporary csf deny files into one list."""
        entries: list[FirewallBan] = []
        entries.extend(_read_deny_file(self._deny_path))
        entries.extend(_read_tempban_file(self._tempban_path))
        entries.sort(key=lambda entry: (entry.kind != "permanent", entry.target))
        return tuple(entries)

    def _ban(self, ip: str, *, flag: str, description: str) -> bool:
        address = _parse_ip(ip)
        if self._is_whitelisted(address):
            logger.info("refusing to ban whitelisted IP %s", address)
            return False
        result = self._runner.run((self._binary, flag, str(address)))
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no output"
            raise FirewallError(
                f"firewall command failed with exit code {result.returncode}: {detail}"
            )
        logger.info("IP %s %s", address, description)
        return True

    def _is_whitelisted(self, address: IPAddress) -> bool:
        if self._whitelist_path is None:
            return False
        try:
            lines = self._whitelist_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise FirewallError(f"failed to read firewall whitelist: {exc}") from exc
        for line in lines:
            candidate = line.strip()
            if not candidate or candidate.startswith("#"):
                continue
            try:
                entry = ip_address(candidate)
            except ValueError:
                continue
            if entry == address:
                return True
        return False


def _parse_ip(ip: str) -> IPAddress:
    try:
        return ip_address(ip.strip())
    except (AttributeError, ValueError) as exc:
        raise InvalidIPAddressError("invalid IP address") from exc


def _parse_target(target: str) -> str:
    """Validate and normalize an IP address or CIDR target."""
    try:
        text = str(target).strip()
        if not text:
            raise ValueError("empty target")
        try:
            return str(ip_address(text))
        except ValueError:
            return str(ip_network(text, strict=False))
    except (AttributeError, ValueError) as exc:
        raise InvalidIPAddressError("invalid IP address") from exc


def _read_deny_file(path: Path) -> list[FirewallBan]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise FirewallError(f"failed to read firewall deny file: {exc}") from exc
    entries: list[FirewallBan] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.lower().startswith("include "):
            continue
        candidate, _, comment = line.partition("#")
        parts = candidate.strip().split(maxsplit=1)
        if not parts:
            continue
        target = _normalize_ban_target(parts[0])
        if target is None:
            continue
        reason = comment.strip()
        if not reason and len(parts) > 1:
            reason = parts[1].strip()
        entries.append(
            FirewallBan(
                target=target,
                kind="permanent",
                reason=reason or "csf.deny",
            )
        )
    return entries


def _read_tempban_file(path: Path) -> list[FirewallBan]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise FirewallError(f"failed to read firewall tempban file: {exc}") from exc
    entries: list[FirewallBan] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        expiry_token = ""
        target_token = ""
        reason = ""
        if "|" in line:
            parts = line.split("|")
            if len(parts) < 2:
                continue
            expiry_token = parts[0].strip()
            target_token = parts[1].strip()
            if len(parts) >= 6:
                reason = parts[5].strip()
            elif len(parts) >= 3:
                reason = parts[-1].strip()
        else:
            match = _TEMPBAN_COLON_RE.match(line)
            if match is None:
                continue
            expiry_token = match.group(1)
            target_token = match.group(2)
            reason = (match.group(3) or "").strip()
        target = _normalize_ban_target(target_token)
        if target is None:
            continue
        expires_at = _parse_expiry(expiry_token)
        entries.append(
            FirewallBan(
                target=target,
                kind="temporary",
                reason=reason or "csf.tempban",
                expires_at=expires_at,
            )
        )
    return entries


def _normalize_ban_target(target: str) -> str | None:
    try:
        value = target.strip()
        if not value:
            return None
        try:
            return str(ip_address(value))
        except ValueError:
            return str(ip_network(value, strict=False))
    except ValueError:
        return None


def _parse_expiry(value: str) -> datetime | None:
    if not value.isdigit():
        return None
    timestamp = int(value)
    if timestamp <= 0 or timestamp > 10**12:
        return None
    try:
        return datetime.fromtimestamp(timestamp, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
