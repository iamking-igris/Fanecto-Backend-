"""Allow agent listing tests without changing an account's verification status."""
from app.integrations.payments import rental_checkout


def agent_listing_test_enabled() -> bool:
    # mode() already refuses mock and Paystack test checkout in production.
    return rental_checkout.mode() in ("mock", "paystack_test")


def can_publish_agent(user) -> bool:
    return (
        user.role == "agent"
        and user.account_status == "active"
        and (user.verification_status == "verified" or agent_listing_test_enabled())
    )
