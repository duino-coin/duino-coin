"""Atomic management of legacy moderation text lists (jail/whitelist files)."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path

from duco_server.domain.accounts import validate_username


@dataclass(frozen=True, slots=True)
class ModerationFiles:
    """Paths to legacy jailed and whitelist text files."""

    jailed_file: Path = Path("config/jailed.txt")
    whitelist_ips_file: Path = Path("config/whitelisted.txt")
    whitelist_usernames_file: Path = Path("config/whitelistedUsernames.txt")

    def list_jailed(self) -> tuple[str, ...]:
        return _read_lines(self.jailed_file)

    def list_whitelisted_ips(self) -> tuple[str, ...]:
        return _read_lines(self.whitelist_ips_file)

    def list_whitelisted_usernames(self) -> tuple[str, ...]:
        return _read_lines(self.whitelist_usernames_file)

    def add_jailed(self, username: str) -> bool:
        validated = validate_username(username)
        return _add_value(self.jailed_file, validated)

    def remove_jailed(self, username: str) -> bool:
        validated = validate_username(username)
        return _remove_value(self.jailed_file, validated)

    def add_whitelisted_ip(self, ip: str) -> bool:
        validated = str(ip_address(ip.strip()))
        return _add_value(self.whitelist_ips_file, validated)

    def remove_whitelisted_ip(self, ip: str) -> bool:
        validated = str(ip_address(ip.strip()))
        return _remove_value(self.whitelist_ips_file, validated)

    def add_whitelisted_username(self, username: str) -> bool:
        validated = validate_username(username)
        return _add_value(self.whitelist_usernames_file, validated)

    def remove_whitelisted_username(self, username: str) -> bool:
        validated = validate_username(username)
        return _remove_value(self.whitelist_usernames_file, validated)


def _read_lines(path: Path) -> tuple[str, ...]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    values: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        value = line.strip()
        if not value or value.startswith("#") or value in seen:
            continue
        values.append(value)
        seen.add(value)
    return tuple(values)


def _write_lines(path: Path, values: tuple[str, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(f"{value}\n" for value in values)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def _add_value(path: Path, value: str) -> bool:
    existing = _read_lines(path)
    if value in existing:
        return False
    _write_lines(path, (*existing, value))
    return True


def _remove_value(path: Path, value: str) -> bool:
    existing = _read_lines(path)
    if value not in existing:
        return False
    _write_lines(path, tuple(item for item in existing if item != value))
    return True
