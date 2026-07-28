"""Async database access.

Three helpers instead of an ORM. The queries in this project are read-heavy
and hand-written for a reason — an ORM would hide the index usage that the
performance targets depend on.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker | None = None


def init_engine() -> AsyncEngine:
    global _engine, _session_factory
    if _engine is None:
        settings = get_settings()
        _engine = create_async_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,       # survives Neon dropping idle connections
            echo=False,
        )
        _session_factory = async_sessionmaker(_engine, expire_on_commit=False)
        logger.info("Database engine initialised")
    return _engine


async def close_engine() -> None:
    global _engine
    if _engine is not None:
        await _engine.dispose()
        _engine = None


@asynccontextmanager
async def session():
    if _session_factory is None:
        init_engine()
    async with _session_factory() as s:  # type: ignore[misc]
        yield s


async def fetch_all(stmt, params: dict[str, Any] | None = None) -> list[dict]:
    async with session() as s:
        result = await s.execute(stmt, params or {})
        return [dict(row) for row in result.mappings()]


async def fetch_one(stmt, params: dict[str, Any] | None = None) -> dict | None:
    async with session() as s:
        result = await s.execute(stmt, params or {})
        row = result.mappings().first()
        return dict(row) if row else None


async def execute(stmt, params: dict[str, Any] | None = None) -> None:
    async with session() as s:
        await s.execute(stmt, params or {})
        await s.commit()
