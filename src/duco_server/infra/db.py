"""Asyncpg connection pool, transaction helpers and timeouts."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg  # type: ignore[import-untyped]

DEFAULT_MIN_POOL_SIZE = 5
DEFAULT_MAX_POOL_SIZE = 20
DEFAULT_COMMAND_TIMEOUT = 30.0


class Database:
    """Thin wrapper around an asyncpg connection pool."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @classmethod
    async def connect(
        cls,
        dsn: str,
        *,
        min_size: int = DEFAULT_MIN_POOL_SIZE,
        max_size: int = DEFAULT_MAX_POOL_SIZE,
        command_timeout: float = DEFAULT_COMMAND_TIMEOUT,
    ) -> "Database":
        """Create a connection pool and wrap it."""
        pool = await asyncpg.create_pool(
            dsn=dsn,
            min_size=min_size,
            max_size=max_size,
            command_timeout=command_timeout,
        )
        return cls(pool)

    async def close(self) -> None:
        """Close the underlying pool."""
        await self._pool.close()

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        """Acquire a connection from the pool."""
        async with self._pool.acquire() as connection:
            yield connection

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[asyncpg.Connection]:
        """Acquire a connection and run a transaction block on it."""
        async with self._pool.acquire() as connection, connection.transaction():
            yield connection
