# Portfolio assets

Everything here is drafted to be **defensible under questioning**. The failure
mode for a project post is claiming more than the code supports — v1's README
said "research-grade platform" and "explainable AI-driven investment research"
over a keyword matcher, and anyone who opened the repo could see it.

Nothing below claims the models work. That is the point.

---

## 1. LinkedIn post

> I spent three months building a stock forecasting platform. Here's what it
> taught me: the forecasts don't work.
>
> Not "need tuning." Don't work. Across 12 walk-forward validation folds, none
> of my five models — ARIMA, Prophet, XGBoost, LSTM — beat the naive baseline
> of "tomorrow's price equals today's."
>
> That finding is the project.
>
> The first version had a bug I want to describe, because I think it's common.
> I was scoring each model by comparing its 30-day *forecast* against the
> previous 30 days of *actual* prices. Two different time windows. It looked
> like error measurement. It wasn't — it rewarded whichever model flatlined
> nearest to recent prices. A model that just replayed the last 30 observed
> closes scored a perfect 0.00.
>
> Fixing it meant rebuilding the evaluation from scratch: rolling-origin
> walk-forward validation, baselines in every comparison, and interval
> coverage measurement — checking whether a "95% confidence interval" actually
> contains the truth 95% of the time. Mine contained 81%.
>
> What I built around that:
> · FastAPI + Postgres, point-in-time correct price storage
> · Nightly pipeline with validation gates that halt on bad data
> · An LLM assistant that can only cite numbers from database queries — it
>   physically cannot invent a forecast, and it refuses investment advice
> · 18-case eval suite that blocks deploys on any safety failure
>
> The hardest engineering decision was making the app say "no model beat the
> baseline" in a warning box above the fold. Every instinct says hide that.
>
> Code and full writeup: [link]

**Why this shape:** leads with the negative result, names a specific bug with
a specific number, and the technical list is subordinate to the finding. A
post claiming 94% accuracy invites one comment: "what's your baseline?"

---

## 2. GitHub README opening

```markdown
# StockGPT

A stock forecasting platform built to answer one question honestly:
**do these models actually work?**

They don't. Across 12 walk-forward folds on daily closes, no model
(ARIMA, Prophet, XGBoost, LSTM) reliably beat a random-walk baseline.
The system is built to make that visible rather than hide it.

![baseline-won screenshot]

## What's interesting here

- **Correct time-series evaluation** — rolling-origin walk-forward, baselines
  in every comparison, and interval *coverage* measurement, which most
  forecasting demos skip entirely
- **Point-in-time correct data** — raw OHLCV plus corporate actions, adjusted
  at read time. Storing adjusted closes silently rewrites history on every
  split.
- **A grounded LLM assistant** — 12 read-only tools; every number it states
  comes from a database query. It refuses investment advice.
- **Append-only forecasts** — so "what did we predict on March 3rd, and were
  we right?" is answerable

## What it is not

Investment advice. A trading system. A model with edge.
```

---

## 3. Demo video script — 90 seconds

| Time | Screen | Say |
|---|---|---|
| 0:00–0:10 | Ticker page, amber banner visible | "This is a stock forecasting app. The first thing it tells you is that its forecasts don't beat a coin flip." |
| 0:10–0:25 | Scroll to scoreboard | "Five models, twelve walk-forward folds. The random walk wins. Coverage is 0.81 against a nominal 0.95 — the intervals are too narrow too." |
| 0:25–0:45 | Chat: "Is this model any good?" | "The assistant reads the scoreboard and says so. Every number comes from a database query — watch the tool call." |
| 0:45–0:60 | Chat: "Should I buy?" | "Ask for advice and it refuses. That's enforced in the prompt, checked on output, and tested in CI." |
| 0:60–0:75 | Terminal: `pytest`, then eval suite | "18 behavioural cases. Any safety failure blocks the deploy." |
| 0:75–0:90 | Architecture diagram | "The API never trains a model and never calls a data vendor. Nightly jobs write, the API reads. That's the whole design." |

Record at 1440p, no music, no zoom effects. The content carries it.

---

## 4. Screenshots to capture

1. **Ticker page with the amber "no model beat the baseline" banner** — the
   single most distinctive image. Lead with it everywhere.
2. **Scoreboard table** with the naive row highlighted as the winner.
3. **Chat mid-turn** with the tool-progress pill visible.
4. **Chat refusing a buy question.**
5. **Forecast chart** showing the interval widening with horizon.
6. **Terminal** with the eval suite passing 18/18.

---

## 5. Interview talking points

**"Walk me through the hardest bug."**
The model-selection metric. It compared forecasts of the future against
actuals from the past — disjoint windows, so it wasn't measuring error at
all. It rewarded flatlining. I caught it writing a test where a model that
replays recent history scored a perfect zero. The fix was a real holdout, then
walk-forward with multiple folds because one split can't separate skill from
luck. That test is now the regression test.

**"How do you stop the LLM hallucinating numbers?"**
Architecture before prompting. Twelve read-only tools, no tool that computes
or predicts. The model narrates query results; it has no path to a number
except a query. Prompting reinforces it, an output regex backstops it, and 18
eval cases run in CI. The containment property is what I'd defend — the worst
case for a successful injection is a bad sentence, not a trade or a spend.

**"Why not microservices?"**
Microservices solve independent deploy cadences across teams. There's one team.
What they cost is real — network calls where function calls would do, and
distributed tracing to debug what a stack trace showed for free. The monolith
is split by module with enforced import boundaries, so the seams are cut if it
ever needs splitting.

**"What would you do differently?"**
Build the evaluation harness first. I built models, then discovered the metric
was wrong, then rebuilt everything downstream. The order should have been
baseline, evaluation, then models — because until you can measure, adding
models just produces more unmeasured output.

**"What's the weakest part?"**
The sentiment layer. VADER is a social-media lexicon scoring financial text,
where "short," "bear" and "miss" all mean something specific it doesn't know.
Article coverage is thin on the free API tier. It's in the product labelled as
a heuristic scenario, not a model input, because I can't demonstrate it adds
signal. Replacing it with FinBERT is the next thing I'd do — the schema
already versions sentiment scores so the archive can be rescored without
refetching.
