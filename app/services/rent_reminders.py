"""Daily scheduler: python -m app.services.rent_reminders."""
import asyncio

from app.database.session import get_session_factory
from app.services.rent_service import reminders


async def main():
    async with get_session_factory()() as db:
        await reminders(db)
        await db.commit()


if __name__ == "__main__":
    asyncio.run(main())
