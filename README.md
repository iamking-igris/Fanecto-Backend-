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
| Inspections (request→quote→pay→access→report) | Ready |
| Messages (rental chat on published listings; inspection and roommate gates) | Ready |
| Roommates (₦3,000 fee) | Ready |
| Rent payment requests | Ready |
| Notifications / support | Ready |
| Admin (users, verify, activate inspector) | Ready |
| Uploads | Local disk, or Cloudflare R2 when `R2_*` is set |
| Payments | Mock until `PAYMENT_*` filled |

## Product rules (server-side)

- Rent platform fee **5%**
- Inspection **20% / 80%** (transport policy configurable)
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

## Tests

```bash
PYTHONPATH=. pytest -q
```
# Fanecto-Backend-
