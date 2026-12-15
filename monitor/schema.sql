-- 热门指数监控 — 表结构 (幂等)
CREATE TABLE IF NOT EXISTS monitor_index (
    code        VARCHAR(16) PRIMARY KEY,
    name        VARCHAR(64) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order  INTEGER NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS monitor_rule (
    id            SERIAL PRIMARY KEY,
    name          VARCHAR(64) NOT NULL,
    type          VARCHAR(32) NOT NULL,
    params        JSONB NOT NULL DEFAULT '{}'::jsonb,
    level         VARCHAR(16) NOT NULL DEFAULT 'warn',
    cooldown_sec  INTEGER NOT NULL DEFAULT 300,
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS monitor_channel (
    id          SERIAL PRIMARY KEY,
    name        VARCHAR(64) NOT NULL,
    type        VARCHAR(16) NOT NULL DEFAULT 'webhook',
    url         TEXT NOT NULL,
    method      VARCHAR(8) NOT NULL DEFAULT 'POST',
    headers     JSONB NOT NULL DEFAULT '{}'::jsonb,
    secret      VARCHAR(128),
    payload_template JSONB,
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 已有库增量字段: 通道自定义消息体模板 (NULL 表示使用默认 payload)
ALTER TABLE monitor_channel ADD COLUMN IF NOT EXISTS payload_template JSONB;

CREATE TABLE IF NOT EXISTS monitor_alert (
    id            BIGSERIAL PRIMARY KEY,
    rule_id       INTEGER,
    rule_name     VARCHAR(64),
    rule_type     VARCHAR(32),
    index_code    VARCHAR(16),
    index_name    VARCHAR(64),
    level         VARCHAR(16) NOT NULL DEFAULT 'warn',
    title         VARCHAR(200) NOT NULL,
    message       TEXT,
    payload       JSONB,
    price         NUMERIC,
    pct           NUMERIC,
    triggered_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    push_status   VARCHAR(16) NOT NULL DEFAULT 'pending',
    push_result   TEXT
);

CREATE INDEX IF NOT EXISTS idx_monitor_alert_time ON monitor_alert (triggered_at DESC);
CREATE INDEX IF NOT EXISTS idx_monitor_alert_index ON monitor_alert (index_code, triggered_at DESC);

-- 默认热门指数 (可按需增删)
INSERT INTO monitor_index (code, name, symbol, enabled, sort_order) VALUES
    ('000001', '上证指数', 'sh000001', TRUE, 1),
    ('399001', '深证成指', 'sz399001', TRUE, 2),
    ('399006', '创业板指', 'sz399006', TRUE, 3),
    ('000300', '沪深300', 'sh000300', TRUE, 4),
    ('000688', '科创50', 'sh000688', TRUE, 5),
    ('000680', '科创综指', 'sh000680', TRUE, 6)
ON CONFLICT (code) DO NOTHING;

-- 默认异动规则
INSERT INTO monitor_rule (name, type, params, level, cooldown_sec, enabled)
SELECT '价格急涨急跌', 'price_jump',
       '{"window1_sec": 60, "pct1": 0.8, "window2_sec": 300, "pct2": 1.5}'::jsonb,
       'warn', 300, TRUE
WHERE NOT EXISTS (SELECT 1 FROM monitor_rule WHERE type = 'price_jump');

INSERT INTO monitor_rule (name, type, params, level, cooldown_sec, enabled)
SELECT '成交量突然放大', 'volume_spike',
       '{"lookback": 20, "multiple": 3, "min_volume": 1000}'::jsonb,
       'warn', 300, TRUE
WHERE NOT EXISTS (SELECT 1 FROM monitor_rule WHERE type = 'volume_spike');

INSERT INTO monitor_rule (name, type, params, level, cooldown_sec, enabled)
SELECT '日内新高加速', 'day_extreme',
       '{"pct_1m": 0.5}'::jsonb,
       'info', 300, TRUE
WHERE NOT EXISTS (SELECT 1 FROM monitor_rule WHERE type = 'day_extreme');
