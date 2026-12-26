from datetime import datetime
from decimal import Decimal

import asyncpg

from src.repositories.errors import NotFoundError
from src.repositories.models import CyclePosition
from src.repositories.values import check_aware, check_decimal
from src.trading.reasons import CycleExitReason


class CyclePositionRepository:
    """대순환(일봉) 모의 포지션."""

    async def get_open(self, conn: asyncpg.Connection, market_id: int) -> CyclePosition | None:
        """마켓의 열린 포지션. 없으면 None."""
        row = await conn.fetchrow("SELECT * FROM cycle_position WHERE market_id = $1 AND status = 'OPEN'", market_id)
        return None if row is None else CyclePosition.from_record(row)

    async def last_exit_time(self, conn: asyncpg.Connection, market_id: int) -> datetime | None:
        """마지막으로 판 캔들의 시작 시각. 판 적이 없으면 None."""
        return await conn.fetchval("SELECT max(exit_time) FROM cycle_position WHERE market_id = $1", market_id)

    async def open(
        self,
        conn: asyncpg.Connection,
        *,
        market_id: int,
        entry_time: datetime,
        entry_price: Decimal,
        stop_price: Decimal,
    ) -> CyclePosition | None:
        """매수를 기록한다. 마켓에 이미 열린 포지션이 있으면 기록하지 않고 None."""
        check_aware("entry_time", entry_time)
        check_decimal("entry_price", entry_price, positive=True)
        check_decimal("stop_price", stop_price, positive=True)
        row = await conn.fetchrow(
            """
            INSERT INTO cycle_position (market_id, entry_time, entry_price, stop_price, last_candle_time)
            VALUES ($1, $2, $3, $4, $2)
            ON CONFLICT (market_id) WHERE status = 'OPEN' DO NOTHING
            RETURNING *
            """,
            market_id,
            entry_time,
            entry_price,
            stop_price,
        )
        return None if row is None else CyclePosition.from_record(row)

    async def mark_judged(self, conn: asyncpg.Connection, *, position_id: int, candle_time: datetime) -> CyclePosition:
        """candle_time 캔들까지 매도를 판단했다고 기록한다. 열린 포지션이 아니면 NotFoundError."""
        check_aware("candle_time", candle_time)
        return self._updated(
            await conn.fetchrow(
                "UPDATE cycle_position SET last_candle_time = $2 WHERE position_id = $1 AND status = 'OPEN' RETURNING *",
                position_id,
                candle_time,
            ),
            position_id,
        )

    async def sell_half(
        self, conn: asyncpg.Connection, *, position_id: int, time: datetime, price: Decimal
    ) -> CyclePosition:
        """절반 매도를 기록한다. 열린 포지션이 아니거나 이미 절반을 팔았으면 NotFoundError."""
        check_aware("time", time)
        check_decimal("price", price, positive=True)
        return self._updated(
            await conn.fetchrow(
                """
                UPDATE cycle_position SET half_time = $2, half_price = $3, last_candle_time = $2
                WHERE position_id = $1 AND status = 'OPEN' AND half_time IS NULL
                RETURNING *
                """,
                position_id,
                time,
                price,
            ),
            position_id,
        )

    async def close(
        self,
        conn: asyncpg.Connection,
        *,
        position_id: int,
        time: datetime,
        price: Decimal,
        reason: CycleExitReason,
        net_profit_rate: Decimal,
    ) -> CyclePosition:
        """남은 수량을 모두 팔고 닫는다. 열린 포지션이 아니면 NotFoundError."""
        check_aware("time", time)
        check_decimal("price", price, positive=True)
        return self._updated(
            await conn.fetchrow(
                """
                UPDATE cycle_position
                SET status = 'CLOSED', exit_time = $2, exit_price = $3, exit_reason = $4, net_profit_rate = $5,
                    last_candle_time = $2
                WHERE position_id = $1 AND status = 'OPEN'
                RETURNING *
                """,
                position_id,
                time,
                price,
                reason,
                net_profit_rate,
            ),
            position_id,
        )

    @staticmethod
    def _updated(row: asyncpg.Record | None, position_id: int) -> CyclePosition:
        if row is None:
            raise NotFoundError(f"open cycle position not found: {position_id}")
        return CyclePosition.from_record(row)
