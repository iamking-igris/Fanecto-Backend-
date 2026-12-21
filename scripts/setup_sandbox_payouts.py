"""Run with python -m scripts.setup_sandbox_payouts on an isolated staging database."""
import asyncio
from app.api.v1.endpoints.payouts import Destination, Transfer, key
from app.database.session import get_engine


async def main():
    key()
    engine = get_engine()
    async with engine.begin() as conn:
        for table in (Destination.__table__, Transfer.__table__):
            await conn.run_sync(lambda sync: table.create(sync, checkfirst=True))
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
