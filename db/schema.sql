-- upbit-bot 스키마. 지금까지 구현한 기능(지표·신호, 모의 매매, 실거래 주문·포지션)에 필요한 테이블만 둔다.

-- 거래 대상 마켓
CREATE TABLE market (
    market_id      int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exchange       varchar(20) NOT NULL DEFAULT 'upbit',
    symbol         varchar(20) NOT NULL,
    base_currency  varchar(10) NOT NULL,
    quote_currency varchar(10) NOT NULL,
    is_active      boolean     NOT NULL DEFAULT true,
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (exchange, symbol),
    CHECK (quote_currency IN ('KRW', 'BTC', 'USDT')),
    -- 마켓 코드와 통화 컬럼이 어긋나지 않게 한다
    CHECK (symbol = quote_currency || '-' || base_currency)
);

-- 마켓 × 지표 타입별 최신 값과 신호 상태. 값이 아직 없으면(캔들 부족) value, signal은 NULL이다.
-- 신호 상태는 마지막으로 발생한 이벤트이고, *_time은 그 이벤트가 발생한 캔들의 시작 시각이다 (매매 로직 4).
CREATE TABLE indicator_info (
    market_id      int         NOT NULL REFERENCES market (market_id),
    indicator_type varchar(20) NOT NULL,
    value          double precision,
    signal         double precision,
    candle_time    timestamptz NOT NULL,
    over_state     varchar(20),
    over_time      timestamptz,
    cross_state    varchar(20),
    cross_time     timestamptz,
    updated_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (market_id, indicator_type),
    CHECK (indicator_type IN ('RSI', 'STOCHASTIC', 'MACD_SHORT', 'MACD_MID', 'MACD_LONG')),
    CHECK (over_state IN ('OVER_BOUGHT', 'OVER_SOLD')),
    CHECK (cross_state IN ('GOLDEN_CROSS', 'DEAD_CROSS')),
    -- 상태와 발생 캔들은 함께 있거나 함께 없다
    CHECK ((over_state IS NULL) = (over_time IS NULL)),
    CHECK ((cross_state IS NULL) = (cross_time IS NULL)),
    -- 신호는 지표를 계산한 캔들보다 뒤에 발생할 수 없다
    CHECK (over_time <= candle_time),
    CHECK (cross_time <= candle_time),
    -- MACD에는 과매수/과매도가 없다
    CHECK (over_state IS NULL OR indicator_type IN ('RSI', 'STOCHASTIC'))
);

-- 모의 포지션. 실제 주문 없이 매매 판단을 기록해 판단이 맞는지 검증한다.
-- 체결은 판단한 캔들의 종가로 가정하고, 평단가는 매수 수수료를 포함한다 (매매 로직 5.2).
CREATE TABLE paper_position (
    position_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    market_id       int         NOT NULL REFERENCES market (market_id),
    status          varchar(10) NOT NULL DEFAULT 'OPEN',
    entry_time      timestamptz NOT NULL,
    entry_price     numeric     NOT NULL,
    average_price   numeric     NOT NULL,
    -- 매수할 때의 매도 기준(%). 보유 중에 설정을 바꿔도 이 포지션은 이 값을 끝까지 쓴다 (매매 로직 2.3)
    take_profit_rate numeric    NOT NULL,
    stop_loss_rate  numeric     NOT NULL,
    min_profit_rate numeric     NOT NULL,
    exit_time       timestamptz,
    exit_price      numeric,
    exit_reason     varchar(20),
    net_profit_rate numeric,
    created_at      timestamptz NOT NULL DEFAULT now(),
    -- 매수 횟수(첫 매수 포함)와 누적 매수 금액(첫 매수 금액을 1로 본 비율). 추가 매수의 평단가 계산에 쓴다 (매매 로직 5.6)
    buy_count       int         NOT NULL DEFAULT 1,
    units           numeric     NOT NULL DEFAULT 1,
    CHECK (status IN ('OPEN', 'CLOSED')),
    -- 추가 매수로 평단가가 첫 매수가보다 낮아질 수 있다
    CONSTRAINT paper_position_check CHECK (entry_price > 0 AND average_price > 0),
    CHECK (take_profit_rate > 0 AND stop_loss_rate > 0 AND min_profit_rate >= 0),
    CHECK (exit_reason IN ('STOP_LOSS', 'TAKE_PROFIT', 'OVERBOUGHT_EXIT', 'DEAD_CROSS_EXIT')),
    -- 열린 포지션은 매도 정보가 모두 없고, 닫힌 포지션은 모두 있다
    CHECK (
        (status = 'OPEN' AND exit_time IS NULL AND exit_price IS NULL AND exit_reason IS NULL AND net_profit_rate IS NULL)
        OR (status = 'CLOSED' AND exit_time IS NOT NULL AND exit_price > 0 AND exit_reason IS NOT NULL
            AND net_profit_rate IS NOT NULL)
    ),
    -- 매도는 매수한 캔들보다 뒤의 캔들에서만 한다
    CHECK (exit_time > entry_time),
    CONSTRAINT paper_position_buys_check CHECK (buy_count >= 1 AND units >= 1)
);

-- 마켓당 열린 포지션은 하나 (매매 로직 5.1). 같은 마켓을 두 번 사는 것을 DB에서 막는다
CREATE UNIQUE INDEX paper_position_open_market ON paper_position (market_id) WHERE status = 'OPEN';

-- 이동평균선 대순환(일봉) 모의 포지션. 기존 매매 로직의 모의 포지션(paper_position)과 따로 기록한다.
-- 시각은 모두 판단한 일봉의 시작 시각이고, 가격은 그 캔들의 종가(손절은 손절가)로 체결됐다고 본다.
CREATE TABLE cycle_position (
    position_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    market_id        int         NOT NULL REFERENCES market (market_id),
    status           varchar(10) NOT NULL DEFAULT 'OPEN',
    entry_time       timestamptz NOT NULL,
    entry_price      numeric     NOT NULL,
    -- 매수할 때 정한 손절가 (매수 캔들까지 최근 캔들의 최저가). 보유 중에는 바꾸지 않는다
    stop_price       numeric     NOT NULL,
    -- 매도를 마지막으로 판단한 캔들. 봇이 꺼져 있던 동안의 캔들을 빠짐없이, 한 번씩만 판단하는 데 쓴다
    last_candle_time timestamptz NOT NULL,
    -- 절반 매도 (한 번만). 없으면 NULL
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

-- 마켓당 열린 포지션은 하나
CREATE UNIQUE INDEX cycle_position_open_market ON cycle_position (market_id) WHERE status = 'OPEN';

-- 실거래 주문. 거래소에 보내기 전에 기록하고, identifier를 업비트 주문의 identifier로 보낸다.
-- 응답을 받지 못하거나 봇이 멈춰도 다시 보내지 않고 identifier로 거래소에 조회해 결과를 확인한다 (매매 로직 5.1).
-- 시장가 주문만 쓴다: 매수(bid)는 원화 금액으로(업비트 ord_type=price), 매도(ask)는 수량으로(ord_type=market) 주문한다.
-- 체결 결과는 주문이 끝났을 때 합계로 기록한다. executed_funds는 체결 금액 합계(수수료 제외)다.
CREATE TABLE orders (
    order_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    market_id        int         NOT NULL REFERENCES market (market_id),
    identifier       uuid        NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    side             varchar(3)  NOT NULL,
    reason           varchar(20) NOT NULL,
    -- pending: 기록했지만 거래소 접수를 아직 확인하지 못함. failed: 거래소가 접수하지 않음.
    -- wait, done, cancel: 업비트 주문 상태
    state            varchar(10) NOT NULL DEFAULT 'pending',
    requested_amount numeric,
    requested_volume numeric,
    executed_volume  numeric     NOT NULL DEFAULT 0,
    executed_funds   numeric     NOT NULL DEFAULT 0,
    paid_fee         numeric     NOT NULL DEFAULT 0,
    created_at       timestamptz NOT NULL DEFAULT now(),
    CHECK (side IN ('bid', 'ask')),
    CHECK (state IN ('pending', 'wait', 'done', 'cancel', 'failed')),
    -- 매수는 신규 매수·추가 매수이고, 매도는 손절·익절·신호 매도다
    CONSTRAINT orders_check CHECK (
        (side = 'bid' AND reason IN ('ENTRY', 'ADD'))
        OR (side = 'ask' AND reason IN ('STOP_LOSS', 'TAKE_PROFIT', 'OVERBOUGHT_EXIT', 'DEAD_CROSS_EXIT'))
    ),
    -- 매수는 주문 금액만, 매도는 주문 수량만 있다. 체결은 주문한 만큼을 넘을 수 없다.
    -- NULL과 비교하면 CHECK가 통과되므로 IS NOT NULL을 함께 쓴다
    CHECK (
        (side = 'bid' AND requested_amount IS NOT NULL AND requested_amount > 0 AND requested_volume IS NULL AND executed_funds <= requested_amount)
        OR (side = 'ask' AND requested_volume IS NOT NULL AND requested_volume > 0 AND requested_amount IS NULL AND executed_volume <= requested_volume)
    ),
    CHECK (executed_volume >= 0 AND executed_funds >= 0 AND paid_fee >= 0),
    -- 체결 수량과 금액은 함께 있거나 함께 없다
    CHECK ((executed_volume = 0) = (executed_funds = 0)),
    -- 거래소가 접수하지 않은 주문에는 체결이 없다
    CHECK (state IN ('wait', 'done', 'cancel') OR (executed_volume = 0 AND paid_fee = 0))
);

-- 마켓당 끝나지 않은 주문은 하나 (매매 로직 5.1). 같은 마켓에 주문이 두 번 나가는 것을 DB에서 막는다
CREATE UNIQUE INDEX orders_unfinished_market ON orders (market_id) WHERE state IN ('pending', 'wait');

-- 실거래 포지션. 매수 주문이 체결되면 만들고, 매도 주문이 체결될 때마다 매도 수량과 회수 금액을 더한다.
-- entry_cost는 매수 체결 금액 + 매수 수수료, sold_proceeds는 매도 체결 금액 - 매도 수수료다.
-- 평단가(entry_cost / entry_volume)와 보유 수량(entry_volume - sold_volume)은 모델에서 계산한다.
CREATE TABLE position (
    position_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    market_id        int         NOT NULL REFERENCES market (market_id),
    status           varchar(10) NOT NULL DEFAULT 'OPEN',
    -- 매수할 때의 매도 기준(%). 보유 중에 설정을 바꿔도 이 포지션은 이 값을 끝까지 쓴다 (매매 로직 2.3)
    take_profit_rate numeric     NOT NULL,
    stop_loss_rate   numeric     NOT NULL,
    min_profit_rate  numeric     NOT NULL,
    entry_volume     numeric     NOT NULL,
    entry_cost       numeric     NOT NULL,
    sold_volume      numeric     NOT NULL DEFAULT 0,
    sold_proceeds    numeric     NOT NULL DEFAULT 0,
    opened_at        timestamptz NOT NULL,
    closed_at        timestamptz,
    exit_reason      varchar(20),
    -- 매수 횟수(첫 매수 포함)와 첫 매수 주문 금액. 추가 매수 금액과 횟수 한도에 쓴다 (매매 로직 5.6, 6.1)
    buy_count        int         NOT NULL DEFAULT 1,
    first_buy_amount numeric     NOT NULL,
    CHECK (status IN ('OPEN', 'CLOSED')),
    CHECK (take_profit_rate > 0 AND stop_loss_rate > 0 AND min_profit_rate >= 0),
    CHECK (entry_volume > 0 AND entry_cost > 0),
    -- 보유한 것보다 많이 팔 수 없다
    CHECK (sold_volume >= 0 AND sold_volume <= entry_volume AND sold_proceeds >= 0),
    CHECK (exit_reason IN ('STOP_LOSS', 'TAKE_PROFIT', 'OVERBOUGHT_EXIT', 'DEAD_CROSS_EXIT')),
    -- 열린 포지션은 종료 정보가 없고, 닫힌 포지션은 모두 있다
    CHECK (
        (status = 'OPEN' AND closed_at IS NULL AND exit_reason IS NULL)
        OR (status = 'CLOSED' AND closed_at IS NOT NULL AND closed_at >= opened_at AND exit_reason IS NOT NULL)
    ),
    CONSTRAINT position_buys_check CHECK (buy_count >= 1 AND first_buy_amount > 0)
);

-- 마켓당 열린 포지션은 하나 (매매 로직 5.1). 같은 마켓을 두 번 사는 것을 DB에서 막는다
CREATE UNIQUE INDEX position_open_market ON position (market_id) WHERE status = 'OPEN';

-- 실거래 매매 중단. 행이 있는 마켓은 주문하지 않는다(비상 손절 포함). 재시작해도 유지되고, 사람이 확인한 뒤 해제할 때만 지운다.
-- 마켓당 하나다. 이미 중단된 마켓을 다시 중단해도 처음 기록한 사유를 그대로 둔다
CREATE TABLE market_halt (
    market_id int         PRIMARY KEY REFERENCES market (market_id),
    reason    text        NOT NULL,
    halted_at timestamptz NOT NULL,
    CONSTRAINT market_halt_reason_check CHECK (btrim(reason) <> '')
);

CREATE FUNCTION set_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

CREATE TRIGGER indicator_info_updated_at
    BEFORE UPDATE ON indicator_info
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
