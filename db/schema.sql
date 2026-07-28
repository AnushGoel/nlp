-- StockGPT v2 schema (PostgreSQL 15+)
--
-- Four layers, each rebuildable from the one before it:
--
--   raw       prices_daily, news_articles, corporate_actions
--   core      securities, adjusted_prices (view)
--   features  features_daily, article_sentiment
--   serving   model_runs, forecasts, backtest_folds, strategy_backtests
--
-- Two decisions drive most of the design:
--
-- 1. Prices are stored RAW. Adjusted closes are recomputed retroactively
--    every time a split or dividend happens, so a table of adjusted prices
--    silently rewrites its own history. Any backtest reading it is training
--    on numbers that did not exist on the date it claims to know them.
--    Raw OHLCV plus corporate_actions, adjusted at read time, keeps the
--    system point-in-time correct.
--
-- 2. forecasts is APPEND-ONLY. Never update a prediction. That is what makes
--    "what did we say on March 3rd, and were we right?" answerable at all.

CREATE EXTENSION IF NOT EXISTS "pgcrypto";
CREATE EXTENSION IF NOT EXISTS "pg_trgm";
CREATE EXTENSION IF NOT EXISTS "citext";

-- ========================================================================= --
-- reference
-- ========================================================================= --

CREATE TABLE securities (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticker      TEXT        NOT NULL UNIQUE,
    name        TEXT        NOT NULL,
    exchange    TEXT        NOT NULL,
    currency    CHAR(3)     NOT NULL DEFAULT 'USD',
    sector      TEXT,
    industry    TEXT,
    is_active   BOOLEAN     NOT NULL DEFAULT TRUE,
    first_seen  DATE        NOT NULL DEFAULT CURRENT_DATE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ticker_format CHECK (ticker ~ '^[A-Z][A-Z0-9.\-]{0,9}$')
);

-- Trigram index so name search stays fast as coverage grows.
CREATE INDEX securities_name_trgm ON securities USING gin (name gin_trgm_ops);
CREATE INDEX securities_active ON securities (is_active) WHERE is_active;

-- ========================================================================= --
-- raw market data
-- ========================================================================= --

CREATE TABLE prices_daily (
    security_id BIGINT      NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    date        DATE        NOT NULL,
    open        NUMERIC(18,6) NOT NULL,
    high        NUMERIC(18,6) NOT NULL,
    low         NUMERIC(18,6) NOT NULL,
    close       NUMERIC(18,6) NOT NULL,
    volume      BIGINT        NOT NULL,
    source      TEXT          NOT NULL DEFAULT 'yfinance',
    ingested_at TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    PRIMARY KEY (security_id, date),
    CONSTRAINT ohlc_coherent CHECK (high >= low AND high >= open AND high >= close
                                    AND low <= open AND low <= close),
    CONSTRAINT positive_prices CHECK (low > 0)
);

CREATE INDEX prices_date ON prices_daily (date DESC);

COMMENT ON TABLE prices_daily IS
  'Raw unadjusted OHLCV. Never store adjusted closes here — see adjusted_prices.';

CREATE TABLE corporate_actions (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    security_id BIGINT NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    ex_date     DATE   NOT NULL,
    action_type TEXT   NOT NULL CHECK (action_type IN ('split', 'dividend')),
    ratio       NUMERIC(18,8),   -- split: 4.0 means 4-for-1
    amount      NUMERIC(18,6),   -- dividend: per-share cash
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (security_id, ex_date, action_type),
    CONSTRAINT action_payload CHECK (
        (action_type = 'split'    AND ratio  IS NOT NULL) OR
        (action_type = 'dividend' AND amount IS NOT NULL)
    )
);

-- Cumulative split factor from each date forward, applied to historical bars.
CREATE MATERIALIZED VIEW split_factors AS
SELECT p.security_id,
       p.date,
       COALESCE(EXP(SUM(LN(ca.ratio)) FILTER (WHERE ca.ex_date > p.date)
                    OVER (PARTITION BY p.security_id)), 1.0) AS cumulative_split
FROM prices_daily p
LEFT JOIN corporate_actions ca
       ON ca.security_id = p.security_id AND ca.action_type = 'split'
GROUP BY p.security_id, p.date, ca.ratio, ca.ex_date;

CREATE UNIQUE INDEX split_factors_pk ON split_factors (security_id, date);

CREATE VIEW adjusted_prices AS
SELECT s.ticker,
       p.security_id,
       p.date,
       p.open  / sf.cumulative_split AS open,
       p.high  / sf.cumulative_split AS high,
       p.low   / sf.cumulative_split AS low,
       p.close / sf.cumulative_split AS close,
       p.volume * sf.cumulative_split AS volume,
       (p.close / NULLIF(LAG(p.close) OVER w, 0)) - 1 AS daily_return,
       (p.close / MAX(p.close) OVER (PARTITION BY p.security_id
                                     ORDER BY p.date
                                     ROWS UNBOUNDED PRECEDING)) - 1 AS drawdown
FROM prices_daily p
JOIN securities s     ON s.id = p.security_id
JOIN split_factors sf ON sf.security_id = p.security_id AND sf.date = p.date
WINDOW w AS (PARTITION BY p.security_id ORDER BY p.date);

-- ========================================================================= --
-- news and sentiment
-- ========================================================================= --

CREATE TABLE news_articles (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    security_id  BIGINT REFERENCES securities(id) ON DELETE SET NULL,
    scope        TEXT   NOT NULL CHECK (scope IN ('ticker', 'macro')),
    source       TEXT   NOT NULL,
    title        TEXT   NOT NULL,
    description  TEXT,
    url          TEXT   NOT NULL UNIQUE,
    content_hash TEXT   NOT NULL,
    published_at TIMESTAMPTZ NOT NULL,
    ingested_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Same story republished under a different URL is still a duplicate.
CREATE UNIQUE INDEX news_dedupe ON news_articles (content_hash, published_at);
CREATE INDEX news_lookup ON news_articles (security_id, scope, published_at DESC);

CREATE TABLE article_sentiment (
    article_id    BIGINT NOT NULL REFERENCES news_articles(id) ON DELETE CASCADE,
    model_version TEXT   NOT NULL,          -- 'vader-3.9' today, 'finbert-v1' later
    compound      REAL   NOT NULL CHECK (compound BETWEEN -1 AND 1),
    pos           REAL   NOT NULL,
    neu           REAL   NOT NULL,
    neg           REAL   NOT NULL,
    scored_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (article_id, model_version)
);

COMMENT ON TABLE article_sentiment IS
  'Separate from news_articles so a better scorer can be run over the archive
   without refetching a single article.';

-- ========================================================================= --
-- features
-- ========================================================================= --

CREATE TABLE features_daily (
    security_id      BIGINT NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    date             DATE   NOT NULL,
    feature_set_version TEXT NOT NULL,

    close            NUMERIC(18,6) NOT NULL,
    log_return_1d    REAL,
    lag_1            REAL, lag_2 REAL, lag_3 REAL, lag_5 REAL, lag_10 REAL, lag_21 REAL,
    ma_20            REAL, ma_50 REAL, ma_200 REAL,
    realised_vol_20  REAL,
    rsi_14           REAL CHECK (rsi_14 BETWEEN 0 AND 100),
    macd             REAL, macd_signal REAL, macd_hist REAL,
    atr_14           REAL,

    day_of_week      SMALLINT, month_of_year SMALLINT,
    is_month_end     BOOLEAN, is_quarter_end BOOLEAN,
    dow_sin          REAL, dow_cos REAL,      -- cyclical encoding

    sentiment_1d     REAL, sentiment_7d REAL, sentiment_article_count_7d INT,

    computed_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (security_id, date, feature_set_version)
);

CREATE INDEX features_recent ON features_daily (security_id, date DESC);

COMMENT ON TABLE features_daily IS
  'This table IS the feature store. Feast solves cross-team discovery and
   online/offline skew, neither of which exists in a single-writer system.';

-- ========================================================================= --
-- model runs, forecasts, evaluation
-- ========================================================================= --

CREATE TABLE model_runs (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    security_id   BIGINT NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    model_name    TEXT   NOT NULL,
    params        JSONB  NOT NULL DEFAULT '{}',
    feature_set_version TEXT,
    horizon_days  SMALLINT NOT NULL,
    train_start   DATE   NOT NULL,
    train_end     DATE   NOT NULL,
    artifact_uri  TEXT,
    git_sha       TEXT,
    is_active     BOOLEAN NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- At most one active run per security/horizon: the one serving forecasts.
CREATE UNIQUE INDEX one_active_run
    ON model_runs (security_id, horizon_days) WHERE is_active;
CREATE INDEX model_runs_lookup ON model_runs (security_id, created_at DESC);

CREATE TABLE forecasts (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    model_run_id  UUID NOT NULL REFERENCES model_runs(id) ON DELETE CASCADE,
    generated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    target_date   DATE NOT NULL,
    yhat          NUMERIC(18,6) NOT NULL,
    lower_95      NUMERIC(18,6) NOT NULL,
    upper_95      NUMERIC(18,6) NOT NULL,
    UNIQUE (model_run_id, target_date),
    CONSTRAINT interval_ordered CHECK (lower_95 <= yhat AND yhat <= upper_95)
);

CREATE INDEX forecasts_target ON forecasts (target_date);

COMMENT ON TABLE forecasts IS
  'APPEND ONLY. A revoked UPDATE grant on this table is what makes historical
   accuracy measurable at all.';

CREATE TABLE backtest_folds (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    model_run_id  UUID NOT NULL REFERENCES model_runs(id) ON DELETE CASCADE,
    fold_index    SMALLINT NOT NULL,
    train_end     DATE NOT NULL,
    test_start    DATE NOT NULL,
    test_end      DATE NOT NULL,
    mae           REAL, rmse REAL, mape REAL,
    direction_acc REAL CHECK (direction_acc BETWEEN 0 AND 1),
    coverage_95   REAL CHECK (coverage_95 BETWEEN 0 AND 1),
    UNIQUE (model_run_id, fold_index)
);

COMMENT ON COLUMN backtest_folds.coverage_95 IS
  'Share of actuals inside the 95% band. Should be near 0.95; well below
   means the model is overconfident, which is the usual direction.';

CREATE TABLE feature_importance (
    model_run_id  UUID NOT NULL REFERENCES model_runs(id) ON DELETE CASCADE,
    feature_name  TEXT NOT NULL,
    mean_abs_shap REAL NOT NULL,
    direction     TEXT CHECK (direction IN ('positive', 'negative', 'mixed')),
    PRIMARY KEY (model_run_id, feature_name)
);

CREATE TABLE strategy_backtests (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    security_id         BIGINT NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    model_name          TEXT   NOT NULL,
    cost_bps            REAL   NOT NULL,
    sharpe              REAL,
    total_return_pct    REAL,
    max_drawdown_pct    REAL,
    hit_rate            REAL,
    n_trades            INT,
    buy_hold_return_pct REAL,
    buy_hold_sharpe     REAL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE strategy_backtests IS
  'Turns "MAE 2.14" into "would this have made money". Expect the answer to
   be no; the buy_hold columns are there so that comparison is unavoidable.';

-- ========================================================================= --
-- users, auth, watchlists
-- ========================================================================= --

CREATE TABLE users (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email         CITEXT NOT NULL UNIQUE,
    password_hash TEXT   NOT NULL,          -- argon2id
    role          TEXT   NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_login_at TIMESTAMPTZ
);

CREATE TABLE watchlist_items (
    user_id     UUID   NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    security_id BIGINT NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    position    SMALLINT NOT NULL DEFAULT 0,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, security_id)
);

-- ========================================================================= --
-- chat
-- ========================================================================= --

CREATE TABLE conversations (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title      TEXT,
    summary    TEXT,                        -- rolling compression of old turns
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX conversations_by_user ON conversations (user_id, updated_at DESC);

CREATE TABLE chat_messages (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id UUID NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content         TEXT NOT NULL,
    tools_used      TEXT[],
    tokens_in       INT NOT NULL DEFAULT 0,
    tokens_out      INT NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX chat_messages_thread ON chat_messages (conversation_id, created_at);

-- ========================================================================= --
-- observability
-- ========================================================================= --

CREATE TABLE ingestion_runs (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_name     TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    started_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at  TIMESTAMPTZ,
    rows_written INT,
    error        TEXT
);

CREATE INDEX ingestion_recent ON ingestion_runs (job_name, started_at DESC);

CREATE TABLE drift_alerts (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    security_id  BIGINT REFERENCES securities(id) ON DELETE CASCADE,
    metric       TEXT NOT NULL,            -- 'psi', 'ks', 'rolling_mae'
    feature_name TEXT,
    value        REAL NOT NULL,
    threshold    REAL NOT NULL,
    detected_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    acknowledged BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE audit_log (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id    UUID REFERENCES users(id) ON DELETE SET NULL,
    action     TEXT NOT NULL,
    detail     JSONB,
    ip_hash    TEXT,                        -- hashed, not raw
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ========================================================================= --
-- least privilege
-- ========================================================================= --
-- The API role can read market data and write only chat and watchlists. The
-- worker role writes the pipeline tables. Neither can UPDATE forecasts, so
-- the append-only guarantee holds even if application code has a bug.

CREATE ROLE stockgpt_api  LOGIN;
CREATE ROLE stockgpt_worker LOGIN;

GRANT SELECT ON ALL TABLES IN SCHEMA public TO stockgpt_api;
GRANT INSERT, UPDATE, DELETE ON conversations, chat_messages, watchlist_items
    TO stockgpt_api;
GRANT INSERT ON audit_log TO stockgpt_api;

GRANT SELECT, INSERT, UPDATE ON prices_daily, corporate_actions, news_articles,
    article_sentiment, features_daily, model_runs, backtest_folds,
    feature_importance, strategy_backtests, ingestion_runs, drift_alerts
    TO stockgpt_worker;
GRANT SELECT, INSERT ON forecasts TO stockgpt_worker;   -- INSERT only, no UPDATE

-- ========================================================================= --
-- refresh helper
-- ========================================================================= --
-- split_factors is materialized, so it must be refreshed after any price or
-- corporate-action ingest. The nightly job calls this as its last step.

CREATE OR REPLACE FUNCTION refresh_split_factors() RETURNS void AS $$
BEGIN
    REFRESH MATERIALIZED VIEW CONCURRENTLY split_factors;
EXCEPTION WHEN OTHERS THEN
    -- CONCURRENTLY requires a populated view; fall back on first run.
    REFRESH MATERIALIZED VIEW split_factors;
END;
$$ LANGUAGE plpgsql;
