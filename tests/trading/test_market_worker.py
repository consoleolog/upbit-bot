import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from pytest_mock import MockerFixture

from src.app.config import (
    CandleConfirmSettings,
    ExitSettings,
    OrderSettings,
    StageFilterSettings,
    Timeframe,
    VolatilityFilterSettings,
)
from src.connections.database import Database
from src.exchange.candle import Candle
from src.exchange.upbit_client import UpbitConnectionError
from src.repositories.indicator_info import IndicatorInfoRepository
from src.repositories.market import MarketRepository
from src.repositories.models import IndicatorInfo, IndicatorType
from src.trading.decision import Action, Decision, Reason
from src.trading.indicators import Indicators, IndicatorSettings, Line, atr_rate, calculate, ema_stage
from src.trading.market_worker import (
    MAX_MISSED_CANDLES,
    MIN_CANDLES_FOR_SIGNAL,
    MarketWorker,
    ReplayResult,
    judge_candle,
    replay,
    signal_settings_at,
)
from src.trading.paper import PaperTrade
from src.trading.signals import CrossState, OverState, SignalSettings, Threshold

MACD_TYPES = (IndicatorType.MACD_SHORT, IndicatorType.MACD_MID, IndicatorType.MACD_LONG)

T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=30)
# 과매도·과매수 기준 사이에서 두 선이 겹쳐 아무 이벤트도 없는 값
FLAT = Line(main=(50.0, 50.0), signal=(50.0, 50.0))


def _indicators(*, rsi: Line = FLAT, stochastic: Line = FLAT, macd: Line = FLAT) -> Indicators:
    return Indicators(macd_short=macd, macd_mid=macd, macd_long=macd, rsi=rsi, stochastic=stochastic)


def _next(
    indicators: Indicators, previous: dict[IndicatorType, IndicatorInfo] | None = None, *, judge: bool = True
) -> dict[IndicatorType, IndicatorInfo]:
    return judge_candle(
        market_id=1,
        candle_time=T1,
        indicators=indicators,
        previous=previous or {},
        settings=SignalSettings(),
        judge=judge,
    )


def _previous(indicator_type: IndicatorType, candle_time: datetime = T0, **states: object) -> IndicatorInfo:
    return IndicatorInfo(
        market_id=1, indicator_type=indicator_type, value=1.0, signal=1.0, candle_time=candle_time, **states
    )  # type: ignore[arg-type]


def test_first_candle_has_latest_values_and_no_states() -> None:
    infos = _next(_indicators(rsi=Line(main=(None, 45.0), signal=(None, None))))

    assert set(infos) == set(IndicatorType)
    rsi = infos[IndicatorType.RSI]
    assert (rsi.market_id, rsi.candle_time, rsi.value, rsi.signal) == (1, T1, 45.0, None)
    assert all(info.over_state is None and info.cross_state is None for info in infos.values())


def test_events_set_state_and_candle_time() -> None:
    golden = Line(main=(1.0, 3.0), signal=(2.0, 2.0))
    infos = _next(
        _indicators(
            rsi=Line(main=(40.0, 30.0), signal=(35.0, 35.0)),
            stochastic=Line(main=(70.0, 80.0), signal=(78.0, 76.0)),
            macd=golden,
        )
    )

    assert (infos[IndicatorType.RSI].over_state, infos[IndicatorType.RSI].over_time) == (OverState.OVER_SOLD, T1)
    assert (infos[IndicatorType.RSI].cross_state, infos[IndicatorType.RSI].cross_time) == (CrossState.DEAD_CROSS, T1)
    assert infos[IndicatorType.STOCHASTIC].over_state == OverState.OVER_BOUGHT
    assert infos[IndicatorType.STOCHASTIC].cross_state == CrossState.GOLDEN_CROSS
    for macd_type in (IndicatorType.MACD_SHORT, IndicatorType.MACD_MID, IndicatorType.MACD_LONG):
        assert infos[macd_type].cross_state == CrossState.GOLDEN_CROSS
        assert infos[macd_type].over_state is None


def test_stochastic_over_needs_both_lines() -> None:
    infos = _next(_indicators(stochastic=Line(main=(20.0, 20.0), signal=(30.0, 30.0))))

    assert infos[IndicatorType.STOCHASTIC].over_state is None


def test_no_event_keeps_previous_states() -> None:
    previous = {
        IndicatorType.RSI: _previous(
            IndicatorType.RSI,
            over_state=OverState.OVER_SOLD,
            over_time=T0,
            cross_state=CrossState.GOLDEN_CROSS,
            cross_time=T0,
        )
    }

    rsi = _next(_indicators(rsi=Line(main=(50.0, 51.0), signal=(45.0, 46.0))), previous)[IndicatorType.RSI]

    assert (rsi.value, rsi.candle_time) == (51.0, T1)
    assert (rsi.over_state, rsi.over_time, rsi.cross_state, rsi.cross_time) == (
        OverState.OVER_SOLD,
        T0,
        CrossState.GOLDEN_CROSS,
        T0,
    )


def test_new_event_replaces_only_its_state() -> None:
    previous = {
        IndicatorType.RSI: _previous(
            IndicatorType.RSI,
            over_state=OverState.OVER_SOLD,
            over_time=T0,
            cross_state=CrossState.DEAD_CROSS,
            cross_time=T0,
        )
    }

    rsi = _next(_indicators(rsi=Line(main=(40.0, 65.0), signal=(45.0, 50.0))), previous)[IndicatorType.RSI]

    assert (rsi.over_state, rsi.over_time) == (OverState.OVER_BOUGHT, T1)
    assert (rsi.cross_state, rsi.cross_time) == (CrossState.GOLDEN_CROSS, T1)


def test_without_judging_values_update_but_states_stay() -> None:
    previous = {IndicatorType.RSI: _previous(IndicatorType.RSI, cross_state=CrossState.DEAD_CROSS, cross_time=T0)}

    rsi = _next(_indicators(rsi=Line(main=(40.0, 20.0), signal=(30.0, 30.0))), previous, judge=False)[IndicatorType.RSI]

    assert (rsi.value, rsi.candle_time) == (20.0, T1)
    assert (rsi.over_state, rsi.cross_state, rsi.cross_time) == (None, CrossState.DEAD_CROSS, T0)


DEAD = Line(main=(2.0, 1.0), signal=(1.5, 1.5))


def _rsi_and_stochastic_with_states() -> dict[IndicatorType, IndicatorInfo]:
    states = {
        "over_state": OverState.OVER_SOLD,
        "over_time": T0,
        "cross_state": CrossState.GOLDEN_CROSS,
        "cross_time": T0,
    }
    return {t: _previous(t, **states) for t in (IndicatorType.RSI, IndicatorType.STOCHASTIC)}


def test_macd_all_dead_resets_rsi_and_stochastic_states() -> None:
    infos = _next(_indicators(macd=DEAD), _rsi_and_stochastic_with_states())

    for indicator_type in (IndicatorType.RSI, IndicatorType.STOCHASTIC):
        info = infos[indicator_type]
        assert (info.over_state, info.over_time, info.cross_state, info.cross_time) == (None, None, None, None)
        # 지표 값은 그대로 갱신한다
        assert (info.value, info.candle_time) == (50.0, T1)
    assert all(infos[t].cross_state == CrossState.DEAD_CROSS for t in MACD_TYPES)


def test_macd_reset_when_last_one_turns_dead() -> None:
    previous = _rsi_and_stochastic_with_states() | {
        IndicatorType.MACD_SHORT: _previous(IndicatorType.MACD_SHORT, cross_state=CrossState.DEAD_CROSS, cross_time=T0),
        IndicatorType.MACD_MID: _previous(IndicatorType.MACD_MID, cross_state=CrossState.DEAD_CROSS, cross_time=T0),
        IndicatorType.MACD_LONG: _previous(IndicatorType.MACD_LONG, cross_state=CrossState.GOLDEN_CROSS, cross_time=T0),
    }

    # 이미 데드크로스였던 둘은 상태가 그대로이고, MACD_LONG만 골든크로스에서 데드크로스로 바뀐다
    infos = _next(_indicators(macd=DEAD), previous)

    assert infos[IndicatorType.RSI].cross_state is None
    assert infos[IndicatorType.STOCHASTIC].over_state is None


def test_macd_staying_dead_does_not_reset_again() -> None:
    dead = {"cross_state": CrossState.DEAD_CROSS, "cross_time": T0}
    previous = _rsi_and_stochastic_with_states() | {t: _previous(t, **dead) for t in MACD_TYPES}

    infos = _next(_indicators(macd=DEAD), previous)

    assert infos[IndicatorType.RSI].over_state == OverState.OVER_SOLD
    assert infos[IndicatorType.STOCHASTIC].cross_state == CrossState.GOLDEN_CROSS


def test_macd_partly_dead_does_not_reset() -> None:
    previous = _rsi_and_stochastic_with_states() | {
        IndicatorType.MACD_LONG: _previous(IndicatorType.MACD_LONG, cross_state=CrossState.GOLDEN_CROSS, cross_time=T0)
    }
    # MACD_SHORT, MACD_MID만 데드크로스. MACD_LONG은 골든크로스 상태를 유지
    indicators = Indicators(macd_short=DEAD, macd_mid=DEAD, macd_long=FLAT, rsi=FLAT, stochastic=FLAT)

    infos = _next(indicators, previous)

    assert infos[IndicatorType.RSI].over_state == OverState.OVER_SOLD


def test_without_judging_macd_does_not_reset() -> None:
    infos = _next(_indicators(macd=DEAD), _rsi_and_stochastic_with_states(), judge=False)

    assert infos[IndicatorType.RSI].over_state == OverState.OVER_SOLD


class FakeUpbit:
    def __init__(self, candles: list[Candle]) -> None:
        self.candles = candles
        self.calls: list[tuple[str, Timeframe, datetime]] = []

    async def get_candles(self, market: str, timeframe: Timeframe, to: datetime) -> list[Candle]:
        self.calls.append((market, timeframe, to))
        return self.candles


def _candles(market: str, count: int, close: datetime) -> list[Candle]:
    # 오르내리는 종가. 고가·저가는 종가 ±1
    closes = [Decimal(100 + (i * 7) % 23) for i in range(count)]
    return [
        Candle(market=market, start=close - timedelta(minutes=30 * (count - i)), open=c, high=c + 1, low=c - 1, close=c)
        for i, c in enumerate(closes)
    ]


CLOSE = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
THIRTY = timedelta(minutes=30)


def _replay(candles: list[Candle], previous: dict[IndicatorType, IndicatorInfo] | None = None) -> ReplayResult:
    return replay(
        market_id=1,
        candles=candles,
        previous=previous or {},
        timeframe=Timeframe.MINUTE_30,
        indicator_settings=IndicatorSettings(),
        signal_settings=SignalSettings(),
    )


def _replay_by_hand(
    candles: list[Candle], start: int, previous: dict[IndicatorType, IndicatorInfo]
) -> dict[IndicatorType, IndicatorInfo]:
    """기준: start번째 캔들부터 마지막까지, 각 캔들까지의 구간으로 차례로 판정한다."""
    states: Mapping[IndicatorType, IndicatorInfo] = previous
    for i in range(start, len(candles)):
        window = candles[: i + 1]
        states = judge_candle(
            market_id=1,
            candle_time=window[-1].start,
            indicators=calculate(window, IndicatorSettings()),
            previous=states,
            settings=SignalSettings(),
            judge=len(window) >= MIN_CANDLES_FOR_SIGNAL,
        )
    return states


def _done_at(candle_time: datetime) -> dict[IndicatorType, IndicatorInfo]:
    """candle_time까지 처리한 이전 상태. RSI에 지난 신호가 남아 있다."""
    return {
        t: _previous(t, candle_time)
        if t is not IndicatorType.RSI
        else _previous(t, candle_time, cross_state=CrossState.DEAD_CROSS, cross_time=candle_time)
        for t in IndicatorType
    }


def test_replay_first_time_judges_recent_candles() -> None:
    candles = _candles("KRW-BTC", 200, CLOSE)

    result = _replay(candles)

    # 최근 50개를 놓친 것으로 보고 오래된 것부터 판정해, 그동안 발생한 신호로 상태를 채운다
    assert (result.judged, result.reset) == (MAX_MISSED_CANDLES, False)
    infos = {info.indicator_type: info for info in result.infos}
    assert infos == _replay_by_hand(candles, 200 - MAX_MISSED_CANDLES, {})
    assert any(info.cross_state is not None for info in infos.values())


def test_replay_first_time_with_few_candles_judges_all() -> None:
    candles = _candles("KRW-BTC", 30, CLOSE)

    result = _replay(candles)

    # 받은 캔들이 50개보다 적으면 모두 판정한다. 150개 미만이라 값만 갱신하고 신호는 판정하지 않는다
    assert result.judged == 30
    assert all(info.over_state is None and info.cross_state is None for info in result.infos)


def test_replay_next_candle_judges_one() -> None:
    candles = _candles("KRW-BTC", 200, CLOSE)
    previous = _done_at(candles[-2].start)

    result = _replay(candles, previous)

    assert result.judged == 1
    assert {info.indicator_type: info for info in result.infos} == _replay_by_hand(candles, 199, previous)


@pytest.mark.parametrize("missed", [3, MAX_MISSED_CANDLES])
def test_replay_missed_candles_oldest_first(missed: int) -> None:
    candles = _candles("KRW-BTC", 200, CLOSE)
    previous = _done_at(candles[-missed - 1].start)

    result = _replay(candles, previous)

    assert (result.judged, result.reset) == (missed, False)
    infos = {info.indicator_type: info for info in result.infos}
    assert infos == _replay_by_hand(candles, 200 - missed, previous)
    assert all(info.candle_time == candles[-1].start for info in infos.values())


def test_replay_too_many_missed_resets_states() -> None:
    candles = _candles("KRW-BTC", 200, CLOSE)
    previous = _done_at(candles[-MAX_MISSED_CANDLES - 2].start)

    result = _replay(candles, previous)

    assert (result.judged, result.reset) == (1, True)
    # 지난 신호(RSI 데드크로스)는 남지 않고, 마지막 캔들만 새로 판정한다
    assert {info.indicator_type: info for info in result.infos} == _replay_by_hand(candles, 199, {})


def test_replay_counts_missed_by_time_not_by_received_candles() -> None:
    # 거래가 없어 캔들이 드문드문 온다. 받은 캔들은 적지만 시각으로는 50개를 넘게 놓쳤다
    candles = _candles("KRW-BTC", 200, CLOSE)
    sparse = [*candles[:150], candles[-1]]
    previous = _done_at(candles[-MAX_MISSED_CANDLES - 2].start)

    assert _replay(sparse, previous).reset


@pytest.mark.parametrize("offset", [0, 1])
def test_replay_already_processed_does_nothing(offset: int) -> None:
    candles = _candles("KRW-BTC", 200, CLOSE)

    result = _replay(candles, _done_at(candles[-1].start + THIRTY * offset))

    assert (result.infos, result.judged, result.reset) == ((), 0, False)


def _worker(
    upbit: FakeUpbit,
    database: Database,
    market_ids: dict[str, int],
    sleeps: list[float] | None = None,
    stage_filter: StageFilterSettings | None = None,
    volatility_filter: VolatilityFilterSettings | None = None,
    candle_confirm: CandleConfirmSettings | None = None,
) -> MarketWorker:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return MarketWorker(
        sleep=sleep,
        upbit=upbit,
        database=database,
        timeframe=Timeframe.MINUTE_30,
        indicator_settings=IndicatorSettings(),
        signal_settings=SignalSettings(),
        exit_settings=ExitSettings(),
        stochastic_entry_max=50.0,
        order_settings=OrderSettings(),
        market_ids=market_ids,
        stage_filter=stage_filter,
        volatility_filter=volatility_filter,
        candle_confirm=candle_confirm,
    )


async def test_no_candles_does_not_touch_database(caplog: pytest.LogCaptureFixture) -> None:
    database = MagicMock()

    await _worker(FakeUpbit([]), database, {"KRW-BTC": 1}).candle_close_job("KRW-BTC", T1)()

    database.transaction.assert_not_called()
    assert "no closed candles" in caplog.text


class FlakyUpbit(FakeUpbit):
    """정해 둔 횟수만큼 연결에 실패한 뒤 캔들을 돌려준다."""

    def __init__(self, candles: list[Candle], failures: int) -> None:
        super().__init__(candles)
        self.failures = failures

    async def get_candles(self, market: str, timeframe: Timeframe, to: datetime) -> list[Candle]:
        self.calls.append((market, timeframe, to))
        if self.failures:
            self.failures -= 1
            raise UpbitConnectionError("GET /v1/candles/minutes/30 failed to connect: ConnectError")
        return self.candles


async def test_candle_fetch_is_retried_after_connection_failure(caplog: pytest.LogCaptureFixture) -> None:
    # DNS 조회 실패 같은 일시적인 연결 실패로 이번 마감의 판단을 놓치지 않는다
    upbit = FlakyUpbit([], failures=2)
    sleeps: list[float] = []

    await _worker(upbit, MagicMock(), {"KRW-BTC": 1}, sleeps).candle_close_job("KRW-BTC", T1)()

    assert len(upbit.calls) == 3
    assert sleeps == [1.0, 2.0]
    assert "candle fetch (market=KRW-BTC) failed (UpbitConnectionError)" in caplog.text
    assert "no closed candles" in caplog.text


async def test_candle_fetch_gives_up_after_retries() -> None:
    upbit = FlakyUpbit([], failures=3)
    database = MagicMock()

    # 계속 실패하면 작업이 실패한다 (애플리케이션이 기록하고, 다음 마감에서 놓친 캔들까지 처리한다)
    with pytest.raises(UpbitConnectionError):
        await _worker(upbit, database, {"KRW-BTC": 1}, []).candle_close_job("KRW-BTC", T1)()

    assert len(upbit.calls) == 3
    database.transaction.assert_not_called()


async def test_unknown_market_fails_before_fetching() -> None:
    upbit = FakeUpbit([])

    with pytest.raises(KeyError):
        await _worker(upbit, MagicMock(), {}).candle_close_job("KRW-BTC", T1)()

    assert upbit.calls == []


async def test_missing_just_closed_candle_is_warned(caplog: pytest.LogCaptureFixture) -> None:
    close = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
    # 마지막 캔들이 방금 마감된 캔들(23:30)이 아니라 그 전 캔들(23:00)이다
    candles = _candles("KRW-BTC", 10, close - timedelta(minutes=30))
    database = MagicMock()
    database.transaction.side_effect = RuntimeError("stop before database")

    with pytest.raises(RuntimeError, match="stop before database"):
        await _worker(FakeUpbit(candles), database, {"KRW-BTC": 1}).candle_close_job("KRW-BTC", close)()

    assert "just-closed candle missing (market=KRW-BTC, expected=2026-01-09T23:30:00+00:00" in caplog.text
    assert "last=2026-01-09T23:00:00+00:00" in caplog.text


# ---------------------------------------------------------------------------
# 캔들 마감 확인 (다시 받아 방금 마감된 캔들이 바뀌지 않았는지 본다)
# ---------------------------------------------------------------------------


class SequenceUpbit(FakeUpbit):
    """받을 때마다 정해 둔 응답을 차례로 돌려준다. 다 쓰면 마지막 응답을 되풀이한다."""

    def __init__(self, responses: list[list[Candle]]) -> None:
        super().__init__(responses[-1])
        self.responses = responses

    async def get_candles(self, market: str, timeframe: Timeframe, to: datetime) -> list[Candle]:
        self.calls.append((market, timeframe, to))
        return self.responses[min(len(self.calls), len(self.responses)) - 1]


CONFIRM = CandleConfirmSettings(delay_seconds=3.0, recheck_seconds=2.0, max_rechecks=3)


def _with_last_close(candles: list[Candle], close: Decimal) -> list[Candle]:
    return [*candles[:-1], replace(candles[-1], close=close)]


async def _confirm(responses: list[list[Candle]], sleeps: list[float]) -> tuple[list[Candle], SequenceUpbit]:
    upbit = SequenceUpbit(responses)
    worker = _worker(upbit, MagicMock(), {"KRW-BTC": 1}, sleeps, candle_confirm=CONFIRM)
    first = await worker._fetch_candles("KRW-BTC", CLOSE)
    return await worker._confirm_last_candle("KRW-BTC", CLOSE, first, CONFIRM), upbit


async def test_confirm_uses_candles_when_last_candle_unchanged(caplog: pytest.LogCaptureFixture) -> None:
    candles = _candles("KRW-BTC", 200, CLOSE)
    sleeps: list[float] = []

    caplog.set_level("INFO")
    confirmed, upbit = await _confirm([candles, list(candles)], sleeps)

    # 한 번 다시 받아 같으면 바로 판단한다
    assert confirmed == candles
    assert (len(upbit.calls), sleeps) == (2, [2.0])
    assert "changed on recheck" not in caplog.text


async def test_confirm_refetches_until_last_candle_settles(caplog: pytest.LogCaptureFixture) -> None:
    # 마감 직후 마지막 체결이 반영되는 중이라 방금 마감된 캔들의 종가가 바뀐다
    caplog.set_level("INFO")
    candles = _candles("KRW-BTC", 200, CLOSE)
    settled = _with_last_close(candles, candles[-1].close + 1)
    sleeps: list[float] = []

    confirmed, upbit = await _confirm([candles, settled, settled], sleeps)

    assert confirmed == settled
    assert (len(upbit.calls), sleeps) == (3, [2.0, 2.0])
    assert "just-closed candle changed on recheck (market=KRW-BTC" in caplog.text
    assert "still changing" not in caplog.text


async def test_confirm_refetches_when_just_closed_candle_was_missing() -> None:
    # 처음에는 방금 마감된 캔들이 아직 없었다
    candles = _candles("KRW-BTC", 200, CLOSE)

    confirmed, upbit = await _confirm([candles[:-1], candles, candles], [])

    assert confirmed == candles
    assert len(upbit.calls) == 3


async def test_confirm_uses_latest_fetch_when_still_changing(caplog: pytest.LogCaptureFixture) -> None:
    candles = _candles("KRW-BTC", 200, CLOSE)
    responses = [_with_last_close(candles, candles[-1].close + i) for i in range(5)]
    sleeps: list[float] = []

    confirmed, upbit = await _confirm(responses, sleeps)

    # 처음 받기 + 다시 받기 3번. 끝까지 바뀌면 판단을 놓치지 않게 마지막으로 받은 캔들로 판단한다
    assert confirmed == responses[3]
    assert (len(upbit.calls), sleeps) == (4, [2.0, 2.0, 2.0])
    assert "just-closed candle still changing; using the latest fetch (market=KRW-BTC" in caplog.text


async def test_candle_close_job_rechecks_when_confirm_on() -> None:
    upbit = SequenceUpbit([[]])
    sleeps: list[float] = []

    await _worker(upbit, MagicMock(), {"KRW-BTC": 1}, sleeps, candle_confirm=CONFIRM).candle_close_job("KRW-BTC", T1)()

    # 마감 후 대기는 스케줄러가 하므로 작업 안에서는 다시 받기 전 간격만 기다린다
    assert (len(upbit.calls), sleeps) == (2, [2.0])


async def test_candle_close_job_fetches_once_when_confirm_off() -> None:
    upbit = SequenceUpbit([[]])
    sleeps: list[float] = []

    await _worker(upbit, MagicMock(), {"KRW-BTC": 1}, sleeps).candle_close_job("KRW-BTC", T1)()

    assert (len(upbit.calls), sleeps) == (1, [])


# ---------------------------------------------------------------------------
# 실제 PostgreSQL (TEST_DB_* 가 없으면 건너뜀)
# ---------------------------------------------------------------------------


@pytest.fixture
async def market(database: Database) -> AsyncIterator[tuple[str, int]]:
    """커밋된 테스트용 마켓. 테스트가 끝나면 지운다."""
    symbol = "KRW-T" + uuid.uuid4().hex[:8].upper()
    async with database.transaction() as conn:
        added = await MarketRepository().add(conn, symbol)
    assert added is not None
    yield symbol, added.market_id
    async with database.transaction() as conn:
        await conn.execute("DELETE FROM indicator_info WHERE market_id = $1", added.market_id)
        await conn.execute("DELETE FROM market WHERE market_id = $1", added.market_id)


async def _saved(database: Database, market_id: int) -> dict[IndicatorType, IndicatorInfo]:
    async with database.transaction() as conn:
        return await IndicatorInfoRepository().list_by_market(conn, market_id)


@pytest.mark.integration
async def test_job_saves_indicators_and_signals(database: Database, market: tuple[str, int]) -> None:
    symbol, market_id = market
    close = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
    candles = _candles(symbol, 200, close)
    upbit = FakeUpbit(candles)

    await _worker(upbit, database, {symbol: market_id}).candle_close_job(symbol, close)()

    # 마감 시각을 to로 넘겨 마감된 캔들만 받는다
    assert upbit.calls == [(symbol, Timeframe.MINUTE_30, close)]
    expected = _replay_by_hand(candles, 200 - MAX_MISSED_CANDLES, {})
    assert await _saved(database, market_id) == {t: replace(info, market_id=market_id) for t, info in expected.items()}


@pytest.mark.integration
async def test_same_close_twice_does_not_change_saved_state(database: Database, market: tuple[str, int]) -> None:
    symbol, market_id = market
    close = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
    worker = _worker(FakeUpbit(_candles(symbol, 200, close)), database, {symbol: market_id})
    await worker.candle_close_job(symbol, close)()
    first = await _saved(database, market_id)

    await worker.candle_close_job(symbol, close)()

    assert await _saved(database, market_id) == first


@pytest.mark.integration
async def test_too_few_candles_updates_values_but_keeps_states(database: Database, market: tuple[str, int]) -> None:
    symbol, market_id = market
    close = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
    earlier = close - timedelta(hours=2)
    async with database.transaction() as conn:
        await IndicatorInfoRepository().save(
            conn,
            IndicatorInfo(
                market_id=market_id,
                indicator_type=IndicatorType.RSI,
                value=10.0,
                signal=10.0,
                candle_time=earlier,
                over_state=OverState.OVER_BOUGHT,
                over_time=earlier,
            ),
        )
    candles = _candles(symbol, MIN_CANDLES_FOR_SIGNAL - 1, close)

    await _worker(FakeUpbit(candles), database, {symbol: market_id}).candle_close_job(symbol, close)()

    rsi = (await _saved(database, market_id))[IndicatorType.RSI]
    assert rsi.candle_time == candles[-1].start
    assert rsi.value == calculate(candles, IndicatorSettings()).rsi.main[-1]
    assert (rsi.over_state, rsi.over_time, rsi.cross_state) == (OverState.OVER_BOUGHT, earlier, None)


@pytest.mark.integration
async def test_job_replays_missed_candles(database: Database, market: tuple[str, int]) -> None:
    symbol, market_id = market
    candles = _candles(symbol, 200, CLOSE)
    done = candles[-4].start
    async with database.transaction() as conn:
        for info in _done_at(done).values():
            await IndicatorInfoRepository().save(conn, replace(info, market_id=market_id))

    await _worker(FakeUpbit(candles), database, {symbol: market_id}).candle_close_job(symbol, CLOSE)()

    previous = {t: replace(info, market_id=market_id) for t, info in _done_at(done).items()}
    expected = _replay_by_hand(candles, 197, previous)
    assert await _saved(database, market_id) == {t: replace(info, market_id=market_id) for t, info in expected.items()}


@pytest.mark.integration
async def test_job_judges_paper_trade_once_on_latest_candle(
    database: Database, market: tuple[str, int], mocker: MockerFixture
) -> None:
    symbol, market_id = market
    candles = _candles(symbol, 200, CLOSE)
    apply = mocker.patch("src.trading.market_worker.apply_paper_decision", new_callable=mocker.AsyncMock)
    apply.return_value = None
    worker = _worker(FakeUpbit(candles), database, {symbol: market_id})

    await worker.candle_close_job(symbol, CLOSE)()
    # 같은 마감을 다시 처리하면 저장한 것이 없으므로 판단하지 않는다 (같은 마켓을 두 번 사지 않음)
    await worker.candle_close_job(symbol, CLOSE)()

    apply.assert_awaited_once()
    kwargs = apply.await_args.kwargs
    assert (kwargs["market_id"], kwargs["candle"], kwargs["allow_buy"]) == (market_id, candles[-1], True)
    assert kwargs["states"] == await _saved(database, market_id)
    # 스테이지 필터가 없으면 신규 매수를 막지 않고, 스테이지도 계산하지 않는다
    assert kwargs["entry_allowed"] is True
    assert worker.latest_stage(symbol) is None


def _stage_filter(block: int) -> StageFilterSettings:
    return StageFilterSettings(ema_short=20, ema_mid=50, ema_long=100, block_stages=frozenset({block}))


@pytest.mark.integration
@pytest.mark.parametrize("blocked", [True, False])
async def test_job_passes_stage_filter_result(
    database: Database, market: tuple[str, int], mocker: MockerFixture, caplog: pytest.LogCaptureFixture, blocked: bool
) -> None:
    caplog.set_level("INFO")
    symbol, market_id = market
    candles = _candles(symbol, 200, CLOSE)
    # 받은 캔들의 종가로 계산한 마지막 캔들의 스테이지
    stage = ema_stage([candle.close for candle in candles], 20, 50, 100)
    assert stage is not None
    apply = mocker.patch("src.trading.market_worker.apply_paper_decision", new_callable=mocker.AsyncMock)
    apply.return_value = None
    stage_filter = _stage_filter(stage if blocked else (stage + 1) % 7)

    worker = _worker(FakeUpbit(candles), database, {symbol: market_id}, stage_filter=stage_filter)
    assert worker.latest_stage(symbol) is None

    await worker.candle_close_job(symbol, CLOSE)()

    assert apply.await_args.kwargs["entry_allowed"] is (not blocked)
    # 상태 알림에서 쓰도록 마지막 스테이지를 기억한다
    assert worker.latest_stage(symbol) == stage
    assert f"stage={stage}, atr_rate=None, entry_allowed={not blocked}" in caplog.text


@pytest.mark.integration
async def test_job_does_not_allow_buy_with_too_few_candles(
    database: Database, market: tuple[str, int], mocker: MockerFixture
) -> None:
    symbol, market_id = market
    apply = mocker.patch("src.trading.market_worker.apply_paper_decision", new_callable=mocker.AsyncMock)
    apply.return_value = None

    candles = _candles(symbol, MIN_CANDLES_FOR_SIGNAL - 1, CLOSE)
    await _worker(FakeUpbit(candles), database, {symbol: market_id}).candle_close_job(symbol, CLOSE)()

    assert apply.await_args.kwargs["allow_buy"] is False


@pytest.mark.integration
async def test_job_logs_paper_trade(
    database: Database, market: tuple[str, int], mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    symbol, market_id = market
    candles = _candles(symbol, 200, CLOSE)
    position = mocker.MagicMock(average_price=Decimal("100.05"), net_profit_rate=None)
    trade = PaperTrade(decision=Decision(action=Action.BUY, reason=Reason.ENTRY), position=position)
    mocker.patch("src.trading.market_worker.apply_paper_decision", new_callable=mocker.AsyncMock, return_value=trade)

    await _worker(FakeUpbit(candles), database, {symbol: market_id}).candle_close_job(symbol, CLOSE)()

    assert f"paper BUY (market={symbol}, reason=ENTRY" in caplog.text


class FakeLive:
    """실거래 판단 대신 호출을 기록한다. 호출될 때 지표·신호가 이미 커밋됐는지도 확인한다."""

    def __init__(self, database: Database) -> None:
        self.database = database
        self.calls: list[tuple[str, int, Candle, bool]] = []
        self.entry_allowed: list[bool] = []
        self.committed: list[bool] = []

    async def on_candle(
        self,
        market: str,
        market_id: int,
        *,
        candle: Candle,
        states: dict[IndicatorType, IndicatorInfo],
        allow_buy: bool,
        entry_allowed: bool,
        stochastic_entry_max: float,
    ) -> None:
        self.calls.append((market, market_id, candle, allow_buy))
        self.entry_allowed.append(entry_allowed)
        # 다른 커넥션에서 보이면 커밋된 것이다. 거래소를 호출하는 판단은 트랜잭션 밖에서 해야 한다
        self.committed.append(await _saved(self.database, market_id) == states)


@pytest.mark.integration
async def test_live_judges_after_commit_instead_of_paper(
    database: Database, market: tuple[str, int], mocker: MockerFixture
) -> None:
    symbol, market_id = market
    paper = mocker.patch("src.trading.market_worker.apply_paper_decision", new_callable=mocker.AsyncMock)
    close = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
    candles = _candles(symbol, 200, close)
    live = FakeLive(database)
    worker = MarketWorker(
        upbit=FakeUpbit(candles),
        database=database,
        timeframe=Timeframe.MINUTE_30,
        indicator_settings=IndicatorSettings(),
        signal_settings=SignalSettings(),
        exit_settings=ExitSettings(),
        stochastic_entry_max=50.0,
        order_settings=OrderSettings(),
        market_ids={symbol: market_id},
        live=live,  # type: ignore[arg-type]
    )

    await worker.candle_close_job(symbol, close)()
    # 이미 처리한 마감이면 다시 판단하지 않는다
    await worker.candle_close_job(symbol, close)()

    assert live.calls == [(symbol, market_id, candles[-1], True)]
    # 스테이지 필터가 없으면 신규 매수를 막지 않는다
    assert live.entry_allowed == [True]
    assert live.committed == [True]
    # 실거래일 때는 모의 실행으로 판단하지 않는다. 둘 다 하면 서로의 신호 상태를 지운다
    paper.assert_not_awaited()


@pytest.mark.integration
async def test_live_does_not_buy_with_short_window(database: Database, market: tuple[str, int]) -> None:
    symbol, market_id = market
    close = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
    live = FakeLive(database)
    worker = MarketWorker(
        upbit=FakeUpbit(_candles(symbol, MIN_CANDLES_FOR_SIGNAL - 1, close)),
        database=database,
        timeframe=Timeframe.MINUTE_30,
        indicator_settings=IndicatorSettings(),
        signal_settings=SignalSettings(),
        exit_settings=ExitSettings(),
        stochastic_entry_max=50.0,
        order_settings=OrderSettings(),
        market_ids={symbol: market_id},
        live=live,  # type: ignore[arg-type]
    )

    await worker.candle_close_job(symbol, close)()

    assert [allow_buy for *_, allow_buy in live.calls] == [False]


# ---------------------------------------------------------------------------
# 스테이지별 스토캐스틱 기준
# ---------------------------------------------------------------------------

STAGE_OVER_SOLD = StageFilterSettings(
    ema_short=5, ema_mid=8, ema_long=13, block_stages=frozenset({4}), stochastic_over_sold=((4, 20.0),)
)


def _trend(count: int, step: int) -> list[Candle]:
    """종가가 꾸준히 step씩 움직이는 캔들 (step < 0이면 스테이지 4, > 0이면 스테이지 1)."""
    return [
        Candle(market="KRW-T", start=CLOSE - THIRTY * (count - i), open=c, high=c + 1, low=c - 1, close=c)
        for i, c in enumerate(Decimal(1000 + step * i) for i in range(count))
    ]


def test_signal_settings_follow_stage_of_last_candle() -> None:
    base = SignalSettings()

    # 내림세(스테이지 4)에서는 스토캐스틱 과매도 기준을 20으로 바꾸고, 나머지 기준은 그대로 둔다
    falling = signal_settings_at(_trend(30, -5), base, STAGE_OVER_SOLD)
    assert falling == replace(base, stochastic=Threshold(over_sold=20.0, over_bought=base.stochastic.over_bought))
    # 정하지 않은 스테이지와 필터가 없을 때는 그대로
    assert signal_settings_at(_trend(30, 5), base, STAGE_OVER_SOLD) is base
    assert signal_settings_at(_trend(30, -5), base, None) is base
    assert signal_settings_at(_trend(30, -5), base, _stage_filter(4)) is base


def test_replay_judges_with_stage_over_sold() -> None:
    candles = _candles("KRW-T", 200, CLOSE)
    # 모든 스테이지의 과매도 기준을 74로 두면, 과매도 기준 74로 판정한 것과 같아야 한다
    everywhere = replace(STAGE_OVER_SOLD, stochastic_over_sold=tuple((stage, 74.0) for stage in range(7)))
    settings = SignalSettings()
    loose = replace(settings, stochastic=Threshold(over_sold=74.0, over_bought=settings.stochastic.over_bought))

    def run(signal_settings: SignalSettings, stage_filter: StageFilterSettings | None) -> ReplayResult:
        return replay(
            market_id=1,
            candles=candles,
            previous={},
            timeframe=Timeframe.MINUTE_30,
            indicator_settings=IndicatorSettings(),
            signal_settings=signal_settings,
            stage_filter=stage_filter,
        )

    assert run(settings, everywhere) == run(loose, None)
    # 기준이 실제로 결과를 바꾸는 데이터인지도 확인한다
    assert run(loose, None) != run(settings, None)


@pytest.mark.integration
@pytest.mark.parametrize("matches", [True, False])
async def test_job_passes_stage_entry_max(
    database: Database, market: tuple[str, int], mocker: MockerFixture, matches: bool
) -> None:
    symbol, market_id = market
    candles = _candles(symbol, 200, CLOSE)
    stage = ema_stage([candle.close for candle in candles], 5, 8, 13)
    assert stage is not None
    apply = mocker.patch("src.trading.market_worker.apply_paper_decision", new_callable=mocker.AsyncMock)
    apply.return_value = None
    # 마지막 캔들의 스테이지에 상한을 정했으면 그 값을, 아니면 설정의 50을 넘긴다
    table = ((stage if matches else (stage + 1) % 7, 70.0),)
    stage_filter = StageFilterSettings(
        ema_short=5, ema_mid=8, ema_long=13, block_stages=frozenset({(stage + 2) % 7}), stochastic_entry_max=table
    )

    await _worker(FakeUpbit(candles), database, {symbol: market_id}, stage_filter=stage_filter).candle_close_job(
        symbol, CLOSE
    )()

    assert apply.await_args.kwargs["stochastic_entry_max"] == (70.0 if matches else 50.0)


@pytest.mark.integration
@pytest.mark.parametrize("quiet", [True, False])
async def test_job_blocks_entry_in_quiet_market(
    database: Database, market: tuple[str, int], mocker: MockerFixture, caplog: pytest.LogCaptureFixture, quiet: bool
) -> None:
    caplog.set_level("INFO")
    symbol, market_id = market
    candles = _candles(symbol, 200, CLOSE)
    rate = atr_rate(candles, 14)
    assert rate is not None
    apply = mocker.patch("src.trading.market_worker.apply_paper_decision", new_callable=mocker.AsyncMock)
    apply.return_value = None
    # 기준을 ATR 비율보다 높게 잡으면 조용한 시장으로 보고 신규 매수를 막는다
    threshold = rate + 0.01 if quiet else rate - 0.01
    worker = _worker(
        FakeUpbit(candles),
        database,
        {symbol: market_id},
        volatility_filter=VolatilityFilterSettings(atr_period=14, min_atr_rate=threshold),
    )

    await worker.candle_close_job(symbol, CLOSE)()

    assert apply.await_args.kwargs["entry_allowed"] is (not quiet)
    assert f"atr_rate={rate:.3f}, entry_allowed={not quiet}" in caplog.text
