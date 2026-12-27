from duco_server import __version__


def test_package_version() -> None:
    assert __version__ == "0.1.0"
