import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from pytest_mock import MockerFixture

from src.app.config import GrandCycleSettings, Timeframe
from src.connections.database import Database
from src.exchange.candle import Candle
from src.exchange.upbit_client import UpbitTimeoutError
from src.main import register_markets
from src.repositories.models import CyclePosition, PositionStatus
from src.trading import grand_cycle
from src.trading.grand_cycle import MIN_CANDLES, CycleSignal, GrandCyclePaper, cycle_profit_rate, judge
from src.trading.reasons import CycleExitReason

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
SETTINGS = GrandCycleSettings(markets=("KRW-BTC",))

ENTRY = CycleSignal(stage=6, all_rising=True, falling=False, below_signal=False)
HOLD = CycleSignal(stage=1, all_rising=False, falling=False, below_signal=False)
FALLING = CycleSignal(stage=1, all_rising=False, falling=True, below_signal=False)
CROSSED = CycleSignal(stage=2, all_rising=False, falling=True, below_signal=True)
BELOW_BUT_RISING = CycleSignal(stage=4, all_rising=False, falling=False, below_signal=True)


def _candles(closes: list[float], market: str = "KRW-BTC") -> list[Candle]:
    return [
        Candle(
            market=market,
            start=T0 + i * DAY,
            open=Decimal(str(close)),
            high=Decimal(str(close + 1)),
            low=Decimal(str(close - 1)),
            close=Decimal(str(close)),
        )
        for i, close in enumerate(closes)
    ]


# ---------------------------------------------------------------------------
# 신호
# ---------------------------------------------------------------------------


def test_judge_needs_enough_candles() -> None:
    assert judge(_candles([100.0] * (MIN_CANDLES - 1)), SETTINGS) is None
    assert judge(_candles([100.0] * MIN_CANDLES), SETTINGS) is not None


def test_flat_market_has_no_signal() -> None:
    signal = judge(_candles([100.0] * 80), SETTINGS)

    # EMA가 모두 같으면 스테이지가 없고, MACD는 오르지도 내리지도 않는다
    assert signal == CycleSignal(stage=0, all_rising=False, falling=False, below_signal=False)
    assert not signal.entry


def test_rebound_after_decline_gives_entry_at_stage_6() -> None:
    down = [200.0 - i for i in range(80)]
    closes = down + [down[-1] + 4.0 * i for i in range(1, 8)]
    signals = [judge(_candles(closes[:n]), SETTINGS) for n in range(80, len(closes) + 1)]

    # 하락의 4스테이지에서 반등하면 6스테이지를 거쳐 1스테이지로 간다. 6스테이지에서만 매수 신호가 난다
    assert signals[0] is not None and signals[0].stage == 4
    assert signals[-1] is not None and signals[-1].stage == 1
    entries = [s for s in signals if s is not None and s.entry]
    assert entries and all(s.stage == 6 and s.all_rising for s in entries)


def test_decline_after_rise_is_falling_and_below_signal() -> None:
    up = [100.0 + i for i in range(80)]
    signal = judge(_candles([*up, 170.0, 160.0, 150.0]), SETTINGS)

    assert signal is not None
    assert signal.falling and signal.below_signal and not signal.entry


@pytest.mark.parametrize(
    ("stage", "all_rising", "expected"), [(6, True, True), (6, False, False), (5, True, False), (None, True, False)]
)
def test_entry_needs_stage_6_and_all_macd_rising(stage: int | None, all_rising: bool, expected: bool) -> None:
    assert CycleSignal(stage=stage, all_rising=all_rising, falling=False, below_signal=False).entry is expected


def _position(half_price: Decimal | None) -> CyclePosition:
    return CyclePosition(
        position_id=1,
        market_id=1,
        status=PositionStatus.OPEN,
        entry_time=T0,
        entry_price=Decimal(100),
        stop_price=Decimal(90),
        last_candle_time=T0,
        half_time=None if half_price is None else T0 + DAY,
        half_price=half_price,
        exit_time=None,
        exit_price=None,
        exit_reason=None,
        net_profit_rate=None,
    )


def test_profit_rate_includes_fees_and_half_sale() -> None:
    fee = Decimal("0.0005")

    assert cycle_profit_rate(_position(None), Decimal(110)) == pytest.approx(
        (110 * (1 - fee) / (100 * (1 + fee)) - 1) * 100
    )
    # 절반은 130, 절반은 110에 팔면 120에 모두 판 것과 같다
    assert cycle_profit_rate(_position(Decimal(130)), Decimal(110)) == cycle_profit_rate(_position(None), Decimal(120))


# ---------------------------------------------------------------------------
# 일봉 마감 처리 (실제 PostgreSQL)
# ---------------------------------------------------------------------------

N = 70  # 기본 캔들 수. 마지막 캔들(N - 1)이 방금 마감됐다


class Bot:
    """캔들과 캔들별 신호를 정해 놓고 마감을 처리한다."""

    def __init__(self, database: Database, market: str, market_id: int, mocker: MockerFixture) -> None:
        self.database, self.market, self.market_id = database, market, market_id
        self.candles = _candles([100.0] * N, market)
        self.signals: dict[datetime, CycleSignal] = {}
        self.messages: list[str] = []
        self.late = timedelta(seconds=10)
        self.fetches = 0
        self.fail_first = False
        mocker.patch.object(
            grand_cycle, "judge", side_effect=lambda candles, _: self.signals.get(candles[-1].start, HOLD)
        )
        self.close = T0 + N * DAY
        self.paper = GrandCyclePaper(
            upbit=self,
            database=database,
            settings=GrandCycleSettings(markets=(market,)),
            market_ids={market: market_id},
            submit=lambda *_: True,
            notifier=self,
            clock=lambda: self.close + self.late,
            sleep=_no_sleep,
        )

    async def get_candles(self, market: str, timeframe: Timeframe, to: datetime) -> list[Candle]:
        assert (market, timeframe) == (self.market, Timeframe.DAY_1)
        self.fetches += 1
        if self.fail_first and self.fetches == 1:
            raise UpbitTimeoutError("timeout")
        return [candle for candle in self.candles if candle.start < to]

    def notify(self, message: str) -> None:
        self.messages.append(message)

    async def day(self, i: int, signal: CycleSignal = HOLD, **prices: int) -> None:
        """i번째 캔들을 정하고(없으면 만들고) 그 마감을 처리한다."""
        self.set(i, signal, **prices)
        await self.run(i)

    def set(self, i: int, signal: CycleSignal = HOLD, **prices: int) -> None:
        while len(self.candles) <= i:
            self.candles.append(replace(self.candles[0], start=T0 + len(self.candles) * DAY))
        self.candles[i] = replace(self.candles[i], **{key: Decimal(value) for key, value in prices.items()})
        self.signals[T0 + i * DAY] = signal

    async def run(self, i: int) -> None:
        self.close = T0 + (i + 1) * DAY
        await self.paper.on_close(self.market, self.close)

    async def rows(self) -> list[CyclePosition]:
        async with self.database.transaction() as conn:
            rows = await conn.fetch(
                "SELECT * FROM cycle_position WHERE market_id = $1 ORDER BY entry_time", self.market_id
            )
        return [CyclePosition.from_record(row) for row in rows]


async def _no_sleep(_: float) -> None:
    return None


@pytest_asyncio.fixture
async def bot(database: Database, mocker: MockerFixture) -> AsyncGenerator[Bot, None]:
    market = "KRW-T" + uuid.uuid4().hex[:8].upper()
    market_id = (await register_markets(database, [market]))[market]
    try:
        yield Bot(database, market, market_id, mocker)
    finally:
        async with database.transaction() as conn:
            await conn.execute("DELETE FROM cycle_position WHERE market_id = $1", market_id)
            await conn.execute("DELETE FROM market WHERE market_id = $1", market_id)


L = N - 1


@pytest.mark.integration
async def test_buys_at_close_with_stop_at_recent_low(bot: Bot) -> None:
    bot.set(L - 10, low=50)  # 최근 10개 밖이라 손절가에 쓰지 않는다
    bot.set(L - 9, low=80)
    await bot.day(L, ENTRY)

    (position,) = await bot.rows()
    assert (position.entry_time, position.entry_price, position.stop_price) == (T0 + L * DAY, 100, 80)
    assert len(bot.messages) == 1 and "대순환 모의 매수" in bot.messages[0]


@pytest.mark.integration
async def test_no_entry_signal_does_nothing(bot: Bot) -> None:
    await bot.day(L, HOLD)

    assert await bot.rows() == []
    assert bot.messages == []


@pytest.mark.integration
async def test_same_close_twice_changes_nothing(bot: Bot) -> None:
    await bot.day(L, ENTRY, low=90)
    await bot.day(L + 1, FALLING)
    before, sent = await bot.rows(), list(bot.messages)
    assert before[0].half_time is not None and before[0].status is PositionStatus.OPEN

    await bot.run(L + 1)

    assert await bot.rows() == before
    assert bot.messages == sent


@pytest.mark.integration
async def test_sells_half_once_then_rest_on_cross(bot: Bot) -> None:
    await bot.day(L, ENTRY, low=90)
    await bot.day(L + 1, FALLING, close=130, high=130)
    await bot.day(L + 2, FALLING, close=125, high=125)
    # 시그널 아래여도 MACD가 오르는 중이면 팔지 않는다
    await bot.day(L + 3, BELOW_BUT_RISING)
    (held,) = await bot.rows()
    assert (held.status, held.half_time, held.half_price) == (PositionStatus.OPEN, T0 + (L + 1) * DAY, 130)
    assert held.last_candle_time == T0 + (L + 3) * DAY

    await bot.day(L + 4, CROSSED, close=110, high=110)

    (closed,) = await bot.rows()
    assert (closed.exit_reason, closed.exit_price) == (CycleExitReason.SIGNAL_CROSS, 110)
    assert closed.net_profit_rate == pytest.approx(cycle_profit_rate(_position(Decimal(130)), Decimal(110)))
    assert [m.split("]")[0] for m in bot.messages] == [
        "🔵 [대순환 모의 매수",
        "🟡 [대순환 모의 절반 매도",
        "🟢 [대순환 모의 매도",
    ]


@pytest.mark.integration
@pytest.mark.parametrize(("open_", "expected"), [(100, 99), (90, 90)])
async def test_stop_loss_at_stop_price_or_gap_open(bot: Bot, open_: int, expected: int) -> None:
    # 기본 캔들의 저가는 99라 손절가는 99다. 손절은 다른 매도보다 먼저 본다
    await bot.day(L, ENTRY)
    await bot.day(L + 1, CROSSED, open=open_, low=85)

    (closed,) = await bot.rows()
    assert (closed.exit_reason, closed.exit_price) == (CycleExitReason.STOP_LOSS, expected)
    assert "손절" in bot.messages[-1] and bot.messages[-1].startswith("🔴")


@pytest.mark.integration
async def test_does_not_rebuy_on_the_candle_it_sold(bot: Bot) -> None:
    await bot.day(L, ENTRY)
    await bot.day(L + 1, ENTRY, low=85)
    await bot.run(L + 1)
    assert [p.status for p in await bot.rows()] == [PositionStatus.CLOSED]

    # 다음 캔들부터는 다시 살 수 있다
    await bot.day(L + 2, ENTRY)
    assert [p.status for p in await bot.rows()] == [PositionStatus.CLOSED, PositionStatus.OPEN]


@pytest.mark.integration
async def test_missed_candles_are_judged_in_order(bot: Bot) -> None:
    bot.set(L, ENTRY, low=90)
    await bot.run(L)
    # 이틀 동안 봇이 꺼져 있었다. 그 사이 절반 매도와 손절이 있었다
    bot.set(L + 1, FALLING, close=130, high=130, low=100)
    bot.set(L + 2, HOLD, low=85)
    await bot.day(L + 3)

    (closed,) = await bot.rows()
    assert (closed.half_time, closed.half_price) == (T0 + (L + 1) * DAY, 130)
    assert (closed.exit_time, closed.exit_price) == (T0 + (L + 2) * DAY, 90)
    assert len(bot.messages) == 3


@pytest.mark.integration
async def test_late_start_sells_but_does_not_buy(bot: Bot) -> None:
    await bot.day(L, ENTRY, low=90)
    bot.late = timedelta(hours=2)
    await bot.day(L + 1, CROSSED)
    assert (await bot.rows())[0].exit_reason is CycleExitReason.SIGNAL_CROSS

    # 마감 2시간 뒤에는 종가에 샀다고 볼 수 없다
    await bot.day(L + 2, ENTRY)
    assert len(await bot.rows()) == 1


@pytest.mark.integration
async def test_missing_last_candle_does_not_buy(bot: Bot, caplog: pytest.LogCaptureFixture) -> None:
    bot.set(L, ENTRY)

    await bot.run(L + 1)  # L + 1 캔들은 아직 없다

    assert await bot.rows() == []
    assert "just-closed candle missing" in caplog.text


@pytest.mark.integration
async def test_not_enough_candles_is_skipped(bot: Bot, mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    mocker.patch.object(grand_cycle, "judge", return_value=None)

    await bot.run(L)

    assert await bot.rows() == []
    assert "not enough daily candles" in caplog.text


@pytest.mark.integration
async def test_temporary_fetch_failure_is_retried(bot: Bot) -> None:
    bot.fail_first = True

    await bot.day(L, ENTRY)

    assert bot.fetches == 2
    assert len(await bot.rows()) == 1


# ---------------------------------------------------------------------------
# 서비스
# ---------------------------------------------------------------------------


class _StopError(Exception):
    pass


@pytest.mark.parametrize(
    ("now", "first_wait", "first_close"),
    [
        # 마감 직후에 시작하면 지연 시간을 채운 뒤 방금 마감된 캔들부터 처리한다
        (T0 + timedelta(seconds=4), 6.0, T0),
        (T0 + timedelta(hours=5), 0.0, T0),
    ],
)
async def test_run_handles_last_close_then_waits_for_next(
    mocker: MockerFixture, now: datetime, first_wait: float, first_close: datetime
) -> None:
    clock = [now]
    waits: list[float] = []
    jobs: list[tuple[str, Callable[[], Awaitable[None]]]] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock[0] += timedelta(seconds=seconds)
        if len(jobs) >= 4:
            raise _StopError

    def submit(name: str, job: Callable[[], Awaitable[None]]) -> bool:
        jobs.append((name, job))
        return True

    paper = GrandCyclePaper(
        upbit=mocker.Mock(),
        database=mocker.Mock(),
        settings=GrandCycleSettings(markets=("KRW-BTC", "KRW-ETH")),
        market_ids={"KRW-BTC": 1, "KRW-ETH": 2},
        submit=submit,
        notifier=mocker.Mock(),
        clock=lambda: clock[0],
        sleep=sleep,
    )
    on_close = mocker.patch.object(paper, "on_close", new_callable=mocker.AsyncMock)

    with pytest.raises(_StopError):
        await paper.run()
    for _, job in jobs:
        await job()

    assert waits[0] == first_wait
    # 기존 매매 작업과 다른 잠금을 쓴다
    assert [name for name, _ in jobs] == ["grand-cycle:KRW-BTC", "grand-cycle:KRW-ETH"] * 2
    assert [call.args for call in on_close.await_args_list] == [
        ("KRW-BTC", first_close),
        ("KRW-ETH", first_close),
        ("KRW-BTC", first_close + DAY),
        ("KRW-ETH", first_close + DAY),
    ]
