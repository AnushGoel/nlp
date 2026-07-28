"""Read endpoints for securities, prices, indicators and forecasts."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, HTTPException, Path, Query
from sqlalchemy import text

from app.chatbot import repository as repo
from app.core.db import fetch_all

router = APIRouter(prefix="/api/securities", tags=["securities"])

TICKER = r"^[A-Z][A-Z0-9.\-]{0,9}$"


@router.get("")
async def list_securities(q: str | None = None, limit: int = Query(50, le=200)):
    if q:
        return await repo.search_securities(q, limit)
    return await fetch_all(text("""
        SELECT ticker, name, sector, exchange, currency
        FROM securities WHERE is_active ORDER BY ticker LIMIT :limit
    """), {"limit": limit})


@router.get("/{ticker}/prices")
async def prices(
    ticker: str = Path(pattern=TICKER),
    start: date | None = None,
    end: date | None = None,
    interval: str = Query("daily", pattern="^(daily|weekly|monthly)$"),
):
    end = end or await repo.latest_price_date(ticker)
    if end is None:
        raise HTTPException(404, f"No price data stored for {ticker}.")
    start = start or end - timedelta(days=365)
    if (end - start).days > 365 * 20:
        raise HTTPException(400, "Range capped at 20 years.")

    series = await repo.price_history(ticker, start, end, interval)
    return {"ticker": ticker, "interval": interval, "series": series,
            "note": "Adjusted for splits and dividends as of today."}


@router.get("/{ticker}/indicators")
async def indicators(ticker: str = Path(pattern=TICKER),
                     lookback_days: int = Query(90, le=365)):
    rows = await repo.indicators(ticker, None, lookback_days)
    if not rows:
        raise HTTPException(404, f"No indicators computed for {ticker} yet.")
    return {"ticker": ticker, "latest": rows[-1], "history": rows}


@router.get("/{ticker}/forecast")
async def forecast(ticker: str = Path(pattern=TICKER),
                   horizon_days: int = Query(30, le=60)):
    result = await repo.current_forecast(ticker, horizon_days)
    if not result:
        raise HTTPException(404, "No forecast yet — the training job hasn't run.")
    return result


@router.get("/{ticker}/scoreboard")
async def scoreboard(ticker: str = Path(pattern=TICKER),
                     horizon_days: int = Query(30, le=60),
                     per_fold: bool = False):
    result = await repo.scoreboard(ticker, horizon_days, per_fold)
    if not result:
        raise HTTPException(404, "No backtest results yet.")
    return result
