# Security monitoring and authentication rate limits
Deploy backend first. Back up the database and run the normal
`alembic upgrade head` (revision d4c8a7e10b92). No new environment variables
or infrastructure service are required.

- Limits are atomic database reservations shared across workers and restarts.
  Password sign-ins: 8 attempts per client/account pair, 30 per account, 40 per
  client within aligned five-minute windows. All attempts count. Registration:
  15 per client/10 minutes; recovery, verification and OAuth have separate
  limits. A 429 includes Retry-After and expires automatically.
- A short-lived keyed fingerprint of client/identity is used only for rate
  reservations. No raw addresses, emails or credentials are stored by this
  feature. Keep SESSION_SECRET strong and consistent across workers.
- Confirm the trusted reverse-proxy configuration provides the actual client
  address as ASGI request.client; the app does not trust arbitrary forwarded
  headers. If the proxy exposes only a common IP, clients will share its budget.
  Validate this before opening beta traffic. App limits complement, not replace,
  an edge WAF and request-body limits; an account-wide cap may temporarily
  affect a legitimate user under distributed attack.
- System Health > Security monitoring displays last 24 aligned hourly buckets,
  refreshes every 30 seconds while visible, and shows counts for rejected and
  throttled sign-ins, denied requests and server errors. It does not identify an
  attack or provide a complete forensic audit. Thresholds are heuristics.
- Counters are batched every ten seconds per worker with bounded memory. A
  process crash or prolonged database outage may lose recent counts. Counters
  are retained for seven days; expired rate buckets are removed hourly.
  A warning is logged for batches with at least ten rejected/throttled logins.
  Wire hosting log alerts to the team's monitored channel separately if needed.
- Test only against a local/staging database with synthetic accounts. Never
  simulate a login flood against the production deployment.
