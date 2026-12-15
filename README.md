# UV EdTech Backend (`nexus-backend`)

Production FastAPI backend for **UV EdTech** (UV Labs) serving B.Pharm Semesters 1–4 curriculum delivery, Study Hub CMS & official PCI syllabus datasets, Firebase identity synchronization, Gmail SMTP OTP verification, billing webhooks, and study progress persistence.

## Architecture & Included Modules

- **Entry point:** `main.py` (`app` ASGI instance, lifespan-managed MongoDB pooling & Firebase Admin init)
- **Core (`app/core/`):** environment settings (`config.py`), Firebase/Gemini client init (`clients.py`), pooled async PyMongo lifecycle (`database.py`), index definitions (`indexes.py`), Firebase token verification, MongoDB-backed RBAC & security headers (`security.py`)
- **Routers (`app/routers/`):**
  - `health.py`: `GET /`, `GET /health/live`, `GET /health/ready`
  - `identity.py`: `POST /api/auth/sync`, `GET /api/me`, `PUT /api/me/onboarding`, `PUT /api/me/admission-year`, `POST /api/auth/link-legacy`, `POST /api/auth/verify-email`
  - `curriculum.py`: `GET /api/curriculum/my`, semester/subject/unit/topic endpoints, `GET/PUT /api/curriculum/progress`, admin override routes
  - `cms.py`: Admin CMS hierarchy, authoring, review workflow, JSON/CSV/official PCI syllabus ingestion, source uploads
  - `auth_otp.py`: `POST /api/send-otp`, `POST /api/verify-otp`
  - `billing.py`: Razorpay & legacy Polar billing webhooks/orders
- **Official PCI Datasets (`app/data/`):**
  - `pci_bpharm_2016_17_sem1_4.json` (`bpharm_2016_17`)
  - `pci_bpharm_2026_nep2020_sem1_4.json` (`bpharm_2026_nep2020`)
- **Legacy (`app/legacy/`):** Retained RPG module gated behind `LEGACY_RPG_ROUTES_ENABLED` (set `false` in production).

## Render Deployment Settings

- **Runtime:** Python `3.12`
- **Root Directory:** `.` (repository root)
- **Build Command:** `pip install --upgrade pip && pip install -r requirements.txt`
- **Start Command:** `uvicorn main:app --host 0.0.0.0 --port $PORT`
- **Health Check Path:** `/health/ready` (requires live MongoDB connection) or `/health/live`

## Environment Variables & Secret Files

Configure these in the Render Dashboard (never commit real values or credential files):

### Secret File
- Upload Firebase Admin JSON as a Render **Secret File** (for example `/etc/secrets/service-account.json`) and set:
  - `FIREBASE_CREDENTIALS_PATH=/etc/secrets/service-account.json`

### Required in Staging / Production
- `APP_ENV` (`staging` or `production`)
- `APP_NAME` (default: `"UV EdTech API"`)
- `CORS_ALLOWED_ORIGINS` (comma-separated allowed frontend URLs, e.g. `https://app.uvedtech.in`; never `*`)
- `MONGODB_URI` (or `DATABASE_CONNECTION_STRING`) — MongoDB Atlas SRV URI without hardcoded DB name
- `MONGODB_DB_NAME` (`uv_edtech_staging` or `uv_edtech`)
- `OTP_HMAC_SECRET` — 64-char hex secret (`python -c "import secrets; print(secrets.token_hex(32))"`); mandatory when `APP_ENV != development`
- `EMAIL_PROVIDER` (`gmail_smtp`)
- `SMTP_HOST` (`smtp.gmail.com`)
- `SMTP_PORT` (`587`)
- `SMTP_USERNAME`
- `SMTP_PASSWORD` (Gmail App Password)
- `SMTP_FROM_EMAIL`
- `LEGACY_RPG_ROUTES_ENABLED` (`false`)

### Feature & Optional Variables
- `GEMINI_API_KEY`
- `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`
- `FIREBASE_CHECK_REVOKED` (default: `true`)
- `CMS_UPLOAD_DIR` (default: `tmp/cms_sources`; point to a persistent disk mount path such as `/var/data/cms_sources` if PDF uploads must survive deploys)
- `CMS_ALLOW_SELF_APPROVAL` (default: `false`)
- `OTP_EXPIRE_MINUTES` (`10`), `OTP_RESEND_COOLDOWN_SECONDS` (`60`), `OTP_MAX_ATTEMPTS` (`5`), `SMTP_TIMEOUT_SECONDS` (`15.0`)
- `MONGODB_MIN_POOL_SIZE` (`5`), `MONGODB_MAX_POOL_SIZE` (`50`), `MONGODB_MAX_IDLE_TIME_MS` (`60000`), `MONGODB_SERVER_SELECTION_TIMEOUT_MS` (`5000`), `MONGODB_CONNECT_TIMEOUT_MS` (`10000`), `MONGODB_SOCKET_TIMEOUT_MS` (`20000`), `MONGODB_TLS_ENABLED` (`true`)
- Legacy billing (rollback/disabled unless needed): `POLAR_ACCESS_TOKEN`, `POLAR_WEBHOOK_SECRET`, `POLAR_SERVER`, `POLAR_SUCCESS_URL`, `POLAR_PRODUCT_PREMIUM_TIER`, `POLAR_PRODUCT_ENERGY_100`, `POLAR_PRODUCT_ENERGY_50`
- `ADMIN_BOOTSTRAP_UIDS` (leave empty in production; roles are governed strictly by MongoDB `users.role`)

## Local Verification

```bash
pip install -r requirements.txt
python -m pytest tests -q
uvicorn main:app --host 0.0.0.0 --port 8000
```
