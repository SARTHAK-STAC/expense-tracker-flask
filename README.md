# Personal Finance SaaS Platform (Configurable Brand)

A multi-tenant personal finance web platform built with **Flask**, **SQLAlchemy**, **SQLite / PostgreSQL**, and **Chart.js** — designed with an Apple-inspired minimalist interface that works seamlessly on both **phones** and **laptops**.

Brand identity is fully configurable via `APP_NAME` and `APP_TAGLINE` environment variables (`FinPulse` is used only as a fallback placeholder when unset).

---

## Product Overview

- **Target Audience**: Everyday individuals tracking cashflow, budgets, goals, bills, and net worth.
- **Initial Market**: India (`INR` default), built currency- and timezone-independently (`INR`, `USD`, `EUR`, `GBP`, `AED`, `SGD`, `AUD`, `CAD`, `JPY`).
- **Business Model**: Freemium (`Free` plan + server-enforced `Pro` entitlement architecture, with Razorpay & Stripe adapter interfaces ready for future billing).

---

## Architecture

- **`app.py`**: Application factory (`create_app`), environment configuration selection (`DevelopmentConfig`, `TestingConfig`, `ProductionConfig`), structured JSON logging, centralized error handlers (`400`, `403`, `404`, `429`, `500`), and `/health` + `/health/db` endpoints.
- **`config.py`**: Environment-driven configuration, `postgres://` → `postgresql://` URL normalization, connection pooling options for PostgreSQL, HTTPS cookie flags, and production secret validation.
- **`models.py`**: Multi-tenant SQLAlchemy models (`User`, `UserSession`, `AuthToken`, `Plan`, `Subscription`, `SubscriptionEvent`, `Transaction`, `Category`, `Budget`, `Goal`, `RecurringPayment`, `NetWorthAccount`, `NetWorthSnapshot`, `Portfolio`, `InvestmentAsset`, `InvestmentTransaction`, `MarketPriceCache`) with `Decimal`-safe `Numeric` precision, composite indexes, and cross-dialect schema migrations.
- **`routes.py` & `wealth_routes.py`**: Authentication & recovery, onboarding, dashboard, cashflow/ledger, recurring payments, budgets, goals, financial calendar, wealth portfolios & investment ledger, net worth, analytics, reports, account/privacy controls, and server-side `@require_entitlement(...)` gating.
- **`services/`**:
  - `wealth.py` & `market_data.py`: `Decimal`-safe Weighted Average Cost (WAC) cost-basis engine, realized/unrealized P&L, XIRR/CAGR analytics, AI context builder, and provider-independent market data caching with stale-price flagging.
  - `auth_service.py`: Expiring SHA-256 verification/reset tokens, tracked `UserSession` expiry & revocation, brute-force login lockout, and atomic single-user account deletion.
  - `mailer.py`: Configurable SMTP mailer with explicit `dev` / `memory` outbox backends (never pretends external email delivery when SMTP credentials are absent).
  - `subscriptions.py` & `payment_providers.py`: Free/Pro plan entitlements, subscription history, expiration handling, and Razorpay/Stripe adapter interfaces.
  - `analytics.py`, `smart.py`, `recurring.py`, `net_worth.py`, `calendar_view.py`, `currency.py`, `data_io.py`, `logging_config.py`.
- **`scripts/migrate_sqlite_to_postgres.py`**: Topological data migration utility from SQLite to PostgreSQL with `--dry-run` support and sequence reset.

---

## Technology Stack

- **Backend**: Python 3.12, Flask 3.1, Flask-SQLAlchemy 3.1, SQLAlchemy 2.x, Werkzeug 3.1
- **Database**: SQLite (local development) / PostgreSQL (production)
- **Frontend**: Jinja2, CSS3 (light & dark themes, responsive sidebar + mobile bottom bar), Vanilla JS, Chart.js 4, Font Awesome 6
- **Production WSGI**: Gunicorn

---

## Local SQLite Development Setup

```powershell
.\venv\Scripts\Activate.ps1
pip install -r expense-tracker-flask-main\requirements.txt
python expense-tracker-flask-main\app.py
```

- **Laptop**: `http://127.0.0.1:5000`
- **Phone (same Wi-Fi)**: `http://<your-laptop-local-ip>:5000`

---

## PostgreSQL Setup & SQLite-to-PostgreSQL Migration

### 1. Install production dependencies
```bash
pip install -r expense-tracker-flask-main/requirements-prod.txt
```

### 2. Configure environment
```bash
export APP_ENV=production
export SECRET_KEY="your-strong-random-secret"
export DATABASE_URL="postgresql://user:password@host:5432/finance_db"
```

### 3. Dry-run & Migrate existing SQLite data
```bash
# Preview source row counts
python expense-tracker-flask-main/scripts/migrate_sqlite_to_postgres.py \
  --sqlite expense-tracker-flask-main/instance/database.db \
  --postgres "$DATABASE_URL" \
  --dry-run

# Execute migration (preserves user IDs, ownership, and resets PG sequences)
python expense-tracker-flask-main/scripts/migrate_sqlite_to_postgres.py \
  --sqlite expense-tracker-flask-main/instance/database.db \
  --postgres "$DATABASE_URL"
```

---

## Environment Variables

Copy `expense-tracker-flask-main/.env.example` to `.env` (never commit real secrets):

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `APP_NAME` | No | `FinPulse` (placeholder) | Configurable product name |
| `APP_TAGLINE` | No | `Personal Finance Platform` | Configurable subtitle |
| `APP_ENV` | Prod | `development` | `development`, `testing`, or `production` |
| `SECRET_KEY` | **Yes (Prod)** | Dev key in `instance/.secret_key` | Session signing key |
| `DATABASE_URL` | Prod | `sqlite:///database.db` | SQLite or PostgreSQL URI |
| `SESSION_COOKIE_SECURE` | Prod | `1` in prod / `0` in dev | HTTPS-only cookie flag |
| `SESSION_LIFETIME_MINUTES` | No | `720` | Session expiration window |
| `LOGIN_MAX_ATTEMPTS` | No | `5` | Failed attempts before lockout |
| `LOGIN_LOCKOUT_MINUTES` | No | `15` | Temporary lockout duration |
| `MAIL_BACKEND` | No | `dev` | `dev`, `memory`, or `smtp` |
| `MAIL_SERVER` / `MAIL_PORT` | For SMTP | `""` / `587` | SMTP server configuration |
| `MAIL_USERNAME` / `MAIL_PASSWORD` | For SMTP | `""` | SMTP credentials |
| `OPENAI_API_KEY` | No | `""` | Optional AI advisor key (Pro feature) |
| `MARKET_DATA_PROVIDER` | No | `manual` | `manual` (offline default) or `yahoo` (optional HTTP adapter) |
| `MARKET_CACHE_TTL_MINUTES` | No | `60` | Minutes before a cached quote is marked `Stale` |

---

## Wealth Management & Calculation Methodology

- **Cost Basis (Weighted Average Cost)**: Acquisition brokerage fees and taxes are capitalized into the holding's cost basis (`units * price + fees + taxes`). Partial sales deduct proportionate average cost and subtract sale fees/taxes from proceeds to compute realized gains/losses.
- **Cash Pool Separation**: `DEPOSIT` and `WITHDRAW` entries track uninvested portfolio cash separately and are never counted as investment returns.
- **XIRR & Returns**: XIRR solves annualized internal rate of return over dated cashflows (`BUY` outflows, `SELL`/`DIVIDEND` inflows, and priced terminal value) using Newton-Raphson with bisection fallback.
- **Market Data & Stale Protection**: External quotes are cached in `market_price_cache` with timestamps and source attribution. Quotes older than `MARKET_CACHE_TTL_MINUTES` are explicitly flagged `Stale`, and unpriced holdings are excluded from market valuation rather than fabricating prices.
- **Net Worth Single Source of Truth**: Tracked investment portfolios automatically feed into Net Worth under `Investments` / `Cash` without duplicating manual `NetWorthAccount` entries.

---

## Security & Subscription Architecture

- **Security**: Salted Werkzeug password hashing, single-use expiring SHA-256 verification/reset tokens, brute-force account lockout (`429`), tracked session expiry & remote session revocation, strict `user_id` isolation on all queries, CSRF validation on all `POST` requests, `HttpOnly`/`SameSite=Lax` cookies, atomic CSV row validation, and redacted structured JSON logs.
- **Privacy & Data Control**: Downloadable account metadata (`/account/export-profile`), complete personal data archive (`/account/export-data`), retention policy settings, and password + `DELETE` confirmed single-user account deletion (`/account/delete`).
- **Subscriptions (Freemium)**:
  - **Free**: Expense/income tracking, basic budgets, savings goals, basic analytics, manual net worth, basic insights, calendar, CSV/JSON portability.
  - **Pro**: Server-side enforced via `@require_entitlement(...)` on `/insights/ai-summary` (`pro_ai_insights`), `/api/pro/forecasts` (`pro_forecasts`), `/reports/detailed` (`pro_detailed_reports`), and `/wealth/investment-analytics` (`pro_investment_analytics`). Expired subscriptions automatically revert to Free. Live payment collection is not activated in Phase 3A.

---

## Running Tests

```powershell
.\venv\Scripts\python.exe -m unittest discover -s "expense-tracker-flask-main\tests" -v
```

---

## Deployment Instructions

1. Provision a PostgreSQL database and set `APP_ENV=production`, `SECRET_KEY`, and `DATABASE_URL`.
2. Install production packages: `pip install -r expense-tracker-flask-main/requirements-prod.txt`.
3. Start with Gunicorn behind HTTPS reverse proxy:
   ```bash
   gunicorn --chdir expense-tracker-flask-main app:app --bind 0.0.0.0:8000 --workers 2
   ```
4. Configure platform health checks against `GET /health` and `GET /health/db`.
