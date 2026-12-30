"""Admin overview, analytics, and revenue aggregates.

Money definitions (NGN integers):
- total_sales: sum of captured payment amounts (GMV). Captured includes
  captured, settlement_pending, settled, refund_pending, and refunded.
- platform_fees: sum of fanecto_fee on those captured payments.
- refunds_total: refunded amounts whose refund status is not failed/cancelled.
- refunded_fees: fanecto_fee lost on refunded payments (full fee when the
  refund covers the payment, otherwise a proportional share).
- net_profit: platform_fees − refunded_fees.
- payouts_paid: successful provider transfers.
- payouts_pending: captured remainder still owed to landlords, agents, and
  inspectors (amount − fanecto_fee − successful transfers), floored at 0.
- take_rate_pct: platform_fees / total_sales × 100.
- average_order_value: total_sales / transactions.

`include_test` defaults to true. Test providers are mock and paystack_test.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError, ValidationAppError
from app.models.inspection import Inspection
from app.models.messaging import Conversation, Message, RentalIncident
from app.models.payment import Payment, Refund
from app.models.platform import AuditLog, SupportTicket
from app.models.property import Property
from app.models.user import User

RANGES = ("7d", "30d", "90d", "12m", "all")
TEST_PROVIDERS = ("mock", "paystack_test")
CAPTURED_STATUSES = (
    "captured",
    "settlement_pending",
    "settled",
    "refund_pending",
    "refunded",
)
REFUND_COUNTED = ("initiated", "processing", "needs-attention", "processed", "refunded")
KIND_LABELS = {"rental": "Rent", "inspection": "Inspection", "roommate": "Roommate"}
STATUS_LABELS = {
    "captured": "Captured",
    "settlement_pending": "Settlement pending",
    "settled": "Settled",
    "refund_pending": "Refund pending",
    "refunded": "Refunded",
    "initiated": "Initiated",
    "pending": "Pending",
    "failed": "Failed",
    "review_required": "Review required",
}


def _require_admin(user: User) -> None:
    if user.role != "admin":
        raise ForbiddenError("Admin only")


def parse_range(value: str | None) -> str:
    key = (value or "30d").strip() or "30d"
    if key not in RANGES:
        raise ValidationAppError("range must be one of: 7d, 30d, 90d, 12m, all")
    return key


def bucket_kind(range_key: str) -> str:
    if range_key in {"7d", "30d"}:
        return "day"
    if range_key == "90d":
        return "week"
    return "month"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def range_window(range_key: str, *, now: datetime | None = None) -> tuple[datetime | None, datetime, timedelta | None]:
    now = now or utcnow()
    if range_key == "7d":
        delta = timedelta(days=7)
    elif range_key == "30d":
        delta = timedelta(days=30)
    elif range_key == "90d":
        delta = timedelta(days=90)
    elif range_key == "12m":
        delta = timedelta(days=365)
    else:
        return None, now, None
    return now - delta, now, delta


def _start_of_day(value: datetime) -> datetime:
    value = _aware(value) or utcnow()
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def _start_of_week(value: datetime) -> datetime:
    day = _start_of_day(value)
    return day - timedelta(days=day.weekday())


def _start_of_month(value: datetime) -> datetime:
    day = _start_of_day(value)
    return day.replace(day=1)


def _add_bucket(value: datetime, kind: str) -> datetime:
    if kind == "day":
        return value + timedelta(days=1)
    if kind == "week":
        return value + timedelta(days=7)
    month = value.month + 1
    year = value.year + (1 if month == 13 else 0)
    month = 1 if month == 13 else month
    return value.replace(year=year, month=month, day=1)


def bucket_starts(range_key: str, start: datetime | None, end: datetime, earliest: datetime | None) -> list[datetime]:
    kind = bucket_kind(range_key)
    last_day = _start_of_day(end)
    if range_key == "7d":
        cursor = last_day - timedelta(days=6)
        last = last_day
    elif range_key == "30d":
        cursor = last_day - timedelta(days=29)
        last = last_day
    elif kind == "week":
        cursor = _start_of_week(start or earliest or end)
        last = _start_of_week(end)
    elif range_key == "12m":
        last = _start_of_month(end)
        cursor = last
        for _ in range(11):
            month = cursor.month - 1 or 12
            year = cursor.year - (1 if cursor.month == 1 else 0)
            cursor = cursor.replace(year=year, month=month, day=1)
    else:
        cursor = _start_of_month(start or earliest or end)
        last = _start_of_month(end)
        if range_key == "all" and earliest is not None:
            cursor = _start_of_month(earliest)
    buckets = []
    while cursor <= last:
        buckets.append(cursor)
        cursor = _add_bucket(cursor, kind)
        if len(buckets) > 400:
            break
    return buckets or [_start_of_day(end)]


def bucket_key(value: datetime, kind: str) -> str:
    value = _aware(value) or utcnow()
    if kind == "day":
        return _start_of_day(value).date().isoformat()
    if kind == "week":
        return _start_of_week(value).date().isoformat()
    return _start_of_month(value).date().isoformat()


def _trunc_expr(column, kind: str, dialect: str):
    if dialect == "postgresql":
        unit = {"day": "day", "week": "week", "month": "month"}[kind]
        return func.date_trunc(unit, column)
    if kind == "day":
        return func.strftime("%Y-%m-%d", column)
    if kind == "week":
        return func.strftime("%Y-%W", column)
    return func.strftime("%Y-%m-01", column)


def _normalize_sql_bucket(raw, kind: str) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return bucket_key(raw, kind)
    text = str(raw)
    if kind == "week" and len(text) == 7 and text[4] == "-":
        # SQLite %Y-%W → convert to Monday date when possible.
        try:
            year = int(text[:4])
            week = int(text[5:])
            jan4 = datetime(year, 1, 4, tzinfo=timezone.utc)
            monday = _start_of_week(jan4) + timedelta(weeks=week - 1)
            return monday.date().isoformat()
        except ValueError:
            return text
    if kind == "day":
        return text[:10]
    if kind == "month":
        return (text[:7] + "-01") if len(text) >= 7 else text
    return text[:10]


def _in_window(column, start: datetime | None, end: datetime):
    clauses = [column <= end]
    if start is not None:
        clauses.append(column >= start)
    return and_(*clauses)


def _pct(delta: float, previous: float) -> float:
    if not previous:
        return 0.0
    return round((delta / previous) * 100, 1)


def _kpi(value: int, current_period: int, previous_period: int, spark: list[int]) -> dict:
    delta = current_period - previous_period
    return {
        "value": int(value),
        "delta": int(delta),
        "delta_pct": _pct(delta, previous_period),
        "spark": spark,
    }


async def _count(db: AsyncSession, stmt) -> int:
    return int(await db.scalar(stmt) or 0)


async def _earliest(db: AsyncSession) -> datetime | None:
    stamps = []
    for model in (User, Property, Inspection, Payment, Message, Conversation):
        value = await db.scalar(select(func.min(model.created_at)))
        if value is not None:
            stamps.append(_aware(value))
    return min(stamps) if stamps else None


async def _spark_counts(
    db: AsyncSession,
    model,
    column,
    *,
    kind: str,
    buckets: list[datetime],
    start: datetime | None,
    end: datetime,
    extra=None,
) -> list[int]:
    dialect = db.get_bind().dialect.name
    expr = _trunc_expr(column, kind, dialect)
    stmt = select(expr, func.count()).where(_in_window(column, start, end))
    if extra is not None:
        stmt = stmt.where(extra)
    rows = (await db.execute(stmt.group_by(expr))).all()
    mapped = {_normalize_sql_bucket(key, kind): int(count) for key, count in rows}
    return [mapped.get(bucket_key(bucket, kind), 0) for bucket in buckets]


async def _spark_sums(
    db: AsyncSession,
    amount_col,
    stamp_col,
    *,
    kind: str,
    buckets: list[datetime],
    start: datetime | None,
    end: datetime,
    extra=None,
) -> list[int]:
    dialect = db.get_bind().dialect.name
    expr = _trunc_expr(stamp_col, kind, dialect)
    stmt = select(expr, func.coalesce(func.sum(amount_col), 0)).where(_in_window(stamp_col, start, end))
    if extra is not None:
        stmt = stmt.where(extra)
    rows = (await db.execute(stmt.group_by(expr))).all()
    mapped = {_normalize_sql_bucket(key, kind): int(total) for key, total in rows}
    return [mapped.get(bucket_key(bucket, kind), 0) for bucket in buckets]


def _payment_filters(include_test: bool):
    clauses = [Payment.status.in_(CAPTURED_STATUSES)]
    if not include_test:
        clauses.append(or_(Payment.provider.is_(None), Payment.provider.notin_(TEST_PROVIDERS)))
    return and_(*clauses)


async def overview(db: AsyncSession, *, user: User, range_key: str) -> dict:
    _require_admin(user)
    range_key = parse_range(range_key)
    start, end, duration = range_window(range_key)
    prev_start = (start - duration) if start is not None and duration is not None else None
    prev_end = start
    kind = bucket_kind(range_key)
    earliest = await _earliest(db) if range_key == "all" else None
    buckets = bucket_starts(range_key, start, end, earliest)

    users_total = await _count(db, select(func.count()).select_from(User))
    props_total = await _count(db, select(func.count()).select_from(Property))
    inspections_total = await _count(db, select(func.count()).select_from(Inspection))
    payments_total = await _count(db, select(func.count()).select_from(Payment))

    async def created_between(model, window_start, window_end) -> int:
        if window_end is None:
            return 0
        stmt = select(func.count()).select_from(model).where(model.created_at <= window_end)
        if window_start is not None:
            stmt = stmt.where(model.created_at >= window_start)
        return await _count(db, stmt)

    users_now = await created_between(User, start, end)
    users_prev = await created_between(User, prev_start, prev_end) if prev_end else 0
    props_now = await created_between(Property, start, end)
    props_prev = await created_between(Property, prev_start, prev_end) if prev_end else 0
    insp_now = await created_between(Inspection, start, end)
    insp_prev = await created_between(Inspection, prev_start, prev_end) if prev_end else 0
    pay_now = await created_between(Payment, start, end)
    pay_prev = await created_between(Payment, prev_start, prev_end) if prev_end else 0

    sales_filter = _payment_filters(True)
    sales_now = int(
        await db.scalar(
            select(func.coalesce(func.sum(Payment.amount), 0)).where(sales_filter, _in_window(Payment.created_at, start, end))
        )
        or 0
    )
    sales_prev = 0
    if prev_end is not None:
        sales_prev = int(
            await db.scalar(
                select(func.coalesce(func.sum(Payment.amount), 0)).where(
                    sales_filter, _in_window(Payment.created_at, prev_start, prev_end)
                )
            )
            or 0
        )
    fees_now = int(
        await db.scalar(
            select(func.coalesce(func.sum(Payment.fanecto_fee), 0)).where(sales_filter, _in_window(Payment.created_at, start, end))
        )
        or 0
    )
    fees_prev = 0
    if prev_end is not None:
        fees_prev = int(
            await db.scalar(
                select(func.coalesce(func.sum(Payment.fanecto_fee), 0)).where(
                    sales_filter, _in_window(Payment.created_at, prev_start, prev_end)
                )
            )
            or 0
        )
    refunded_fees_now = await _refunded_fees(db, start, end, include_test=True)
    refunded_fees_prev = await _refunded_fees(db, prev_start, prev_end, include_test=True) if prev_end else 0
    profit_now = fees_now - refunded_fees_now
    profit_prev = fees_prev - refunded_fees_prev

    from app.models.trust import TrustReview
    from app.services.trust import active_review_clause
    identity_pending = await _count(db, select(func.count()).where(TrustReview.status == "pending", active_review_clause()))
    support_open = await _count(
        db, select(func.count()).where(SupportTicket.status.in_(["submitted", "reviewing"]))
    )
    refunds_pending = await _count(
        db,
        select(func.count()).where(Refund.status.in_(["initiated", "processing", "needs-attention"])),
    )
    payouts_awaiting = await _payouts_awaiting(db)
    from app.services.dispute_service import open_dispute_count

    reports_open = await _count(db, select(func.count()).where(RentalIncident.state == "pending"))
    disputes_open = await open_dispute_count(db)
    appeals_open = await _count(
        db,
        select(func.count()).where(
            RentalIncident.appeal.is_not(None),
            RentalIncident.resolution.is_(None),
        ),
    )

    return {
        "range": range_key,
        "kpis": {
            "users": _kpi(
                users_total,
                users_now,
                users_prev,
                await _spark_counts(db, User, User.created_at, kind=kind, buckets=buckets, start=start, end=end),
            ),
            "properties": _kpi(
                props_total,
                props_now,
                props_prev,
                await _spark_counts(db, Property, Property.created_at, kind=kind, buckets=buckets, start=start, end=end),
            ),
            "inspections": _kpi(
                inspections_total,
                insp_now,
                insp_prev,
                await _spark_counts(
                    db, Inspection, Inspection.created_at, kind=kind, buckets=buckets, start=start, end=end
                ),
            ),
            "transactions": _kpi(
                payments_total,
                pay_now,
                pay_prev,
                await _spark_counts(db, Payment, Payment.created_at, kind=kind, buckets=buckets, start=start, end=end),
            ),
            "total_sales": _kpi(
                sales_now,
                sales_now,
                sales_prev,
                await _spark_sums(
                    db,
                    Payment.amount,
                    Payment.created_at,
                    kind=kind,
                    buckets=buckets,
                    start=start,
                    end=end,
                    extra=sales_filter,
                ),
            ),
            "net_profit": _kpi(
                profit_now,
                profit_now,
                profit_prev,
                await _spark_sums(
                    db,
                    Payment.fanecto_fee,
                    Payment.created_at,
                    kind=kind,
                    buckets=buckets,
                    start=start,
                    end=end,
                    extra=sales_filter,
                ),
            ),
        },
        "needs_attention": [
            {"key": "identity_pending", "label": "Trust checks pending", "count": identity_pending, "href": "/admin/verification", "severity": "warning"},
            {"key": "support_open", "label": "Open support tickets", "count": support_open, "href": "/admin/support", "severity": "info"},
            {"key": "refunds_pending", "label": "Refunds pending", "count": refunds_pending, "href": "/admin/refunds", "severity": "warning"},
            {"key": "payouts_awaiting", "label": "Payouts awaiting approval", "count": payouts_awaiting, "href": "/admin/payouts", "severity": "info"},
            {"key": "disputes_open", "label": "Open disputes & reports", "count": disputes_open, "href": "/admin/disputes", "severity": "danger"},
            {"key": "reports_open", "label": "Open reports", "count": reports_open, "href": "/admin/reports", "severity": "danger"},
            {"key": "appeals_open", "label": "Suspension appeals", "count": appeals_open, "href": "/admin/suspensions", "severity": "warning"},
        ],
        "recent_activity": await _recent_activity(db),
    }


async def _refunded_fees(db: AsyncSession, start, end, *, include_test: bool) -> int:
    if end is None:
        return 0
    stmt = (
        select(Refund.amount, Payment.amount, Payment.fanecto_fee, Payment.provider)
        .join(Payment, Payment.id == Refund.payment_id)
        .where(
            Refund.status.notin_(["failed", "cancelled"]),
            _in_window(Refund.created_at, start, end),
        )
    )
    if not include_test:
        stmt = stmt.where(or_(Payment.provider.is_(None), Payment.provider.notin_(TEST_PROVIDERS)))
    total = 0
    for refund_amount, pay_amount, fee, _provider in (await db.execute(stmt)).all():
        fee = int(fee or 0)
        pay_amount = int(pay_amount or 0)
        refund_amount = int(refund_amount or 0)
        if pay_amount <= 0 or refund_amount >= pay_amount:
            total += fee
        else:
            total += int(round(fee * refund_amount / pay_amount))
    return total


async def _payouts_awaiting(db: AsyncSession) -> int:
    try:
        from app.api.v1.endpoints.payouts import LiveTransfer, Transfer
    except Exception:
        return 0
    paid_ids = select(Transfer.payment).union(select(LiveTransfer.payment))
    return await _count(
        db,
        select(func.count()).where(Payment.status == "captured", ~Payment.id.in_(paid_ids)),
    )


async def _payout_sums(db: AsyncSession, start, end) -> tuple[int, int]:
    paid = 0
    pending = 0
    try:
        from app.api.v1.endpoints.payouts import LiveTransfer, Transfer
    except Exception:
        LiveTransfer = Transfer = None
    captured = _payment_filters(True)
    owed = int(
        await db.scalar(
            select(func.coalesce(func.sum(Payment.amount - Payment.fanecto_fee), 0)).where(
                captured, _in_window(Payment.created_at, start, end)
            )
        )
        or 0
    )
    if Transfer is not None:
        for model in (Transfer, LiveTransfer):
            paid += int(
                await db.scalar(
                    select(func.coalesce(func.sum(model.amount), 0)).where(
                        model.status == "success",
                        _in_window(model.created, start, end),
                    )
                )
                or 0
            )
    pending = max(owed - paid, 0)
    return paid, pending


async def _recent_activity(db: AsyncSession) -> list[dict]:
    items: list[dict] = []
    users = (await db.scalars(select(User).order_by(User.created_at.desc()).limit(8))).all()
    for person in users:
        role = (person.role or "user").replace("_", " ").title()
        items.append({
            "id": person.id,
            "kind": "signup",
            "title": f"{person.display_name} joined as {role}",
            "subtitle": person.email,
            "href": f"/admin/users/{person.id}",
            "created_at": person.created_at,
        })
    listings = (await db.scalars(select(Property).order_by(Property.created_at.desc()).limit(6))).all()
    for prop in listings:
        items.append({
            "id": prop.id,
            "kind": "listing",
            "title": prop.title,
            "subtitle": f"{prop.area} · {prop.status}",
            "href": "/admin/listings",
            "created_at": prop.created_at,
        })
    inspections = (await db.scalars(select(Inspection).order_by(Inspection.created_at.desc()).limit(6))).all()
    for job in inspections:
        items.append({
            "id": job.id,
            "kind": "inspection",
            "title": f"Inspection {job.status.replace('_', ' ')}",
            "subtitle": job.property_id,
            "href": "/admin/inspections",
            "created_at": job.created_at,
        })
    payments = (await db.scalars(select(Payment).order_by(Payment.created_at.desc()).limit(6))).all()
    for payment in payments:
        items.append({
            "id": payment.id,
            "kind": "payment",
            "title": f"₦{payment.amount:,} {payment.kind}",
            "subtitle": payment.status,
            "href": "/admin/payments",
            "created_at": payment.created_at,
        })
    audits = (await db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(6))).all()
    for row in audits:
        items.append({
            "id": row.id,
            "kind": "audit",
            "title": row.action,
            "subtitle": row.reason or row.target,
            "href": "/admin/audit",
            "created_at": row.created_at,
        })
    tickets = (await db.scalars(select(SupportTicket).order_by(SupportTicket.created_at.desc()).limit(6))).all()
    for ticket in tickets:
        items.append({
            "id": ticket.id,
            "kind": "support",
            "title": ticket.subject,
            "subtitle": ticket.status,
            "href": "/admin/support",
            "created_at": ticket.created_at,
        })
    items.sort(key=lambda row: _aware(row["created_at"]) or utcnow(), reverse=True)
    trimmed = items[:20]
    for row in trimmed:
        stamp = row["created_at"]
        row["created_at"] = stamp.isoformat() if hasattr(stamp, "isoformat") else stamp
    return trimmed


async def analytics(db: AsyncSession, *, user: User, range_key: str) -> dict:
    _require_admin(user)
    range_key = parse_range(range_key)
    start, end, _duration = range_window(range_key)
    kind = bucket_kind(range_key)
    earliest = await _earliest(db) if range_key == "all" else None
    buckets = bucket_starts(range_key, start, end, earliest)

    async def grouped(model, column) -> dict[str, int]:
        rows = (await db.execute(select(column, func.count()).group_by(column))).all()
        return {str(key if key is not None else "unknown"): int(count) for key, count in rows}

    roles = await grouped(User, User.role)
    verification = await grouped(User, User.verification_status)
    listings = await grouped(Property, Property.status)
    inspections = await grouped(Inspection, Inspection.status)
    payments_by_kind = await grouped(Payment, Payment.kind)
    fanecto_yes = await _count(db, select(func.count()).where(User.fanecto_verified.is_(True)))
    users_total = await _count(db, select(func.count()).select_from(User))

    signups = await _spark_counts(db, User, User.created_at, kind=kind, buckets=buckets, start=start, end=end)
    listing_counts = await _spark_counts(db, Property, Property.created_at, kind=kind, buckets=buckets, start=start, end=end)
    inspection_counts = await _spark_counts(
        db, Inspection, Inspection.created_at, kind=kind, buckets=buckets, start=start, end=end
    )
    payment_counts = await _spark_counts(db, Payment, Payment.created_at, kind=kind, buckets=buckets, start=start, end=end)
    message_counts = await _spark_counts(db, Message, Message.created_at, kind=kind, buckets=buckets, start=start, end=end)
    timeseries = [
        {
            "date": bucket_key(bucket, kind),
            "signups": signups[i],
            "listings": listing_counts[i],
            "inspections": inspection_counts[i],
            "payments": payment_counts[i],
            "messages": message_counts[i],
        }
        for i, bucket in enumerate(buckets)
    ]

    area_rows = (
        await db.execute(
            select(Property.area, func.count())
            .where(Property.area.is_not(None), Property.status != "deleted")
            .group_by(Property.area)
            .order_by(func.count().desc())
            .limit(8)
        )
    ).all()
    top_areas = []
    for area, listing_count in area_rows:
        inspection_count = await _count(
            db,
            select(func.count())
            .select_from(Inspection)
            .join(Property, Property.id == Inspection.property_id)
            .where(Property.area == area),
        )
        top_areas.append({"area": area, "listings": int(listing_count), "inspections": inspection_count})

    verified = await _count(db, select(func.count()).where(User.verification_status == "verified"))
    inspections_booked = await _count(db, select(func.count()).select_from(Inspection))
    rentals_paid = await _count(
        db,
        select(func.count()).where(Payment.kind == "rental", Payment.status.in_(CAPTURED_STATUSES)),
    )

    return {
        "range": range_key,
        "buckets": kind,
        "totals": {
            "users": users_total,
            "new_users": await _count(
                db, select(func.count()).select_from(User).where(_in_window(User.created_at, start, end))
            ),
            "properties": await _count(db, select(func.count()).select_from(Property)),
            "published_properties": await _count(db, select(func.count()).where(Property.status == "published")),
            "inspections": inspections_booked,
            "completed_inspections": await _count(
                db, select(func.count()).where(Inspection.status.in_(["report_ready", "completed", "settled"]))
            ),
            "transactions": await _count(db, select(func.count()).select_from(Payment)),
            "conversations": await _count(db, select(func.count()).select_from(Conversation)),
            "messages": await _count(db, select(func.count()).select_from(Message)),
        },
        "timeseries": timeseries,
        "breakdowns": {
            "roles": {
                "student": roles.get("student", 0),
                "landlord": roles.get("landlord", 0),
                "inspector": roles.get("inspector", 0),
                "agent": roles.get("agent", 0),
                "seeker": roles.get("seeker", 0),
                "admin": roles.get("admin", 0),
            },
            "verification": {
                "verified": verification.get("verified", 0),
                "unverified": verification.get("unverified", 0),
                "pending": verification.get("pending", 0),
            },
            "fanecto_verified": {"yes": fanecto_yes, "no": max(users_total - fanecto_yes, 0)},
            "listings": {
                "published": listings.get("published", 0),
                "unpublished": listings.get("unpublished", 0),
                "deleted": listings.get("deleted", 0),
            },
            "inspections": {
                "report_ready": inspections.get("report_ready", 0),
                "confirmed": inspections.get("confirmed", 0),
                "declined": inspections.get("declined", 0),
                "cancelled": inspections.get("cancelled", 0),
                "in_progress": inspections.get("in_progress", 0),
            },
            "payments_by_kind": {
                "rental": payments_by_kind.get("rental", 0),
                "inspection": payments_by_kind.get("inspection", 0),
            },
        },
        "top_areas": top_areas,
        "funnel": {
            "signups": users_total,
            "verified": verified,
            "inspections_booked": inspections_booked,
            "rentals_paid": rentals_paid,
        },
    }


def _short_name(name: str | None) -> str:
    parts = (name or "Deleted user").split()
    if not parts:
        return "Deleted user"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


async def revenue(db: AsyncSession, *, user: User, range_key: str, include_test: bool) -> dict:
    _require_admin(user)
    range_key = parse_range(range_key)
    start, end, duration = range_window(range_key)
    prev_start = (start - duration) if start is not None and duration is not None else None
    prev_end = start
    kind = bucket_kind(range_key)
    earliest = await _earliest(db) if range_key == "all" else None
    buckets = bucket_starts(range_key, start, end, earliest)
    captured = _payment_filters(include_test)

    async def money(window_start, window_end) -> dict[str, int]:
        if window_end is None:
            return {"total_sales": 0, "platform_fees": 0, "refunds_total": 0, "refunded_fees": 0, "net_profit": 0, "transactions": 0}
        sales = int(
            await db.scalar(
                select(func.coalesce(func.sum(Payment.amount), 0)).where(
                    captured, _in_window(Payment.created_at, window_start, window_end)
                )
            )
            or 0
        )
        fees = int(
            await db.scalar(
                select(func.coalesce(func.sum(Payment.fanecto_fee), 0)).where(
                    captured, _in_window(Payment.created_at, window_start, window_end)
                )
            )
            or 0
        )
        tx = await _count(
            db,
            select(func.count()).where(captured, _in_window(Payment.created_at, window_start, window_end)),
        )
        refund_stmt = (
            select(func.coalesce(func.sum(Refund.amount), 0))
            .join(Payment, Payment.id == Refund.payment_id)
            .where(
                Refund.status.notin_(["failed", "cancelled"]),
                _in_window(Refund.created_at, window_start, window_end),
            )
        )
        if not include_test:
            refund_stmt = refund_stmt.where(or_(Payment.provider.is_(None), Payment.provider.notin_(TEST_PROVIDERS)))
        refunds_total = int(await db.scalar(refund_stmt) or 0)
        refunded_fees = await _refunded_fees(db, window_start, window_end, include_test=include_test)
        return {
            "total_sales": sales,
            "platform_fees": fees,
            "refunds_total": refunds_total,
            "refunded_fees": refunded_fees,
            "net_profit": fees - refunded_fees,
            "transactions": tx,
        }

    current = await money(start, end)
    previous = await money(prev_start, prev_end) if prev_end is not None else {
        "total_sales": 0, "platform_fees": 0, "net_profit": 0
    }
    payouts_paid, payouts_pending = await _payout_sums(db, start, end)
    take_rate = round((current["platform_fees"] / current["total_sales"]) * 100, 2) if current["total_sales"] else 0.0
    aov = int(current["total_sales"] / current["transactions"]) if current["transactions"] else 0

    sales_spark = await _spark_sums(
        db, Payment.amount, Payment.created_at, kind=kind, buckets=buckets, start=start, end=end, extra=captured
    )
    fee_spark = await _spark_sums(
        db, Payment.fanecto_fee, Payment.created_at, kind=kind, buckets=buckets, start=start, end=end, extra=captured
    )
    dialect = db.get_bind().dialect.name
    refund_expr = _trunc_expr(Refund.created_at, kind, dialect)
    refund_stmt = (
        select(refund_expr, func.coalesce(func.sum(Refund.amount), 0))
        .join(Payment, Payment.id == Refund.payment_id)
        .where(Refund.status.notin_(["failed", "cancelled"]), _in_window(Refund.created_at, start, end))
    )
    if not include_test:
        refund_stmt = refund_stmt.where(or_(Payment.provider.is_(None), Payment.provider.notin_(TEST_PROVIDERS)))
    refund_map = {
        _normalize_sql_bucket(key, kind): int(total)
        for key, total in (await db.execute(refund_stmt.group_by(refund_expr))).all()
    }
    timeseries = []
    for i, bucket in enumerate(buckets):
        key = bucket_key(bucket, kind)
        refunds = refund_map.get(key, 0)
        timeseries.append({
            "date": key,
            "sales": sales_spark[i],
            "fees": fee_spark[i],
            "refunds": refunds,
            "net_profit": fee_spark[i],
        })

    kind_rows = (
        await db.execute(
            select(Payment.kind, func.coalesce(func.sum(Payment.amount), 0), func.coalesce(func.sum(Payment.fanecto_fee), 0), func.count())
            .where(captured, _in_window(Payment.created_at, start, end))
            .group_by(Payment.kind)
        )
    ).all()
    status_stmt = select(
        Payment.status, func.coalesce(func.sum(Payment.amount), 0), func.count()
    ).where(_in_window(Payment.created_at, start, end))
    if not include_test:
        status_stmt = status_stmt.where(or_(Payment.provider.is_(None), Payment.provider.notin_(TEST_PROVIDERS)))
    status_rows = (await db.execute(status_stmt.group_by(Payment.status))).all()

    recent_stmt = select(Payment).where(_in_window(Payment.created_at, start, end)).order_by(Payment.created_at.desc()).limit(20)
    if not include_test:
        recent_stmt = recent_stmt.where(or_(Payment.provider.is_(None), Payment.provider.notin_(TEST_PROVIDERS)))
    recent = list((await db.scalars(recent_stmt)).all())
    payer_ids = {p.payer_id for p in recent if p.payer_id}
    property_ids = {p.property_id for p in recent if p.property_id}
    payers = {}
    properties = {}
    if payer_ids:
        payers = {u.id: u for u in (await db.scalars(select(User).where(User.id.in_(payer_ids)))).all()}
    if property_ids:
        properties = {p.id: p for p in (await db.scalars(select(Property).where(Property.id.in_(property_ids)))).all()}

    recent_transactions = []
    for payment in recent:
        payer = payers.get(payment.payer_id) if payment.payer_id else None
        prop = properties.get(payment.property_id) if payment.property_id else None
        payer_name = payer.display_name if payer else "Deleted user"
        kind_label = "rent" if payment.kind == "rental" else payment.kind
        recent_transactions.append({
            "id": payment.id,
            "title": f"₦{payment.amount:,} {kind_label} from {_short_name(payer_name)}",
            "amount": payment.amount,
            "fee": payment.fanecto_fee,
            "kind": payment.kind,
            "status": payment.status,
            "provider": payment.provider,
            "is_test": (payment.provider or "") in TEST_PROVIDERS,
            "payer": {
                "id": payer.id if payer else None,
                "name": payer_name,
                "role": payer.role if payer else None,
            },
            "property": {"id": prop.id, "title": prop.title} if prop else None,
            "created_at": payment.created_at.isoformat() if payment.created_at else None,
        })

    return {
        "range": range_key,
        "include_test": include_test,
        "currency": "NGN",
        "test_providers": list(TEST_PROVIDERS),
        "summary": {
            "total_sales": current["total_sales"],
            "platform_fees": current["platform_fees"],
            "refunds_total": current["refunds_total"],
            "refunded_fees": current["refunded_fees"],
            "net_profit": current["net_profit"],
            "payouts_paid": payouts_paid,
            "payouts_pending": payouts_pending,
            "transactions": current["transactions"],
            "average_order_value": aov,
            "take_rate_pct": take_rate,
        },
        "previous": {
            "total_sales": previous.get("total_sales", 0),
            "platform_fees": previous.get("platform_fees", 0),
            "net_profit": previous.get("net_profit", 0),
        },
        "timeseries": timeseries,
        "by_kind": [
            {
                "kind": row_kind,
                "label": KIND_LABELS.get(row_kind, row_kind.title()),
                "sales": int(sales),
                "fees": int(fees),
                "count": int(count),
            }
            for row_kind, sales, fees, count in kind_rows
        ],
        "by_status": [
            {
                "status": status,
                "label": STATUS_LABELS.get(status, status.replace("_", " ").title()),
                "amount": int(amount),
                "count": int(count),
            }
            for status, amount, count in status_rows
        ],
        "recent_transactions": recent_transactions,
    }
