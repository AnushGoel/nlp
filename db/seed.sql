-- Minimal seed so the app boots with something to look at.
-- Loaded automatically by docker-compose on first start.

INSERT INTO securities (ticker, name, exchange, sector, industry) VALUES
  ('AAPL',  'Apple Inc.',            'NASDAQ', 'Technology',        'Consumer Electronics'),
  ('MSFT',  'Microsoft Corporation', 'NASDAQ', 'Technology',        'Software'),
  ('NVDA',  'NVIDIA Corporation',    'NASDAQ', 'Technology',        'Semiconductors'),
  ('GOOGL', 'Alphabet Inc.',         'NASDAQ', 'Communication',     'Internet Content'),
  ('AMZN',  'Amazon.com Inc.',       'NASDAQ', 'Consumer Cyclical', 'Internet Retail'),
  ('TSLA',  'Tesla Inc.',            'NASDAQ', 'Consumer Cyclical', 'Auto Manufacturers')
ON CONFLICT (ticker) DO NOTHING;

-- Development user. deps.current_user falls back to this id outside production
-- so the API is usable before auth is built. The password hash is not a real
-- credential — this row cannot be logged into.
INSERT INTO users (id, email, password_hash, role) VALUES
  ('00000000-0000-0000-0000-000000000001', 'dev@localhost', 'x-not-a-credential', 'user')
ON CONFLICT (email) DO NOTHING;

INSERT INTO watchlist_items (user_id, security_id, position)
SELECT '00000000-0000-0000-0000-000000000001', id, ROW_NUMBER() OVER (ORDER BY ticker)
FROM securities WHERE ticker IN ('AAPL', 'MSFT', 'NVDA')
ON CONFLICT DO NOTHING;
