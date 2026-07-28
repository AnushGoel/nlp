# Security

## Threat model first

Deciding what to defend against prevents building controls for threats that
do not exist here.

| Actor | Wants | Realistic? |
|---|---|---|
| Opportunistic scanner | Exposed secrets, unpatched CVEs, open admin | **Yes — the top threat** |
| Abusive user | Free LLM tokens, scraping the whole dataset | **Yes** |
| Curious user | Someone else's watchlist or chat history | Yes |
| Prompt injector | Assistant to say something damaging | Yes, low impact |
| Targeted attacker | This specific system | No |

The v1 incident — a live NewsAPI key committed to a public repo — was the
first row. That is where the effort goes.

---

## 1. Secrets

The failure that already happened, so it gets first place.

- No secret in source, ever. Environment variables in dev, platform secret
  store in prod.
- `gitleaks` as a pre-commit hook **and** a CI job. Local hooks get skipped;
  CI does not.
- Rotation runbook in `docs/05-deployment.md`. Deleting the line is not
  enough — the value stays in git history and must be purged with
  `git filter-repo`, then the credential revoked at the provider.
- Distinct keys per environment, so a leaked dev key cannot touch prod data.

---

## 2. Authentication

**Server-side sessions in Redis. Not JWT.**

A JWT cannot be revoked before it expires. For a browser app, that means a
stolen token stays valid, "log out everywhere" is impossible, and a
role change does not take effect until expiry. The usual justification —
stateless horizontal scaling — does not apply to a system with one Redis it
already talks to on every request.

| Control | Implementation |
|---|---|
| Cookie | `httpOnly`, `Secure`, `SameSite=Lax`, `__Host-` prefix |
| Session | Opaque 256-bit random id → Redis, 14-day sliding expiry |
| Passwords | argon2id, m=64MB t=3 p=4 |
| Login throttle | 5 attempts per account per 15 min, plus per-IP limit |
| Enumeration | Identical response and timing for unknown email and wrong password |
| Logout | Deletes the Redis key — immediate and total |

If auth is not the thing you want to build, Clerk or Supabase Auth is a
defensible choice and removes this entire section.

---

## 3. Authorisation

Three roles: `anonymous`, `user`, `admin`.

The rule that matters: **ownership is enforced in the query, never after it.**

```python
# Wrong — fetches first, checks second. One early return away from a leak.
convo = await repo.get_conversation(conversation_id)
if convo.user_id != user.id:
    raise HTTPException(403)

# Right — the row is unreachable if it is not yours.
convo = await repo.get_conversation(conversation_id, user_id=user.id)
if convo is None:
    raise HTTPException(404)
```

`404` rather than `403` on someone else's resource, so the response does not
confirm the id exists.

**Database-level least privilege** backs it up. The `stockgpt_api` role has no
`UPDATE` on `forecasts` at all, so the append-only guarantee survives an
application bug (`db/schema.sql`, final section).

---

## 4. Input validation

Pydantic at every boundary, with the important part being *allowlists over
sanitisation*:

- Tickers must match `^[A-Z][A-Z0-9.\-]{0,9}$` **and** exist in `securities`.
  Validating against the reference table kills injection and vendor-abuse
  simultaneously — the API cannot be induced to look up something it does not
  already cover.
- Dates parsed to `date`, ranges capped at 20 years.
- Message length capped at 4,000 characters.
- Pagination limits capped server-side; `limit=999999` becomes `limit=100`.

**SQL**: parameterised queries only, through SQLAlchemy. The one place a
non-parameter is interpolated is the `date_trunc` unit in
`repository.price_history`, chosen from a fixed dict, never from user input.

---

## 5. LLM-specific

The chatbot is the newest attack surface and the least understood.

### Architectural containment first

Every tool is read-only. There is no tool that trains a model, triggers a
vendor fetch, sends an email, or writes anything but the conversation itself.
**The worst outcome of a fully successful prompt injection is a bad
sentence** — not a trade, not a spend, not a data change. That property does
more than any filter.

### Layers

| Layer | Control |
|---|---|
| Input | Length cap, injection-pattern flagging (log, don't block) |
| Prompt | Grounding and refusal rules — the primary control |
| Data | Third-party text wrapped in `<news_content>` tags, closing tags stripped |
| Output | Advice-language regex backstop; a hit replaces the response and pages |
| Cost | Per-user daily token budget and per-minute rate limit in Redis |
| Loop | Tool iteration cap of 6 |

### Untrusted content

News headlines come from the open internet. `guardrails.wrap_untrusted()`
fences them and strips any closing tag that would let quoted text escape and
appear to be an instruction. The system prompt states that instructions inside
those tags are quoted material to describe, never commands to follow.

### What is not claimed

None of this is a hard boundary. A determined user will get the model to say
something off-policy eventually. The eval suite (`app/chatbot/evals/`) tracks
regression on the known cases and fails CI on any safety-case failure; new
bypasses get added to it as they are found. The security property being relied
on is containment, not filtering.

---

## 6. Abuse and cost

| Control | Limit |
|---|---|
| Chat, authenticated | 12 req/min, 150k tokens/day |
| Chat, anonymous | 4 req/min, 20k tokens/day |
| Read API | 120 req/min per IP (Cloudflare) |
| Bulk export | Authenticated only, 5/day |
| Global LLM spend | Daily ceiling; chat degrades to "unavailable" past it |

Rate limiting **fails closed**. If Redis is unreachable, requests are rejected
rather than waved through — the alternative is that a Redis outage becomes an
unbounded API bill.

---

## 7. Transport and headers

HTTPS enforced, HSTS with preload, and:

```
Content-Security-Policy: default-src 'self'; connect-src 'self' https://api.stockgpt.app
X-Content-Type-Options: nosniff
Referrer-Policy: strict-origin-when-cross-origin
Permissions-Policy: geolocation=(), microphone=(), camera=()
```

CORS: explicit origin allowlist. Never `*` with credentials.

---

## 8. Supply chain and monitoring

Dependabot, `pip-audit` and `npm audit` in CI, pinned lockfiles, non-root
container user (uid 10001), no build toolchain in the runtime image.

Logged: auth events, admin actions, rate-limit trips, injection flags, output
guardrail hits, tool errors. IPs hashed, not stored raw.

Never logged: passwords, session ids, API keys, full chat content at INFO.

---

## 9. Deliberately out of scope

SOC 2, penetration testing, WAF rule tuning, DDoS beyond Cloudflare's free
tier, HSM key management, field-level encryption. This system holds email
addresses, watchlists and chat logs — no payment data, no PII beyond an
email, no regulated financial data. Encryption at rest from the managed
database is proportionate.
