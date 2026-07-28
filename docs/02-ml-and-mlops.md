# ML pipeline and MLOps

## The premise

Daily equity closes are close to a random walk. The honest expected outcome of
this entire pipeline is **that no model reliably beats the naive baseline**.

That is not a reason to skip the work — it is the reason to do the work
properly, because a system that reports "ARIMA won, MAE $3.41" without a
baseline is worse than useless. It manufactures false confidence. This design
is built so the negative result is visible rather than hidden.

---

## 1. Evaluation

### Walk-forward, rolling origin

```
fold 1  |=========== train ===========|== test ==|
fold 2  |============= train =============|== test ==|
fold 3  |=============== train ===============|== test ==|
...
fold 12 |======================= train =======================|== test ==|
```

One holdout is one sample. It cannot distinguish skill from luck, and with
three models it is close to guaranteed that one looks good by chance. Twelve
folds give a distribution — which is why `backtest_folds.mae_sd` exists and
why the UI shows it. If the gap between two models is smaller than the spread
across folds, they are tied.

This is the direct fix for the v1 bug where the "MAE" compared each model's
*future* forecast against the *previous* 30 days of actuals. That metric
rewarded whichever model flatlined nearest recent prices, and a model that
simply replayed the last 30 observed closes scored a perfect 0.00.

### Metrics, and what each one hides

| Metric | Reports | Blind spot |
|---|---|---|
| MAE | Average dollar error | Not comparable across price levels |
| RMSE | Same, penalising large misses | Dominated by a few outliers |
| Directional accuracy | Share of correct sign predictions | Says nothing about magnitude |
| Coverage @95% | Are the intervals honest | Usually the most damning number |
| Skill vs naive | Improvement over a random walk | The only one with a meaningful zero |
| Sharpe after costs | Whether the signal is *usable* | Backward-looking; regime-dependent |

**Coverage is the underrated one.** Nearly every published forecasting demo
reports point error and never checks whether its 95% band actually contains
95% of outcomes. It typically contains 70–85%. Measuring it takes one SQL
aggregate and is a genuine differentiator.

### Baselines, always in the table

- **Naive** — tomorrow equals today, interval widening as √h
- **Seasonal naive** — same weekday last week
- **Drift** — last value plus average historical slope

If a neural network cannot beat "tomorrow equals today", the interesting
finding is that fact, and the UI leads with it.

---

## 2. Models

| Model | Role |
|---|---|
| Naive / seasonal naive / drift | Baselines |
| ARIMA | Classical linear, order selected by grid on inner validation |
| Prophet | Trend + seasonality decomposition |
| XGBoost | Tabular framing: lags, rolling stats, calendar, sentiment |
| LSTM | Sequence model, kept from v1, now without the scaler leak |

Five families is plenty. Adding N-BEATS and Temporal Fusion Transformer to a
harness that already shows the random walk winning produces two more rows
saying the same thing.

**SHAP on XGBoost only.** TreeExplainer is exact for tree ensembles.
KernelSHAP on an LSTM is a slow approximation that invites over-reading, and
the tool returns an explicit "not defined for this model" rather than a
plausible-looking chart.

### Leakage controls

Three specific traps, all of which v1 fell into or nearly did:

1. **Scaler fit on the full series.** Fitting `MinMaxScaler` before splitting
   leaks the test period's min and max. Fit on train only.
2. **Adjusted prices as raw input.** Adjusted closes are rewritten
   retroactively on every split. Store raw, adjust at read time.
3. **Tuning on the evaluation window.** Hyper-parameter search runs on an
   *inner* split placed before the outer holdout:

```
|------------ fit ------------|-- inner val --|---- holdout ----|
                                tuning scores    backtest scores
```

---

## 3. Feature pipeline

Computed nightly into `features_daily`, versioned by `feature_set_version` so
old model runs remain reproducible.

- **Price**: log returns, lags 1/2/3/5/10/21, MA 20/50/200, rolling volatility
- **Technical**: RSI (Wilder), MACD, ATR
- **Calendar**: day of week, month, month/quarter end, cyclical sin/cos encoding
- **Sentiment**: 1-day and 7-day rolling mean, article count as a confidence weight

Every feature at date *t* uses only data available at *t*. The nightly job
asserts this with a shift check before writing.

`features_daily` **is** the feature store. Feast solves cross-team discovery
and online/offline skew; there is one writer here and one reader, and a table
with a version column covers it.

---

## 4. MLOps

Deliberately minimal, because most MLOps tooling solves team-scale problems.

| Concern | Solution | Why not the heavier option |
|---|---|---|
| Experiment tracking | `model_runs` + `backtest_folds` | MLflow's UI is nice; a SQL query is nicer when the data is already relational |
| Model registry | `model_runs.is_active`, unique per ticker×horizon | A registry is a table with a pointer |
| Artifacts | R2, URI in `model_runs.artifact_uri` | — |
| Reproducibility | `git_sha` + `params` + `feature_set_version` per run | — |
| Retraining | Scheduled nightly | Trigger-based retraining on drift is a good way to retrain on garbage |
| Drift | PSI on features, rolling MAE on predictions, into `drift_alerts` | — |
| CI for ML | Tests + eval suite on every PR | — |

Add MLflow when `SELECT ... FROM backtest_folds` stops answering the question.
Not before.

### Drift detection

Two signals:

- **Feature drift** — PSI between the last 30 days and the training
  distribution. PSI > 0.2 raises an alert.
- **Performance drift** — 30-day rolling realised MAE against backtest MAE.
  A 50% degradation raises an alert.

Alerts are recorded and surfaced, not acted on automatically. Retraining
happens on schedule. Auto-retraining on a drift trigger during a genuine
market regime change means fitting hardest to the least representative data
available.

---

## 5. The strategy layer

The part most projects skip, and the part that makes the rest mean something.

Convert each forecast to a position, apply costs, and measure:

- Sharpe after 5 bps round-trip cost
- Max drawdown
- Hit rate and trade count
- **Buy-and-hold over the same window**, in the same table, always

MAE of $3.41 is not interpretable. "Sharpe 0.12 after costs versus 0.71 for
buy-and-hold" is. Expect that result. Understanding why — costs eat the edge,
directional accuracy sits at a coin flip, and the level is easy to track while
the change is not — is the actual education in this project.

Costs are modelled as a flat spread with no slippage, market impact, borrow
cost or tax, and the tool says so in its response. Real results would be
worse.

---

## 6. Nightly job

```
02:00  ingest prices        → prices_daily, corporate_actions
02:10  ingest news          → news_articles
02:15  validate             → halt on gate failure
02:20  compute features     → features_daily
02:30  score sentiment      → article_sentiment
02:35  walk-forward backtest → backtest_folds
03:30  select + refit       → model_runs, forecasts
04:00  SHAP                 → feature_importance
04:10  strategy backtest    → strategy_backtests
04:20  drift checks         → drift_alerts
04:25  warm cache
```

Every step is idempotent — re-running a day is a no-op, not a duplicate — and
writes a row to `ingestion_runs` whether it succeeded or failed.

### Validation gates

| Check | Action on failure |
|---|---|
| Row count within 50% of the 30-day median | Halt |
| No date gaps beyond expected market holidays | Halt |
| No single-day price move beyond 50% without a matching corporate action | Quarantine that security |
| OHLC coherence (high ≥ low, etc.) | Rejected by a DB constraint |
| No duplicate (security, date) | Rejected by the primary key |

Constraints in the schema do the last two. A validation rule that lives only
in application code is a rule that eventually gets bypassed.
