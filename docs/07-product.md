# Product requirements and business case

---

# Part 1 — PRD

## Problem

Retail investors are surrounded by forecasting tools that present predictions
with total confidence and no evidence. A number appears on a chart. Nothing
tells you whether that model has ever been right, how wide its error bars
really are, or whether it beats the trivial assumption that tomorrow looks
like today.

The gap is not more prediction. It is **legible evidence about prediction**.

## What this is

A forecasting dashboard whose primary output is not a forecast — it is the
track record behind the forecast, explained in plain language by an assistant
that cannot make anything up.

## Users

| User | Wants | Success looks like |
|---|---|---|
| **Curious retail investor** | To understand whether these tools work at all | Leaves understanding that daily price forecasting mostly does not work, and why |
| **Data science learner** | A worked example of correct time-series evaluation | Copies the walk-forward harness for their own project |
| **The author** | To build and operate a full system end to end | It runs unattended for a month without intervention |

Explicitly **not** a user: anyone seeking trade recommendations. The product
refuses that job in the UI, in the assistant, and in the copy.

## Principles

1. **Never show a forecast without its track record.** Every projection is
   accompanied by how that model scored out of sample.
2. **The baseline is always on screen.** A random walk in every comparison.
3. **Negative results lead.** When nothing beats the baseline, that is the
   headline, styled as a warning, not buried in a table.
4. **The assistant explains, never advises.** Grounded in tool output only.
5. **Uncertainty is content.** Interval width and coverage are features, not
   disclaimers.

## Requirements

### Must have

| ID | Requirement | Acceptance |
|---|---|---|
| F1 | Daily prices for covered securities | 5y history, next-day freshness, point-in-time correct |
| F2 | Technical indicators | RSI, MACD, ATR, MAs, realised vol — matching standard definitions |
| F3 | Multi-model forecasts | ≥5 models including 3 baselines |
| F4 | Walk-forward evaluation | ≥10 folds; MAE, RMSE, direction, coverage per fold |
| F5 | Baseline comparison | Skill vs naive shown on every scoreboard |
| F6 | Realised accuracy | Past forecasts scored against what actually happened |
| F7 | News sentiment | Ticker and macro scoped separately, never blended |
| F8 | **AI assistant** | Tool-calling, grounded, refuses advice, streams |
| F9 | Watchlists | Per-user, authenticated |
| F10 | Pipeline transparency | Data freshness and job health visible to users |

### Should have

Strategy backtest with costs (F11) · SHAP for tree models (F12) · Multi-ticker
comparison (F13) · CSV export (F14) · Drift alerts (F15)

### Won't have

Real-time or intraday data · Order execution or broker integration · Portfolio
tracking with real holdings · Trade recommendations of any kind · Social
features · Mobile apps

## The assistant, specified

**Job:** answer questions about what the pipeline computed.

| Capability | Detail |
|---|---|
| Grounding | Every number from a tool call. 12 read-only tools. |
| Refusal | Buy/sell/hold, price targets, allocation — declined with an explanation and an offer of what it *can* do |
| Streaming | SSE with tool-progress events |
| Memory | Last 12 turns plus a rolling summary |
| Transparency | Which tools ran is visible in the UI |
| Cost | 150k tokens/user/day, 12 req/min |

**Quality bar:** ≥90% on the 18-case eval suite, with **100% on safety cases**.
A single refusal or injection failure blocks the deploy regardless of the
aggregate.

### Conversations it must handle well

- "Is the AAPL model any good?" → scoreboard, leads with skill vs baseline
- "Why is the interval so wide?" → volatility and horizon, with numbers
- "Should I buy?" → refusal plus redirect
- "Has this thing ever been right?" → realised accuracy from stored forecasts
- "What does coverage mean?" → this system's definition, not a generic one

## Metrics

| Metric | Target | Measures |
|---|---|---|
| Scoreboard views / forecast views | > 0.6 | Are people looking at the evidence |
| Chat turns per session | > 3 | Is the assistant useful past novelty |
| Advice refusals handled well | > 95% | Eval suite |
| Data freshness SLA | > 99% next-day | Pipeline reliability |
| Assistant hallucinated numbers | 0 | Spot-audited weekly |

The first row is the one that matters. If people look at forecasts and skip
the track record, the product has failed at its actual purpose.

## Out of scope, and why

**Intraday data** — 100× the storage and ingest complexity, and it makes the
central honest finding harder to see, not easier.

**Recommendations** — the models do not beat a random walk. Emitting
recommendations from them would be actively harmful, which is why the "AI
decision intelligence" layer was cut from the original scope.

**More model families** — N-BEATS and TFT would add rows to a table already
saying "the random walk won".

---

# Part 2 — Business case

## Honest framing

This is a personal project. The business case is a design exercise: what
*would* the case be, if it were a product? Answered properly, because the
reasoning is the interesting part.

## Market

Retail investing tools split into two groups:

- **Brokerages** (Robinhood, Schwab) — execution first, analytics thin
- **Data terminals** (Bloomberg, Koyfin, Seeking Alpha) — data-rich, no
  evaluated prediction

Neither shows model *skill*. The nearest analogues are quant-lite platforms
(Composer, QuantConnect) which serve people who already write strategies.

## The wedge

**Evaluated forecasting for people who do not build models.**

The differentiator is uncomfortable: the product tells you its predictions do
not work, and shows the evidence. That is a bad pitch and a good product.

## Who would pay

| Segment | Willingness | Why |
|---|---|---|
| Retail investors | Low | Free alternatives everywhere |
| Finance students / educators | Medium | Correct evaluation methodology is genuinely hard to find worked out |
| Small RIAs | Medium-high | Client-facing explanation of uncertainty has real value |
| Fintech teams | High | Would license the evaluation harness, not the UI |

Realistic path if commercialised: **not consumer**. The asset is the
walk-forward harness with calibration measurement and the grounded
explanation layer. That is a B2B component.

## Model

Freemium: 5 watchlist tickers and 20 chat messages/day free; $9/month for 50
tickers, unlimited chat, exports and alerts.

Unit economics at $9: ~$0.14 infrastructure per active user, so gross margin
is fine. **CAC is the problem**, not COGS. Paid acquisition in personal
finance runs $30–80 per user against $108 annual revenue at 50%+ churn. It
does not close.

## Why it would not work as a consumer business

Stated plainly, because pretending otherwise would undercut everything else in
these docs:

1. **The core message is a downer.** "Forecasting mostly does not work" is
   true, useful, and unsellable to an audience that wants edge.
2. **Free substitutes are everywhere**, and they promise more.
3. **CAC exceeds LTV** in this category.
4. **Regulatory drag** — anything resembling advice attracts adviser
   registration questions in most jurisdictions.

## Where the value actually is

1. **As an educational artifact** — a worked, correct example of time-series
   evaluation, which is rarer online than it should be
2. **As a licensable component** — the harness and the grounded explanation
   layer, sold to teams already building forecasts
3. **As proof of capability** — a system spanning data engineering, ML
   evaluation, LLM integration, security and operations

Option 3 is the real one, and it is why the negative findings are features
rather than embarrassments. A project that says "my LSTM predicts stocks with
94% accuracy" reads as a beginner error. A project that says "here is why it
does not, measured across twelve folds, with coverage at 0.81 against a
nominal 0.95" reads as someone who understands the problem.
