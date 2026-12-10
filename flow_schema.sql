-- ETF 资金流看板 (flow) 独立表结构
-- 与现有国家队看板共用数据库, 但表全部以 flow_ 前缀隔离

CREATE TABLE IF NOT EXISTS flow_etf_info (
    ts_code        VARCHAR(10) PRIMARY KEY,
    name           VARCHAR(80) NOT NULL,
    exchange       VARCHAR(4) NOT NULL DEFAULT '',
    fund_type      VARCHAR(40),
    is_t0          BOOLEAN NOT NULL DEFAULT FALSE,
    benchmark_code VARCHAR(32),
    benchmark_name VARCHAR(80),
    category       VARCHAR(16) NOT NULL DEFAULT '其他',
    manager        VARCHAR(80),
    list_date      DATE,
    updated_at     TIMESTAMP NOT NULL DEFAULT NOW()
);

-- 兼容已存在的旧表
ALTER TABLE flow_etf_info
    ADD COLUMN IF NOT EXISTS category VARCHAR(16) NOT NULL DEFAULT '其他';

CREATE INDEX IF NOT EXISTS idx_flow_info_benchmark
    ON flow_etf_info (benchmark_code);

CREATE INDEX IF NOT EXISTS idx_flow_info_category
    ON flow_etf_info (category);

-- 每日份额 (上交所按日可回填 3 年, 深交所自上线日起逐日累积)
CREATE TABLE IF NOT EXISTS flow_etf_share (
    ts_code     VARCHAR(10) NOT NULL,
    trade_date  DATE NOT NULL,
    total_share NUMERIC(24,2) NOT NULL,
    PRIMARY KEY (ts_code, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_flow_share_date
    ON flow_etf_share (trade_date);

-- 每日行情快照 (采集脚本运行日写入, 用于规模/资金流估算)
CREATE TABLE IF NOT EXISTS flow_etf_quote (
    ts_code    VARCHAR(10) NOT NULL,
    trade_date DATE NOT NULL,
    close      NUMERIC(12,4),
    pct_chg    NUMERIC(8,4),
    amount     NUMERIC(20,2),
    iopv       NUMERIC(12,4),
    PRIMARY KEY (ts_code, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_flow_quote_date
    ON flow_etf_quote (trade_date);
