"""Redis client. Used for sessions, response cache and token budgets."""

from __future__ import annotations

import logging

from redis.asyncio import Redis, from_url

from app.core.config import get_settings

logger = logging.getLogger(__name__)
_client: Redis | None = None


def get_client() -> Redis:
    global _client
    if _client is None:
        _client = from_url(get_settings().redis_url, decode_responses=True)
        logger.info("Redis client initialised")
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
