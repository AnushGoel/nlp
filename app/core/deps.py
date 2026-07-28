"""FastAPI dependencies: current user, redis, llm client.

Dev mode allows an anonymous pseudo-user so the API is usable before auth is
built. That path is disabled in production — see `_dev_user`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Cookie, Depends, HTTPException, status

from app.core.config import get_settings
from app.core.redis import get_client

SESSION_COOKIE = "sg_session"
DEV_USER_ID = "00000000-0000-0000-0000-000000000001"


@dataclass
class User:
    id: str
    email: str
    role: str = "user"

    @property
    def is_authenticated(self) -> bool:
        return self.role != "anonymous"


async def get_redis():
    return get_client()


async def get_llm():
    """Anthropic client. Imported lazily so the API boots without a key set."""
    settings = get_settings()
    if not settings.anthropic_api_key:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The assistant is unavailable — no ANTHROPIC_API_KEY is configured. "
            "Everything else on the site still works.",
        )
    from anthropic import AsyncAnthropic
    return AsyncAnthropic(api_key=settings.anthropic_api_key)


async def current_user(
    sg_session: Annotated[str | None, Cookie()] = None,
    redis=Depends(get_redis),
) -> User:
    settings = get_settings()

    if sg_session:
        data = await redis.hgetall(f"session:{sg_session}")
        if data:
            # Sliding expiry: active sessions stay alive.
            await redis.expire(f"session:{sg_session}",
                               settings.session_ttl_days * 86400)
            return User(id=data["user_id"], email=data["email"],
                        role=data.get("role", "user"))

    if not settings.is_prod:
        # Local development convenience. Never reachable in production.
        return User(id=DEV_USER_ID, email="dev@localhost", role="user")

    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in to continue.")


CurrentUser = Annotated[User, Depends(current_user)]
