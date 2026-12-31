"""Contract checks against the production REST API app.py and Server.py.

The production checkout is located through DUCO_PROD_APP or as a sibling
directory (../duino-coin-master-server). The test is skipped when it is absent.
"""

from __future__ import annotations

import ast
import os
import warnings
from pathlib import Path

import pytest

from duco_server.compat import Server

ENV_KEYS = {
    "DUCO_EMAIL",
    "DUCO_EMAIL_ALT",
    "DUCO_PASS",
    "HOSTNAME",
    "CAPTCHA_SECRET_KEY",
}

# Legacy Server.py allowed this password as a login override for any account.
# It is intentionally not part of the rewrite or its compatibility facade.
REMOVED_LEGACY_SYMBOLS = {"NodeS_Overide"}


def _prod_root() -> Path | None:
    override = os.environ.get("DUCO_PROD_APP")
    if override:
        path = Path(override)
        return path.parent if path.is_file() else path
    sibling = Path(__file__).resolve().parents[3] / "duino-coin-master-server"
    return sibling if sibling.is_dir() else None


def _prod_sources() -> tuple[Path, Path]:
    root = _prod_root()
    if root is None:
        pytest.skip("production duino-coin-master-server checkout not available")
    app = root / "app.py"
    server = root / "Server.py"
    if not app.is_file() or not server.is_file():
        pytest.skip("production app.py/Server.py not available")
    return app, server


def _parse(path: Path) -> ast.Module:
    source = path.read_text(encoding="utf-8")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source)


def _imported_server_symbols(app_path: Path) -> set[str]:
    tree = _parse(app_path)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "Server":
            for alias in node.names:
                imported.add(alias.name)
    return imported


def test_facade_exports_every_symbol_imported_by_prod_app() -> None:
    app_path, _ = _prod_sources()
    imported = _imported_server_symbols(app_path) - REMOVED_LEGACY_SYMBOLS

    assert imported
    missing = sorted(name for name in imported if not hasattr(Server, name))
    assert missing == []
    assert imported <= set(Server.__all__)
    for removed in REMOVED_LEGACY_SYMBOLS:
        assert not hasattr(Server, removed)
        assert removed not in Server.__all__


def test_facade_constants_match_prod_server_literals() -> None:
    app_path, server_path = _prod_sources()
    imported = _imported_server_symbols(app_path)
    tree = _parse(server_path)
    prod_literals: dict[str, str | int | float] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in imported:
                try:
                    value = ast.literal_eval(node.value)
                except (ValueError, SyntaxError):
                    continue
                if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                    prod_literals[target.id] = value
            if isinstance(target, ast.Name) and target.id == "CONFIG_BASE_DIR":
                try:
                    base = ast.literal_eval(node.value)
                except (ValueError, SyntaxError):
                    base = None
                if isinstance(base, str):
                    prod_literals["CONFIG_BASE_DIR"] = base
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in imported:
                source = ast.get_source_segment(server_path.read_text(encoding="utf-8"), node.value)
                if source and source.startswith("CONFIG_BASE_DIR +"):
                    continue
    for name, expected in prod_literals.items():
        if name in ENV_KEYS:
            continue
        actual = getattr(Server, name)
        assert actual == expected, f"{name}: facade={actual!r} prod={expected!r}"
        assert type(actual) is type(expected)


def test_facade_path_constants_match_prod_derived_paths() -> None:
    _, server_path = _prod_sources()
    tree = _parse(server_path)
    namespace: dict[str, object] = {}
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1):
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        name = target.id
        if not (
            name.startswith("CONFIG_") or name in {"DATABASE", "BLOCKCHAIN", "MINI_PROXY_CHAIN"}
        ):
            continue
        try:
            namespace[name] = ast.literal_eval(node.value)
        except (ValueError, SyntaxError):
            # Evaluate simple CONFIG_BASE_DIR + "..." expressions.
            if (
                isinstance(node.value, ast.BinOp)
                and isinstance(node.value.op, ast.Add)
                and isinstance(node.value.left, ast.Name)
                and node.value.left.id == "CONFIG_BASE_DIR"
                and isinstance(node.value.right, ast.Constant)
                and isinstance(node.value.right.value, str)
            ):
                namespace[name] = "config" + node.value.right.value
    checked = 0
    for name, expected in namespace.items():
        if not hasattr(Server, name):
            continue
        actual = getattr(Server, name)
        if isinstance(expected, str):
            assert actual == expected, f"{name}: facade={actual!r} prod={expected!r}"
            checked += 1
    assert checked >= 15


def test_facade_hooks_are_callable() -> None:
    app_path, _ = _prod_sources()
    for name in _imported_server_symbols(app_path):
        if name.startswith("protocol_") or name in {
            "alt_check",
            "acc_check",
            "user_exists",
            "email_exists",
            "get_warnings",
            "get_user_ips",
            "now",
            "temporary_ban",
            "perm_ban",
            "buy_finished_mail",
            "update_last_ip_use",
        }:
            assert callable(getattr(Server, name))
