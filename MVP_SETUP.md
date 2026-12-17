# Fanecto Backend — MVP setup

This backend is ready for local MVP testing with the existing frontend.
Third-party services work in **mock / local** mode until you paste real values into `.env`.

## 1. Install

```bash
cd fanecto-backend
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`:

1. Set `SESSION_SECRET` to a long random string.
2. Keep `DATABASE_URL` as SQLite for local MVP, **or** paste your Neon URL.
3. Leave Google / R2 / Payment / Email blank until you have keys.

## 2. Run

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

- API docs: http://localhost:8000/docs  
- Health: http://localhost:8000/health  

## 3. Create first admin (optional)

```bash
PYTHONPATH=. python scripts/create_admin.py \
  --email admin@fanecto.ng \
  --password 'YourStrongPassword' \
  --name 'Fanecto Admin'
```

## 4. Frontend wiring

Point the frontend at:

```
VITE_API_BASE_URL=http://localhost:8000/api/v1
```

Use header:

```
Authorization: Bearer <access_token>
```

Suggested order to replace Zustand mocks:

1. Auth (`/auth/register`, `/auth/login`, `/auth/me`)
2. Properties
3. Inspections (request → quote → accept/pay → access → report)
4. Messages
5. Roommates
6. Payments / rent requests
7. Notifications, support, admin

## 5. When you get real credentials

| Service | Env vars to fill | Behavior until filled |
|---------|------------------|------------------------|
| Neon Postgres | `DATABASE_URL` | SQLite file |
| Google OAuth | `GOOGLE_CLIENT_*` | Email/password only |
| Cloudflare R2 | `R2_*` | Local filesystem storage until the key, secret, buckets, and account id or endpoint are set. Public objects also need `R2_PUBLIC_BASE_URL`. Bucket CORS is in the README. |
| Paystack / Flutterwave | `PAYMENT_*` | Mock capture (dev only) |
| Email | `EMAIL_*` | Console log |

After filling keys, restart the server. No code rewrite required for the factory pattern.

## 6. Production checklist (before real users)

- [ ] `ENVIRONMENT=production`
- [ ] Strong `SESSION_SECRET`
- [ ] Neon `DATABASE_URL` + Alembic migrations
- [ ] Real payment provider + webhook verification
- [ ] R2 for private identity docs
- [ ] CORS limited to real frontend origin
- [ ] HTTPS only
- [ ] No mock payment path enabled in production

## Locked product rules (server-enforced)

- Rent fee: **5%**
- Inspection split: **20% Fanecto / 80% inspector**
- Roommate connection: **₦3,000** (payment ≠ acceptance)
- Rental chat is available on a published listing without an inspection. Inspection chat unlocks **only after payment**
- Quote: student can only **accept** or **decline**
- Property access needs landlord/authorized agent approval
