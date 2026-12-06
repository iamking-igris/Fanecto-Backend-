from app.services.inspection_finance import calculate_inspection_fees, rental_platform_fee


def test_inspection_split_20_80_include_transport():
    b = calculate_inspection_fees(inspection_fee=20_000, transport_fee=5_000)
    assert b.total_payable == 25_000
    assert b.fanecto_share + b.inspector_share == b.split_basis
    assert b.fanecto_share == 5_000  # 20% of 25k when include_in_split
    assert b.inspector_share == 20_000


def test_rental_fee_5_percent():
    assert rental_platform_fee(1_000_000) == 50_000
    assert rental_platform_fee(4500000) == 225_000


def test_min_amounts_non_negative():
    b = calculate_inspection_fees(inspection_fee=1000, transport_fee=0)
    assert b.total_payable == 1000
    assert b.fanecto_share == 200
    assert b.inspector_share == 800
