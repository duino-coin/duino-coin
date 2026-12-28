"""Tests for pool registration validation."""

import pytest

from duco_server.domain.pools import (
    InvalidPoolHostError,
    InvalidPoolIdentifierError,
    InvalidPoolNameError,
    InvalidPoolPortError,
    PoolRegistrationRequest,
    build_pool_registration_request,
    validate_pool_identifier,
)


def test_validate_pool_identifier_accepts_valid_values() -> None:
    assert validate_pool_identifier("pool-1") == "pool-1"
    assert validate_pool_identifier("Pool_01.test") == "Pool_01.test"


@pytest.mark.parametrize("identifier", ["", "bad id", "bad/id", "a" * 65, "pool\n"])
def test_validate_pool_identifier_rejects_invalid_values(identifier: str) -> None:
    with pytest.raises(InvalidPoolIdentifierError, match="identifier"):
        validate_pool_identifier(identifier)


def test_build_pool_registration_request_normalizes_fields() -> None:
    request = build_pool_registration_request(
        identifier="pool-1",
        name="  Pool One  ",
        host="  pool.example  ",
        port=2811,
        hidden=True,
    )

    assert request == PoolRegistrationRequest(
        identifier="pool-1",
        name="Pool One",
        host="pool.example",
        port=2811,
        hidden=True,
    )


@pytest.mark.parametrize(
    ("kwargs", "error_type"),
    [
        ({"identifier": "bad id"}, InvalidPoolIdentifierError),
        ({"name": "   "}, InvalidPoolNameError),
        ({"name": "a" * 129}, InvalidPoolNameError),
        ({"name": "bad\nname"}, InvalidPoolNameError),
        ({"host": ""}, InvalidPoolHostError),
        ({"host": "bad host"}, InvalidPoolHostError),
        ({"host": "a" * 256}, InvalidPoolHostError),
        ({"port": 0}, InvalidPoolPortError),
        ({"port": 65536}, InvalidPoolPortError),
        ({"port": True}, InvalidPoolPortError),
    ],
)
def test_build_pool_registration_request_rejects_invalid_fields(
    kwargs: dict[str, object],
    error_type: type[ValueError],
) -> None:
    values: dict[str, object] = {
        "identifier": "pool-1",
        "name": "Pool One",
        "host": "pool.example",
        "port": 2811,
    }
    values.update(kwargs)

    with pytest.raises(error_type):
        build_pool_registration_request(**values)  # type: ignore[arg-type]
