# StockGPT v2

A stock forecasting platform built to answer one question honestly: **do these
models actually work?**

They don't. Across 12 walk-forward folds on daily closes, no model — ARIMA,
Prophet, XGBoost, LSTM — reliably beats a random-walk baseline. The system is
designed to make that visible rather than hide it, which turns out to be the
most interesting engineering constraint in the project.

---

## What's here

This repository is a **design package plus the chatbot implementation**. The
architecture, schema, API contract, and product docs are complete and
specific. The assistant is written out in full because it was the priority.
The remaining application code (ingestion jobs, the ML package, the Next.js
frontend) is specified but not implemented — `docs/04-folder-structure.md`
shows where each piece goes.

| # | Deliverable | Where |
|---|---|---|
| 1, 2 | System architecture, high and low level | `docs/01-architecture.md` |
| 3 | Database schema | `db/schema.sql` |
| 4 | API specification | `api/openapi.yaml` |
| 5, 6 | ML pipeline and MLOps | `docs/02-ml-and-mlops.md` |
| 7 | UI/UX wireframes | `docs/08-wireframes.html` |
| 8 | Folder structure | `docs/04-folder-structure.md` |
| 9 | Production code — the assistant | `app/chatbot/` |
| 10 | Docker setup | `docker/` |
| 11 | Deployment guide | `docs/05-deployment.md` |
| 12 | This file | — |
| 13, 14 | Business case and PRD | `docs/07-product.md` |
| 15, 16, 17 | Scalability, cost, benchmarks | `docs/06-operations.md` |
| 18 | Portfolio assets | `docs/09-portfolio-assets.md` |
| — | Security design | `docs/03-security.md` |

---

## The three ideas worth reading for

**1. The API never computes.** Background jobs write to Postgres on a
schedule; the API reads from Postgres and nothing else. No request path
touches a data vendor or fits a model. Every latency and cost property in
these docs follows from that one rule — and it's the direct fix for v1, which
retrained an LSTM every time you moved a slider.

**2. Evaluation before models.** Rolling-origin walk-forward with a
random-walk baseline in every comparison, plus interval *coverage* —
does a "95% confidence interval" actually contain the truth 95% of the time?
(Mine contains 81%.) Almost no forecasting demo measures this. It is one SQL
aggregate and it is the most honest number the system produces.

**3. The assistant is contained, not filtered.** Twelve read-only tools. No
tool trains, fetches, spends, or writes anything but the conversation. The
worst outcome of a completely successful prompt injection is a bad sentence —
not a trade, not a bill, not a data change. Prompting and output checks are
secondary; the architecture is the control.

---

## The bug that shaped v2

v1 selected its best model like this:

```python
actual_recent = data["Close"][-forecast_days:].values      # the PAST 30 days
errors["Prophet"] = np.abs(actual_recent - forecast).mean()  # vs the NEXT 30 days
```

Two disjoint time windows. Not error measurement — a similarity score between
a projection and recent prices, which rewards whichever model flatlines
nearest to where the stock has just been. A model that simply replayed the
last 30 observed closes scored a perfect 0.00.

That single bug is why v2 puts the evaluation harness before the models, and
why `test_backtest.py` has a regression test asserting the replay model can't
score a free zero.

---

## Quick start

```bash
cp docker/.env.example docker/.env      # add SESSION_SECRET, ANTHROPIC_API_KEY
docker compose -f docker/docker-compose.yml up --build

docker compose -f docker/docker-compose.yml run --rm worker \
  python -m app.jobs.backfill --tickers AAPL,MSFT,NVDA --years 5
```

API docs at `localhost:8000/docs`.

**See [RUNNING.md](RUNNING.md)** for the full walkthrough and an honest table
of what is implemented versus specified — the ML package and frontend are
designed but not yet written, so several chatbot tools return "no data" until
those exist.

```bash
pytest tests/ -v                                    # 10 smoke tests
python -m app.chatbot.evals.run_evals --filter refuse   # safety evals
```

---

## Build order

Each phase deploys on its own. Don't start the next until the current one runs
in production.

1. **Data foundation** — schema, ingestion, validation gates, `ingestion_runs`
2. **API** — FastAPI, Pydantic, read endpoints, Docker, CI
3. **ML offline** — walk-forward, baselines, coverage, nightly job
4. **Auth and security hardening**
5. **Frontend**
6. **Assistant** — already written; wire it to the live database
7. **Monitoring, drift, strategy backtest**

---

## Not built, deliberately

Kubernetes, microservices, API gateway, service mesh, Celery, Kafka, vector
database, Terraform, autoscaling, circuit breakers, Temporal Fusion
Transformer, N-BEATS, and any layer that emits trade recommendations.

Each solves a problem this system won't have, and the last one would be
actively harmful given that the models don't beat a random walk.
`docs/06-operations.md` states the honest ceiling of this design and what to
change first when it's reached.

---

## Not investment advice

This is a technical demonstration of time-series and NLP methods. It has no
demonstrated predictive edge. Nothing it produces should inform a financial
decision.
