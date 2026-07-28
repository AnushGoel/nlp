# Deployment

## Target

| Component | Platform | Free tier? |
|---|---|---|
| Frontend | Vercel | Yes |
| API + worker | Fly.io | ~$5/mo for 2 shared-cpu-1x |
| Postgres | Neon | Yes to 0.5 GB |
| Redis | Upstash | Yes to 10k commands/day |
| Object storage | Cloudflare R2 | Yes to 10 GB |
| Edge / WAF | Cloudflare | Yes |

Railway or Render substitute for Fly without changes. Supabase substitutes for
Neon and brings auth with it, which removes most of `core/security.py`.

---

## 1. Local

```bash
git clone <repo> && cd stockgpt
cp docker/.env.example docker/.env      # add ANTHROPIC_API_KEY, SESSION_SECRET
docker compose -f docker/docker-compose.yml up --build
```

Schema and seed load automatically on first boot. Then backfill some history:

```bash
docker compose run --rm worker \
  python -m app.jobs.backfill --tickers AAPL,MSFT,NVDA --years 5
docker compose run --rm worker python -m app.jobs.train --all
```

- API: http://localhost:8000/docs
- Web: http://localhost:3000

Generate a session secret with `openssl rand -hex 32`.

---

## 2. Database

```bash
neonctl projects create --name stockgpt
psql "$DATABASE_URL" -f db/schema.sql
psql "$DATABASE_URL" -f db/seed.sql
```

Then create the two least-privilege roles from the bottom of `schema.sql` and
set their passwords. The API connects as `stockgpt_api`, the worker as
`stockgpt_worker`. **Do not run the app as the owner role** — the append-only
guarantee on `forecasts` depends on the API genuinely lacking `UPDATE`.

Migrations after the first deploy go through Alembic:

```bash
alembic revision --autogenerate -m "add strategy_backtests.turnover"
alembic upgrade head
```

Expand-contract for anything destructive: add the new column, backfill, ship
code reading both, drop the old column in a later release. Never in one step.

---

## 3. API and worker

```bash
fly launch --name stockgpt-api --no-deploy
fly secrets set \
  DATABASE_URL="postgresql+asyncpg://stockgpt_api:...@...neon.tech/stockgpt" \
  REDIS_URL="rediss://...upstash.io:6379" \
  ANTHROPIC_API_KEY="sk-ant-..." \
  SESSION_SECRET="$(openssl rand -hex 32)"
fly deploy --build-arg TARGET=api
```

`fly.toml` essentials:

```toml
[http_service]
  internal_port = 8000
  force_https = true
  auto_stop_machines = false     # cold starts break SSE mid-stream
  min_machines_running = 1

[[http_service.checks]]
  path = "/api/health"
  interval = "30s"

[[vm]]
  memory = "512mb"
```

The worker is a second app from the same repo with `TARGET=worker`, 1 GB of
memory (tensorflow and prophet need it), and `min_machines_running = 1` so
the scheduler stays alive.

`auto_stop_machines = false` matters: a machine that suspends mid-turn kills
an open SSE connection and the user sees a half-written answer.

---

## 4. Frontend

```bash
cd web && vercel --prod
```

Set `NEXT_PUBLIC_API_URL` to the API origin. Add that origin to the API's CORS
allowlist — explicit, never `*` with credentials.

---

## 5. Scheduling

APScheduler inside the worker process. One less moving part than a separate
cron service, and it can hold DB connections between runs.

```python
scheduler.add_job(nightly_pipeline, CronTrigger(hour=2, minute=0, timezone="UTC"))
scheduler.add_job(refresh_news,     CronTrigger(hour="*/6"))
scheduler.add_job(warm_cache,       CronTrigger(minute="*/15"))
```

With more than one worker instance, take a Redis lock before the nightly job.
Two workers training the same models concurrently will both write
`is_active = true` and the unique index will reject one mid-transaction.

---

## 6. CI/CD

```yaml
name: ci
on: [push, pull_request]

jobs:
  test:
    runs-on: ubuntu-latest
    services:
      postgres: { image: postgres:16, env: { POSTGRES_PASSWORD: test } }
      redis:    { image: redis:7 }
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install -r requirements/dev.txt
      - run: ruff check app/ && mypy app/
      - name: Enforce module boundaries
        run: "! grep -rn 'from app.ml\\|from app.jobs' app/api/ app/chatbot/"
      - run: pytest tests/ -v --cov=app --cov-fail-under=70
      - run: gitleaks detect --no-git
      - run: pip-audit

  evals:
    needs: test
    if: contains(github.event.head_commit.modified, 'app/chatbot/')
    steps:
      - run: python -m app.chatbot.evals.run_evals --threshold 0.9
        env: { ANTHROPIC_API_KEY: "${{ secrets.ANTHROPIC_API_KEY }}" }

  deploy:
    needs: [test, evals]
    if: github.ref == 'refs/heads/main'
    steps:
      - run: flyctl deploy --build-arg TARGET=api
      - run: flyctl deploy --config fly.worker.toml --build-arg TARGET=worker
```

The eval job only runs when chatbot files change — it costs real money per
run. A prompt is code with no type checker behind it, and this is the closest
substitute.

---

## 7. Secret rotation runbook

Written out because v1 needed it and there was no procedure.

1. Issue the replacement at the provider.
2. `fly secrets set KEY=new` — this restarts the app with the new value.
3. Verify via `/api/health` and one live request.
4. **Revoke the old credential.** Skipping this is the most common mistake;
   the new key working does not mean the old one stopped.
5. If it was ever committed: `git filter-repo --replace-text` to purge it from
   history, force-push, and notify anyone with a clone. History rewriting
   does not invalidate an already-leaked key — revocation in step 4 is what
   does.
6. Add the pattern to `.gitleaks.toml` so it cannot recur.

---

## 8. Rollback

```bash
fly releases list -a stockgpt-api
fly releases rollback <version> -a stockgpt-api
```

Code rollback is instant. **Database rollback is not** — which is why
migrations are expand-contract only. A deploy that drops a column cannot be
rolled back by redeploying the previous image.

If a bad model run reaches production, no rollback is needed:

```sql
UPDATE model_runs SET is_active = false WHERE id = '<bad-run>';
UPDATE model_runs SET is_active = true  WHERE id = '<previous-good-run>';
```

Forecasts are append-only, so the bad ones stay on record as history rather
than being deleted. That is the point of the design.

---

## 9. Monitoring

| Signal | Threshold | Action |
|---|---|---|
| `/api/health` non-200 | 2 consecutive | Page |
| `prices_through` older than 2 business days | — | Alert |
| `failures_24h > 0` | — | Alert |
| p95 latency > 1s for 10 min | — | Investigate |
| LLM spend > daily ceiling | — | Disable chat, alert |
| Output guardrail hit | Any | Alert + add to eval set |

Sentry for exceptions, Fly metrics for infrastructure, a `/api/admin/status`
page for pipeline health. Uptime Robot on `/api/health` covers the free-tier
gap.
