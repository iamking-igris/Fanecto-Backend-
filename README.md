# Fanecto Backend (MVP)

FastAPI backend for the Fanecto PropTech frontend.

**Local MVP works with zero third-party keys** (SQLite + mock payments + local storage).  
Paste real values into `.env` when ready — factories switch automatically.

## Quick start

```bash
cp .env.example .env
# set SESSION_SECRET at minimum
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

- Docs: http://localhost:8000/docs  
- Setup guide: [MVP_SETUP.md](./MVP_SETUP.md)

## What is included

| Domain | Status |
|--------|--------|
| Auth (register/login/JWT) | Ready |
| Google OAuth | Scaffold — fill `GOOGLE_*` |
| Properties | Ready |
| Inspections (request→quote→pay→access→reschedule→report) | Ready |
| Messages (rental chat on published listings; inspection, landlord–inspector, and roommate gates) | Ready |
| Roommates (₦3,000 fee) | Ready |
| Rent payment requests | Ready |
| Notifications / support | Ready |
| Admin (users, verify, activate inspector) | Ready |
| Uploads | Local disk, or Cloudflare R2 when `R2_*` is set |
| Payments | Rent: opt-in hosted checkout (see below). Other payment flows: mock. |

## Product rules (server-side)

- Rent platform fee **5% of agreed rent, added to the tenant bill, excluding refundable deposits**
- Inspection **20% deducted from the inspector payout**. The student pays the quoted items only. Transport is included in the fee basis by default; pass-through transport is exempt.
- Roommate connection **₦3,000**
- Rental chat is available on a published listing without an inspection. Inspection chat still unlocks only after payment. Roommate chat still unlocks only after a paid, accepted connection.
- Quote accept/decline only (no counter-offer)
- Landlord/agent access authorization required

## Message interactions

Messages may reply to an existing text or attachment message in the same conversation via `reply_to_id` on the send endpoint. Participants can set or remove their own like with `PUT /messages/conversations/{conversation_id}/messages/{message_id}/like` and `{"liked": true|false}`. Pins use the same path ending in `/pin` with `{"pinned": true|false}`. Each conversation has one shared pin; only the current pin can be unpinned. Existing inspection and roommate chat gates apply. Reactions and replies are returned in message history and the pinned preview is returned in the conversation list.

Before deploying this version against PostgreSQL, apply the new Alembic revision:

```bash
alembic upgrade head
```

Revision `7d9c5b31af02` adds three tables; no existing message rows are changed.

## Uploads and Cloudflare R2

The browser asks for a slot, PUTs the bytes straight to storage, then confirms the object.

1. `POST /api/v1/uploads/presign` with `purpose` and `content_type`.
2. `PUT` the bytes to `upload_url` with `required_headers` (the R2 signature includes `Content-Type`).
3. `POST /api/v1/uploads/complete` with `key` and `purpose`.
4. For a private object, `GET /api/v1/uploads/url?key=...` returns a short-lived read URL.

`key` and `object_key` are the same. `headers` and `required_headers` are the same. `method` is `PUT`. Public purposes include `public_url`. With R2 that is `{R2_PUBLIC_BASE_URL}/{key}`. In local development it is `{BACKEND_URL}/api/v1/files/{key}`.

After a successful `property_image`, `avatar`, or `roommate_photo` upload, the API also writes compressed WebP variants next to the original: `{uuid}.thumb.webp` (about 480 px wide) and `{uuid}.medium.webp` (about 1280 px wide). Listing image objects expose `thumb_url` and `medium_url`; those fields are null when a variant is missing. Existing `url` values stay the original. A variant failure is logged and does not fail the upload.

Existing images can be filled in with:

```bash
python scripts/backfill_image_variants.py --dry-run
python scripts/backfill_image_variants.py --limit 50
python scripts/backfill_image_variants.py
```

The backfill is idempotent and skips images that already have both variants. Run it only after `alembic upgrade head` (revision `a3c91e70b4d2`).

The factory uses R2 when `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, both bucket names, and either `R2_ACCOUNT_ID` or `R2_ENDPOINT_URL` are set. Otherwise it keeps local storage under `/tmp/fanecto_storage` (lost on every Render redeploy). `R2_PUBLIC_BASE_URL` is required before a public upload is issued. Set the values in the host environment. Do not commit them.

| Purpose | Bucket | Max | Content types |
|---------|--------|-----|----------------|
| `property_image` | public | 10 MB | jpeg, png, webp |
| `property_video` | public | 100 MB | mp4, webm, quicktime |
| `avatar` | public | 10 MB | jpeg, png, webp |
| `roommate_photo` | public | 10 MB | jpeg, png, webp |
| `id_document` | private | 20 MB | jpeg, png, webp, pdf |
| `inspection_photo` | private | 10 MB | jpeg, png, webp |
| `inspection_video` | private | 100 MB | mp4, webm, quicktime |
| `chat_attachment` | private | 25 MB | jpeg, png, webp, gif, pdf, mp4, webm, mp3, m4a |

Sizes are `N × 1024 × 1024` bytes. The server picks the object key (`{purpose}/{user_id}/{uuid}.{ext}`) and ignores any client filename. Presigned PUTs expire after 15 minutes. Private GET links expire after 5 minutes. On R2, size and content type are checked by `HEAD` in `/uploads/complete`, not by the signature. Local `PUT /api/v1/uploads/local/{key}` and `GET /api/v1/files/{key}` stay in place for development. A local PUT with no `X-Max-Bytes` header is still capped at 5 MB.

Put this CORS policy on both R2 buckets so the browser can `PUT` from the app:

```json
[
  {
    "AllowedOrigins": [
      "https://fanecto.vercel.app",
      "http://localhost:8080",
      "http://localhost:3000"
    ],
    "AllowedMethods": ["GET", "PUT", "HEAD"],
    "AllowedHeaders": ["Content-Type"],
    "ExposeHeaders": ["ETag"],
    "MaxAgeSeconds": 3600
  }
]
```

When the provider is `r2`, send only `Content-Type` on the storage PUT. `X-Max-Bytes` is a local-storage header and is not part of the bucket CORS policy.

## Live updates and navbar badges

Connect a browser WebSocket to `GET /api/v1/ws?token=<access_token>` (alias: `/ws?token=...`). Send `ping` or `{"type":"ping"}`; the server replies `{"type":"pong"}` and emits `{"type":"heartbeat"}` about every 20 seconds.

After connect the socket receives `{"type":"connected","payload":{"user_id":"..."}}`. Later events use `{type, payload}`:

- `message.created`, `conversation.updated`
- `agreement.updated`
- `inspection.updated`
- `notification.created`, `notification.updated`
- `property.updated`
- `badges.updated`

`GET /api/v1/notifications/summary` and `GET /api/v1/badges` return `{unread_messages, unread_notifications, pending_agreements, pending_inspections}` for the signed-in user.

Inspector booking accepts the directory `id` / `user_id` (the same canonical user id). `POST /api/v1/inspections/requests` also accepts `user_id` or `inspector_profile_id` as aliases of `inspector_id`.

## Inspection reschedule and landlord–inspector chat

Paid inspections that are awaiting property authorization, confirmed, or scheduled can collect a new time without cancelling the booking.

- `POST /api/v1/inspections/{id}/suggest-time` — landlord, managing agent, inspector, or student. Body: `suggested_scheduled_at`, or `suggested_date` + `suggested_time`, plus optional `note` / `reason`.
- `POST /api/v1/inspections/{id}/access` with `decision=suggest_time` still works and now stores the same suggestion fields.
- `POST /api/v1/inspections/{id}/accept-suggested-time` — the other side accepts. The inspection `scheduled_at` updates. If the inspection was still awaiting property authorization and the suggestion (or the acceptor) is the landlord or managing agent, status becomes `confirmed` and `property_authorization_status` becomes `approved`.
- Inspection detail and `/inspections/mine` include `suggested_scheduled_at`, `suggested_date`, `suggested_time`, `suggested_by_role`, `suggested_note`, `reschedule_status`, `can_suggest_time`, `can_accept_suggested_time`, `can_chat_inspector`, and `inspector_conversation_id`.
- Cancelling while authorization is still pending or a time is only suggested still records a full refund.

`POST /api/v1/inspections/{id}/chat-inspector` lets the landlord or managing agent open or reuse a dedicated chat with the assigned inspector. Optional `message` is sent on that call. Repeating the call returns the same conversation. Both parties see it in `GET /api/v1/messages/conversations` and can send messages on the existing conversation endpoints.

Apply Alembic revision `d4a91c07e2b8` before serving this version against PostgreSQL. It adds agent availability and `service_areas` columns on `users`.

## Agent availability, service areas, and earnings

- `GET /api/v1/agents/me/availability` returns the signed-in agent's saved weekly schedule. If nothing has been saved, the response uses `status=not_configured`, all seven days disabled, empty slots, and the agent's current `service_areas`.
- `PUT /api/v1/agents/me/availability` validates and stores that schedule. The body may use a structured `days` array, the `/agent/availability` toggle map (`Mon`…`Sun`), or an inspector-like `week` object. Optional `slots`/`windows`, per-day `notes`, a top-level `notes` string, `status` (`open`/`paused`/`not_configured`), and `accepting_enquiries`/`on` are accepted.
- `PATCH /api/v1/auth/me` accepts `service_areas` for agents. `/auth/me` and provider profile cards return the normalized list.
- `GET /api/v1/payouts/me` still returns `mode`, `account`, and `history`. Agents also receive `pending_payouts`, `commission_ledger`, `total_commission_earned`, `pending_payout_total`, and `paid_out_total`.
- Agents may `POST /api/v1/agreements` on a landlord listing. `GET /api/v1/agreements/proposal-options` works for agents and includes eligible `landlords` plus proposable `properties`.

## Tests

```bash
PYTHONPATH=. pytest -q
```
# Fanecto-Backend-

## Rent requests and tenancy records

Deploy the backend first. Run `alembic upgrade head` (revision `ce8a14b763f9`) on existing databases before serving traffic. Use an isolated database for testing. Prior paid records retain their original amounts. Unpaid legacy requests become `superseded`: send a new agreement from the property chat rather than silently changing the amount owed.

- POST `/api/v1/payments/rent-requests` from the owner or assigned agent in a rental chat: `conversation_id`, `property_id`, `to_user_id`, `annual_rent` (legacy name, now rent for the **entire** term, whole NGN), `months` (3/6/12), `deposit`, `period_start`, `due_date` and `notes` (include deposit return terms). Dates use YYYY-MM-DD, Africa/Lagos. Expiry is exclusive, calculated in calendar months. A renewal includes `renewal_of` and starts at the previous expiry; it does not take a second unit.
- POST `/api/v1/payments/rent-requests/{id}/respond` with `action` accept/decline (tenant) or withdraw (issuer). Accepting records consent and reserves one unit for 15 minutes. Terms do not change in place. Replacements require a fresh acceptance. POST `/api/v1/payments/rent-requests/{id}/pay` while reserved. The server computes all charges, with the fee rounded half up to whole NGN; deposits are not rent or income.
- GET `/api/v1/payments/rent-requests` for participant-specific terms, receipts and schedules. Both parties see student-paid fees; only the sender sees net earnings. Existing requests and inspection quotes retain their original totals. Test payments affect inventory in the test database but not live job totals.
- Schedule `python -m app.services.rent_reminders` daily for in-app reminders to both parties at 60, 30 and 7 days. Loading notifications also catches up the nearest threshold; duplicate runs are safe.

### Rent checkout configuration (server only)

`RENT_CHECKOUT=auto` enables a simulation only for development SQLite. Otherwise checkout defaults to disabled. `mock` is non-production only. Use `paystack_test` with a test `PAYMENT_SECRET_KEY` on isolated non-production data. The customer returns to `FRONTEND_URL/payments`; configure the Paystack webhook to the deployed API's **/api/v1/payments/rent-webhook** (not the old generic stub). For Paystack-Signature configure `PAYMENT_WEBHOOK_SECRET` with the matching signing secret; without it the endpoint checks the legacy x-paystack-signature with the secret key. Never put secrets in Vite variables.

After testing and agreeing operational payout/refund procedures, live checkout requires explicit `RENT_CHECKOUT=paystack_live`, `ENVIRONMENT=production`, an HTTPS frontend origin, and the matching live secret. This does not activate inspector/roommate payments. Both the signed webhook and the returning tenant's POST to `/api/v1/payments/rent-checkout/{reference}/verify` check status, reference, amount in kobo, currency and mode directly with Paystack. A return URL alone is not proof. Replays cannot consume extra inventory.

Monitor `payments.status='review_required'`: successful charges arriving after the hold or a listing conflict are recorded for manual reconciliation, not allocated a unit. Investigate and refund through the provider where appropriate before reissuing. Expired abandoned checkouts need a new request. This flow records collection, not bank settlement, automated deposit refunds, escrow or landlord payouts.

## Student–landlord chat safety

Text screening remains active. OCR and speech transcription are paused by default (`CHAT_MEDIA_SCREENING_ENABLED=false`) so photos and voice notes can be delivered without those services. Do not enable media screening until its dependencies, staging tests, and user-facing policy copy are ready.

Before serving the new API:

1. Back up the database and run `alembic upgrade head` (revision `d312f8bd204e`). Keep a strong stable SESSION_SECRET for retry fingerprints.
2. Only for a future media-screening rollout: install Tesseract with English data on the API host (Debian: `apt-get install tesseract-ocr tesseract-ocr-eng`). Install `pip install -r requirements-voice.txt` instead of the base file for speech support.
3. Provision a local faster-whisper model directory (e.g. a multilingual tiny or base CTranslate2 model including tokenizer files). Set `CHAT_WHISPER_PATH=/absolute/path/to/model` and `CHAT_MEDIA_SCREENING_ENABLED=true`. Restart and test both clean and prohibited photos and voice notes on staging. Model files aren't fetched on user requests. Budget CPU/RAM per worker; up to two media jobs per process, and uploads are checked synchronously. Missing dependencies, failed checks or unreadable audio prevent delivery without a strike.
4. Test with a student and landlord in a rental thread. Admin → Suspensions handles review, appeals, bans and restores. This is independent from the older general account lock. Landlord safety restrictions allow reading history, password changes, support, read receipts and appeals but deny other protected writes and new rent checkout. A restore resets current counters, not history. Dismissal recalculates the remaining confirmed decisions. Administrative 72-hour suspensions also count toward the third-suspension ban.

Only exact student/landlord rental pairs are screened. Text, opening messages, terms and attachment names use local rules. OCR and speech use the same rules only when media screening is enabled. Clear phone/bank text matches can count immediately. Other matches go to review; no student strikes. Rejected messages are not delivered even if a case is later dismissed. Resend corrected content. Same normalized hit in a thread does not add another strike. Detection is best effort: poor audio, handwriting, unusual obfuscation and numbers split across sends may evade it. Human review is required for ambiguous matches. Test against local accents and languages before rollout.

Only image and audio attachments, each up to 8 MiB, are accepted in these threads. Videos and documents remain blocked. The 16 MP still-image and 180-second decoded-audio limits are enforced by the optional media scanner when enabled; while paused, upload MIME/size and exact byte-length checks remain, but decoded media contents are not examined. The delivered object is a new private copy of the uploaded bytes, not the mutable upload. Configure private storage and a cleanup process for unreferenced originals and rejected uploads; no automatic purge is included. Never expire the entire chat prefix. Decisions contain limited excerpts with digit/link masking, not full transcripts. Restrict admin access and establish retention and appeal procedures before launch.
