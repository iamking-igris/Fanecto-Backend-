"""Agent eligibility is no longer overridden by payment test mode."""


def agent_listing_test_enabled() -> bool:
    return False


def can_publish_agent(user) -> bool:
    return (
        user.role == "agent"
        and user.account_status == "active"
        and (user.verification_status == "verified" or agent_listing_test_enabled())
    )
