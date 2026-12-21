"""Idempotently prepare isolated test and live payout tables; no provider calls."""
import asyncio
from app.api.v1.endpoints.payouts import Destination, Transfer, LiveDestination, LiveTransfer
from app.database.session import get_engine


async def main():
    engine = get_engine()
    async with engine.begin() as conn:
        for table in (Destination.__table__, Transfer.__table__, LiveDestination.__table__, LiveTransfer.__table__):
            await conn.run_sync(lambda sync: table.create(sync, checkfirst=True))
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

