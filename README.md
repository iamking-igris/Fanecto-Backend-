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
| Messages (with payment/roommate gates) | Ready |
| Roommates (₦3,000 fee) | Ready |
| Rent payment requests | Ready |
| Notifications / support | Ready |
| Admin (users, verify, activate inspector) | Ready |
| Uploads | Local until `R2_*` filled |
| Payments | Mock until `PAYMENT_*` filled |

## Product rules (server-side)

- Rent platform fee **5%**
- Inspection **20% / 80%** (transport policy configurable)
- Roommate connection **₦3,000**
- Chat after inspection payment only
- Quote accept/decline only (no counter-offer)
- Landlord/agent access authorization required

## Tests

```bash
PYTHONPATH=. pytest -q
```
# Fanecto-Backend-
