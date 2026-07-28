# Folder structure

```
stockgpt/
├── README.md
├── docker-compose.yml -> docker/docker-compose.yml
│
├── app/                          # Python monolith
│   ├── main.py                   # FastAPI factory, middleware, router mounts
│   │
│   ├── core/                     # imported by everything, imports nothing local
│   │   ├── config.py             # pydantic-settings, fails fast on missing env
│   │   ├── db.py                 # async engine, fetch_all / fetch_one / execute
│   │   ├── redis.py
│   │   ├── deps.py               # CurrentUser, get_redis, get_llm
│   │   ├── security.py           # argon2, session create/verify/revoke
│   │   └── logging.py            # structlog, request id propagation
│   │
│   ├── api/                      # HTTP only. MUST NOT import ml/ or jobs/
│   │   ├── securities.py
│   │   ├── forecasts.py
│   │   ├── watchlist.py
│   │   ├── auth.py
│   │   └── health.py
│   │
│   ├── chatbot/                  # the assistant
│   │   ├── agent.py              # tool loop, streaming, summarisation
│   │   ├── tools.py              # 12 tool schemas + dispatch
│   │   ├── repository.py         # read-only SQL behind the tools
│   │   ├── prompts.py            # system prompt, refusal text
│   │   ├── guardrails.py         # screening, injection fencing, budgets
│   │   ├── router.py             # POST /api/chat, /api/chat/stream
│   │   └── evals/
│   │       ├── eval_set.yaml     # 18 behavioural cases
│   │       └── run_evals.py      # CI harness
│   │
│   ├── ml/
│   │   ├── models/               # naive, arima, prophet, xgboost, lstm
│   │   │   └── base.py           # the shared forecast contract
│   │   ├── features.py
│   │   ├── backtest.py           # walk-forward, rolling origin
│   │   ├── tuning.py             # inner-split grid search
│   │   ├── strategy.py           # positions, costs, Sharpe, drawdown
│   │   ├── drift.py              # PSI, rolling MAE
│   │   └── explain.py            # SHAP, tree models only
│   │
│   └── jobs/
│       ├── scheduler.py          # APScheduler entrypoint
│       ├── ingest_prices.py
│       ├── ingest_news.py
│       ├── validate.py           # gates that halt the pipeline
│       ├── train.py
│       └── backfill.py           # one-off historical load
│
├── web/                          # Next.js App Router
│   ├── app/
│   │   ├── (marketing)/page.tsx
│   │   ├── (app)/dashboard/page.tsx
│   │   ├── (app)/s/[ticker]/page.tsx
│   │   └── (app)/chat/page.tsx
│   ├── components/
│   │   ├── chat/                 # message list, composer, tool-progress pill
│   │   ├── charts/               # price, forecast band, scoreboard
│   │   └── ui/                   # shadcn primitives
│   └── lib/
│       ├── api.ts                # typed client generated from openapi.yaml
│       └── sse.ts                # EventSource wrapper
│
├── db/
│   ├── schema.sql
│   ├── seed.sql
│   └── migrations/               # alembic
│
├── api/openapi.yaml
├── docker/
│   ├── Dockerfile                # multi-stage, TARGET=api|worker
│   ├── docker-compose.yml
│   └── .env.example
├── requirements/
│   ├── api.txt                   # slim: no prophet, no tensorflow
│   ├── worker.txt                # heavy: the model stack
│   └── dev.txt
├── tests/
│   ├── unit/
│   ├── integration/              # testcontainers Postgres
│   └── ml/                       # leakage and contract tests
├── docs/
└── .github/workflows/ci.yml
```

## Two rules the layout encodes

**`api/` may not import `ml/` or `jobs/`.** That import is exactly how a model
fit sneaks back into a request path — the v1 failure. A lint rule in CI
enforces it:

```yaml
- name: Enforce module boundaries
  run: |
    ! grep -rn "from app.ml\|from app.jobs" app/api/ app/chatbot/
```

**Two requirements files, two images.** The API image has no prophet, no
tensorflow, no xgboost. It is roughly 200 MB against the worker's 1.5 GB,
which means faster cold starts, a smaller CVE surface, and an API that cannot
accidentally train anything because the library is not installed.
