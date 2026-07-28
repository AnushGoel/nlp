"""One-off historical load. Same path as the nightly job, longer window."""

from __future__ import annotations

import argparse
import asyncio
import logging

from app.jobs.ingest_prices import ingest


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tickers", required=True, help="Comma separated")
    parser.add_argument("--years", type=int, default=5)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    tickers = [t.strip().upper() for t in args.tickers.split(",")]
    total = asyncio.run(ingest(tickers, days=args.years * 366))
    print(f"Backfilled {total} bars for {len(tickers)} tickers.")


if __name__ == "__main__":
    main()
