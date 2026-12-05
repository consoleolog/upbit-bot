import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from src.app.application import Job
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
from src.exchange.retry import retry_read
from src.repositories.indicator_info import IndicatorInfoRepository
from src.repositories.models import IndicatorInfo, IndicatorType
from src.trading.indicators import Indicators, IndicatorSettings, Line, atr_rate, calculate, ema_stage
from src.trading.live_trader import LiveTrader
from src.trading.paper import apply_paper_decision
from src.trading.signals import CrossState, SignalSettings, Threshold, cross, over

logger = logging.getLogger(__name__)

# 계산 구간이 이보다 짧으면 지표 초기 값의 차이가 커서 신호를 갱신하지 않는다 (매매 로직 3.0)
MIN_CANDLES_FOR_SIGNAL = 150
# 놓친 캔들이 이보다 많으면 그 사이의 신호는 이미 지난 것으로 보고 상태를 비운다 (매매 로직 3.0)
MAX_MISSED_CANDLES = 50

MACD_TYPES = (IndicatorType.MACD_SHORT, IndicatorType.MACD_MID, IndicatorType.MACD_LONG)


class CandleSource(Protocol):
    async def get_candles(self, market: str, timeframe: Timeframe, to: datetime) -> list[Candle]: ...


class MarketWorker:
    """마켓의 캔들 마감 처리. 마감된 캔들로 보조지표를 계산하고 신호를 판정해 DB에 저장한다."""

    def __init__(
        self,
        *,
        upbit: CandleSource,
        database: Database,
        timeframe: Timeframe,
        indicator_settings: IndicatorSettings,
        signal_settings: SignalSettings,
        exit_settings: ExitSettings,
        stochastic_entry_max: float,
        market_ids: Mapping[str, int],
        order_settings: OrderSettings,
        live: LiveTrader | None = None,
        stage_filter: StageFilterSettings | None = None,
        volatility_filter: VolatilityFilterSettings | None = None,
        candle_confirm: CandleConfirmSettings | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._upbit = upbit
        # 캔들 조회를 다시 시도하기 전 대기
        self._sleep = sleep
        self._database = database
        self._timeframe = timeframe
        self._indicator_settings = indicator_settings
        self._signal_settings = signal_settings
        self._exit_settings = exit_settings
        self._stochastic_entry_max = stochastic_entry_max
        self._market_ids = market_ids
        # 있으면 실거래로 판단하고, 없으면 모의 실행으로 기록한다 (둘 중 하나만 한다)
        self._live = live
        # 모의 실행의 추가 매수 배수·횟수 한도 (매매 로직 5.6)
        self._order_settings = order_settings
        # 있으면 마감된 캔들의 3중 EMA 스테이지가 막는 스테이지일 때 신규 매수하지 않는다
        self._stage_filter = stage_filter
        # 있으면 마감된 캔들의 ATR 비율이 기준보다 작을 때 신규 매수하지 않는다
        self._volatility_filter = volatility_filter
        # 있으면 캔들을 다시 받아 방금 마감된 캔들이 바뀌지 않았는지 확인한 뒤 판단한다 (마감 후 대기는 스케줄러가 한다)
        self._candle_confirm = candle_confirm
        # 마켓별 마지막으로 계산한 스테이지 (상태 알림용). 봇이 시작한 뒤 아직 계산하지 않았으면 없다
        self._stages: dict[str, int | None] = {}
        self._indicator_infos = IndicatorInfoRepository()

    def latest_stage(self, market: str) -> int | None:
        """마지막 캔들 마감 때 계산한 3중 EMA 스테이지. 스테이지 필터가 없거나 아직 계산하지 않았으면 None."""
        return self._stages.get(market)

    def candle_close_job(self, market: str, close: datetime) -> Job:
        """스케줄러에 넘기는 작업. 마켓의 close 시각 캔들 마감을 처리한다."""

        async def job() -> None:
            await self.on_candle_close(market, close)

        return job

    async def _fetch_candles(self, market: str, close: datetime) -> list[Candle]:
        # 일시적인 실패(DNS 등)로 이번 마감의 판단을 놓치지 않게 다시 시도한다
        return await retry_read(
            lambda: self._upbit.get_candles(market, self._timeframe, close),
            what=f"candle fetch (market={market})",
            sleep=self._sleep,
        )

    async def _confirm_last_candle(
        self, market: str, close: datetime, candles: list[Candle], confirm: CandleConfirmSettings
    ) -> list[Candle]:
        """잠시 뒤 다시 받아 마지막 캔들(방금 마감된 캔들)이 같으면 그대로 쓴다.

        다르면 아직 체결이 반영되는 중이었던 것이므로 다시 받기를 되풀이한다. 끝까지 바뀌면 마지막으로 받은 캔들을 쓴다.
        """
        for attempt in range(1, confirm.max_rechecks + 1):
            await self._sleep(confirm.recheck_seconds)
            again = await self._fetch_candles(market, close)
            if (candles[-1] if candles else None) == (again[-1] if again else None):
                return again
            logger.info(
                "just-closed candle changed on recheck (market=%s, close=%s, attempt=%d/%d)",
                market,
                close.isoformat(),
                attempt,
                confirm.max_rechecks,
            )
            candles = again
        logger.warning(
            "just-closed candle still changing; using the latest fetch (market=%s, close=%s)", market, close.isoformat()
        )
        return candles

    async def on_candle_close(self, market: str, close: datetime) -> None:
        market_id = self._market_ids[market]
        # 거래소 호출은 트랜잭션 밖에서 한다
        candles = await self._fetch_candles(market, close)
        if self._candle_confirm is not None:
            candles = await self._confirm_last_candle(market, close, candles, self._candle_confirm)
        if not candles:
            logger.warning("no closed candles (market=%s, close=%s)", market, close.isoformat())
            return
        expected = close - self._timeframe.duration
        if candles[-1].start != expected:
            # 업비트 반영 지연이나 거래 없음으로 방금 마감된 캔들이 빠졌다. 그 캔들의 신호를 놓칠 수 있으므로 알린다
            logger.warning(
                "just-closed candle missing (market=%s, expected=%s, last=%s)",
                market,
                expected.isoformat(),
                candles[-1].start.isoformat(),
            )
        stage = None
        if self._stage_filter is not None:
            f = self._stage_filter
            stage = ema_stage([candle.close for candle in candles], f.ema_short, f.ema_mid, f.ema_long)
            self._stages[market] = stage
        entry_allowed = self._stage_filter is None or self._stage_filter.allows(stage)
        atr = None
        if self._volatility_filter is not None:
            atr = atr_rate(candles, self._volatility_filter.atr_period)
            entry_allowed = entry_allowed and self._volatility_filter.allows(atr)
        entry_max = (
            self._stochastic_entry_max
            if self._stage_filter is None
            else self._stage_filter.stochastic_entry_max_at(stage, self._stochastic_entry_max)
        )
        async with self._database.transaction() as conn:
            previous = await self._indicator_infos.list_by_market(conn, market_id)
            result = replay(
                market_id=market_id,
                candles=candles,
                previous=previous,
                timeframe=self._timeframe,
                indicator_settings=self._indicator_settings,
                signal_settings=self._signal_settings,
                stage_filter=self._stage_filter,
            )
            saved = [info for info in result.infos if await self._indicator_infos.save(conn, info) is not None]
            # 새로 처리한 최신 캔들에서만 한 번 판단한다 (매매 로직 3.0). 이미 처리한 마감이면 저장한 것이 없다
            trade = None
            if saved and self._live is None:
                trade = await apply_paper_decision(
                    conn,
                    market_id=market_id,
                    candle=candles[-1],
                    states={info.indicator_type: info for info in result.infos},
                    exit_settings=self._exit_settings,
                    stochastic_entry_max=entry_max,
                    allow_buy=len(candles) >= MIN_CANDLES_FOR_SIGNAL,
                    order_settings=self._order_settings,
                    entry_allowed=entry_allowed,
                )
        if saved and self._live is not None:
            # 실거래는 거래소를 호출하므로 지표·신호를 커밋한 뒤 트랜잭션 밖에서 판단한다
            await self._live.on_candle(
                market,
                market_id,
                candle=candles[-1],
                states={info.indicator_type: info for info in result.infos},
                allow_buy=len(candles) >= MIN_CANDLES_FOR_SIGNAL,
                entry_allowed=entry_allowed,
                stochastic_entry_max=entry_max,
            )
        # 커밋된 뒤에 기록한다
        if result.reset:
            logger.warning("missed more than %d candles; signal states reset (market=%s)", MAX_MISSED_CANDLES, market)
        logger.info(
            "candle close (market=%s, close=%s, candles=%d, last=%s, judged=%d, saved=%d, "
            "stage=%s, atr_rate=%s, entry_allowed=%s) %s",
            market,
            close.isoformat(),
            len(candles),
            candles[-1].start_kst.isoformat(),
            result.judged,
            len(saved),
            stage,
            None if atr is None else f"{atr:.3f}",
            entry_allowed,
            " ".join(_describe(info) for info in saved),
        )
        if trade is not None:
            position = trade.position
            logger.info(
                "paper %s (market=%s, reason=%s, candle=%s, price=%s, average_price=%s, buy_count=%s, "
                "net_profit_rate=%s)",
                trade.decision.action,
                market,
                trade.decision.reason,
                candles[-1].start_kst.isoformat(),
                candles[-1].close,
                position.average_price,
                position.buy_count,
                position.net_profit_rate,
            )


@dataclass(frozen=True, kw_only=True)
class ReplayResult:
    infos: tuple[IndicatorInfo, ...]
    # 판정한 캔들 수. 놓친 캔들을 다시 판정하면 2 이상이다
    judged: int
    # 놓친 캔들이 너무 많아 신호 상태를 비웠는지
    reset: bool


def replay(
    *,
    market_id: int,
    candles: Sequence[Candle],
    previous: Mapping[IndicatorType, IndicatorInfo],
    timeframe: Timeframe,
    indicator_settings: IndicatorSettings,
    signal_settings: SignalSettings,
    stage_filter: StageFilterSettings | None = None,
) -> ReplayResult:
    """마지막으로 처리한 캔들 이후의 마감 캔들을 오래된 것부터 하나씩 판정한다 (매매 로직 3.0).

    처음 처리하면 최근 MAX_MISSED_CANDLES개를 놓친 것으로 보고 판정해, 그동안 실제로 발생한 신호로 상태를 채운다.
    놓친 캔들이 MAX_MISSED_CANDLES를 넘으면 신호 상태를 비우고 마지막 캔들만 판정한다.
    각 캔들의 지표는 받은 캔들 중 그 캔들까지의 구간으로 계산한다. 이미 모두 처리했으면 infos는 비어 있다.
    stage_filter에 스테이지별 스토캐스틱 과매도 기준이 있으면, 판정하는 캔들의 스테이지에 맞는 기준을 쓴다.
    """
    last_done = max((info.candle_time for info in previous.values()), default=None)
    latest = candles[-1].start
    if last_done is not None and last_done >= latest:
        return ReplayResult(infos=(), judged=0, reset=False)
    # 거래가 없는 구간은 캔들이 없으므로 받은 개수가 아니라 시각 차이로 센다
    reset = last_done is not None and (latest - last_done) // timeframe.duration > MAX_MISSED_CANDLES
    if last_done is None:
        states: Mapping[IndicatorType, IndicatorInfo] = {}
        targets = list(range(max(len(candles) - MAX_MISSED_CANDLES, 0), len(candles)))
    elif reset:
        states = {}
        targets = [len(candles) - 1]
    else:
        states = previous
        targets = [i for i, candle in enumerate(candles) if candle.start > last_done]
    for i in targets:
        window = candles[: i + 1]
        states = judge_candle(
            market_id=market_id,
            candle_time=window[-1].start,
            indicators=calculate(window, indicator_settings),
            previous=states,
            settings=signal_settings_at(window, signal_settings, stage_filter),
            judge=len(window) >= MIN_CANDLES_FOR_SIGNAL,
        )
    return ReplayResult(infos=tuple(states.values()), judged=len(targets), reset=reset)


def signal_settings_at(
    window: Sequence[Candle], settings: SignalSettings, stage_filter: StageFilterSettings | None
) -> SignalSettings:
    """window 마지막 캔들의 스테이지에 맞춘 신호 기준. 스테이지별 스토캐스틱 과매도 기준이 없으면 그대로 돌려준다."""
    if stage_filter is None or not stage_filter.stochastic_over_sold:
        return settings
    f = stage_filter
    stage = ema_stage([candle.close for candle in window], f.ema_short, f.ema_mid, f.ema_long)
    over_sold = f.stochastic_over_sold_at(stage, settings.stochastic.over_sold)
    if over_sold == settings.stochastic.over_sold:
        return settings
    return replace(settings, stochastic=Threshold(over_sold=over_sold, over_bought=settings.stochastic.over_bought))


def judge_candle(
    *,
    market_id: int,
    candle_time: datetime,
    indicators: Indicators,
    previous: Mapping[IndicatorType, IndicatorInfo],
    settings: SignalSettings,
    judge: bool,
) -> dict[IndicatorType, IndicatorInfo]:
    """캔들 하나(candle_time)의 지표 값과 신호 상태 (매매 로직 4.1, 7).

    이벤트가 없거나 판정하지 않으면(judge=False) 이전 상태를 그대로 둔다.
    MACD 3종이 모두 데드크로스가 되면 RSI와 스토캐스틱의 신호 상태를 비운다.
    """
    # 지표 타입별 (값 목록, 과매도/과매수 기준, 과매도/과매수 판정에 시그널선도 쓰는지)
    sources: dict[IndicatorType, tuple[Line, Threshold | None, bool]] = {
        IndicatorType.RSI: (indicators.rsi, settings.rsi, False),
        IndicatorType.STOCHASTIC: (indicators.stochastic, settings.stochastic, True),
        IndicatorType.MACD_SHORT: (indicators.macd_short, None, False),
        IndicatorType.MACD_MID: (indicators.macd_mid, None, False),
        IndicatorType.MACD_LONG: (indicators.macd_long, None, False),
    }
    infos: dict[IndicatorType, IndicatorInfo] = {}
    for indicator_type, (line, threshold, with_signal) in sources.items():
        before = previous.get(indicator_type)
        info = IndicatorInfo(
            market_id=market_id,
            indicator_type=indicator_type,
            value=line.main[-1],
            signal=line.signal[-1],
            candle_time=candle_time,
            over_state=before.over_state if before else None,
            over_time=before.over_time if before else None,
            cross_state=before.cross_state if before else None,
            cross_time=before.cross_time if before else None,
        )
        if judge:
            values = (line.main[-1], line.signal[-1]) if with_signal else (line.main[-1],)
            if threshold is not None and (over_state := over(values, threshold)) is not None:
                info = replace(info, over_state=over_state, over_time=candle_time)
            if (cross_state := cross(line)) is not None:
                info = replace(info, cross_state=cross_state, cross_time=candle_time)
        infos[indicator_type] = info
    if _macd_turned_all_dead(previous, infos):
        for indicator_type in (IndicatorType.RSI, IndicatorType.STOCHASTIC):
            infos[indicator_type] = replace(
                infos[indicator_type], over_state=None, over_time=None, cross_state=None, cross_time=None
            )
    return infos


def _macd_turned_all_dead(
    previous: Mapping[IndicatorType, IndicatorInfo], current: Mapping[IndicatorType, IndicatorInfo]
) -> bool:
    """MACD 3종이 모두 데드크로스이고, 그중 하나라도 이번 캔들에서 데드크로스가 됐는지 (매매 로직 7).

    데드크로스가 이어지는 동안 매 캔들 초기화를 반복하지 않기 위해 바뀐 경우만 본다.
    """
    dead = CrossState.DEAD_CROSS
    if any(current[t].cross_state != dead for t in MACD_TYPES):
        return False
    return any(t not in previous or previous[t].cross_state != dead for t in MACD_TYPES)


def _describe(info: IndicatorInfo) -> str:
    """로그용 요약. 값은 유효숫자로 적어, 가격이 낮은 코인의 작은 MACD 값도 0으로 보이지 않게 한다."""

    def number(value: float | None) -> str:
        return "None" if value is None else f"{value:.6g}"

    return (
        f"{info.indicator_type}={number(info.value)}/{number(info.signal)}"
        f"[over={info.over_state}, cross={info.cross_state}]"
    )
