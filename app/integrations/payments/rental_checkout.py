"""Hosted Paystack checkout for all collection flows. No keys or payment credentials go to the SPA."""
import hashlib
import hmac
import ipaddress
import time
from urllib.parse import urlsplit

import httpx

from app.core.config import get_settings
from app.core.exceptions import ConflictError, ForbiddenError


def mode():
    s = get_settings()
    name = s.rent_checkout
    if name == "auto":
        name = "mock" if s.database_url.startswith("sqlite") and s.environment == "development" else "disabled"
    if name == "mock" and not s.is_production:
        return name
    if name == "paystack_test" and not s.is_production and s.payment_secret_key.startswith("sk_test_"):
        return name
    if name == "paystack_live" and s.is_production and s.payment_secret_key.startswith("sk_live_") and s.frontend_url.startswith("https://"):
        return "paystack"
    return "disabled"


def return_url():
    """Use the configured public frontend, never a hosted API's localhost default."""
    s = get_settings()
    origin = urlsplit(s.frontend_url.strip())
    host = origin.hostname or ""
    local = host == "localhost" or host.endswith((".localhost", ".local"))
    try:
        local = local or not ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    if origin.scheme == "https" and host and not local and not origin.username and not origin.password:
        return f"https://{origin.netloc}/payments"
    if (s.environment == "development" and s.database_url.startswith("sqlite")
            and local and origin.scheme in ("http", "https") and not origin.username and not origin.password):
        return f"{origin.scheme}://{origin.netloc}/payments"
    return "https://fanecto.vercel.app/payments"


def include_test_history():
    """Only the presentation layer combines test records during testing."""
    return mode() in ("mock", "paystack_test")


async def _call(path, payload=None):
    if not mode().startswith("paystack"):
        raise ConflictError("Hosted checkout is unavailable")
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            res = await client.request(
                "POST" if payload else "GET", "https://api.paystack.co/transaction/" + path,
                headers={"Authorization": "Bearer " + get_settings().payment_secret_key},
                json=payload,
            )
            res.raise_for_status()
            data = res.json()
            if data.get("status") is True and isinstance(data.get("data"), dict):
                return data["data"]
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    raise ConflictError("Could not reach Paystack. Check payment status before retrying.")


async def initialize(reference, amount, email):
    result = await _call("initialize", {
        "amount": amount * 100, "currency": "NGN", "email": email, "reference": reference,
        "callback_url": return_url(),
    })
    url = result.get("authorization_url", "")
    if result.get("reference") != reference or urlsplit(url).netloc != "checkout.paystack.com" or not url.startswith("https://"):
        raise ConflictError("Invalid checkout response")
    return url


async def verified(reference, amount):
    data = await _call("verify/" + reference)
    if data.get("status") != "success":
        return False
    domain = "test" if mode() == "paystack_test" else "live"
    if (data.get("reference") != reference or data.get("currency") != "NGN"
            or data.get("amount") != amount * 100 or data.get("domain") != domain):
        raise ConflictError("Payment details do not match the agreement")
    return True


def authenticate(body: bytes, headers):
    settings = get_settings()
    if not mode().startswith("paystack"):
        raise ForbiddenError("Hosted checkout not enabled")
    # Standard Paystack webhooks are HMAC-SHA512 with the API secret.
    expected = hmac.new(settings.payment_secret_key.encode(), body, hashlib.sha512).hexdigest()
    if hmac.compare_digest(expected.encode(), headers.get("x-paystack-signature", "").encode()):
        return
    secret = settings.payment_webhook_secret
    if secret:
        pairs = [item.strip().partition("=") for item in headers.get("paystack-signature", "").split(",")]
        stamp = next((v for k, _, v in pairs if k == "t"), "")
        if stamp.isascii() and stamp.isdigit() and len(stamp) <= 12 and abs(time.time() - int(stamp)) <= 300:
            expected = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha512).hexdigest()
            if any(hmac.compare_digest(expected.encode(), value.partition(":")[2].encode())
                   for key, _, value in pairs if key == "v1"):
                return
    raise ForbiddenError("Invalid webhook signature")

