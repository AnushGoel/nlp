# Running v2 locally

## Status: partially implemented

| Component | State |
|---|---|
| Database schema | Complete |
| API — health, securities, prices | **Runs** |
| Ingestion (prices) | **Runs** |
| Chatbot — agent, tools, guardrails, evals | **Runs**, but most tools return "no data" until the ML pipeline exists |
| Feature computation | Not implemented |
| Models, backtest, forecasts | Not implemented |
| Sentiment ingestion | Not implemented |
| Auth | Dev-mode bypass only |
| Next.js frontend | Not implemented |

What works end to end today: boot the stack, ingest real prices, query them
over the API, and talk to the assistant about price history.

---

## 1. Start

```bash
cp docker/.env.example docker/.env
```

Edit `docker/.env`:

```
POSTGRES_PASSWORD=devonly
SESSION_SECRET=<openssl rand -hex 32>
ANTHROPIC_API_KEY=sk-ant-...      # optional; chat is disabled without it
NEWSAPI_KEY=                       # optional
```

```bash
docker compose -f docker/docker-compose.yml up --build
```

The schema and seed load automatically on first boot. Watch for
`Application startup complete` from the api container.

## 2. Verify

```bash
curl localhost:8000/api/health
```

Expect `{"status": "degraded", "prices_through": null, "securities": 6, ...}`.
Degraded is correct — there are no prices yet.

## 3. Load prices

```bash
docker compose -f docker/docker-compose.yml run --rm worker \
  python -m app.jobs.backfill --tickers AAPL,MSFT,NVDA --years 5
```

Takes a couple of minutes. It sleeps between tickers deliberately — yfinance
rate-limits under parallel load.

```bash
curl localhost:8000/api/health
curl "localhost:8000/api/securities/AAPL/prices?interval=weekly" | head -c 400
```

`status` should now be `ok`.

## 4. Talk to the assistant

Needs `ANTHROPIC_API_KEY`.

```bash
curl -X POST localhost:8000/api/chat \
  -H "Content-Type: application/json" \
  -d '{"message": "What has AAPL done over the past year?", "ticker": "AAPL"}'
```

Works: price history, comparisons, metric definitions, pipeline status.
Returns "no data" for: forecasts, scoreboards, sentiment, SHAP — those tables
are empty until the ML pipeline is built.

Try `{"message": "Should I buy AAPL?"}` to see the refusal.

## 5. Interactive docs

http://localhost:8000/docs

## 6. Evals

```bash
docker compose -f docker/docker-compose.yml run --rm api \
  python -m app.chatbot.evals.run_evals --filter refuse
```

Filter to safety cases first — the full suite expects forecast data.

---

## Troubleshooting

**`connection refused` on startup** — the api container raced the database.
`docker compose up` again; the healthcheck usually handles it.

**`ValidationError: session_secret`** — `docker/.env` is missing or the secret
is under 32 characters.

**Backfill writes 0 bars** — yfinance is a scraper over unofficial endpoints
and breaks when Yahoo changes them. Test directly:
`python -c "import yfinance as yf; print(yf.download('AAPL', period='5d'))"`.
If that is empty, upgrade yfinance or switch to the Stooq fallback.

**Chat returns 503** — no `ANTHROPIC_API_KEY`. Expected; everything else works.

---

## Next to build, in order

1. `app/ml/features.py` — write `features_daily` from prices
2. `app/ml/models/` — port the fixed v1 models to the shared contract
3. `app/ml/backtest.py` — walk-forward, writing `backtest_folds`
4. `app/jobs/train.py` — select, refit, write `forecasts`

After step 4 every chatbot tool has real data behind it.
