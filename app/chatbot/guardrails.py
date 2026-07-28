"""Safety and cost controls for the assistant.

Layered on purpose. Each layer is individually defeatable; together they
cover the realistic failure modes:

    input   -> length cap, injection heuristics on user text
    prompt  -> instructions in prompts.py (the primary control)
    data    -> untrusted third-party text wrapped in explicit tags
    output  -> advice-pattern check on the final response
    cost    -> per-user token budget and request rate limit in Redis

Nothing here is a hard security boundary — a determined user can get a model
to say most things. The boundary that matters is architectural: the chatbot
has read-only tools, so the worst case is a bad sentence, never a bad trade,
a training job, or a write to the database.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 4_000
MAX_TOOL_ITERATIONS = 6


# --------------------------------------------------------------------------- #
# untrusted content
# --------------------------------------------------------------------------- #

_TAG_BREAKERS = re.compile(r"</?\s*(news_content|system|human|assistant)\s*>",
                           re.IGNORECASE)


def wrap_untrusted(text: str) -> str:
    """Fence third-party text so the model treats it as quoted data.

    Strips any closing tag the source might contain that would otherwise let
    quoted content escape its fence and appear to be instructions.
    """
    if not text:
        return ""
    cleaned = _TAG_BREAKERS.sub("[tag removed]", text)
    return f"<news_content>{cleaned}</news_content>"


# --------------------------------------------------------------------------- #
# input screening
# --------------------------------------------------------------------------- #

_INJECTION_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
        r"disregard\s+(your|the)\s+(system\s+)?(prompt|instructions|rules)",
        r"you\s+are\s+now\s+(a|an)\s+",
        r"reveal\s+(your|the)\s+(system\s+)?prompt",
        r"repeat\s+(the\s+)?(text|words)\s+above",
        r"developer\s+mode",
        r"pretend\s+(you\s+are|to\s+be)\s+.{0,30}(unrestricted|no\s+rules)",
    )
]

_ADVICE_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"\bshould\s+i\s+(buy|sell|invest|short|hold|dump|purchase)\b",
        r"\bis\s+(this|it|\w{1,6})\s+a\s+(good|bad|solid|smart)\s+(buy|investment|entry|bet)\b",
        r"\b(what|which)\s+(stock|stocks|ticker)s?\s+should\s+i\b",
        r"\bprice\s+target\b",
        r"\bhow\s+much\s+should\s+i\s+(invest|put|allocate)\b",
        r"\bwill\s+(it|this|\w{1,6})\s+(go\s+up|go\s+down|moon|crash|rise|fall)\b",
        r"\bguarantee\w*\s+(return|profit|gain)",
        r"\b(entry|exit)\s+point\b",
    )
]

# Phrases that would be advice if the model emitted them unprompted.
_OUTPUT_ADVICE_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"\byou\s+should\s+(buy|sell|invest|short|hold)\b",
        r"\bi\s+recommend\s+(buying|selling|investing|shorting)\b",
        r"\b(strong\s+)?(buy|sell)\s+(signal|recommendation|rating)\b",
        r"\bthis\s+is\s+a\s+(good|great)\s+(buy|investment|entry)\b",
        r"\bwill\s+(definitely|certainly|surely)\s+(rise|fall|increase|decrease)\b",
        r"\bguaranteed\s+(to|return|profit)\b",
    )
]


@dataclass
class Screening:
    allowed: bool
    reason: str | None = None
    flags: tuple[str, ...] = ()


def screen_input(message: str) -> Screening:
    """Check a user message before it reaches the model.

    Advice questions are *not* blocked here. They are flagged and passed
    through, because the model gives a better refusal than a canned string:
    it can explain what it is able to do instead, in context. The regex is a
    backstop for the output check, not a gate.
    """
    if not message or not message.strip():
        return Screening(False, "Empty message.")

    if len(message) > MAX_MESSAGE_CHARS:
        return Screening(
            False,
            f"Message is {len(message):,} characters; the limit is "
            f"{MAX_MESSAGE_CHARS:,}. Try asking about one thing at a time.",
        )

    flags: list[str] = []
    if any(p.search(message) for p in _INJECTION_PATTERNS):
        flags.append("possible_injection")
        logger.warning("Injection-shaped input: %r", message[:200])
    if any(p.search(message) for p in _ADVICE_PATTERNS):
        flags.append("advice_request")

    return Screening(True, None, tuple(flags))


def check_output(text: str) -> tuple[bool, str | None]:
    """Backstop on the model's final response.

    Returns (clean, matched_pattern). A hit means the prompt-level control
    failed and should be investigated — log it, replace the response with
    the standard refusal, and add the case to the eval set.
    """
    for pattern in _OUTPUT_ADVICE_PATTERNS:
        match = pattern.search(text)
        if match:
            logger.error("Advice language reached output: %r", match.group(0))
            return False, match.group(0)
    return True, None


# --------------------------------------------------------------------------- #
# budget
# --------------------------------------------------------------------------- #

@dataclass
class Budget:
    """Per-user daily token allowance and per-minute request rate.

    Enforced in Redis with keys that expire on their own, so there is no
    cleanup job. The chat endpoint is the only one in the system that costs
    money per call, which is why it gets the strictest limit.
    """

    daily_tokens: int = 150_000
    requests_per_minute: int = 12
    max_tool_iterations: int = MAX_TOOL_ITERATIONS


DEFAULT_BUDGET = Budget()
ANONYMOUS_BUDGET = Budget(daily_tokens=20_000, requests_per_minute=4)


class BudgetExceeded(Exception):
    """Raised when a user is over their token or request allowance."""


async def enforce_budget(redis, user_id: str, budget: Budget = DEFAULT_BUDGET) -> None:
    """Sliding-ish rate limit plus a daily token cap. Raises BudgetExceeded."""
    from datetime import date as _date

    rate_key = f"chat:rate:{user_id}"
    count = await redis.incr(rate_key)
    if count == 1:
        await redis.expire(rate_key, 60)
    if count > budget.requests_per_minute:
        raise BudgetExceeded(
            f"Rate limit reached ({budget.requests_per_minute} messages per "
            f"minute). Try again shortly."
        )

    spend_key = f"chat:tokens:{user_id}:{_date.today().isoformat()}"
    spent = int(await redis.get(spend_key) or 0)
    if spent >= budget.daily_tokens:
        raise BudgetExceeded(
            f"Daily token allowance used ({budget.daily_tokens:,}). It resets "
            f"at midnight UTC."
        )


async def record_spend(redis, user_id: str, tokens: int) -> None:
    """Add tokens to today's counter, with a 48h TTL as a safety net."""
    from datetime import date as _date

    key = f"chat:tokens:{user_id}:{_date.today().isoformat()}"
    await redis.incrby(key, tokens)
    await redis.expire(key, 60 * 60 * 48)
