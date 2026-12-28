"""Ensure every base module in the package is importable."""

import importlib
import pkgutil

import duco_server


def test_all_modules_import() -> None:
    prefix = f"{duco_server.__name__}."
    module_names = [module.name for module in pkgutil.walk_packages(duco_server.__path__, prefix)]
    assert module_names
    for module_name in module_names:
        importlib.import_module(module_name)
