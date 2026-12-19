from app.services.inspection_finance import calculate_inspection_fees, rental_platform_fee


def test_inspection_student_surcharge_include_transport():
    b = calculate_inspection_fees(inspection_fee=20_000, transport_fee=5_000)
    assert b.total_payable == 30_000
    assert b.fanecto_share + b.inspector_share == b.total_payable
    assert b.fanecto_share == 5_000  # 20% of 25k when include_in_split
    assert b.inspector_share == 25_000


def test_rental_fee_5_percent():
    assert rental_platform_fee(1_000_000) == 50_000
    assert rental_platform_fee(4500000) == 225_000


def test_min_amounts_non_negative():
    b = calculate_inspection_fees(inspection_fee=1000, transport_fee=0)
    assert b.total_payable == 1200
    assert b.fanecto_share == 200
    assert b.inspector_share == 1000


def test_exempt_transport_still_goes_to_inspector(monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "transport_split_policy", "pass_through_inspector")
    fees = calculate_inspection_fees(inspection_fee=10_000, transport_fee=2_000)
    assert fees.inspector_share == 12_000
    assert fees.fanecto_share == 2_000
    assert fees.total_payable == 14_000
