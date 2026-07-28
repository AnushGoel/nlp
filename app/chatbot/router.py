"""Chat HTTP surface: SSE streaming, history, and conversation management."""

from __future__ import annotations

import logging
import uuid
from typing import Annotated, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from app.chatbot import repository as repo
from app.chatbot.agent import Agent
from app.chatbot.guardrails import (ANONYMOUS_BUDGET, DEFAULT_BUDGET,
                                    MAX_MESSAGE_CHARS)
from app.core.deps import CurrentUser, get_llm, get_redis

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/chat", tags=["chat"])

TICKER_PATTERN = r"^[A-Z][A-Z0-9.\-]{0,9}$"


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    conversation_id: uuid.UUID | None = None
    ticker: str | None = Field(default=None, pattern=TICKER_PATTERN)

    @field_validator("message")
    @classmethod
    def strip_message(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Message cannot be blank.")
        return cleaned


class ChatResponse(BaseModel):
    conversation_id: uuid.UUID
    message: str
    tools_used: list[str]
    tokens: dict[str, int]


async def _resolve_conversation(conversation_id: uuid.UUID | None,
                                user_id: str) -> uuid.UUID:
    """Return an owned conversation id, creating one if needed.

    The ownership check is the important line: without it, passing someone
    else's conversation id would read their history. Filter by user_id in
    the query, never in application logic after the fact.
    """
    if conversation_id is None:
        return await repo.create_conversation(user_id)

    owner = await repo.conversation_owner(conversation_id)
    if owner != user_id:
        # 404 rather than 403 so the endpoint does not confirm the id exists.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found.")
    return conversation_id


@router.post("", response_model=ChatResponse)
async def send_message(
    body: ChatRequest,
    user: CurrentUser,
    redis=Depends(get_redis),
    llm=Depends(get_llm),
) -> ChatResponse:
    """Non-streaming turn. Used by the eval harness and API clients."""
    conversation_id = await _resolve_conversation(body.conversation_id, user.id)
    budget = DEFAULT_BUDGET if user.is_authenticated else ANONYMOUS_BUDGET

    agent = Agent(llm, redis, str(conversation_id), user.id, budget)
    result = await agent.run(body.message, body.ticker)

    if result.blocked:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, result.text)

    return ChatResponse(
        conversation_id=conversation_id,
        message=result.text,
        tools_used=result.tool_calls,
        tokens={"input": result.input_tokens, "output": result.output_tokens},
    )


@router.post("/stream")
async def stream_message(
    body: ChatRequest,
    user: CurrentUser,
    redis=Depends(get_redis),
    llm=Depends(get_llm),
) -> StreamingResponse:
    """SSE stream. Emits token, tool_start, tool_end, done and error events."""
    conversation_id = await _resolve_conversation(body.conversation_id, user.id)
    budget = DEFAULT_BUDGET if user.is_authenticated else ANONYMOUS_BUDGET
    agent = Agent(llm, redis, str(conversation_id), user.id, budget)

    async def event_source() -> AsyncIterator[str]:
        yield f"event: start\ndata: {{\"conversation_id\": \"{conversation_id}\"}}\n\n"
        try:
            async for event in agent.stream(body.message, body.ticker):
                yield event.to_sse()
        except Exception:  # noqa: BLE001
            logger.exception("Stream failed for conversation %s", conversation_id)
            yield ('event: error\ndata: {"message": "The assistant hit an '
                   'error. The conversation is saved; try again."}\n\n')

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # stops nginx buffering the stream
            "Connection": "keep-alive",
        },
    )


@router.get("/conversations")
async def list_conversations(user: CurrentUser, limit: int = 20) -> list[dict]:
    return await repo.list_conversations(user.id, min(limit, 100))


@router.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: uuid.UUID, user: CurrentUser) -> dict:
    if await repo.conversation_owner(conversation_id) != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found.")
    return {
        "id": conversation_id,
        "messages": await repo.recent_turns(str(conversation_id), 200),
    }


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(conversation_id: uuid.UUID, user: CurrentUser) -> None:
    if await repo.conversation_owner(conversation_id) != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found.")
    await repo.delete_conversation(conversation_id)
