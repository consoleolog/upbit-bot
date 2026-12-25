import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from src.trading.indicators import IndicatorSettings
from src.trading.signals import SignalSettings, Threshold

MARKET_PREFIX = "KRW-"


class ConfigError(ValueError):
    """설정 파일이 없거나 형식·값이 잘못됨."""


class Timeframe(StrEnum):
    """업비트 캔들 단위. 일봉은 대순환(grand_cycle)만 쓰고, 설정의 timeframe에는 쓸 수 없다."""

    MINUTE_1 = "1m"
    MINUTE_3 = "3m"
    MINUTE_5 = "5m"
    MINUTE_10 = "10m"
    MINUTE_15 = "15m"
    MINUTE_30 = "30m"
    MINUTE_60 = "60m"
    MINUTE_240 = "240m"
    DAY_1 = "1d"

    @property
    def duration(self) -> timedelta:
        if self is Timeframe.DAY_1:
            return timedelta(days=1)
        return timedelta(minutes=int(self.value.removesuffix("m")))


class AddBuyBase(StrEnum):
    """추가 매수 금액의 기준."""

    FIRST = "first"  # 매번 첫 매수 금액 * add_buy_multiple
    PREVIOUS = "previous"  # 직전 매수 금액 * add_buy_multiple (첫 매수의 1.5배, 2.25배, ...)


class AddBuyTrigger(StrEnum):
    """추가 매수 조건."""

    ENTRY = "entry"  # 신규 매수와 같은 9개 조건 (수익과 무관)
    # 손실 중(순수익률 < 0)이고 완화된 6개 조건: RSI 골든, 스토캐스틱 과매도·골든, MACD 3종 골든 (숫자 저장소)
    LOSS_RELAXED = "loss_relaxed"


class StopLossBy(StrEnum):
    """손절 방식."""

    RATE = "rate"  # 순수익률이 exit.stop_loss_rate 이하면 판다 (캔들 마감과 실시간 모두)
    # MACD 단기·중기·장기가 모두 데드크로스면 판다 (수익과 무관, 캔들 마감 때만). 고정 % 손절은 하지 않는다
    MACD_DEAD_CROSS = "macd_dead_cross"


@dataclass(frozen=True, kw_only=True)
class OrderSettings:
    """주문 금액 (매매 로직 6.1). 매수 금액 = 원화 주문 가능 잔고 * buy_ratio / 100.

    보유 중 매수 신호가 다시 나면 add_buy_base 기준 금액 * add_buy_multiple만큼 추가 매수하고, 최대 max_add_buys번까지
    한다 (매매 로직 5.6). max_add_buys가 0이면 추가 매수하지 않는다.
    """

    buy_ratio: Decimal = Decimal("10.0")
    add_buy_multiple: Decimal = Decimal("1.5")
    max_add_buys: int = 0
    add_buy_base: AddBuyBase = AddBuyBase.FIRST
    add_buy_trigger: AddBuyTrigger = AddBuyTrigger.ENTRY
    # 참이면 추가 매수가 남아 있는 동안 손절하지 않는다 (추가 매수로 복구할 기회를 준다)
    stop_loss_after_adds: bool = False
    stop_loss_by: StopLossBy = StopLossBy.RATE

    def adds_left(self, buy_count: int) -> bool:
        """지금까지 buy_count번 샀을 때 추가 매수를 더 할 수 있는지."""
        return buy_count - 1 < self.max_add_buys

    def stop_loss_deferred(self, buy_count: int) -> bool:
        """비상 손절을 미루는지 (stop_loss_after_adds이고 추가 매수가 남아 있을 때)."""
        return self.stop_loss_after_adds and self.adds_left(buy_count)

    def add_buy_units(self, buy_count: int) -> Decimal:
        """지금까지 buy_count번 샀을 때 다음 추가 매수 금액이 첫 매수 금액의 몇 배인지.

        FIRST면 add_buy_multiple, PREVIOUS면 add_buy_multiple ** buy_count.
        추가 매수는 금액을 줄여서 사지 않으므로, PREVIOUS의 직전 매수 금액은 항상 첫 매수 금액 * multiple ** (buy_count - 1)이다.
        """
        if buy_count < 1:
            raise ValueError(f"buy_count must be at least 1: {buy_count}")
        if self.add_buy_base is AddBuyBase.PREVIOUS:
            return self.add_buy_multiple**buy_count
        return self.add_buy_multiple


@dataclass(frozen=True, kw_only=True)
class ExitSettings:
    """매도 기준 순수익률(%) (매매 로직 5.3~5.5)."""

    take_profit_rate: Decimal = Decimal("1.5")
    stop_loss_rate: Decimal = Decimal("3.0")
    min_profit_rate: Decimal = Decimal("0.5")


# 3중 EMA 스테이지 값 (src.trading.indicators.ema_stage). 0은 두 EMA가 같은 경우다
EMA_STAGES = frozenset(range(7))


@dataclass(frozen=True, kw_only=True)
class StageFilterSettings:
    """신규 매수 스테이지 필터. 마감된 캔들의 3중 EMA 스테이지가 block_stages면 신규 매수하지 않는다.

    추가 매수와 매도에는 적용하지 않는다. 막힌 매수 신호는 신호 상태를 비우지 않으므로,
    스테이지가 바뀐 뒤 조건이 계속 맞으면 그때 매수한다.

    stochastic_over_sold: 스테이지별 스토캐스틱 과매도 기준. 판정하는 캔들의 스테이지에 있으면 threshold 대신 쓴다.
    stochastic_entry_max: 스테이지별 신규 매수 %K·%D 상한. 매수를 판단하는 캔들의 스테이지에 있으면 대신 쓴다.
    둘 다 (스테이지, 값) 쌍이고, 없는 스테이지는 원래 기준을 쓴다.
    """

    ema_short: int
    ema_mid: int
    ema_long: int
    block_stages: frozenset[int]
    stochastic_over_sold: tuple[tuple[int, float], ...] = ()
    stochastic_entry_max: tuple[tuple[int, float], ...] = ()

    def __post_init__(self) -> None:
        periods = (self.ema_short, self.ema_mid, self.ema_long)
        if any(not isinstance(p, int) or isinstance(p, bool) or p < 1 for p in periods):
            raise ValueError(f"stage_filter ema periods must be positive integers: {periods}")
        if not self.ema_short < self.ema_mid < self.ema_long:
            raise ValueError(f"stage_filter ema periods must satisfy short < mid < long: {periods}")
        if not self.block_stages or not self.block_stages <= EMA_STAGES:
            raise ValueError(
                f"stage_filter.block_stages must be a non-empty subset of 0..6: {sorted(self.block_stages)}"
            )
        for name, table in (
            ("stochastic_over_sold", self.stochastic_over_sold),
            ("stochastic_entry_max", self.stochastic_entry_max),
        ):
            stages = [stage for stage, _ in table]
            if len(set(stages)) != len(stages) or not set(stages) <= EMA_STAGES:
                raise ValueError(f"stage_filter.{name} stages must be distinct values in 0..6: {stages}")
            if any(not 0 <= value <= 100 for _, value in table):
                raise ValueError(f"stage_filter.{name} values must be between 0 and 100: {table}")

    def allows(self, stage: int | None) -> bool:
        """그 스테이지에서 신규 매수를 해도 되는지. 계산할 수 없으면(None) 막지 않는다 (짧은 구간은 매수 자체를 하지 않는다)."""
        return stage is None or stage not in self.block_stages

    def stochastic_over_sold_at(self, stage: int | None, default: float) -> float:
        """그 스테이지의 스토캐스틱 과매도 기준. 정하지 않았거나 계산할 수 없으면(None) default."""
        return dict(self.stochastic_over_sold).get(stage, default) if stage is not None else default

    def stochastic_entry_max_at(self, stage: int | None, default: float) -> float:
        """그 스테이지의 신규 매수 %K·%D 상한. 정하지 않았거나 계산할 수 없으면(None) default."""
        return dict(self.stochastic_entry_max).get(stage, default) if stage is not None else default


@dataclass(frozen=True, kw_only=True)
class VolatilityFilterSettings:
    """신규 매수 변동성 필터. 마감된 캔들의 ATR(atr_period) / 종가 * 100이 min_atr_rate(%)보다 작으면 신규 매수하지 않는다.

    가격이 거의 움직이지 않는 구간에서는 반등해도 수수료와 손절을 넘기 어렵다. 추가 매수와 매도에는 적용하지 않고,
    막힌 매수 신호는 신호 상태를 비우지 않는다.
    """

    atr_period: int
    min_atr_rate: float

    def __post_init__(self) -> None:
        if not isinstance(self.atr_period, int) or isinstance(self.atr_period, bool) or self.atr_period < 1:
            raise ValueError(f"volatility_filter.atr_period must be a positive integer: {self.atr_period!r}")
        if not 0 < self.min_atr_rate < 100:
            raise ValueError(f"volatility_filter.min_atr_rate must be between 0 and 100: {self.min_atr_rate}")

    def allows(self, atr_rate: float | None) -> bool:
        """그 ATR 비율(%)에서 신규 매수를 해도 되는지. 계산할 수 없으면(None) 막지 않는다 (짧은 구간은 매수 자체를 하지 않는다)."""
        return atr_rate is None or atr_rate >= self.min_atr_rate


@dataclass(frozen=True, kw_only=True)
class CandleConfirmSettings:
    """캔들 마감 확인. 마감 직후에는 마지막 몇 초의 체결이 아직 반영되지 않은 캔들을 받을 수 있다.

    마감 후 delay_seconds 기다렸다가 캔들을 받고, recheck_seconds 뒤에 다시 받아 방금 마감된 캔들이 같으면 그 캔들로 판단한다.
    다르면 다시 받기를 max_rechecks번까지 하고, 그래도 바뀌면 마지막으로 받은 캔들로 판단한다.
    """

    delay_seconds: float
    recheck_seconds: float
    max_rechecks: int

    def __post_init__(self) -> None:
        # 마감 후 대기만큼 판단과 주문이 늦어지고, 다시 받는 동안에는 그 마켓의 잠금을 쥐어 실시간 손절이 밀리므로 짧게 둔다
        if not 0 <= self.delay_seconds <= 60:
            raise ValueError(f"candle_confirm.delay_seconds must be between 0 and 60: {self.delay_seconds}")
        if not 0 < self.recheck_seconds <= 60:
            raise ValueError(
                f"candle_confirm.recheck_seconds must be greater than 0 and at most 60: {self.recheck_seconds}"
            )
        if (
            not isinstance(self.max_rechecks, int)
            or isinstance(self.max_rechecks, bool)
            or not 1 <= self.max_rechecks <= 5
        ):
            raise ValueError(f"candle_confirm.max_rechecks must be an integer between 1 and 5: {self.max_rechecks!r}")


# candle_confirm에서 항목을 빼면 쓰는 값. 업비트 1분봉을 마감 0·3·10·30초에 받아 본 결과,
# 0초에는 바뀌는 경우가 있었고 3초부터는 30초와 같았다
CANDLE_CONFIRM_DEFAULTS = CandleConfirmSettings(delay_seconds=3.0, recheck_seconds=2.0, max_rechecks=3)


# 대순환 EMA 기간의 상한. 일봉 200개로 계산하므로, 기간이 길면 EMA 초기 값의 차이가 남아 판단이 달라진다
MAX_CYCLE_EMA = 40


@dataclass(frozen=True, kw_only=True)
class GrandCycleSettings:
    """이동평균선 대순환 MACD (일봉, 모의 실행만). 기존 매매 로직과 따로 판단하고 따로 기록한다.

    기본값은 백테스트로 검증한 값이다: EMA 5/8/13, MACD 시그널 9, 손절가는 최근 10개 일봉의 최저가.
    """

    markets: tuple[str, ...]
    ema_short: int = 5
    ema_mid: int = 8
    ema_long: int = 13
    macd_signal: int = 9
    # 손절가를 정할 때 보는 캔들 수 (매수를 판단한 캔들 포함)
    stop_candles: int = 10

    def __post_init__(self) -> None:
        if not 1 <= self.ema_short < self.ema_mid < self.ema_long <= MAX_CYCLE_EMA:
            raise ValueError(
                f"grand_cycle ema periods must satisfy 1 <= short < mid < long <= {MAX_CYCLE_EMA}: "
                f"{self.ema_short}, {self.ema_mid}, {self.ema_long}"
            )
        if not 1 <= self.macd_signal <= MAX_CYCLE_EMA:
            raise ValueError(f"grand_cycle.macd_signal must be between 1 and {MAX_CYCLE_EMA}: {self.macd_signal}")
        if not 1 <= self.stop_candles <= 60:
            raise ValueError(f"grand_cycle.stop_candles must be between 1 and 60: {self.stop_candles}")


@dataclass(frozen=True, kw_only=True)
class TradingConfig:
    """매매 설정 (매매 로직 2). 항목을 빼면 매매 로직 2.1의 기본값을 쓴다."""

    timeframe: Timeframe
    markets: tuple[str, ...]
    indicator: IndicatorSettings = field(default_factory=IndicatorSettings)
    signal: SignalSettings = field(default_factory=SignalSettings)
    # 신규 매수 시 현재 스토캐스틱 %K, %D가 이 값 이하여야 한다 (매매 로직 5.6)
    stochastic_entry_max: float = 50.0
    order: OrderSettings = field(default_factory=OrderSettings)
    exit: ExitSettings = field(default_factory=ExitSettings)
    # 없으면 스테이지와 상관없이 신규 매수한다
    stage_filter: StageFilterSettings | None = None
    # 없으면 변동성과 상관없이 신규 매수한다
    volatility_filter: VolatilityFilterSettings | None = None
    # 있으면 캔들 마감 직후 바로 판단하지 않고, 기다렸다가 다시 받아 방금 마감된 캔들이 확정됐는지 확인한다
    candle_confirm: CandleConfirmSettings | None = None
    # 있으면 기존 매매 로직과 별개로 대순환(일봉) 모의 매매도 함께 한다. 실거래(live)와는 함께 쓸 수 없다
    grand_cycle: GrandCycleSettings | None = None
    # True면 업비트에 실제 주문을 낸다. 기본은 모의 실행이다. 모의 실행과 실거래는 신호 상태를 함께 쓰므로 둘 중 하나만 한다
    live: bool = False


def load_config(path: Path) -> TradingConfig:
    """설정 파일을 읽고 검증한다. 잘못되면 ConfigError."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ConfigError(f"cannot read config file: {path}") from error
    except json.JSONDecodeError as error:
        raise ConfigError(f"config file is not valid JSON: {path}") from error
    root = _object(
        raw,
        "config",
        {
            "timeframe",
            "markets",
            "indicator",
            "threshold",
            "order",
            "exit",
            "stage_filter",
            "volatility_filter",
            "candle_confirm",
            "grand_cycle",
            "live",
        },
    )
    indicator = _object(root.get("indicator", {}), "indicator", {"ema", "macd_signal", "rsi", "stochastic"})
    threshold = _object(root.get("threshold", {}), "threshold", {"rsi", "stochastic", "stochastic_entry_max"})
    order = _object(
        root.get("order", {}),
        "order",
        {
            "buy_ratio",
            "add_buy_multiple",
            "max_add_buys",
            "add_buy_base",
            "add_buy_trigger",
            "stop_loss_after_adds",
            "stop_loss_by",
        },
    )
    exit_ = _object(root.get("exit", {}), "exit", {"take_profit_rate", "stop_loss_rate", "min_profit_rate"})
    # 기간·기준의 범위와 순서는 각 설정 클래스가 만들 때 검증한다
    try:
        config = TradingConfig(
            timeframe=_parse_timeframe(root.get("timeframe")),
            markets=_parse_markets(root.get("markets")),
            indicator=_parse_indicator(indicator),
            signal=SignalSettings(
                rsi=_parse_threshold(threshold, "rsi", SignalSettings().rsi),
                stochastic=_parse_threshold(threshold, "stochastic", SignalSettings().stochastic),
            ),
            stochastic_entry_max=_percent(threshold, "stochastic_entry_max", 50.0),
            order=_parse_order(order),
            exit=_parse_exit(exit_),
            stage_filter=_parse_stage_filter(root["stage_filter"]) if "stage_filter" in root else None,
            volatility_filter=(
                _parse_volatility_filter(root["volatility_filter"]) if "volatility_filter" in root else None
            ),
            candle_confirm=_parse_candle_confirm(root["candle_confirm"]) if "candle_confirm" in root else None,
            grand_cycle=_parse_grand_cycle(root["grand_cycle"]) if "grand_cycle" in root else None,
            live=_parse_live(root.get("live", False)),
        )
    except ConfigError:
        raise
    except ValueError as error:
        # 설정 클래스의 검증 오류(ValueError)도 설정 오류로 알린다
        raise ConfigError(str(error)) from error
    if config.live and config.grand_cycle is not None:
        # 대순환은 모의 실행만 구현돼 있다. 실거래 설정에 넣고 실제로 산다고 오해하지 않게 막는다
        raise ConfigError("grand_cycle is paper only and cannot be used with live")
    stage_filter = config.stage_filter
    if stage_filter is not None:
        over_bought = config.signal.stochastic.over_bought
        if any(value >= over_bought for _, value in stage_filter.stochastic_over_sold):
            # 과매도 기준이 과매수 기준 이상이면 한 값이 과매도와 과매수에 동시에 걸린다
            raise ConfigError(
                f"stage_filter.stochastic_over_sold must be below threshold.stochastic.over_bought ({over_bought})"
            )
    return config


def _parse_live(value: object) -> bool:
    # 실제 돈이 오가는 설정이라 "true", 1 같은 값을 참으로 해석하지 않는다
    if not isinstance(value, bool):
        raise ConfigError(f"live must be true or false: {value!r}")
    return value


def _parse_timeframe(value: object) -> Timeframe:
    # 일봉은 대순환만 쓴다. 기존 매매 로직과 감시 스크립트(watchdog)는 분 캔들만 다룬다
    minutes = [t for t in Timeframe if t is not Timeframe.DAY_1]
    if value not in [t.value for t in minutes]:
        raise ConfigError(f"timeframe must be one of {', '.join(t.value for t in minutes)}: {value!r}")
    return Timeframe(value)


def _parse_markets(value: object, name: str = "markets") -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{name} must be a non-empty list")
    for market in value:
        if not isinstance(market, str) or not market.startswith(MARKET_PREFIX) or market == MARKET_PREFIX:
            raise ConfigError(f"market must be a KRW market code like KRW-BTC: {market!r}")
    if len(set(value)) != len(value):
        raise ConfigError(f"{name} must not contain duplicates")
    return tuple(value)


def _object(value: object, name: str, allowed: set[str]) -> Mapping[str, object]:
    """JSON 객체인지, 모르는 키(오타 등)가 없는지 확인한다. 모르는 키가 조용히 기본값으로 바뀌지 않게 한다."""
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be a JSON object")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ConfigError(f"unknown keys in {name}: {unknown}")
    return value


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number: {value!r}")
    return float(value)


def _integer(section: Mapping[str, object], key: str, name: str, default: int) -> int:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer: {value!r}")
    return value


def _percent(section: Mapping[str, object], key: str, default: float) -> float:
    value = _number(section.get(key, default), key)
    if not 0 <= value <= 100:
        raise ConfigError(f"{key} must be between 0 and 100: {value}")
    return value


def _decimal(section: Mapping[str, object], key: str, default: Decimal) -> Decimal:
    if key not in section:
        return default
    value = section[key]
    _number(value, key)
    # 문자열을 거쳐 JSON에 적힌 값 그대로 Decimal로 만든다 (Decimal(1.1)은 이진 오차까지 담는다)
    return Decimal(str(value))


def _parse_indicator(section: Mapping[str, object]) -> IndicatorSettings:
    d = IndicatorSettings()
    ema = _object(section.get("ema", {}), "indicator.ema", {"short", "mid", "long"})
    rsi = _object(section.get("rsi", {}), "indicator.rsi", {"period", "signal"})
    stochastic = _object(section.get("stochastic", {}), "indicator.stochastic", {"k_len", "k_smooth", "d_smooth"})
    return IndicatorSettings(
        ema_short=_integer(ema, "short", "indicator.ema.short", d.ema_short),
        ema_mid=_integer(ema, "mid", "indicator.ema.mid", d.ema_mid),
        ema_long=_integer(ema, "long", "indicator.ema.long", d.ema_long),
        macd_signal=_integer(section, "macd_signal", "indicator.macd_signal", d.macd_signal),
        rsi_period=_integer(rsi, "period", "indicator.rsi.period", d.rsi_period),
        rsi_signal=_integer(rsi, "signal", "indicator.rsi.signal", d.rsi_signal),
        stochastic_k_len=_integer(stochastic, "k_len", "indicator.stochastic.k_len", d.stochastic_k_len),
        stochastic_k_smooth=_integer(stochastic, "k_smooth", "indicator.stochastic.k_smooth", d.stochastic_k_smooth),
        stochastic_d_smooth=_integer(stochastic, "d_smooth", "indicator.stochastic.d_smooth", d.stochastic_d_smooth),
    )


def _parse_threshold(section: Mapping[str, object], key: str, default: Threshold) -> Threshold:
    values = _object(section.get(key, {}), f"threshold.{key}", {"over_sold", "over_bought"})
    return Threshold(
        over_sold=_number(values.get("over_sold", default.over_sold), f"threshold.{key}.over_sold"),
        over_bought=_number(values.get("over_bought", default.over_bought), f"threshold.{key}.over_bought"),
    )


def _parse_order(section: Mapping[str, object]) -> OrderSettings:
    buy_ratio = _decimal(section, "buy_ratio", OrderSettings.buy_ratio)
    # 수수료를 더해도 잔고를 넘지 않도록 100보다 작아야 한다 (매매 로직 2.2)
    if not 0 < buy_ratio < 100:
        raise ConfigError(f"order.buy_ratio must be greater than 0 and less than 100: {buy_ratio}")
    add_buy_multiple = _decimal(section, "add_buy_multiple", OrderSettings.add_buy_multiple)
    if add_buy_multiple <= 0:
        raise ConfigError(f"order.add_buy_multiple must be positive: {add_buy_multiple}")
    max_add_buys = _integer(section, "max_add_buys", "order.max_add_buys", OrderSettings.max_add_buys)
    if max_add_buys < 0:
        raise ConfigError(f"order.max_add_buys must not be negative: {max_add_buys}")
    base = section.get("add_buy_base", OrderSettings.add_buy_base.value)
    if base not in {b.value for b in AddBuyBase}:
        raise ConfigError(f"order.add_buy_base must be one of {[b.value for b in AddBuyBase]}: {base!r}")
    trigger = section.get("add_buy_trigger", OrderSettings.add_buy_trigger.value)
    if trigger not in {t.value for t in AddBuyTrigger}:
        raise ConfigError(f"order.add_buy_trigger must be one of {[t.value for t in AddBuyTrigger]}: {trigger!r}")
    stop_after_adds = section.get("stop_loss_after_adds", OrderSettings.stop_loss_after_adds)
    if not isinstance(stop_after_adds, bool):
        raise ConfigError(f"order.stop_loss_after_adds must be true or false: {stop_after_adds!r}")
    stop_by = section.get("stop_loss_by", OrderSettings.stop_loss_by.value)
    if stop_by not in {b.value for b in StopLossBy}:
        raise ConfigError(f"order.stop_loss_by must be one of {[b.value for b in StopLossBy]}: {stop_by!r}")
    return OrderSettings(
        buy_ratio=buy_ratio,
        add_buy_multiple=add_buy_multiple,
        max_add_buys=max_add_buys,
        add_buy_base=AddBuyBase(base),
        add_buy_trigger=AddBuyTrigger(trigger),
        stop_loss_after_adds=stop_after_adds,
        stop_loss_by=StopLossBy(stop_by),
    )


def _parse_stage_filter(value: object) -> StageFilterSettings:
    section = _object(value, "stage_filter", {"ema", "block_stages", "stochastic_over_sold", "stochastic_entry_max"})
    if "ema" not in section or "block_stages" not in section:
        raise ConfigError("stage_filter must have ema and block_stages")
    ema = _object(section["ema"], "stage_filter.ema", {"short", "mid", "long"})
    if set(ema) != {"short", "mid", "long"}:
        raise ConfigError("stage_filter.ema must have short, mid and long")
    stages = section["block_stages"]
    if not isinstance(stages, list) or any(isinstance(s, bool) or not isinstance(s, int) for s in stages):
        raise ConfigError(f"stage_filter.block_stages must be a list of integers: {stages!r}")
    return StageFilterSettings(
        ema_short=_integer(ema, "short", "stage_filter.ema.short", 0),
        ema_mid=_integer(ema, "mid", "stage_filter.ema.mid", 0),
        ema_long=_integer(ema, "long", "stage_filter.ema.long", 0),
        block_stages=frozenset(stages),
        stochastic_over_sold=_stage_table(section, "stochastic_over_sold"),
        stochastic_entry_max=_stage_table(section, "stochastic_entry_max"),
    )


def _parse_volatility_filter(value: object) -> VolatilityFilterSettings:
    section = _object(value, "volatility_filter", {"atr_period", "min_atr_rate"})
    if "min_atr_rate" not in section:
        raise ConfigError("volatility_filter must have min_atr_rate")
    return VolatilityFilterSettings(
        atr_period=_integer(section, "atr_period", "volatility_filter.atr_period", 14),
        min_atr_rate=_number(section["min_atr_rate"], "volatility_filter.min_atr_rate"),
    )


def _parse_candle_confirm(value: object) -> CandleConfirmSettings:
    section = _object(value, "candle_confirm", {"delay_seconds", "recheck_seconds", "max_rechecks"})
    d = CANDLE_CONFIRM_DEFAULTS
    return CandleConfirmSettings(
        delay_seconds=_number(section.get("delay_seconds", d.delay_seconds), "candle_confirm.delay_seconds"),
        recheck_seconds=_number(section.get("recheck_seconds", d.recheck_seconds), "candle_confirm.recheck_seconds"),
        max_rechecks=_integer(section, "max_rechecks", "candle_confirm.max_rechecks", d.max_rechecks),
    )


def _parse_grand_cycle(value: object) -> GrandCycleSettings:
    section = _object(value, "grand_cycle", {"markets", "ema", "macd_signal", "stop_candles"})
    ema = _object(section.get("ema", {}), "grand_cycle.ema", {"short", "mid", "long"})
    d = GrandCycleSettings
    return GrandCycleSettings(
        markets=_parse_markets(section.get("markets"), "grand_cycle.markets"),
        ema_short=_integer(ema, "short", "grand_cycle.ema.short", d.ema_short),
        ema_mid=_integer(ema, "mid", "grand_cycle.ema.mid", d.ema_mid),
        ema_long=_integer(ema, "long", "grand_cycle.ema.long", d.ema_long),
        macd_signal=_integer(section, "macd_signal", "grand_cycle.macd_signal", d.macd_signal),
        stop_candles=_integer(section, "stop_candles", "grand_cycle.stop_candles", d.stop_candles),
    )


def _stage_table(section: Mapping[str, object], key: str) -> tuple[tuple[int, float], ...]:
    """{"4": 20} 형식(JSON 객체의 키는 문자열)을 ((4, 20.0),)으로 바꾼다. 범위는 StageFilterSettings가 검증한다."""
    value = section.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f'stage_filter.{key} must be a JSON object like {{"4": 20}}')
    table = []
    for stage, number in value.items():
        if not (isinstance(stage, str) and stage.isdigit()):
            raise ConfigError(f"stage_filter.{key} keys must be stage numbers: {stage!r}")
        table.append((int(stage), _number(number, f"stage_filter.{key}.{stage}")))
    return tuple(sorted(table))


def _parse_exit(section: Mapping[str, object]) -> ExitSettings:
    d = ExitSettings()
    take_profit = _decimal(section, "take_profit_rate", d.take_profit_rate)
    stop_loss = _decimal(section, "stop_loss_rate", d.stop_loss_rate)
    min_profit = _decimal(section, "min_profit_rate", d.min_profit_rate)
    if take_profit <= 0 or stop_loss <= 0:
        raise ConfigError(f"exit.take_profit_rate and exit.stop_loss_rate must be positive: {take_profit}, {stop_loss}")
    if min_profit < 0:
        raise ConfigError(f"exit.min_profit_rate must not be negative: {min_profit}")
    return ExitSettings(take_profit_rate=take_profit, stop_loss_rate=stop_loss, min_profit_rate=min_profit)
