from enum import StrEnum


class Action(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class Reason(StrEnum):
    """매매 사유 (매매 로직 5)."""

    ENTRY = "ENTRY"
    ADD = "ADD"  # 보유 중 추가 매수 (매매 로직 5.6)
    STOP_LOSS = "STOP_LOSS"
    TAKE_PROFIT = "TAKE_PROFIT"
    OVERBOUGHT_EXIT = "OVERBOUGHT_EXIT"
    DEAD_CROSS_EXIT = "DEAD_CROSS_EXIT"


class CycleExitReason(StrEnum):
    """대순환(일봉) 모의 포지션을 닫은 이유."""

    STOP_LOSS = "STOP_LOSS"  # 저가가 손절가에 닿음
    SIGNAL_CROSS = "SIGNAL_CROSS"  # MACD가 시그널 아래에서 내려감
