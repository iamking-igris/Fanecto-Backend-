import pytest
from fastapi import Response
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # register model metadata
from app.api.v1.endpoints.profiles import profile
from app.database.base import Base
from app.models.payment import Payment, Refund
from app.models.platform import Review
from app.models.user import User


@pytest.mark.asyncio
@pytest.mark.parametrize("include_tests", [True, False])
async def test_history_display_depends_on_mode_and_is_same_for_owner_and_student(monkeypatch, include_tests):
    monkeypatch.setattr("app.api.v1.endpoints.profiles.include_test_history", lambda: include_tests)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            owner = User(id="owner", email="owner@example.com", role="landlord", display_name="Owner")
            agent = User(id="agent", email="agent@example.com", role="agent", display_name="Agent")
            student = User(id="student", email="student@example.com", role="student", display_name="Student")
            db.add_all([owner, agent, student])
            for key, provider in [("live", "paystack"), ("test", "paystack_test"), ("mock", "mock"),
                                  ("refunded", "paystack")]:
                db.add(Payment(id=key, kind="rental", payer_id=student.id,
                               amount=105, status="captured", provider=provider,
                               idempotency_key=key, property_id="property",
                               rental_owner_id=owner.id, rental_agent_id=agent.id))
                for person in (owner, agent):
                    db.add(Review(author_id=student.id, target_user_id=person.id,
                                  target_role=person.role, work_id=key, rating=5 if key == "live" else 1))
            db.add(Refund(payment_id="refunded", amount=105, status="completed"))
            # Old feedback without verified work cannot inflate public reputation.
            db.add(Review(author_id=student.id, target_user_id=owner.id, target_role="landlord", rating=1))
            await db.commit()
            for person in (owner, agent):
                own = await profile(person.id, Response(), db, person)
                public = await profile(person.id, Response(), db, student)
                for result in (own, public):
                    assert result["include_test_history"] is include_tests
                    assert (result["completed"], result["review_count"], result["rating"]) == ((3, 3, 2.3) if include_tests else (1, 1, 5))
                    assert (result["test_completed"], result["test_review_count"], result["test_rating"]) == (2, 2, 1)
                    assert len(result["work"]) == len(result["reviews"]) == 3
                    assert sum(item["test"] for item in result["work"]) == 2
                assert own == public
    finally:
        await engine.dispose()
