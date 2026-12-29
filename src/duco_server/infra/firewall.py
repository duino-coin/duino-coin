"""csf-compatible firewall backend for legacy IP ban hooks (argv only, no shell)."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from typing import Final, Protocol

from duco_server.config import FirewallSettings, get_firewall_settings

logger = logging.getLogger(__name__)
IPAddress = IPv4Address | IPv6Address

DEFAULT_FIREWALL_TIMEOUT_SECONDS: Final = 10.0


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
        self._runner = runner if runner is not None else SubprocessFirewallRunner()

    @classmethod
    def from_settings(cls, settings: FirewallSettings) -> Firewall:
        """Build a firewall backend from environment-backed settings."""
        return cls(
            binary=settings.firewall_binary,
            whitelist_path=settings.firewall_whitelist_path,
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
