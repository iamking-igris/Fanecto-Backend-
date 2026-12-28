# Fanecto transactional email

Delivery is off by default. No provider network call or historical email backlog is created when disabled.

## Render configuration

Use the company's verified sending domain and a sending-only API key. Keep all keys on the backend, never in the frontend or Git.

```dotenv
EMAIL_ENABLED=true
EMAIL_PROVIDER=resend
EMAIL_API_KEY=<server-side sending key>
EMAIL_FROM=Fanecto <noreply@fanecto.com>
FRONTEND_URL=https://fanecto.vercel.app
EMAIL_TRANSACTIONAL_ENABLED=true
EMAIL_TEST_EVENTS=false
```

The existing SESSION_SECRET must be stable and non-default; do not rotate it casually because existing login and email links would be invalidated. The frontend URL must be the real public frontend origin. Configure sender DNS records using Resend's domain setup before enabling delivery. No frontend key is needed.

Run the usual `alembic upgrade head` before launching the API. The outbox worker runs with the FastAPI lifespan. The admin API Centre email diagnostic sends only to the signed-in admin's registered address and reports provider acceptance, not delivery.

## Test flow

1. Confirm sender verification and configure a test recipient account. Keep `EMAIL_TEST_EVENTS=false` unless deliberately testing labelled mock/test payment emails.
2. Register or request a verification link from Settings → Notifications. Check the inbox and complete verification.
3. On Login select Forgot password, request a reset, and use the emailed link. It expires after 30 minutes and cannot be reused. Resetting revokes prior access sessions. The link is carried in a URL fragment.
4. Confirm a normal account activity notification appears in the verified recipient's inbox and in the in-app notification list; disable activity emails to test preferences.
5. Check payment-related notifications using only the test environment; enable labelled test emails only for intended testing.
6. Turn off `EMAIL_ENABLED` to stop delivery immediately. Never set live credentials until the deployment is ready.

Security mail (reset/verification/password-change and applicable account alerts) is not controlled by the optional activity preference. General activity messages use a minimal subject and a dashboard link, rather than exposing private chat, account information, or financial amounts in email. Already registered users can verify from Settings. Messages are queued in the same transaction as the action, sent with Resend idempotency keys, retried after failure, and discarded after expiry. Earlier notification history is not bulk-emailed.


## Branded email events

Every email, including the API Centre diagnostic, uses the shared Fanecto template with the existing public logo at `FRONTEND_URL/brand/icon.jpg`. Keep that asset publicly accessible over HTTPS; clients that block remote images still show the FANECTO wordmark. Plain text versions are included.

- New registrations receive one welcome/verification email; requesting another verification email uses the verification-only subject.
- Password reset and password-change alerts retain their existing single-use links and security handling.
- Confirmed rent, inspection and roommate payments have dedicated copy and dashboard actions. Payment amounts and sensitive transaction details stay behind authentication. Mock/test confirmations are suppressed unless `EMAIL_TEST_EVENTS=true`, and labelled when enabled.
- In Admin → Announcements, select **Also email this important announcement** to queue a copy of the title and message only for the selected active audience with verified addresses and email updates enabled. Routine announcements are in-app only. The displayed email count is a queue count, not proof of inbox delivery.
- Ordinary chat and support conversation replies are in-app only. Existing workflow and security notices remain active.

## Troubleshooting
- Render startup logs report whether the email worker is enabled and which configuration field names need attention. No secret values are logged.
- Admin → API Centre → Email test sends a harmless diagnostic to the admin's own registered email, even before its verification is complete. A Resend HTTP status is shown on rejection.
- Render logs distinguish queued recovery requests, cooldowns, skipped jobs, provider acceptance and upstream HTTP failures. Resend acceptance does not guarantee inbox delivery; check Resend's Emails page for final delivery status.
- For Google/connected-provider-only accounts without a local password, recovery emails contain sign-in guidance rather than a password reset link. The public page responds uniformly to protect account privacy.
