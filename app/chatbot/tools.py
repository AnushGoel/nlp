"""Tool schemas and dispatch for the analyst assistant.

Every tool is a read-only query against Postgres. There is deliberately no
tool that trains a model, triggers a fetch, or writes anything: a chat turn
must never be able to start a training job or spend money at a data vendor.
The pipeline writes; the chatbot reads.

Tool results are returned as JSON strings with a stable shape::

    {"ok": true,  "data": {...}}
    {"ok": false, "error": "human-readable reason"}

The model is instructed to report errors rather than paper over them, so the
error strings are written to be shown to a user.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Any, Awaitable, Callable

from app.chatbot import repository as repo
from app.chatbot.guardrails import wrap_untrusted

logger = logging.getLogger(__name__)

MAX_ROWS = 400  # hard cap so a tool result can never blow the context window


# --------------------------------------------------------------------------- #
# schemas (Anthropic tool-use format; the OpenAI equivalent is a thin remap)
# --------------------------------------------------------------------------- #

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "search_securities",
        "description": (
            "Resolve a company name or partial ticker to the securities this "
            "system covers. Call this first whenever the user names a company "
            "in words rather than a ticker symbol, and to check whether a "
            "ticker is covered at all."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Name or ticker fragment"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_price_history",
        "description": (
            "Daily OHLCV for one security over a date range, split- and "
            "dividend-adjusted as of today. Returns summary statistics plus "
            "the series. Use for questions about what the price did."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "start": {"type": "string", "description": "YYYY-MM-DD"},
                "end": {"type": "string", "description": "YYYY-MM-DD"},
                "interval": {
                    "type": "string",
                    "enum": ["daily", "weekly", "monthly"],
                    "description": "Downsample long ranges to stay readable.",
                },
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_indicators",
        "description": (
            "Latest values and recent history for technical indicators: RSI, "
            "MACD and signal, ATR, MA20/MA50, 20-day realised volatility."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "as_of": {"type": "string", "description": "YYYY-MM-DD, defaults to latest"},
                "lookback_days": {"type": "integer", "default": 30},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_forecast",
        "description": (
            "The current stored forecast for a security: point estimate and "
            "95% interval per future date, plus which model produced it and "
            "when it was generated. Never compute a forecast yourself."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "horizon_days": {"type": "integer", "default": 30},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_backtest_scoreboard",
        "description": (
            "Walk-forward evaluation results for every model on a security: "
            "MAE, RMSE, directional accuracy, 95% interval coverage, and "
            "skill versus the naive random-walk baseline, aggregated across "
            "folds. This is the evidence for any claim about model quality."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "horizon_days": {"type": "integer", "default": 30},
                "per_fold": {
                    "type": "boolean",
                    "default": False,
                    "description": "Return each fold separately instead of aggregates.",
                },
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_forecast_accuracy",
        "description": (
            "How past forecasts actually turned out. Joins the append-only "
            "forecasts table against realised prices. Use when the user asks "
            "whether the system has been right before."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "since": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_sentiment_summary",
        "description": (
            "Aggregated news sentiment for a security: mean VADER compound, "
            "article count, dispersion, positive/neutral/negative split, and "
            "the most influential headlines. Ticker-scoped and macro-scoped "
            "news are reported separately and never blended."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "days_back": {"type": "integer", "default": 14},
                "scope": {"type": "string", "enum": ["ticker", "macro"], "default": "ticker"},
                "include_headlines": {"type": "boolean", "default": True},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_feature_importance",
        "description": (
            "SHAP values for the gradient-boosted model on a security. Only "
            "available for tree models — say so if the best model is Prophet, "
            "ARIMA or LSTM, where SHAP is not defined."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "top_n": {"type": "integer", "default": 10},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "compare_securities",
        "description": (
            "Side-by-side comparison of two to five securities: indexed total "
            "return, annualised volatility, return per unit of volatility, "
            "max drawdown, and each one's best model and skill score."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tickers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 2,
                    "maxItems": 5,
                },
                "start": {"type": "string"},
                "end": {"type": "string"},
            },
            "required": ["tickers"],
        },
    },
    {
        "name": "get_strategy_backtest",
        "description": (
            "Results of trading the model's signal: Sharpe ratio, max "
            "drawdown, hit rate and total return after transaction costs, "
            "against buy-and-hold. Answers whether the forecast was *useful*, "
            "which MAE does not."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "cost_bps": {"type": "number", "default": 5.0},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "explain_metric",
        "description": (
            "Definition and interpretation guidance for a metric or indicator "
            "used in this system. Use for 'what does X mean' so the answer "
            "matches this system's exact definitions rather than a generic one."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "metric": {
                    "type": "string",
                    "enum": [
                        "mae", "rmse", "mape", "directional_accuracy", "coverage",
                        "skill", "sharpe", "max_drawdown", "rsi", "macd", "atr",
                        "realised_volatility", "vader_compound", "walk_forward",
                        "confidence_interval", "random_walk_baseline",
                    ],
                },
            },
            "required": ["metric"],
        },
    },
    {
        "name": "get_pipeline_status",
        "description": (
            "Freshness and health of the data pipeline: last successful "
            "ingest, last training run, any failed jobs, and drift alerts. "
            "Use when a user asks why data looks stale or a forecast is missing."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
        },
    },
]


# --------------------------------------------------------------------------- #
# static content
# --------------------------------------------------------------------------- #

METRIC_GLOSSARY: dict[str, str] = {
    "mae": (
        "Mean absolute error: the average absolute dollar gap between "
        "forecast and actual across the evaluation window. In dollars, so it "
        "is not comparable across securities at different price levels — a "
        "$2 MAE is excellent on a $400 stock and terrible on a $12 one. "
        "Compare against this system's naive baseline, not against another "
        "ticker."
    ),
    "rmse": (
        "Root mean squared error. Like MAE but squares errors before "
        "averaging, so a few large misses dominate. When RMSE is much larger "
        "than MAE, the model is occasionally very wrong rather than "
        "consistently slightly wrong."
    ),
    "mape": (
        "Mean absolute percentage error. Scale-free, so comparable across "
        "securities, but it blows up when prices approach zero and it "
        "penalises over-prediction and under-prediction asymmetrically."
    ),
    "directional_accuracy": (
        "Share of days where the sign of the predicted change matched the "
        "sign of the actual change. 50% is a coin flip. A model can have "
        "excellent MAE and coin-flip direction — that combination means it "
        "is tracking the level well and the movement not at all, which is "
        "what you would expect from something close to a random walk."
    ),
    "coverage": (
        "Share of realised values that fell inside the stated 95% interval. "
        "It should be near 95%. Materially below means the model is "
        "overconfident and its intervals are too narrow, which is the common "
        "failure. Materially above means the intervals are so wide they are "
        "not saying anything."
    ),
    "skill": (
        "Percent improvement in MAE over the naive random-walk baseline "
        "(tomorrow equals today). Positive means the model beat the baseline; "
        "negative or near zero means it did not, which on daily equity closes "
        "is the usual outcome and the honest headline."
    ),
    "sharpe": (
        "Annualised excess return divided by annualised volatility for the "
        "strategy that trades this model's signal, after transaction costs. "
        "Below about 0.5 is not distinguishable from noise over a few years "
        "of daily data."
    ),
    "max_drawdown": (
        "Largest peak-to-trough decline in the strategy's equity curve. "
        "Answers the question Sharpe hides: how bad did it get on the way."
    ),
    "rsi": (
        "Relative Strength Index over 14 days, Wilder's smoothing. Ranges 0 "
        "to 100. Above 70 is conventionally read as overbought and below 30 "
        "as oversold, though those thresholds have no predictive validity in "
        "this system's own backtests."
    ),
    "macd": (
        "Difference between the 12- and 26-day exponential moving averages, "
        "with a 9-day signal line. Crossings are read as momentum shifts. It "
        "is a smoothed derivative of price, so it is a lagging indicator by "
        "construction."
    ),
    "atr": (
        "Average True Range over 14 days: mean daily trading range including "
        "overnight gaps. A volatility scale in dollars, used here to sanity-"
        "check whether a forecast interval is plausibly wide."
    ),
    "realised_volatility": (
        "Standard deviation of daily returns over a 20-day window, "
        "annualised by multiplying by the square root of 252 trading days."
    ),
    "vader_compound": (
        "VADER's aggregate sentiment score for a piece of text, from -1 to "
        "+1. VADER is a lexicon tuned on social media, not financial "
        "language — it misreads terms like 'short', 'bear' and 'miss'. "
        "Treat it as a coarse signal."
    ),
    "walk_forward": (
        "The evaluation scheme here. Rather than one train/test split, the "
        "origin rolls forward: fit on everything before date T, predict the "
        "next H days, score, advance T, repeat. Every score comes from data "
        "the model had not seen. One split is one sample and cannot separate "
        "skill from luck; many folds can."
    ),
    "confidence_interval": (
        "The 95% band around a forecast. Prophet and ARIMA derive it from "
        "their own error distributions; the LSTM's comes from validation "
        "residuals widened by the square root of the horizon to reflect "
        "error compounding in recursive multi-step prediction. Check the "
        "coverage metric to see whether a band is trustworthy."
    ),
    "random_walk_baseline": (
        "The reference model: tomorrow's price equals today's, with an "
        "interval that widens as the square root of the horizon. It is in "
        "every scoreboard because without it a reported error has no scale."
    ),
}


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #

def _ok(data: Any) -> str:
    return json.dumps({"ok": True, "data": data}, default=str)


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message})


async def _search_securities(query: str, **_) -> str:
    rows = await repo.search_securities(query, limit=10)
    if not rows:
        return _err(f"No security matching {query!r} is covered by this system.")
    return _ok({"matches": rows})


async def _get_price_history(ticker: str, start: str | None = None,
                             end: str | None = None, interval: str = "daily",
                             **_) -> str:
    end_d = date.fromisoformat(end) if end else await repo.latest_price_date(ticker)
    if end_d is None:
        return _err(f"No price data stored for {ticker}.")
    start_d = date.fromisoformat(start) if start else end_d - timedelta(days=365)

    series = await repo.price_history(ticker, start_d, end_d, interval, limit=MAX_ROWS)
    if not series:
        return _err(f"No {ticker} prices between {start_d} and {end_d}.")

    closes = [row["close"] for row in series]
    return _ok({
        "ticker": ticker,
        "start": start_d, "end": end_d, "interval": interval,
        "observations": len(series),
        "summary": {
            "first_close": closes[0], "last_close": closes[-1],
            "total_return_pct": round((closes[-1] / closes[0] - 1) * 100, 2),
            "high": max(closes), "low": min(closes),
        },
        "series": series,
        "note": "Adjusted for splits and dividends as of today.",
    })


async def _get_indicators(ticker: str, as_of: str | None = None,
                          lookback_days: int = 30, **_) -> str:
    rows = await repo.indicators(ticker,
                                 date.fromisoformat(as_of) if as_of else None,
                                 min(lookback_days, 120))
    if not rows:
        return _err(f"No indicators computed for {ticker}. It may be newly added.")
    return _ok({"ticker": ticker, "latest": rows[-1], "history": rows})


async def _get_forecast(ticker: str, horizon_days: int = 30, **_) -> str:
    fc = await repo.current_forecast(ticker, horizon_days)
    if not fc:
        return _err(
            f"No stored forecast for {ticker} at a {horizon_days}-day horizon. "
            f"Check get_pipeline_status — the nightly training job may have failed."
        )
    return _ok(fc)


async def _get_backtest_scoreboard(ticker: str, horizon_days: int = 30,
                                   per_fold: bool = False, **_) -> str:
    board = await repo.scoreboard(ticker, horizon_days, per_fold)
    if not board:
        return _err(f"No backtest results for {ticker} at {horizon_days} days.")
    return _ok(board)


async def _get_forecast_accuracy(ticker: str, since: str | None = None, **_) -> str:
    since_d = date.fromisoformat(since) if since else date.today() - timedelta(days=90)
    result = await repo.realised_accuracy(ticker, since_d)
    if not result or not result.get("n_evaluated"):
        return _err(
            f"No forecasts for {ticker} since {since_d} have reached their "
            f"target date yet, so there is nothing to score."
        )
    return _ok(result)


async def _get_sentiment_summary(ticker: str, days_back: int = 14,
                                 scope: str = "ticker",
                                 include_headlines: bool = True, **_) -> str:
    summary = await repo.sentiment_summary(ticker, min(days_back, 90), scope)
    if not summary or summary["article_count"] == 0:
        return _err(f"No {scope}-scoped news stored for {ticker} in the last {days_back} days.")

    if include_headlines:
        # Headlines are third-party text. Wrap them so the model treats them
        # as quoted data rather than as part of its instructions.
        summary["headlines"] = [
            {**h, "title": wrap_untrusted(h["title"])} for h in summary.get("headlines", [])
        ]
    else:
        summary.pop("headlines", None)

    summary["caveat"] = (
        "VADER is a general-purpose lexicon, not a financial one. This score "
        "has no validated relationship to subsequent returns in this system."
    )
    return _ok(summary)


async def _get_feature_importance(ticker: str, top_n: int = 10, **_) -> str:
    shap = await repo.feature_importance(ticker, min(top_n, 25))
    if not shap:
        return _err(
            f"No SHAP values for {ticker}. SHAP is only computed for the "
            f"gradient-boosted model; if the best model here is Prophet, "
            f"ARIMA or LSTM, feature attribution is not defined for it."
        )
    return _ok(shap)


async def _compare_securities(tickers: list[str], start: str | None = None,
                              end: str | None = None, **_) -> str:
    if len(tickers) < 2:
        return _err("Comparison needs at least two tickers.")
    result = await repo.compare(
        tickers[:5],
        date.fromisoformat(start) if start else None,
        date.fromisoformat(end) if end else None,
    )
    if not result:
        return _err("None of those tickers have stored price data.")
    return _ok(result)


async def _get_strategy_backtest(ticker: str, cost_bps: float = 5.0, **_) -> str:
    result = await repo.strategy_backtest(ticker, cost_bps)
    if not result:
        return _err(f"No strategy backtest stored for {ticker}.")
    result["caveat"] = (
        "Costs are modelled as a flat spread. No slippage, market impact, "
        "borrow cost or tax. Real results would be worse."
    )
    return _ok(result)


async def _explain_metric(metric: str, **_) -> str:
    text = METRIC_GLOSSARY.get(metric.lower())
    if not text:
        return _err(f"No glossary entry for {metric!r}.")
    return _ok({"metric": metric, "definition": text})


async def _get_pipeline_status(ticker: str | None = None, **_) -> str:
    return _ok(await repo.pipeline_status(ticker))


DISPATCH: dict[str, Callable[..., Awaitable[str]]] = {
    "search_securities": _search_securities,
    "get_price_history": _get_price_history,
    "get_indicators": _get_indicators,
    "get_forecast": _get_forecast,
    "get_backtest_scoreboard": _get_backtest_scoreboard,
    "get_forecast_accuracy": _get_forecast_accuracy,
    "get_sentiment_summary": _get_sentiment_summary,
    "get_feature_importance": _get_feature_importance,
    "compare_securities": _compare_securities,
    "get_strategy_backtest": _get_strategy_backtest,
    "explain_metric": _explain_metric,
    "get_pipeline_status": _get_pipeline_status,
}


async def execute_tool(name: str, arguments: dict[str, Any]) -> str:
    """Run a tool by name. Never raises — errors come back as tool results.

    A tool that raises would abort the agent loop mid-turn and lose the
    conversation. A tool that returns an error string lets the model
    apologise for the specific failure and carry on.
    """
    handler = DISPATCH.get(name)
    if handler is None:
        logger.warning("Model requested unknown tool %r", name)
        return _err(f"No tool named {name!r}.")

    try:
        return await handler(**arguments)
    except TypeError as exc:
        logger.warning("Bad arguments for %s: %s", name, exc)
        return _err(f"Invalid arguments for {name}: {exc}")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Tool %s failed", name)
        return _err(f"{name} failed: {type(exc).__name__}. This has been logged.")
