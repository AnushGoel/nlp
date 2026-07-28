"""Liveness and data freshness. Public, unauthenticated."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter
from sqlalchemy import text

from app.core.db import fetch_one

router = APIRouter(prefix="/api", tags=["health"])


@router.get("/health")
async def health() -> dict:
    """Reports degraded rather than failing when data is stale.

    Stale data is a real problem and should be visible, but it is not an
    outage — the app still works, it is just behind.
    """
    try:
        row = await fetch_one(text("""
            SELECT (SELECT MAX(date) FROM prices_daily)                 AS prices_through,
                   (SELECT MAX(published_at)::date FROM news_articles)  AS news_through,
                   (SELECT MAX(created_at) FROM model_runs)             AS last_training,
                   (SELECT COUNT(*) FROM securities WHERE is_active)    AS securities,
                   (SELECT COUNT(*) FROM ingestion_runs
                     WHERE status = 'failed'
                       AND started_at > NOW() - interval '24 hours')    AS failures_24h
        """)) or {}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "detail": f"database unreachable: {type(exc).__name__}"}

    prices_through = row.get("prices_through")
    stale = prices_through is None or prices_through < date.today() - timedelta(days=4)

    return {"status": "degraded" if stale else "ok", **row}
