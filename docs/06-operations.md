# Operations: scalability, cost, benchmarks

---

# Part 1 — Scalability

## What actually scales here

Three axes, and they move independently:

| Axis | Grows with | Bottleneck when it grows |
|---|---|---|
| **Read traffic** | Users browsing | Postgres connections, then CPU |
| **Compute** | Tickers covered | Nightly job wall-clock time |
| **LLM spend** | Chat usage | Money, not machines |

The third is the one that bites first, and it is not solved by adding servers.

## Read traffic

The architecture makes this easy: responses are derived from tables written
once a night, so nearly everything is cacheable.

| Stage | Handles | What changes |
|---|---|---|
| Now | ~1k DAU | Single 512 MB machine, Redis cache |
| 10k DAU | | Add a second machine behind Fly's load balancer. Stateless — sessions are in Redis, not memory. |
| 100k DAU | | Read replica for analytics queries; move the price series endpoint behind a CDN with a 1-hour TTL, since it changes once a day |
| 1M DAU | | Now split the monolith. Chat is the natural first service — different scaling profile, different failure mode, different cost centre. |

**Connection pooling is the first real limit.** Neon caps connections well
below what naive async code will open. PgBouncer in transaction mode, pool
size ~20 per instance. Getting this wrong shows up as intermittent
`too many connections` under load, not as gradual slowdown.

## Compute

Nightly work is linear in tickers × models × folds.

At 50 tickers, 5 models and 12 folds, that is 3,000 model fits. LSTM dominates
— roughly 90% of the wall clock for 20% of the value.

Scaling steps, in order:

1. **Parallelise across tickers.** Each is independent. A `ProcessPoolExecutor`
   over 4 cores gets ~3.5× and costs nothing.
2. **Skip unchanged work.** If a ticker's data has not changed and the feature
   version has not moved, reuse yesterday's run.
3. **Tier the schedule.** Watchlisted tickers nightly, the long tail weekly.
4. **Only then** consider a separate GPU worker for the sequence models.

The honest note: at 500+ tickers the nightly window stops fitting in a night,
and the right answer is dropping the LSTM rather than buying a GPU. It is the
most expensive model and it does not win.

## LLM spend

The only axis where growth is unbounded and hardware does not help.

Controls, in the order they matter:
1. Prompt caching on the static system prompt — ~90% off the largest input component
2. Per-user daily token budget (Redis)
3. Cheap model for summarisation and routing
4. Tool result size caps (400 rows) so a single call cannot balloon context
5. Tool iteration cap of 6
6. Global daily ceiling that disables chat rather than accruing charges

## What breaks first, honestly

1. **Nightly job exceeds its window** (~200 tickers) → parallelise, tier
2. **Postgres connections** (~10k DAU) → PgBouncer
3. **LLM cost** (whenever chat gets popular) → tighter budgets
4. **NewsAPI quota** (already, on the free tier) → paid tier or RSS

Not on the list: CPU, memory, disk, network. Which is why there is no
Kubernetes in this design.

---

# Part 2 — Cost optimisation

## Monthly, at three scales

| Item | Hobby (~100 DAU) | Growing (~5k DAU) | Notes |
|---|---|---|---|
| Vercel | $0 | $20 | Hobby tier fine until commercial |
| Fly API | $0–5 | $30 | 512 MB → 2× 1 GB |
| Fly worker | $5 | $15 | Needs 1 GB for the model stack |
| Neon Postgres | $0 | $25 | 0.5 GB free tier |
| Upstash Redis | $0 | $10 | |
| R2 | $0 | $1 | Artifacts are small |
| Cloudflare | $0 | $0 | |
| NewsAPI | $0 | $449 | **The cliff — see below** |
| Anthropic | $5–20 | $150–400 | Depends entirely on chat usage |
| **Total** | **~$10–30** | **~$700** | |

## The two costs that dominate

**NewsAPI's pricing cliff.** Free is 100 requests/day, developer-only, and
capped at a one-month lookback. The next tier is $449/month. There is nothing
between. Mitigations: cache aggressively (news changes hourly, not by the
second), pull ticker news only for watchlisted securities, or replace it with
RSS feeds from Reuters, AP and company IR pages — free, no quota, more
parsing work. For a personal project, RSS is the right answer.

**LLM tokens.** Compounding levers:

| Lever | Saving | Cost to implement |
|---|---|---|
| Prompt caching on the system prompt | ~90% of input tokens after turn 1 | One line: `cache_control` |
| Rolling summary instead of full history | Caps context growth | Already in `agent.py` |
| Haiku for summarisation | ~10× on those calls | Model string |
| Tool result caps | Prevents context blowouts | Already in `tools.py` |
| Cache identical tool results in Redis | Cuts repeat calls | 5-minute TTL |

Together these take a typical turn from ~$0.04 to ~$0.008.

## Infrastructure levers

- **Two images.** The API image excludes prophet, tensorflow and xgboost —
  200 MB versus 1.5 GB. Faster deploys, faster cold starts, smaller CVE
  surface.
- **Scale the worker to zero between runs.** It is idle 23 hours a day.
  Fly can suspend it and wake it on schedule; the API must *not* be
  suspendable, because a cold start kills an in-flight SSE stream.
- **Aggregate before serving.** `/scoreboard` returns 5 rows aggregated in SQL,
  not 60 fold rows aggregated in Python.
- **Cloudflare in front of static price data.** It changes once a day.

## Cost per user

At 5k DAU with ~15% using chat: roughly **$0.14/user/month**, of which about
$0.09 is LLM tokens. Everything else is close to a rounding error, which is
the right conclusion — optimise the model calls, not the servers.

---

# Part 3 — Performance benchmarks

## Method

`k6` against a staging instance seeded with 50 tickers and 5 years of daily
data. Reported numbers are p50/p95/p99 over a 5-minute steady-state run after
a 1-minute warm-up.

**These are targets and a harness, not measured results.** Nothing here has
been run against a live deployment yet. Publishing invented numbers as if
measured is exactly the kind of claim that makes a reviewer distrust the rest
of a project — the v1 README's "research-grade platform" problem. Fill the
"measured" column after the first staging run.

## Targets

| Endpoint | p50 | p95 | p99 | Why |
|---|---|---|---|---|
| `GET /api/health` | 5 ms | 20 ms | 50 ms | Single aggregate query |
| `GET /securities?q=` | 15 ms | 60 ms | 150 ms | Trigram index |
| `GET /:ticker/prices` (1y daily) | 40 ms | 150 ms | 300 ms | ~250 rows, cached |
| `GET /:ticker/forecast` | 20 ms | 80 ms | 200 ms | ~30 rows, cached |
| `GET /:ticker/scoreboard` | 30 ms | 120 ms | 250 ms | Aggregate over folds |
| `POST /api/chat` (1 tool) | 2.5 s | 5 s | 9 s | Dominated by the model |
| SSE first token | 400 ms | 900 ms | 2 s | The number users feel |

Chat latency is bounded by the LLM, not by this system. **Time to first token
is the metric that matters** — total duration is largely invisible when tokens
are streaming and a tool-progress pill is showing.

## Throughput targets

| Scenario | Target | Limiting factor |
|---|---|---|
| Read-only, cached | 800 req/s per instance | Uvicorn workers |
| Read-only, cold cache | 120 req/s | Postgres |
| Mixed realistic | 300 req/s | — |
| Concurrent SSE streams | 200 per instance | Open connections, not CPU |

## Pipeline targets

| Stage | 50 tickers | Notes |
|---|---|---|
| Ingest prices | 2 min | Vendor rate limits, not compute |
| Features | 40 s | Vectorised pandas |
| Sentiment | 3 min | VADER is fast; fetching is not |
| Walk-forward, all models | 45 min | LSTM is ~90% of this |
| Refit + forecast | 8 min | |
| SHAP | 3 min | Tree models only |
| **Total** | **~60 min** | Window is 4 hours |

## Load profile to run

```javascript
// k6 run --vus 50 --duration 5m load.js
export const options = {
  scenarios: {
    browse: { executor: 'ramping-vus', stages: [
      { duration: '1m', target: 50 },
      { duration: '5m', target: 50 },
      { duration: '1m', target: 0 },
    ]},
    chat: { executor: 'constant-arrival-rate',
            rate: 2, timeUnit: '1s', duration: '5m',
            preAllocatedVUs: 20 },
  },
  thresholds: {
    'http_req_duration{scenario:browse}': ['p(95)<200'],
    'http_req_failed': ['rate<0.01'],
  },
};
```

## Optimisations already in the design

| Optimisation | Effect |
|---|---|
| No computation in the request path | The whole reason p95 targets are double-digit ms |
| Redis cache, 5-min TTL on forecasts | ~85% expected hit rate |
| Composite indexes on every lookup path | Avoids sequential scans as data grows |
| SQL aggregation over Python | Less data over the wire, less GC |
| Async I/O throughout | Concurrency without threads |
| Prompt caching | Cuts chat input tokens and latency together |
| Row caps on tool results | Bounds worst-case context size |

## Known slow paths

- **First chat turn** in a conversation misses the prompt cache — roughly
  +600 ms. Acceptable; it happens once per conversation.
- **Cold-start price query** on a 20-year range bypasses the cache and can hit
  400 ms. Capped at 20 years and downsampled to weekly beyond 3 years.
- **`compare_securities` with 5 tickers** runs 5 aggregate queries. Fine at
  current scale; would need a single windowed query at 10×.
