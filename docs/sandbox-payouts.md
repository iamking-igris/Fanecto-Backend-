# Shared payment and settlement lifecycle

Rent (landlord or authorized agent), inspection quotes and roommate connection fees all use the same hosted checkout configuration and server-side verification. The browser return URL is not evidence of payment. Paystack verification checks the reference, amount, currency, environment and status. A pending payment cannot unlock a service. A late verified payment that cannot be fulfilled is queued for refund review.

## Staging

Use an isolated staging database with current migrations. On the backend:

    ENVIRONMENT=staging
    RENT_CHECKOUT=paystack_test
    PAYMENT_SECRET_KEY=sk_test_REPLACE_WITH_YOUR_TEST_SECRET
    PAYOUT_TEST_ENABLED=true
    PAYOUT_LIVE_ENABLED=false

Retain the startup command that runs `alembic upgrade head` and `python -m scripts.setup_sandbox_payouts` before starting Uvicorn. The setup script idempotently creates the sandbox and live settlement tables; it does not make any transfers. Local SQLite mock checkout is for development only.

Configure the Paystack webhook to the backend's `/api/v1/payments/webhook`. Set `FRONTEND_URL=https://fanecto.vercel.app` on Render (or your actual HTTPS deployment origin). New hosted checkouts use that origin plus `/payments`. Hosted deployments with an unset or local frontend URL fall back to `https://fanecto.vercel.app/payments`; local SQLite development keeps its local return URL. An already-issued Paystack checkout link retains the callback URL it was initialized with; do not create a second payment to fix a stale redirect.

The webhook verifies the HMAC signature and dispatches charge and transfer events. As a fallback, a bounded background worker runs on API startup and every 30 seconds while awake, checking pending checkout references even with the browser closed. Each check goes through the same verification and idempotent capture service. The signed webhook and callback are still the fastest paths. Abandoned or uncertain attempts stay unfulfilled and can be reconciled later; late payments whose reservation cannot be honored enter refund review. The frontend confirms a returned reference after restoring the session and updates history while visible or when refocused. A sleeping Render instance cannot run the worker until it wakes. Use separate Paystack test/live credentials and separate databases. Never change a live deployment to staging.

1. Create a rent request, accept an inspection quote or pay for a roommate connection. Pending payments can be checked from payment history. Check that repeat callbacks produce one ledger entry and one fulfilled request.
2. Providers save a payout destination under Bank account & payouts. The bank name lookup and Fanecto password confirmation are mandatory (Google-only accounts without a password require a separate reauthentication solution). Name lookup does not prove ownership. Test account example: Zenith (057), 1000000001. Never use a bank PIN or collect card details in Fanecto.
3. Complete rent or a final inspection report. Admin reviews eligible payments, verifies each destination and approves the allocation. The 5% rent charge is added to the student's bill. The 20% inspection charge is deducted from the inspector payout; the student pays the quoted inspection items only. Deposits are excluded from rent earnings. Agent commissions on jointly listed rentals are manually allocated from base rent according to the existing agreement. Roommate fee is the platform's connection charge, not rent or a payout to the listing owner.
4. Admin explicitly sends a test transfer, then reconciles by reference. Follow any required OTP approval in Paystack. No automatic transfer. If the outcome is uncertain, do not resend blindly. For a declined inspection access request or other late capture, review and submit the refund, then verify its status. Test transfers and test payments do not qualify for real settlement. While the backend is in mock or Paystack test checkout mode, ordinary profile counts, ratings, payment records and earnings include test transactions to exercise the real product UX. Their stored provider identity is unchanged, receipts remain marked as tests, and production totals exclude them. Use a clean database or an explicitly reviewed reset before launch.

## Production preparation

Live mode is disabled by default. Only after completing test-mode checks, confirming Paystack's business eligibility, funding, legal and operational controls, and obtaining authorization, configure a separate production deployment:

    ENVIRONMENT=production
    RENT_CHECKOUT=paystack_live
    PAYMENT_SECRET_KEY=sk_live_REPLACE_WITH_YOUR_LIVE_SECRET
    PAYOUT_TEST_ENABLED=false
    PAYOUT_LIVE_ENABLED=true

Live destinations and transfers use separate tables. Providers must reconfirm their accounts and be identity-verified; admins must review and explicitly release transfers. Live payout approvals accept only live verified captures, never test/mock payments. Refund sends require the corresponding payout mode to be enabled. For ambiguous payment, transfer or refund results, reconcile against the provider dashboard before any retry.

Before launch, test live-mode behavior with an authorized business and controlled amounts; establish audit, refund/dispute handling, reconciliation, deposit custody, agreement-backed commission controls, rate limits, account ownership and secure OAuth reauthentication. Do not treat local tests or test-mode settlement as proof that live money movement works. No automated payout/refund reconciliation worker or automatic payout scheduler is included.
