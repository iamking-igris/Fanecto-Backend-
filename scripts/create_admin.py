#!/usr/bin/env python3
"""Create an admin user for local MVP / ops bootstrap."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# Allow running as `python scripts/create_admin.py` from repo root
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.security import hash_password
from app.database.base import Base
from app.database.session import get_engine, get_session_factory
from app.models.user import User
import app.models  # noqa: F401


async def main() -> None:
    parser = argparse.ArgumentParser(description="Create Fanecto admin user")
    parser.add_argument("--email", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--name", default="Fanecto Admin")
    args = parser.parse_args()

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = get_session_factory()
    async with factory() as db:
        existing = await db.execute(select(User).where(User.email == args.email.lower()))
        if existing.scalar_one_or_none():
            print(f"User already exists: {args.email}")
            return
        user = User(
            email=args.email.lower(),
            password_hash=hash_password(args.password),
            role="admin",
            display_name=args.name,
            account_status="active",
            verification_status="verified",
            fanecto_verified=True,
        )
        db.add(user)
        await db.commit()
        print(f"Admin created: {user.email} id={user.id}")


if __name__ == "__main__":
    asyncio.run(main())
