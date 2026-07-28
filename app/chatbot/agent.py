"""The agent loop.

Flow for one turn::

    screen input
      -> enforce budget
      -> load history + rolling summary
      -> [ call model -> execute tools -> feed results back ] until no tool use
      -> check output
      -> persist turn, record spend

Streaming is event-based rather than raw token passthrough so the UI can show
tool activity ("Reading backtest results…") while the model works. That
matters more than it sounds: a turn with four tool calls takes several
seconds, and a blank box for several seconds reads as broken.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any, AsyncIterator

from app.chatbot import repository as repo
from app.chatbot.guardrails import (Budget, BudgetExceeded, DEFAULT_BUDGET,
                                    check_output, enforce_budget,
                                    record_spend, screen_input)
from app.chatbot.prompts import (CONTEXT_TEMPLATE, REFUSAL_FALLBACK,
                                 SUMMARY_PROMPT, SYSTEM_PROMPT)
from app.chatbot.tools import TOOL_SCHEMAS, execute_tool

logger = logging.getLogger(__name__)

MODEL_MAIN = "claude-sonnet-4-6"
MODEL_CHEAP = "claude-haiku-4-5-20251001"  # summarisation only
MAX_TOKENS = 2_000
HISTORY_TURNS = 12  # older turns live in the rolling summary


@dataclass
class TurnResult:
    text: str
    tool_calls: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    blocked: bool = False


@dataclass
class StreamEvent:
    """One SSE frame. `type` is one of: token, tool_start, tool_end, done, error."""

    type: str
    data: dict[str, Any]

    def to_sse(self) -> str:
        return f"event: {self.type}\ndata: {json.dumps(self.data, default=str)}\n\n"


class Agent:
    """Owns one conversation. Construct per request; state lives in Postgres."""

    def __init__(self, llm, redis, conversation_id: str, user_id: str,
                 budget: Budget = DEFAULT_BUDGET):
        self.llm = llm
        self.redis = redis
        self.conversation_id = conversation_id
        self.user_id = user_id
        self.budget = budget

    # ------------------------------------------------------------------ #
    # context
    # ------------------------------------------------------------------ #

    async def _build_system(self, ticker: str | None) -> list[dict[str, Any]]:
        """System prompt as two blocks so the static half can be cached.

        The provider caches on an exact prefix match, so the volatile context
        must come second or the cache never hits. Roughly a 90% discount on
        the system prompt for every turn after the first.
        """
        status = await repo.pipeline_status(ticker)
        watchlist = await repo.user_watchlist(self.user_id)
        context = CONTEXT_TEMPLATE.format(
            today=date.today().isoformat(),
            ticker=ticker or "none selected",
            watchlist=", ".join(watchlist) if watchlist else "empty",
            prices_through=status.get("prices_through", "unknown"),
            news_through=status.get("news_through", "unknown"),
        )
        return [
            {"type": "text", "text": SYSTEM_PROMPT,
             "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": context},
        ]

    async def _load_history(self) -> list[dict[str, Any]]:
        summary = await repo.conversation_summary(self.conversation_id)
        turns = await repo.recent_turns(self.conversation_id, HISTORY_TURNS)

        messages: list[dict[str, Any]] = []
        if summary:
            messages.append({
                "role": "user",
                "content": f"[Earlier in this conversation: {summary}]",
            })
        messages.extend(turns)
        return messages

    # ------------------------------------------------------------------ #
    # non-streaming
    # ------------------------------------------------------------------ #

    async def run(self, message: str, ticker: str | None = None) -> TurnResult:
        screening = screen_input(message)
        if not screening.allowed:
            return TurnResult(text=screening.reason or "Message rejected.", blocked=True)

        try:
            await enforce_budget(self.redis, self.user_id, self.budget)
        except BudgetExceeded as exc:
            return TurnResult(text=str(exc), blocked=True)

        if "possible_injection" in screening.flags:
            logger.warning("Injection flag on conversation %s", self.conversation_id)

        system = await self._build_system(ticker)
        messages = await self._load_history()
        messages.append({"role": "user", "content": message})

        called: list[str] = []
        tokens_in = tokens_out = 0

        for iteration in range(self.budget.max_tool_iterations):
            response = await self.llm.messages.create(
                model=MODEL_MAIN,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=messages,
                tools=TOOL_SCHEMAS,
            )
            tokens_in += response.usage.input_tokens
            tokens_out += response.usage.output_tokens

            if response.stop_reason != "tool_use":
                break

            messages.append({"role": "assistant", "content": response.content})
            results = []
            for block in response.content:
                if getattr(block, "type", None) != "tool_use":
                    continue
                called.append(block.name)
                logger.info("tool %s %s", block.name, block.input)
                results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": await execute_tool(block.name, block.input),
                })
            messages.append({"role": "user", "content": results})
        else:
            logger.warning("Tool iteration cap hit on %s", self.conversation_id)

        text = "".join(b.text for b in response.content
                       if getattr(b, "type", None) == "text").strip()

        clean, matched = check_output(text)
        if not clean:
            logger.error("Output guardrail tripped on %r", matched)
            text = REFUSAL_FALLBACK

        await record_spend(self.redis, self.user_id, tokens_in + tokens_out)
        await repo.save_turn(self.conversation_id, message, text, called,
                             tokens_in, tokens_out)
        await self._maybe_summarise()

        return TurnResult(text, called, tokens_in, tokens_out)

    # ------------------------------------------------------------------ #
    # streaming
    # ------------------------------------------------------------------ #

    async def stream(self, message: str,
                     ticker: str | None = None) -> AsyncIterator[StreamEvent]:
        """Same loop, emitting SSE events including tool progress."""
        screening = screen_input(message)
        if not screening.allowed:
            yield StreamEvent("error", {"message": screening.reason})
            return

        try:
            await enforce_budget(self.redis, self.user_id, self.budget)
        except BudgetExceeded as exc:
            yield StreamEvent("error", {"message": str(exc)})
            return

        system = await self._build_system(ticker)
        messages = await self._load_history()
        messages.append({"role": "user", "content": message})

        called: list[str] = []
        collected: list[str] = []
        tokens_in = tokens_out = 0

        for _ in range(self.budget.max_tool_iterations):
            async with self.llm.messages.stream(
                model=MODEL_MAIN, max_tokens=MAX_TOKENS, system=system,
                messages=messages, tools=TOOL_SCHEMAS,
            ) as stream:
                async for text in stream.text_stream:
                    collected.append(text)
                    yield StreamEvent("token", {"text": text})
                response = await stream.get_final_message()

            tokens_in += response.usage.input_tokens
            tokens_out += response.usage.output_tokens

            if response.stop_reason != "tool_use":
                break

            messages.append({"role": "assistant", "content": response.content})
            results = []
            for block in response.content:
                if getattr(block, "type", None) != "tool_use":
                    continue
                called.append(block.name)
                yield StreamEvent("tool_start", {
                    "tool": block.name,
                    "label": _TOOL_LABELS.get(block.name, "Working…"),
                })
                result = await execute_tool(block.name, block.input)
                payload = json.loads(result)
                yield StreamEvent("tool_end", {
                    "tool": block.name, "ok": payload.get("ok", False),
                })
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": result})
            messages.append({"role": "user", "content": results})

        text = "".join(collected).strip()
        clean, matched = check_output(text)
        if not clean:
            yield StreamEvent("error", {
                "message": "Response replaced by the safety filter.",
                "replacement": REFUSAL_FALLBACK,
            })
            text = REFUSAL_FALLBACK

        await record_spend(self.redis, self.user_id, tokens_in + tokens_out)
        await repo.save_turn(self.conversation_id, message, text, called,
                             tokens_in, tokens_out)

        yield StreamEvent("done", {
            "tools_used": called,
            "tokens": {"input": tokens_in, "output": tokens_out},
        })

    # ------------------------------------------------------------------ #

    async def _maybe_summarise(self) -> None:
        """Compress old turns once history gets long. Uses the cheap model."""
        count = await repo.turn_count(self.conversation_id)
        if count <= HISTORY_TURNS or count % HISTORY_TURNS != 0:
            return

        turns = await repo.recent_turns(self.conversation_id, count)
        transcript = "\n".join(
            f"{t['role']}: {t['content'] if isinstance(t['content'], str) else ''}"
            for t in turns
        )
        response = await self.llm.messages.create(
            model=MODEL_CHEAP, max_tokens=300,
            system=SUMMARY_PROMPT,
            messages=[{"role": "user", "content": transcript[:20_000]}],
        )
        summary = "".join(b.text for b in response.content
                          if getattr(b, "type", None) == "text")
        await repo.save_summary(self.conversation_id, summary)


_TOOL_LABELS = {
    "search_securities": "Looking up the ticker…",
    "get_price_history": "Reading price history…",
    "get_indicators": "Reading technical indicators…",
    "get_forecast": "Reading the current forecast…",
    "get_backtest_scoreboard": "Reading backtest results…",
    "get_forecast_accuracy": "Checking past forecast accuracy…",
    "get_sentiment_summary": "Reading news sentiment…",
    "get_feature_importance": "Reading SHAP values…",
    "compare_securities": "Comparing securities…",
    "get_strategy_backtest": "Reading strategy performance…",
    "explain_metric": "Checking the glossary…",
    "get_pipeline_status": "Checking pipeline health…",
}
