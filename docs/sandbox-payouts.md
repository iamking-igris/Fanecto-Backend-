# Payout sandbox — never use production data

Use an isolated staging database with the current application migrations. Configure only on the API host:

    ENVIRONMENT=staging
    PAYOUT_TEST_ENABLED=true
    PAYMENT_SECRET_KEY=sk_test_REPLACE_WITH_PAYSTACK_TEST_SECRET
    RENT_CHECKOUT=paystack_test

Run python -m scripts.setup_sandbox_payouts from the backend root, then restart the API. SQLite dev startup creates the two sandbox tables automatically. The feature is off by default and rejects production and live keys. Do not switch a live deployment to staging. Set PAYOUT_TEST_ENABLED=false to disable. Do not reuse sandbox destinations for live payouts.

1. Sign in with password-enabled test providers. In Settings → Bank account & payouts use Zenith (057), 1000000001. Verify the read-only name and confirm with the Fanecto password, not a bank PIN. Google-only accounts without a password cannot confirm yet. Paystack test names can differ. Account lookup does not prove ownership. Limit access to testers and redact query strings, credentials and request bodies in logs.
2. Complete a new sandbox rental or mock inspection including final report. No live payments qualify. Rental base excludes deposits and Fanecto fees. For jointly listed rentals an administrator must verify the agreement and enter the commission in whole naira out of the rent; do not assume a percentage. Both accounts must be configured. This is a test allocation, not proof of entitlement.
3. Admin overview → Test payout approvals. Review identity and completion, approve, then send each test transfer. Use Verify transfer to reconcile against Paystack by reference. Refresh provider history. No automatic dispatch, no live settlement, optional signed transfer webhook at /api/v1/payouts/webhook (use a dedicated test integration; do not replace the rent webhook). Check provider dashboard if OTP or manual follow-up is needed. Unknown outcomes stay processing: never resend blindly. Changed accounts, failed and reversed payouts require manual investigation. Do not use the older inspection earnings buckets as settlement records.
4. Before production: implement independent identity checks and OAuth reauthentication, unified webhook routing and automated reconciliation, disputes, agreement-backed commission snapshots, funding and ledger controls, audited retry/rejection and distributed rate limits. Review provider eligibility, fees, retention and operational controls.
