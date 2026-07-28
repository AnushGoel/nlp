"""Nightly price ingestion.

Idempotent by construction: an upsert keyed on (security_id, date) means
re-running a day is a no-op rather than a duplicate. Every run writes a row
to ingestion_runs whether it succeeds or fails, so pipeline health is
queryable rather than living in logs.

Stores RAW OHLCV. Adjustment happens at read time from corporate_actions —
see the comment at the top of db/schema.sql for why.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import date, timedelta

from sqlalchemy import text

from app.core.db import execute, fetch_all, fetch_one, init_engine

logger = logging.getLogger(__name__)

UPSERT = text("""
    INSERT INTO prices_daily
        (security_id, date, open, high, low, close, volume, source)
    VALUES (:sid, :date, :open, :high, :low, :close, :volume, :source)
    ON CONFLICT (security_id, date) DO UPDATE SET
        open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low,
        close = EXCLUDED.close, volume = EXCLUDED.volume,
        ingested_at = NOW()
""")


async def _start_run(job: str) -> int:
    row = await fetch_one(
        text("INSERT INTO ingestion_runs (job_name, status) "
             "VALUES (:job, 'running') RETURNING id"), {"job": job})
    return row["id"]


async def _finish_run(run_id: int, status: str, rows: int = 0,
                      error: str | None = None) -> None:
    await execute(
        text("""UPDATE ingestion_runs
                SET status = :status, finished_at = NOW(),
                    rows_written = :rows, error = :error
                WHERE id = :id"""),
        {"id": run_id, "status": status, "rows": rows, "error": error},
    )


def _fetch_from_yahoo(ticker: str, start: date, end: date):
    """yfinance is a scraper over unofficial endpoints, not an API.

    It breaks when Yahoo changes them and rate-limits under parallel load.
    Ingesting once a night keeps us far under the threshold. If this starts
    failing, swap in the Stooq provider rather than retrying harder.
    """
    import yfinance as yf
    df = yf.download(ticker, start=start, end=end,
                     auto_adjust=False, progress=False, threads=False)
    if df is None or df.empty:
        return []
    if hasattr(df.columns, "get_level_values"):
        df.columns = df.columns.get_level_values(0)
    return [
        {"date": idx.date(), "open": float(r.Open), "high": float(r.High),
         "low": float(r.Low), "close": float(r.Close), "volume": int(r.Volume)}
        for idx, r in df.iterrows()
        if not any(v != v for v in (r.Open, r.High, r.Low, r.Close))  # drop NaN rows
    ]


async def ingest(tickers: list[str] | None = None, days: int = 7) -> int:
    init_engine()
    run_id = await _start_run("ingest_prices")
    written = 0

    try:
        if tickers:
            rows = await fetch_all(
                text("SELECT id, ticker FROM securities WHERE ticker = ANY(:t)"),
                {"t": tickers})
        else:
            rows = await fetch_all(
                text("SELECT id, ticker FROM securities WHERE is_active"))

        if not rows:
            raise RuntimeError("No matching securities. Seed the table first.")

        end = date.today() + timedelta(days=1)
        start = end - timedelta(days=days)

        for sec in rows:
            try:
                bars = await asyncio.to_thread(
                    _fetch_from_yahoo, sec["ticker"], start, end)
            except Exception as exc:  # noqa: BLE001
                logger.error("Fetch failed for %s: %s", sec["ticker"], exc)
                continue

            if not bars:
                logger.warning("No bars returned for %s", sec["ticker"])
                continue

            for bar in bars:
                await execute(UPSERT, {"sid": sec["id"], "source": "yfinance", **bar})
            written += len(bars)
            logger.info("%s: %d bars", sec["ticker"], len(bars))
            await asyncio.sleep(0.5)   # be polite; avoids 429s

        await _finish_run(run_id, "succeeded", written)
        return written

    except Exception as exc:  # noqa: BLE001
        logger.exception("Ingestion failed")
        await _finish_run(run_id, "failed", written, str(exc)[:500])
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tickers", help="Comma separated. Default: all active.")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    tickers = [t.strip().upper() for t in args.tickers.split(",")] if args.tickers else None
    total = asyncio.run(ingest(tickers, args.days))
    print(f"Wrote {total} bars.")


if __name__ == "__main__":
    main()
