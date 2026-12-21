from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.database.base import Base
from app.models.messaging import Conversation
from app.models.payment import Payment, Refund
from app.models.platform import Notification
from app.models.roommate import RoommateListing
from app.models.user import User
from app.services import hosted_collection as h, roommate_service as r


@pytest.mark.asyncio
async def test_multiple_students_approval_expiry_and_availability(monkeypatch):
    monkeypatch.setattr(h.checkout, "mode", lambda: "mock")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            owner, a, b, c, d, e = [User(id=x, role="student", email=x+"@example.org", display_name=x) for x in ["owner", "a", "b", "c", "d", "e"]]
            db.add_all([owner, a, b, c, d, e])
            listing = await r.create_listing(db, user=owner, title="Room", location="Lagos", contribution_ngn=50000, roommates_wanted=1)
            await db.commit()
            first = await r.request_connection(db, a, listing.id)
            assert (await r.request_connection(db, a, listing.id)).id == first.id
            second = await r.request_connection(db, b, listing.id)
            assert first.id != second.id
            assert await db.scalar(select(func.count()).select_from(Payment)) == 0
            with pytest.raises(ForbiddenError):
                await r.decide_connection(db, user=a, connection_id=first.id, accept=True)
            with pytest.raises(ConflictError):
                await h.roommate_checkout(db, a, first.id)
            await r.decide_connection(db, user=owner, connection_id=first.id, accept=True)
            with pytest.raises(NotFoundError):
                await h.roommate_checkout(db, b, first.id)
            connection, payment = await h.roommate_checkout(db, a, first.id)
            assert payment["status"] == "captured" and connection.chat_unlocked
            await r.decide_connection(db, user=owner, connection_id=second.id, accept=True)
            second, payment = await h.roommate_checkout(db, b, second.id)
            assert second.chat_unlocked and second.conversation_id != first.conversation_id
            assert r.available(listing)
            third = await r.request_connection(db, c, listing.id)
            await r.decide_connection(db, user=owner, connection_id=third.id, accept=False)
            assert not third.paid and not third.payment_id
            with pytest.raises(ConflictError):
                await h.roommate_checkout(db, c, third.id)
            with pytest.raises(ConflictError):
                await r.request_connection(db, c, listing.id)
            fourth = await r.request_connection(db, d, listing.id)
            at = datetime.now(timezone.utc)
            fourth.expires_at = at - timedelta(seconds=1)
            with pytest.raises(ConflictError):
                await r.decide_connection(db, user=owner, connection_id=fourth.id, accept=True)
            await r.maintain_availability(db, at)
            assert fourth.status == "expired"
            retry = await r.request_connection(db, d, listing.id)
            assert retry.id != fourth.id
            await r.decide_connection(db, user=owner, connection_id=retry.id, accept=True)
            retry.expires_at = at - timedelta(seconds=1)
            with pytest.raises(ConflictError):
                await h.roommate_checkout(db, d, retry.id)
            await r.maintain_availability(db, at)
            assert retry.status == "expired"
            last = await r.request_connection(db, e, listing.id)
            listing.availability_confirmed_at = at - timedelta(days=7)
            await r.maintain_availability(db, at)
            assert listing.status == "active" and listing.availability_reminded_at
            await r.maintain_availability(db, at)
            assert await db.scalar(select(func.count()).select_from(Notification).where(Notification.title == "Still looking for a roommate?")) == 1
            await r.maintain_availability(db, at + timedelta(days=1))
            assert listing.status == "paused" and last.status == "expired"
            assert first.chat_unlocked and second.chat_unlocked
            assert not await r.list_listings(db)
            await r.update_listing(db, user=owner, listing_id=listing.id, updates={"status": "active"})
            assert r.available(listing) and listing.availability_reminded_at is None
            await r.update_listing(db, user=owner, listing_id=listing.id, updates={"status": "closed"})
            assert not r.available(listing)
            with pytest.raises(NotFoundError):
                await r.request_connection(db, e, listing.id)
            assert await db.scalar(select(func.count()).select_from(Conversation)) == 2
            assert await db.scalar(select(func.count()).select_from(Payment)) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_roommate_request_and_checkout_api(monkeypatch):
    import httpx
    from fastapi import FastAPI, Request
    from app.api.deps import get_current_user
    from app.api.v1.endpoints.roommates import router
    from app.core.exceptions import FanectoError, fanecto_error_handler
    from app.database.session import get_db

    monkeypatch.setattr(h.checkout, "mode", lambda: "mock")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as db:
            owner = User(id="owner", role="student", email="owner@example.org", display_name="Owner")
            seeker = User(id="seeker", role="student", email="seeker@example.org", display_name="Seeker")
            db.add_all([owner, seeker])
            listing = await r.create_listing(db, user=owner, title="Room", location="Lagos", contribution_ngn=50000)
            await db.commit()
            listing_id = listing.id
        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.add_exception_handler(FanectoError, fanecto_error_handler)

        async def viewer(request: Request):
            return owner if request.headers.get("x-user") == "owner" else seeker

        async def database():
            async with factory() as db:
                try:
                    yield db
                    await db.commit()
                except BaseException:
                    await db.rollback()
                    raise

        app.dependency_overrides[get_current_user] = viewer
        app.dependency_overrides[get_db] = database
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            root = "/api/v1/roommates"
            response = await client.post(root + f"/listings/{listing_id}/connect")
            assert response.status_code == 200, response.text
            request = response.json()
            cid = request["id"]
            assert request["status"] == "pending" and request["expires_at"] and not request["paid"] and not request["checkout_url"]
            assert (await client.post(root + f"/connections/{cid}/pay")).status_code == 409
            incoming = (await client.get(root + "/connections", headers={"x-user": "owner"})).json()
            assert incoming[0]["id"] == cid and incoming[0]["seeker_name"] == "Seeker"
            approved = await client.post(root + f"/connections/{cid}/decide", json={"accept": True}, headers={"x-user": "owner"})
            assert approved.status_code == 200 and approved.json()["status"] == "approved"
            assert not approved.json()["chat_unlocked"]
            paid = await client.post(root + f"/connections/{cid}/pay")
            assert paid.status_code == 200, paid.text
            assert paid.json()["status"] == "accepted" and paid.json()["paid"] and paid.json()["chat_unlocked"]
            assert paid.json()["conversation_id"] and paid.json()["fee"] == 3000
    finally:
        await engine.dispose()
