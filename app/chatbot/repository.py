"""Read-only data access for the chatbot's tools.

Every query is parameterised. There is no string interpolation of user input
anywhere in this module, and there is deliberately no write path other than
conversation persistence — a chat turn cannot mutate market data, kick off
training, or spend money at a vendor.

Adjustment note: `prices_daily` stores raw OHLCV. Split and dividend
adjustment is applied at read time from `corporate_actions`, via the
`adjusted_prices` view (see db/schema.sql). Storing adjusted closes would
mean silently rewriting history every time a split occurs, which corrupts any
backtest that reads it.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from sqlalchemy import text

from app.core.db import fetch_all, fetch_one, execute

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# securities
# --------------------------------------------------------------------------- #

async def search_securities(query: str, limit: int = 10) -> list[dict[str, Any]]:
    rows = await fetch_all(
        text("""
            SELECT ticker, name, sector, exchange, currency
            FROM securities
            WHERE is_active
              AND (ticker ILIKE :prefix OR name ILIKE :contains)
            ORDER BY (ticker ILIKE :prefix) DESC, ticker
            LIMIT :limit
        """),
        {"prefix": f"{query}%", "contains": f"%{query}%", "limit": limit},
    )
    return [dict(r) for r in rows]


async def latest_price_date(ticker: str) -> date | None:
    row = await fetch_one(
        text("""
            SELECT MAX(p.date) AS d
            FROM prices_daily p JOIN securities s ON s.id = p.security_id
            WHERE s.ticker = :ticker
        """),
        {"ticker": ticker},
    )
    return row["d"] if row else None


# --------------------------------------------------------------------------- #
# prices and indicators
# --------------------------------------------------------------------------- #

_INTERVAL_TRUNC = {"daily": None, "weekly": "week", "monthly": "month"}


async def price_history(ticker: str, start: date, end: date,
                        interval: str = "daily", limit: int = 400) -> list[dict]:
    trunc = _INTERVAL_TRUNC.get(interval)

    if trunc is None:
        sql = """
            SELECT date, open, high, low, close, volume
            FROM adjusted_prices
            WHERE ticker = :ticker AND date BETWEEN :start AND :end
            ORDER BY date
        """
    else:
        # date_trunc unit is chosen from a fixed dict, never from user input.
        sql = f"""
            SELECT date_trunc('{trunc}', date)::date AS date,
                   (array_agg(open  ORDER BY date))[1]        AS open,
                   MAX(high)                                   AS high,
                   MIN(low)                                    AS low,
                   (array_agg(close ORDER BY date DESC))[1]    AS close,
                   SUM(volume)                                 AS volume
            FROM adjusted_prices
            WHERE ticker = :ticker AND date BETWEEN :start AND :end
            GROUP BY 1 ORDER BY 1
        """

    rows = await fetch_all(text(sql),
                           {"ticker": ticker, "start": start, "end": end})
    if len(rows) > limit:  # thin evenly rather than truncating the range
        step = len(rows) // limit + 1
        rows = rows[::step]
    return [dict(r) for r in rows]


async def indicators(ticker: str, as_of: date | None,
                     lookback_days: int) -> list[dict]:
    rows = await fetch_all(
        text("""
            SELECT f.date, f.rsi_14, f.macd, f.macd_signal, f.macd_hist,
                   f.atr_14, f.ma_20, f.ma_50, f.realised_vol_20
            FROM features_daily f JOIN securities s ON s.id = f.security_id
            WHERE s.ticker = :ticker
              AND f.date <= COALESCE(:as_of, (SELECT MAX(date)
                                              FROM features_daily
                                              WHERE security_id = s.id))
            ORDER BY f.date DESC
            LIMIT :lookback
        """),
        {"ticker": ticker, "as_of": as_of, "lookback": lookback_days},
    )
    return [dict(r) for r in reversed(rows)]


# --------------------------------------------------------------------------- #
# forecasts
# --------------------------------------------------------------------------- #

async def current_forecast(ticker: str, horizon_days: int) -> dict | None:
    run = await fetch_one(
        text("""
            SELECT mr.id, mr.model_name, mr.params, mr.train_end, mr.created_at
            FROM model_runs mr JOIN securities s ON s.id = mr.security_id
            WHERE s.ticker = :ticker AND mr.horizon_days = :h AND mr.is_active
            ORDER BY mr.created_at DESC LIMIT 1
        """),
        {"ticker": ticker, "h": horizon_days},
    )
    if not run:
        return None

    points = await fetch_all(
        text("""
            SELECT target_date, yhat, lower_95, upper_95
            FROM forecasts WHERE model_run_id = :run_id
            ORDER BY target_date
        """),
        {"run_id": run["id"]},
    )
    return {
        "ticker": ticker,
        "model": run["model_name"],
        "params": run["params"],
        "trained_through": run["train_end"],
        "generated_at": run["created_at"],
        "horizon_days": horizon_days,
        "points": [dict(p) for p in points],
    }


async def scoreboard(ticker: str, horizon_days: int,
                     per_fold: bool = False) -> dict | None:
    if per_fold:
        rows = await fetch_all(
            text("""
                SELECT mr.model_name, bf.fold_index, bf.train_end, bf.test_start,
                       bf.mae, bf.rmse, bf.direction_acc, bf.coverage_95
                FROM backtest_folds bf
                JOIN model_runs mr ON mr.id = bf.model_run_id
                JOIN securities s ON s.id = mr.security_id
                WHERE s.ticker = :ticker AND mr.horizon_days = :h
                ORDER BY mr.model_name, bf.fold_index
            """),
            {"ticker": ticker, "h": horizon_days},
        )
        return {"ticker": ticker, "folds": [dict(r) for r in rows]} if rows else None

    rows = await fetch_all(
        text("""
            SELECT mr.model_name,
                   COUNT(*)                  AS n_folds,
                   AVG(bf.mae)               AS mae,
                   AVG(bf.rmse)              AS rmse,
                   AVG(bf.direction_acc)     AS direction_acc,
                   AVG(bf.coverage_95)       AS coverage_95,
                   STDDEV_SAMP(bf.mae)       AS mae_sd
            FROM backtest_folds bf
            JOIN model_runs mr ON mr.id = bf.model_run_id
            JOIN securities s ON s.id = mr.security_id
            WHERE s.ticker = :ticker AND mr.horizon_days = :h
            GROUP BY mr.model_name ORDER BY mae
        """),
        {"ticker": ticker, "h": horizon_days},
    )
    if not rows:
        return None

    board = [dict(r) for r in rows]
    baseline = next((r for r in board if r["model_name"] == "Naive"), None)
    if baseline and baseline["mae"]:
        for row in board:
            row["skill_vs_naive_pct"] = round(
                (baseline["mae"] - row["mae"]) / baseline["mae"] * 100, 2)

    best = board[0]
    return {
        "ticker": ticker,
        "horizon_days": horizon_days,
        "evaluation": "walk-forward, rolling origin",
        "models": board,
        "best_model": best["model_name"],
        "beat_baseline": bool(best.get("skill_vs_naive_pct", 0) > 0),
        "note": (
            "MAE varies across folds; compare the spread (mae_sd) before "
            "treating a small difference between models as real."
        ),
    }


async def realised_accuracy(ticker: str, since: date) -> dict | None:
    row = await fetch_one(
        text("""
            SELECT COUNT(*)                                   AS n_evaluated,
                   AVG(ABS(f.yhat - ap.close))                AS mae,
                   AVG(CASE WHEN ap.close BETWEEN f.lower_95 AND f.upper_95
                            THEN 1.0 ELSE 0.0 END)            AS coverage_95,
                   MIN(f.generated_at)                        AS earliest,
                   MAX(f.generated_at)                        AS latest
            FROM forecasts f
            JOIN model_runs mr    ON mr.id = f.model_run_id
            JOIN securities s     ON s.id = mr.security_id
            JOIN adjusted_prices ap ON ap.ticker = s.ticker
                                   AND ap.date = f.target_date
            WHERE s.ticker = :ticker AND f.generated_at >= :since
        """),
        {"ticker": ticker, "since": since},
    )
    if not row or not row["n_evaluated"]:
        return None
    result = dict(row)
    result["ticker"] = ticker
    result["interpretation"] = (
        "Coverage materially below 0.95 means the stated intervals were too "
        "narrow — the model was overconfident."
    )
    return result


# --------------------------------------------------------------------------- #
# sentiment, SHAP, comparison, strategy
# --------------------------------------------------------------------------- #

async def sentiment_summary(ticker: str, days_back: int, scope: str) -> dict | None:
    agg = await fetch_one(
        text("""
            SELECT COUNT(*)                                        AS article_count,
                   AVG(sent.compound)                              AS mean_compound,
                   STDDEV_SAMP(sent.compound)                      AS sd_compound,
                   COUNT(*) FILTER (WHERE sent.compound >=  0.05)  AS positive,
                   COUNT(*) FILTER (WHERE sent.compound <= -0.05)  AS negative,
                   COUNT(*) FILTER (WHERE sent.compound >  -0.05
                                      AND sent.compound <   0.05)  AS neutral
            FROM article_sentiment sent
            JOIN news_articles a ON a.id = sent.article_id
            LEFT JOIN securities s ON s.id = a.security_id
            WHERE a.scope = :scope
              AND (:scope = 'macro' OR s.ticker = :ticker)
              AND a.published_at >= NOW() - (:days || ' days')::interval
        """),
        {"ticker": ticker, "scope": scope, "days": days_back},
    )
    if not agg or not agg["article_count"]:
        return None

    headlines = await fetch_all(
        text("""
            SELECT a.title, a.source, a.published_at, a.url, sent.compound
            FROM article_sentiment sent
            JOIN news_articles a ON a.id = sent.article_id
            LEFT JOIN securities s ON s.id = a.security_id
            WHERE a.scope = :scope
              AND (:scope = 'macro' OR s.ticker = :ticker)
              AND a.published_at >= NOW() - (:days || ' days')::interval
            ORDER BY ABS(sent.compound) DESC LIMIT 8
        """),
        {"ticker": ticker, "scope": scope, "days": days_back},
    )
    return {**dict(agg), "ticker": ticker, "scope": scope,
            "days_back": days_back, "headlines": [dict(h) for h in headlines]}


async def feature_importance(ticker: str, top_n: int) -> dict | None:
    rows = await fetch_all(
        text("""
            SELECT fi.feature_name, fi.mean_abs_shap, fi.direction
            FROM feature_importance fi
            JOIN model_runs mr ON mr.id = fi.model_run_id
            JOIN securities s  ON s.id = mr.security_id
            WHERE s.ticker = :ticker AND mr.is_active
              AND mr.model_name IN ('XGBoost', 'LightGBM')
            ORDER BY fi.mean_abs_shap DESC LIMIT :top_n
        """),
        {"ticker": ticker, "top_n": top_n},
    )
    if not rows:
        return None
    return {"ticker": ticker, "method": "SHAP (TreeExplainer)",
            "features": [dict(r) for r in rows]}


async def compare(tickers: list[str], start: date | None,
                  end: date | None) -> dict | None:
    rows = await fetch_all(
        text("""
            WITH bounds AS (
                SELECT ticker,
                       MIN(date) FILTER (WHERE date >= COALESCE(:start, date)) AS d0,
                       MAX(date) FILTER (WHERE date <= COALESCE(:end,   date)) AS d1
                FROM adjusted_prices WHERE ticker = ANY(:tickers) GROUP BY ticker
            )
            SELECT ap.ticker,
                   (SELECT close FROM adjusted_prices
                     WHERE ticker = ap.ticker AND date = b.d0)      AS first_close,
                   (SELECT close FROM adjusted_prices
                     WHERE ticker = ap.ticker AND date = b.d1)      AS last_close,
                   STDDEV_SAMP(ap.daily_return) * SQRT(252) * 100   AS annual_vol_pct,
                   MIN(ap.drawdown) * 100                           AS max_drawdown_pct
            FROM adjusted_prices ap JOIN bounds b ON b.ticker = ap.ticker
            WHERE ap.date BETWEEN b.d0 AND b.d1
            GROUP BY ap.ticker, b.d0, b.d1
        """),
        {"tickers": tickers, "start": start, "end": end},
    )
    if not rows:
        return None

    out = []
    for row in rows:
        item = dict(row)
        if item["first_close"]:
            item["total_return_pct"] = round(
                (item["last_close"] / item["first_close"] - 1) * 100, 2)
            if item["annual_vol_pct"]:
                item["return_per_vol"] = round(
                    item["total_return_pct"] / item["annual_vol_pct"], 2)
        out.append(item)
    return {"securities": out,
            "note": "Returns are window-specific and not annualised."}


async def strategy_backtest(ticker: str, cost_bps: float) -> dict | None:
    row = await fetch_one(
        text("""
            SELECT sb.model_name, sb.sharpe, sb.total_return_pct,
                   sb.max_drawdown_pct, sb.hit_rate, sb.n_trades,
                   sb.buy_hold_return_pct, sb.buy_hold_sharpe, sb.cost_bps
            FROM strategy_backtests sb JOIN securities s ON s.id = sb.security_id
            WHERE s.ticker = :ticker AND sb.cost_bps = :cost
            ORDER BY sb.created_at DESC LIMIT 1
        """),
        {"ticker": ticker, "cost": cost_bps},
    )
    return dict(row) | {"ticker": ticker} if row else None


# --------------------------------------------------------------------------- #
# pipeline health and conversation state
# --------------------------------------------------------------------------- #

async def pipeline_status(ticker: str | None = None) -> dict:
    row = await fetch_one(text("""
        SELECT (SELECT MAX(date) FROM prices_daily)                    AS prices_through,
               (SELECT MAX(published_at)::date FROM news_articles)     AS news_through,
               (SELECT MAX(created_at) FROM model_runs)                AS last_training,
               (SELECT COUNT(*) FROM ingestion_runs
                 WHERE status = 'failed'
                   AND started_at > NOW() - interval '24 hours')       AS failures_24h,
               (SELECT COUNT(*) FROM drift_alerts WHERE NOT acknowledged) AS open_drift_alerts
    """))
    status = dict(row) if row else {}
    if ticker:
        sec = await fetch_one(
            text("""
                SELECT MAX(p.date) AS ticker_prices_through
                FROM prices_daily p JOIN securities s ON s.id = p.security_id
                WHERE s.ticker = :ticker
            """),
            {"ticker": ticker},
        )
        if sec:
            status.update(dict(sec))
    return status


async def user_watchlist(user_id: str) -> list[str]:
    rows = await fetch_all(
        text("""
            SELECT s.ticker FROM watchlist_items w
            JOIN securities s ON s.id = w.security_id
            WHERE w.user_id = :uid ORDER BY w.position
        """),
        {"uid": user_id},
    )
    return [r["ticker"] for r in rows]


async def recent_turns(conversation_id: str, limit: int) -> list[dict]:
    rows = await fetch_all(
        text("""
            SELECT role, content FROM (
                SELECT role, content, created_at FROM chat_messages
                WHERE conversation_id = :cid ORDER BY created_at DESC LIMIT :limit
            ) t ORDER BY created_at
        """),
        {"cid": conversation_id, "limit": limit},
    )
    return [{"role": r["role"], "content": r["content"]} for r in rows]


async def turn_count(conversation_id: str) -> int:
    row = await fetch_one(
        text("SELECT COUNT(*) AS n FROM chat_messages WHERE conversation_id = :cid"),
        {"cid": conversation_id},
    )
    return int(row["n"]) if row else 0


async def conversation_summary(conversation_id: str) -> str | None:
    row = await fetch_one(
        text("SELECT summary FROM conversations WHERE id = :cid"),
        {"cid": conversation_id},
    )
    return row["summary"] if row else None


async def save_summary(conversation_id: str, summary: str) -> None:
    await execute(
        text("UPDATE conversations SET summary = :s, updated_at = NOW() WHERE id = :cid"),
        {"s": summary, "cid": conversation_id},
    )


async def save_turn(conversation_id: str, user_text: str, assistant_text: str,
                    tools_used: list[str], tokens_in: int, tokens_out: int) -> None:
    await execute(
        text("""
            INSERT INTO chat_messages
                (conversation_id, role, content, tools_used, tokens_in, tokens_out)
            VALUES
                (:cid, 'user', :user_text, NULL, :tin, 0),
                (:cid, 'assistant', :asst_text, :tools, 0, :tout)
        """),
        {"cid": conversation_id, "user_text": user_text,
         "asst_text": assistant_text, "tools": tools_used,
         "tin": tokens_in, "tout": tokens_out},
    )


async def create_conversation(user_id: str) -> str:
    row = await fetch_one(
        text("INSERT INTO conversations (user_id) VALUES (:uid) RETURNING id"),
        {"uid": user_id},
    )
    return row["id"]


async def conversation_owner(conversation_id) -> str | None:
    row = await fetch_one(
        text("SELECT user_id FROM conversations WHERE id = :cid"),
        {"cid": str(conversation_id)},
    )
    return str(row["user_id"]) if row else None


async def list_conversations(user_id: str, limit: int) -> list[dict]:
    rows = await fetch_all(
        text("""
            SELECT c.id, c.title, c.updated_at,
                   COUNT(m.id) AS message_count
            FROM conversations c
            LEFT JOIN chat_messages m ON m.conversation_id = c.id
            WHERE c.user_id = :uid
            GROUP BY c.id ORDER BY c.updated_at DESC LIMIT :limit
        """),
        {"uid": user_id, "limit": limit},
    )
    return [dict(r) for r in rows]


async def delete_conversation(conversation_id) -> None:
    await execute(
        text("DELETE FROM conversations WHERE id = :cid"),
        {"cid": str(conversation_id)},
    )
