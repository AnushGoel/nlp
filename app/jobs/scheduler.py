"""Worker entrypoint. Runs the schedule and keeps the process alive.

Currently only ingestion is wired up — the feature, training and backtest
stages are specified in docs/02-ml-and-mlops.md but not yet implemented.
Their slots are left in place so the shape of the pipeline is visible.
"""

from __future__ import annotations

import asyncio
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import text

from app.core.db import execute, init_engine
from app.jobs.ingest_prices import ingest

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


async def nightly() -> None:
    logger.info("Nightly pipeline starting")
    try:
        await ingest(days=7)
        await execute(text("SELECT refresh_split_factors()"))
        # TODO: compute_features() -> score_sentiment() -> backtest()
        #       -> select_and_refit() -> write_forecasts() -> drift_checks()
        logger.info("Nightly pipeline finished")
    except Exception:
        logger.exception("Nightly pipeline failed; serving data left unchanged")


async def main() -> None:
    init_engine()
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(nightly, CronTrigger(hour=2, minute=0), id="nightly")
    scheduler.start()
    logger.info("Scheduler running. Nightly job at 02:00 UTC.")
    await asyncio.Event().wait()   # block forever


if __name__ == "__main__":
    asyncio.run(main())
