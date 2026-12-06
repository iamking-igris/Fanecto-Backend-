from app.core.config import get_settings


def test_roommate_fee_locked():
    s = get_settings()
    assert s.roommate_connection_fee_ngn == 3000


def test_rental_fee_rate_locked():
    s = get_settings()
    assert abs(s.rental_fee_rate - 0.05) < 1e-9
    assert abs(s.inspection_platform_rate - 0.2) < 1e-9
