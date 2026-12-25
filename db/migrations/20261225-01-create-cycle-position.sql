-- 대순환(일봉) 모의 포지션 테이블 (db/schema.sql의 cycle_position과 같아야 한다).
-- scripts/update.sh가 이미 있는 DB에 적용한다. 여러 번 적용해도 결과가 같다
CREATE TABLE IF NOT EXISTS cycle_position (
    position_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    market_id        int         NOT NULL REFERENCES market (market_id),
    status           varchar(10) NOT NULL DEFAULT 'OPEN',
    entry_time       timestamptz NOT NULL,
    entry_price      numeric     NOT NULL,
    stop_price       numeric     NOT NULL,
    last_candle_time timestamptz NOT NULL,
    half_time        timestamptz,
    half_price       numeric,
    exit_time        timestamptz,
    exit_price       numeric,
    exit_reason      varchar(20),
    net_profit_rate  numeric,
    created_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT cycle_position_status_check CHECK (status IN ('OPEN', 'CLOSED')),
    CONSTRAINT cycle_position_price_check CHECK (stop_price > 0 AND entry_price >= stop_price),
    CONSTRAINT cycle_position_last_candle_check CHECK (last_candle_time >= entry_time),
    CONSTRAINT cycle_position_half_check CHECK (
        (half_time IS NULL AND half_price IS NULL)
        OR (half_time IS NOT NULL AND half_price IS NOT NULL AND half_time > entry_time AND half_price > 0)
    ),
    CONSTRAINT cycle_position_exit_reason_check CHECK (exit_reason IN ('STOP_LOSS', 'SIGNAL_CROSS')),
    CONSTRAINT cycle_position_exit_check CHECK (
        (status = 'OPEN' AND exit_time IS NULL AND exit_price IS NULL AND exit_reason IS NULL AND net_profit_rate IS NULL)
        OR (status = 'CLOSED' AND exit_time IS NOT NULL AND exit_price IS NOT NULL AND exit_price > 0
            AND exit_reason IS NOT NULL AND net_profit_rate IS NOT NULL)
    ),
    CONSTRAINT cycle_position_exit_time_check CHECK (exit_time > entry_time AND (half_time IS NULL OR exit_time > half_time))
);

CREATE UNIQUE INDEX IF NOT EXISTS cycle_position_open_market ON cycle_position (market_id) WHERE status = 'OPEN';
