"""이동평균선 대순환 MACD 모의 매매 (일봉). 실제 주문은 내지 않고, 기존 매매 로직·포지션과 섞이지 않는다.

일봉이 마감되면(한국 시간 09:00) 마켓마다 한 번 판단한다. 체결은 그 캔들의 종가로 가정한다.

매수: 스테이지 6(단기 > 장기 > 중기, 상승의 시작)이고 MACD 3개(단-중, 단-장, 중-장)가 모두 직전 캔들보다 올랐을 때
매도 (중기-장기 MACD로 본다):
  - 캔들의 저가가 손절가(매수 때 정한 최근 일봉의 최저가)에 닿으면 손절가에 전부 판다. 시가가 더 낮으면 시가로 본다
  - MACD가 직전 캔들보다 내렸고 시그널보다 낮으면 남은 것을 모두 판다
  - MACD가 직전 캔들보다 내렸지만 시그널보다 낮지 않으면 절반을 판다 (한 번만)
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

import asyncpg

from src.app.application import Job
from src.app.config import GrandCycleSettings, Timeframe
from src.app.notifier import Notifier
from src.app.scheduler import CandleScheduler, next_candle_close, utc_now
from src.connections.database import Database
from src.exchange.candle import Candle
from src.exchange.retry import retry_read
from src.repositories.cycle_position import CyclePositionRepository
from src.repositories.models import CyclePosition
from src.trading.decision import net_profit_rate
from src.trading.indicators import ema_stage, macd
from src.trading.paper import PAPER_FEE_RATE
from src.trading.reasons import CycleExitReason

logger = logging.getLogger(__name__)

TIMEFRAME = Timeframe.DAY_1
ENTRY_STAGE = 6
# 캔들이 이보다 적으면(새로 상장한 마켓) EMA 초기 값의 차이가 커서 판단하지 않는다 (백테스트와 같은 값)
MIN_CANDLES = 61
# 마감 직후에는 마지막 몇 초의 체결이 캔들에 반영되지 않았을 수 있다. 일봉이라 10초 늦어도 판단에 영향이 없다
CLOSE_DELAY = timedelta(seconds=10)
# 봇을 시작할 때 지난 마감을 다시 판단한다. 마감 후 이 시간이 지났으면 종가에 샀다고 볼 수 없으므로 매수하지 않는다
MAX_ENTRY_DELAY = timedelta(hours=1)

_EXIT_TEXT = {CycleExitReason.STOP_LOSS: "손절", CycleExitReason.SIGNAL_CROSS: "MACD 시그널 하향"}


class CandleSource(Protocol):
    async def get_candles(self, market: str, timeframe: Timeframe, to: datetime) -> list[Candle]: ...


@dataclass(frozen=True, kw_only=True)
class CycleSignal:
    """마지막 캔들의 대순환 신호."""

    stage: int | None
    # MACD 3개가 모두 직전 캔들보다 올랐는지
    all_rising: bool
    # 중기-장기 MACD가 직전 캔들보다 내렸는지, 시그널보다 낮은지
    falling: bool
    below_signal: bool

    @property
    def entry(self) -> bool:
        return self.stage == ENTRY_STAGE and self.all_rising


def judge(candles: Sequence[Candle], settings: GrandCycleSettings) -> CycleSignal | None:
    """candles 마지막 캔들의 신호. 캔들이 MIN_CANDLES보다 적으면 None."""
    if len(candles) < MIN_CANDLES:
        return None
    s = settings
    closes = [candle.close for candle in candles]
    lines = [
        macd(closes, fast, slow, s.macd_signal)
        for fast, slow in ((s.ema_short, s.ema_mid), (s.ema_short, s.ema_long), (s.ema_mid, s.ema_long))
    ]
    changes = []
    for line in lines:
        before, now = line.main[-2:]
        if before is None or now is None:
            return None
        changes.append(now - before)
    now, signal = lines[-1].main[-1], lines[-1].signal[-1]
    if now is None or signal is None:
        return None
    return CycleSignal(
        stage=ema_stage(closes, s.ema_short, s.ema_mid, s.ema_long),
        all_rising=all(change > 0 for change in changes),
        falling=changes[-1] < 0,
        below_signal=now < signal,
    )


def cycle_profit_rate(position: CyclePosition, exit_price: Decimal) -> Decimal:
    """매수·매도 수수료를 뺀 순수익률(%). 절반을 먼저 팔았으면 두 매도가의 평균으로 판 것과 같다."""
    price = exit_price if position.half_price is None else (position.half_price + exit_price) / 2
    return net_profit_rate(
        price=price, average_price=position.entry_price * (1 + PAPER_FEE_RATE), sell_fee_rate=PAPER_FEE_RATE
    )


class GrandCyclePaper:
    """마켓별 일봉 마감 처리. 애플리케이션의 서비스로 run을 실행한다."""

    def __init__(
        self,
        *,
        upbit: CandleSource,
        database: Database,
        settings: GrandCycleSettings,
        market_ids: Mapping[str, int],
        submit: Callable[[str, Job], bool],
        notifier: Notifier,
        clock: Callable[[], datetime] = utc_now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._upbit = upbit
        self._database = database
        self._settings = settings
        self._market_ids = market_ids
        self._submit = submit
        self._notifier = notifier
        self._clock = clock
        self._sleep = sleep
        self._positions = CyclePositionRepository()

    async def run(self) -> None:
        """취소될 때까지 일봉 마감마다 판단 작업을 넘긴다. 시작할 때는 지난 마감부터 처리한다.

        봇이 꺼져 있던 동안의 매도를 다음 날 마감까지 미루지 않기 위해서다. 이미 처리한 마감이면 아무것도 바뀌지 않는다.
        """
        close = next_candle_close(self._clock(), TIMEFRAME) - TIMEFRAME.duration
        await self._sleep(max((close + CLOSE_DELAY - self._clock()).total_seconds(), 0.0))
        for market in self._settings.markets:
            self._submit(_lock_name(market), self._job(market, close))
        scheduler = CandleScheduler(
            timeframe=TIMEFRAME,
            markets=self._settings.markets,
            submit=lambda market, job: self._submit(_lock_name(market), job),
            job_factory=self._job,
            clock=self._clock,
            sleep=self._sleep,
            delay=CLOSE_DELAY,
        )
        await scheduler.run()

    def _job(self, market: str, close: datetime) -> Job:
        async def job() -> None:
            await self.on_close(market, close)

        return job

    async def on_close(self, market: str, close: datetime) -> None:
        """close에 마감된 일봉까지 판단해 모의 매수·매도를 기록하고 알린다."""
        market_id = self._market_ids[market]
        # 거래소 호출은 트랜잭션 밖에서 한다
        candles = await retry_read(
            lambda: self._upbit.get_candles(market, TIMEFRAME, close),
            what=f"daily candle fetch (market={market})",
            sleep=self._sleep,
        )
        signal = judge(candles, self._settings)
        if signal is None:
            logger.warning("grand cycle: not enough daily candles (market=%s, candles=%d)", market, len(candles))
            return
        # 방금 마감된 캔들이 없으면 지난 신호로 사지 않는다
        fresh = candles[-1].start == close - TIMEFRAME.duration
        if not fresh:
            logger.warning(
                "grand cycle: just-closed candle missing (market=%s, close=%s, last=%s)",
                market,
                close.isoformat(),
                candles[-1].start.isoformat(),
            )
        can_buy = fresh and self._clock() - close <= MAX_ENTRY_DELAY
        messages: list[str] = []
        async with self._database.transaction() as conn:
            position = await self._positions.get_open(conn, market_id)
            if position is not None:
                messages = await self._apply_exits(conn, market, position, candles)
            # 판 캔들에서는 다시 사지 않는다
            position = await self._positions.get_open(conn, market_id)
            last_exit = await self._positions.last_exit_time(conn, market_id)
            if position is None and signal.entry and can_buy and (last_exit is None or last_exit < candles[-1].start):
                opened = await self._positions.open(
                    conn,
                    market_id=market_id,
                    entry_time=candles[-1].start,
                    entry_price=candles[-1].close,
                    stop_price=min(candle.low for candle in candles[-self._settings.stop_candles :]),
                )
                if opened is not None:
                    messages.append(
                        f"🔵 [대순환 모의 매수] {market} · {_price(opened.entry_price)}원 · 손절가 {_price(opened.stop_price)}원"
                    )
                    position = opened
        # 커밋된 뒤에 기록하고 알린다
        logger.info(
            "grand cycle close (market=%s, close=%s, stage=%s, all_rising=%s, falling=%s, below_signal=%s, holding=%s)",
            market,
            close.isoformat(),
            signal.stage,
            signal.all_rising,
            signal.falling,
            signal.below_signal,
            position is not None,
        )
        for message in messages:
            logger.info("grand cycle paper trade: %s", message)
            self._notifier.notify(message)

    async def _apply_exits(
        self, conn: asyncpg.Connection, market: str, position: CyclePosition, candles: Sequence[Candle]
    ) -> list[str]:
        """아직 판단하지 않은 캔들을 오래된 것부터 하나씩 보고 매도를 기록한다. 보낼 알림을 돌려준다."""
        messages: list[str] = []
        for i, candle in enumerate(candles):
            if candle.start <= position.last_candle_time:
                continue
            if candle.low <= position.stop_price:
                price = min(position.stop_price, candle.open)
                return [*messages, await self._close(conn, market, position, candle, price, CycleExitReason.STOP_LOSS)]
            signal = judge(candles[: i + 1], self._settings)
            if signal is not None and signal.falling and signal.below_signal:
                reason = CycleExitReason.SIGNAL_CROSS
                return [*messages, await self._close(conn, market, position, candle, candle.close, reason)]
            if signal is not None and signal.falling and position.half_time is None:
                position = await self._positions.sell_half(
                    conn, position_id=position.position_id, time=candle.start, price=candle.close
                )
                rate = net_profit_rate(
                    price=candle.close,
                    average_price=position.entry_price * (1 + PAPER_FEE_RATE),
                    sell_fee_rate=PAPER_FEE_RATE,
                )
                messages.append(f"🟡 [대순환 모의 절반 매도] {market} · {_price(candle.close)}원 · {rate:+.2f}%")
            else:
                position = await self._positions.mark_judged(
                    conn, position_id=position.position_id, candle_time=candle.start
                )
        return messages

    async def _close(
        self,
        conn: asyncpg.Connection,
        market: str,
        position: CyclePosition,
        candle: Candle,
        price: Decimal,
        reason: CycleExitReason,
    ) -> str:
        rate = cycle_profit_rate(position, price)
        await self._positions.close(
            conn, position_id=position.position_id, time=candle.start, price=price, reason=reason, net_profit_rate=rate
        )
        icon = "🟢" if rate > 0 else "🔴"
        return f"{icon} [대순환 모의 매도] {market} · {_EXIT_TEXT[reason]} · {_price(price)}원 · 전체 {rate:+.2f}%"


def _lock_name(market: str) -> str:
    """애플리케이션 작업 잠금 이름. 같은 마켓의 기존 매매 작업(실시간 손절 등)을 기다리게 하지 않는다."""
    return f"grand-cycle:{market}"


def _price(value: Decimal) -> str:
    """원화 가격. 100원보다 싼 코인은 소수점까지 보여 준다."""
    return f"{value:,.0f}" if value >= 100 else f"{value.normalize():f}"
