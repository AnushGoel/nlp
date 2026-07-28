# Architecture

## The one decision everything else follows from

**The API never computes. The worker never serves.**

v1 did everything inside the Streamlit request: downloading prices, fetching
news, summarising articles, training an LSTM — all while the user waited, and
all repeated on every widget interaction. That is why it was slow, why it
burned its NewsAPI quota in fifty clicks, and why it could not be cached.

v2 inverts it. Background jobs write to Postgres on a schedule. The API reads
from Postgres and nothing else. No request path touches Yahoo, NewsAPI, or a
model fit. Every latency and cost property in this document is downstream of
that single rule.

---

## 1. High-level architecture

```mermaid
flowchart TB
    subgraph client [Client]
        BROWSER[Next.js on Vercel<br/>React Server Components]
    end

    subgraph edge [Edge]
        CF[Cloudflare<br/>TLS · WAF · rate limit]
    end

    subgraph app [Application · Fly.io]
        API[FastAPI monolith<br/>read-mostly · async]
        WORKER[Background worker<br/>same image · different entrypoint]
    end

    subgraph state [State]
        PG[(Postgres<br/>Neon)]
        REDIS[(Redis<br/>sessions · cache · budgets)]
        R2[(R2 object store<br/>model artifacts)]
    end

    subgraph external [Third party]
        YF[Yahoo Finance]
        NEWS[NewsAPI]
        LLM[Anthropic API]
    end

    BROWSER --> CF --> API
    API --> PG
    API --> REDIS
    API -->|tool calls| LLM

    WORKER -->|scheduled only| YF
    WORKER -->|scheduled only| NEWS
    WORKER --> PG
    WORKER --> R2

    classDef never fill:#fee,stroke:#c33
    class YF,NEWS never
```

Red nodes are reachable **only** from the worker. If a code path in `app/api/`
ever imports a vendor client, that is a bug.

### Why a monolith

Microservices solve team coordination — independent deploy cadences across
separate owners. There is one owner here. What they cost is real: network
calls where function calls would do, distributed tracing to debug what a stack
trace showed for free, and eventual consistency between services that could
have shared a transaction.

The monolith is split by *module* (`api/`, `jobs/`, `ml/`, `chatbot/`,
`core/`) with no cross-imports except through `core/`. If it ever needs to
split, the seams are already cut. Splitting a well-factored monolith is a
refactor; splitting a prematurely-distributed system is a rewrite.

---

## 2. Low-level architecture

### Request path

```mermaid
sequenceDiagram
    participant B as Browser
    participant CF as Cloudflare
    participant A as FastAPI
    participant R as Redis
    participant P as Postgres

    B->>CF: GET /api/securities/AAPL/forecast
    CF->>CF: WAF, IP rate limit
    CF->>A: forward
    A->>R: session lookup (sg_session cookie)
    R-->>A: user_id, role
    A->>R: GET cache:forecast:AAPL:30
    alt cache hit
        R-->>A: payload
    else miss
        A->>P: SELECT ... FROM forecasts JOIN model_runs
        P-->>A: rows
        A->>R: SETEX 300s
    end
    A-->>B: 200 JSON
```

No model runs. No vendor call. The p95 target of 200 ms is reachable because
the expensive work already happened at 02:00.

### Chat turn

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as FastAPI
    participant G as Guardrails
    participant L as Claude
    participant P as Postgres

    B->>A: POST /api/chat/stream
    A->>G: screen_input, enforce_budget
    G-->>A: allowed
    A->>P: load history + rolling summary
    A->>L: messages + 12 tool schemas
    L-->>A: tool_use: get_backtest_scoreboard
    A-->>B: SSE tool_start "Reading backtest results…"
    A->>P: parameterised SELECT
    P-->>A: rows
    A->>L: tool_result
    L-->>A: text (streamed)
    A-->>B: SSE token ×N
    A->>G: check_output
    A->>P: persist turn
    A-->>B: SSE done
```

The loop caps at 6 tool iterations. Beyond that the model is thrashing, and a
cap is cheaper than a runaway bill.

### Nightly pipeline

```mermaid
flowchart LR
    CRON[02:00 UTC] --> ING[ingest prices + news]
    ING --> VAL{validation<br/>gates}
    VAL -->|fail| ALERT[alert · halt · keep<br/>yesterday's serving data]
    VAL -->|pass| FEAT[compute features]
    FEAT --> SENT[score sentiment]
    SENT --> BT[walk-forward backtest<br/>all models]
    BT --> SEL[select best per<br/>ticker × horizon]
    SEL --> FIT[refit on full history]
    FIT --> FC[write forecasts<br/>append-only]
    FC --> DRIFT[drift checks]
    DRIFT --> WARM[warm Redis cache]
```

The validation gate matters more than it looks. A bad ingest that flows
through to `forecasts` is worse than a stale forecast, because stale data is
visibly stale and wrong data is not. On failure the pipeline halts and the
previous day's serving tables stay live.

---

## 3. Module layout

| Module | Owns | May import |
|---|---|---|
| `app/core/` | config, db session, redis, deps, security | — |
| `app/api/` | HTTP routes, request/response models | `core`, `chatbot` |
| `app/chatbot/` | agent, tools, prompts, guardrails | `core` |
| `app/ml/` | models, features, backtest, strategy | `core` |
| `app/jobs/` | ingest, train, schedule | `core`, `ml` |

`api` must never import `ml` or `jobs`. That import would be how a model fit
sneaks back into a request, and a lint rule enforces it in CI.

---

## 4. Failure behaviour

| Failure | Behaviour |
|---|---|
| Yahoo down at 02:00 | Job retries with backoff, then fails. Serving data unchanged; `/api/health` reports staleness; UI shows a freshness banner. |
| NewsAPI quota exhausted | Sentiment tools return `ok: false`. Forecasts unaffected — they never depended on news. |
| Anthropic API down | Chat returns 503 with a plain message. Every other page works; chat is a layer over the data, not the product. |
| Postgres unreachable | API returns 503. No degraded mode — serving stale cache without knowing how stale is worse than an honest error. |
| Redis unreachable | Sessions fail, so the app is read-only anonymous. Rate limiting fails **closed**, not open. |
| A model blows up in training | That model is recorded with a failure status in the scoreboard; the others still rank. Never silently substituted. |

That last row is the one v1 got wrong: every forecaster caught `Exception` and
returned zeros, which then flowed into the model comparison and onto the chart
as a $0.00 price line. Failure that looks like data is the worst available
outcome in a finance tool.

---

## 5. Explicitly not built

Kubernetes, service mesh, API gateway, Celery, Kafka, vector database,
Terraform, CDN for API responses, autoscaling groups, circuit breakers.

Each solves a problem that appears at a scale this system will not reach.
A single 1 GB Fly machine serves a few thousand daily users on this
architecture; the honest ceiling is in `docs/06-operations.md`, along with
what to do first when it is reached.
