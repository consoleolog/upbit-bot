import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import asyncpg
import pytest

from src.repositories.cycle_position import CyclePositionRepository
from src.repositories.errors import NotFoundError
from src.repositories.market import MarketRepository
from src.repositories.models import CyclePosition, PositionStatus
from src.trading.reasons import CycleExitReason

pytestmark = pytest.mark.integration

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
repo = CyclePositionRepository()


async def _open(conn: asyncpg.Connection) -> CyclePosition:
    market = await MarketRepository().add(conn, "KRW-T" + uuid.uuid4().hex[:8].upper())
    assert market is not None
    opened = await repo.open(
        conn, market_id=market.market_id, entry_time=T0, entry_price=Decimal(100), stop_price=Decimal(90)
    )
    assert opened is not None
    return opened


async def test_open_records_position(conn: asyncpg.Connection) -> None:
    opened = await _open(conn)

    assert (opened.status, opened.entry_price, opened.stop_price) == (PositionStatus.OPEN, Decimal(100), Decimal(90))
    # 매수한 캔들까지는 이미 판단한 것으로 본다
    assert opened.last_candle_time == T0
    assert await repo.get_open(conn, opened.market_id) == opened
    assert await repo.last_exit_time(conn, opened.market_id) is None


async def test_open_twice_is_ignored(conn: asyncpg.Connection) -> None:
    opened = await _open(conn)

    again = await repo.open(
        conn, market_id=opened.market_id, entry_time=T0 + DAY, entry_price=Decimal(110), stop_price=Decimal(95)
    )

    assert again is None
    assert await repo.get_open(conn, opened.market_id) == opened


async def test_sell_half_then_close(conn: asyncpg.Connection) -> None:
    opened = await _open(conn)

    half = await repo.sell_half(conn, position_id=opened.position_id, time=T0 + DAY, price=Decimal(120))
    assert (half.half_time, half.half_price, half.last_candle_time) == (T0 + DAY, Decimal(120), T0 + DAY)
    with pytest.raises(NotFoundError):
        await repo.sell_half(conn, position_id=opened.position_id, time=T0 + 2 * DAY, price=Decimal(130))

    closed = await repo.close(
        conn,
        position_id=opened.position_id,
        time=T0 + 3 * DAY,
        price=Decimal(110),
        reason=CycleExitReason.SIGNAL_CROSS,
        net_profit_rate=Decimal("14.9"),
    )
    assert (closed.status, closed.exit_reason) == (PositionStatus.CLOSED, CycleExitReason.SIGNAL_CROSS)
    assert await repo.get_open(conn, opened.market_id) is None
    assert await repo.last_exit_time(conn, opened.market_id) == T0 + 3 * DAY


async def test_closed_position_cannot_change(conn: asyncpg.Connection) -> None:
    opened = await _open(conn)
    close = {
        "position_id": opened.position_id,
        "time": T0 + DAY,
        "price": Decimal(90),
        "reason": CycleExitReason.STOP_LOSS,
        "net_profit_rate": Decimal(-10),
    }
    await repo.close(conn, **close)

    with pytest.raises(NotFoundError):
        await repo.close(conn, **close)
    with pytest.raises(NotFoundError):
        await repo.mark_judged(conn, position_id=opened.position_id, candle_time=T0 + 2 * DAY)


async def test_stop_above_entry_is_rejected(conn: asyncpg.Connection) -> None:
    opened = await _open(conn)

    with pytest.raises(asyncpg.CheckViolationError):
        async with conn.transaction():
            await conn.execute("UPDATE cycle_position SET stop_price = 101 WHERE position_id = $1", opened.position_id)


async def test_exit_must_be_after_entry(conn: asyncpg.Connection) -> None:
    opened = await _open(conn)

    with pytest.raises(asyncpg.CheckViolationError):
        async with conn.transaction():
            await repo.close(
                conn,
                position_id=opened.position_id,
                time=T0,
                price=Decimal(90),
                reason=CycleExitReason.STOP_LOSS,
                net_profit_rate=Decimal(-10),
            )
