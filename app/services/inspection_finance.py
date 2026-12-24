"""Server-side inspection fee split: student pays quoted items; Fanecto deducts 20% from the inspector."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.core.config import get_settings
from app.services.platform_settings import inspector_fee_pct, platform_fee_pct

TransportSplitPolicy = Literal["include_in_split", "pass_through_inspector"]


@dataclass(frozen=True)
class InspectionFeeBreakdown:
    inspection_fee: int
    transport_fee: int
    other_fee: int
    other_label: str | None
    total_payable: int
    split_basis: int
    fanecto_share: int
    inspector_share: int
    transport_policy: TransportSplitPolicy
    transport_policy_provisional: bool = True


def int_naira(n: float | int) -> int:
    return max(0, int(round(n)))


def calculate_inspection_fees(
    *,
    inspection_fee: int,
    transport_fee: int = 0,
    other_fee: int = 0,
    other_label: str | None = None,
) -> InspectionFeeBreakdown:
    settings = get_settings()
    inspection_fee = int_naira(inspection_fee)
    transport_fee = int_naira(transport_fee)
    other_fee = int_naira(other_fee)
    total = inspection_fee + transport_fee + other_fee
    policy: TransportSplitPolicy = settings.transport_split_policy  # type: ignore[assignment]
    if policy == "include_in_split":
        split_basis = total
    else:
        split_basis = inspection_fee + other_fee
    fanecto = int_naira(split_basis * (inspector_fee_pct() / 100.0))
    # Student pays the quoted items only. Fanecto's 20% is deducted from the
    # inspector payout so inspector_share + fanecto_share == total_payable.
    inspector = total - fanecto
    return InspectionFeeBreakdown(
        inspection_fee=inspection_fee,
        transport_fee=transport_fee,
        other_fee=other_fee,
        other_label=other_label,
        total_payable=total,
        split_basis=split_basis,
        fanecto_share=fanecto,
        inspector_share=inspector,
        transport_policy=policy,
    )


def rental_platform_fee(gross_rent: int) -> int:
    # Half-up to whole NGN. Default 5% keeps the historical (gross + 10) // 20 path.
    pct = platform_fee_pct()
    if abs(pct - 5.0) < 1e-9:
        return max(0, (gross_rent + 10) // 20)
    from decimal import Decimal, ROUND_HALF_UP

    fee = (Decimal(gross_rent) * Decimal(str(pct)) / Decimal(100)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return max(0, int(fee))
