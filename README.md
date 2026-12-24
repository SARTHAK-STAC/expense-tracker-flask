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
| `TRUST_PROXY` | Behind TLS Proxy | `0` | Enable Werkzeug `ProxyFix` when `1` |
| `SESSION_LIFETIME_MINUTES` | No | `720` | Session expiration window |
| `LOGIN_MAX_ATTEMPTS` | No | `5` | Failed attempts before lockout |
| `LOGIN_LOCKOUT_MINUTES` | No | `15` | Temporary lockout duration |
| `MAIL_BACKEND` | No | `dev` | `dev`, `memory`, or `smtp` |
| `MAIL_SERVER` / `MAIL_PORT` | For SMTP | `""` / `587` | SMTP server configuration |
| `MAIL_USERNAME` / `MAIL_PASSWORD` | For SMTP | `""` | SMTP credentials |
| `AI_PROVIDER` | No | `auto` | `auto`, `deterministic`, `openai`, or `ollama` |
| `OPENAI_API_KEY` / `OPENAI_MODEL` | No | `""` / `gpt-4o-mini` | Optional external OpenAI Chat adapter |
| `OLLAMA_BASE_URL` / `OLLAMA_MODEL` | No | `http://127.0.0.1:11434` / `llama3.1:8b` | Optional local Ollama adapter |
| `AI_FREE_DAILY_LIMIT` / `AI_PRO_DAILY_LIMIT` | No | `3` / `50` | Daily assistant request caps |
| `MARKET_DATA_PROVIDER` | No | `manual` | `manual` (offline default) or `yahoo` (optional HTTP adapter) |
| `MARKET_CACHE_TTL_MINUTES` | No | `60` | Minutes before a cached quote is marked `Stale` |

---

## Wealth Management & Calculation Methodology

- **10-Model Wealth Database (`models.py`)**:
  - `InvestmentPortfolio` (table `portfolio`), `FinancialInstrument`, `InvestmentAsset`, `InvestmentTransaction`, `InvestmentLot`, `AssetPrice`, `AssetValuation`, `InvestmentIncome`, `FixedDepositDetails`, `BondDetails`, and `CorporateAction`, all stored using precision-safe `Numeric(..., asdecimal=True)` columns compatible with SQLite and PostgreSQL.
  - **Canonical Instruments & SGB Rule**: Sovereign Gold Bonds (SGBs), mutual funds, stocks, and bonds deduplicate via canonical `FinancialInstrument` (keyed by ISIN, AMFI code, or symbol+exchange). SGBs appear in both **Bonds & SGBs** (`/wealth/bonds`, `/wealth?asset_class=Bonds`) and **Gold** (`/wealth?asset_class=Gold`) views while counting once in holdings and Net Worth.
- **Cost Basis (FIFO Default + Configurable WAC)**: Acquisition brokerage fees and taxes are capitalized into purchase lot unit cost. Default `FIFO` consumes oldest `InvestmentLot` units chronologically on partial sales and computes remaining basis across open lots; portfolios can optionally be configured to `WAC` (Weighted Average Cost). Corporate actions (`SPLIT`, `BONUS`, `MERGER`, `CONSOLIDATION`) scale open lot units proportionally from `ex_date`.
- **Audit-Safe Ledger Corrections**: Editing a recorded investment transaction never silently overwrites financial history; it marks the original entry `is_voided=True` and inserts a linked replacement referencing `parent_txn_id` with `correction_reason`.
- **Income, Fixed Deposits & Bonds (Tax Separated)**: `DIVIDEND`, `INTEREST`, and `COUPON` payouts create separate `InvestmentIncome` records separating `gross_amount`, `tds_amount`, and `net_amount`. Fixed Deposits support `monthly`, `quarterly`, `half_yearly`, `yearly`, and `simple` accrual, cumulative vs. non-cumulative terms, projected maturity values, and premature closure overrides.
- **XIRR, TWR & Period Views**: Supports `1m`, `3m`, `6m`, `1y`, `3y`, and `all` period filters; computes exact `Decimal`-converted Net Worth across multi-currency holdings; computes XIRR via Newton-Raphson + bisection and Time-Weighted Return (`TWR`) across `AssetValuation` snapshots adjusted for cashflows.
- **India-First Market Data Engine (`services/market_data.py`)**:
  - Mutual funds via AMFI NAV format (`AMFIMutualFundProvider`, `parse_amfi_nav_text`, `ingest_amfi_nav_text`).
  - Equities/ETFs via optional external adapter (`YahooFinanceProvider`) with rate-limit cooldowns, offline manual fallback, and timestamped caching in `asset_price` + `market_price_cache`.
  - Bonds via `RBIReferenceBondProvider` metadata + manual valuation fallback.
  - Quotes older than `MARKET_CACHE_TTL_MINUTES` are flagged `Stale`; unpriced holdings are excluded from market valuation rather than fabricating prices.
- **Net Worth Single Source of Truth**: Tracked investment portfolios feed directly into Net Worth under `Investments` / `Cash` with reconciliation warnings to avoid double-counting manual `NetWorthAccount` entries.

---

## Security & Subscription Architecture

- **Security**: Salted Werkzeug password hashing, single-use expiring SHA-256 verification/reset tokens, brute-force account lockout (`429`) with automatic expiry reset, tracked session expiry & remote session revocation, strict `user_id` isolation on all queries, CSRF validation on all `POST` requests, `HttpOnly`/`SameSite=Lax` cookies, HTTP security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, `Cache-Control: no-store`, and `Strict-Transport-Security` when TLS cookies are active), CSV formula-injection neutralization, upload extension/binary validation, SQLite `PRAGMA foreign_keys=ON`, and credential-redacted structured JSON logs.
- **Privacy & Data Control**: Downloadable account metadata (`/account/export-profile`), complete personal data & wealth archive (`/account/export-data` & `/backup/export`), full JSON backup/restore including wealth portfolios & investment transactions, retention policy settings, and password + `DELETE` confirmed single-user account deletion (`/account/delete`).
- **Subscriptions (Freemium & AI Cost Controls)**:
  - **Free**: Expense/income tracking, basic budgets, savings goals, basic analytics, manual net worth, rule-based insights, calendar, CSV/JSON portability, manual investment/FD/bond tracking, basic monthly financial report, and daily quota-capped deterministic AI assistant (`AI_FREE_DAILY_LIMIT`, `AI_FREE_MONTHLY_TOKEN_LIMIT`).
  - **Pro**: Server-side enforced via `@require_entitlement(...)` on `/insights/ai-summary` (`pro_ai_insights`), `/api/pro/forecasts` & `/intelligence/forecasts` (`pro_forecasts`), `/reports/detailed` & `/intelligence/monthly-report/detailed` (`pro_detailed_reports`), `/wealth/investment-analytics` (`pro_investment_analytics`), `/api/pro/wealth-metrics` (`pro_wealth_twr_xirr`), `/wealth/ai-context` (`pro_wealth_ai`), higher AI quotas, and optional OpenAI/Ollama executive narratives. Expired subscriptions automatically revert to Free. Live payment collection is not activated.

## Phase 4 AI Financial Intelligence Guardrails

- **Context Isolation & No PII**: `services/financial_context.py` builds strict `user_id`-scoped `Decimal` context payloads excluding usernames, emails, passwords, tokens, and secrets. Untrusted descriptions/notes are sanitized against prompt injection.
- **Deterministic Math & Forecasts Before AI**: Balance, savings rate, XIRR/TWR, and deterministic cashflow/budget/goal/net-worth forecasts (`services/financial_insights.py`) are always computed deterministically; LLMs never override calculations, execute DB mutations, fabricate quotes, or issue personalized buy/sell securities instructions (`validate_ai_output` in `services/ai_provider.py`).

---

## Running Tests

```powershell
.\venv\Scripts\python.exe -m unittest discover -s "expense-tracker-flask-main\tests" -v
```

---

## Deployment, Backups, Observability & Rollback

1. **Pre-Flight Environment & PostgreSQL Check**:
   - Provision PostgreSQL and set `APP_ENV=production`, a strong `SECRET_KEY` (`>= 16` chars), `SESSION_COOKIE_SECURE=1`, `TRUST_PROXY=1`, `REQUIRE_POSTGRES=1`, and `DATABASE_URL`.
   - Install production packages: `pip install -r expense-tracker-flask-main/requirements-prod.txt`.
   - Verify PostgreSQL connectivity & `NUMERIC` precision:
     ```powershell
     python expense-tracker-flask-main/scripts/check_postgres.py --url "$DATABASE_URL"
     ```
2. **Automated Backups & Verified Restoration**:
   - Create checksummed SQLite or PostgreSQL backups with retention pruning:
     ```powershell
     python expense-tracker-flask-main/scripts/backup_db.py --sqlite instance/database.db --out backups --keep 14
     python expense-tracker-flask-main/scripts/backup_db.py --postgres "$DATABASE_URL" --out backups --keep 14
     ```
   - Verify SHA-256 & integrity and restore into an isolated target database before modifying production:
     ```powershell
     python expense-tracker-flask-main/scripts/restore_db.py --backup backups/backup_YYYYMMDDTHHMMSSZ.db --target instance/restored_verify.db
     ```
3. **Production Startup & HTTPS Reverse Proxy**:
   - Start with WSGI entrypoint (`wsgi:app`) using `gunicorn` (`Procfile` / `Dockerfile`) behind Nginx TLS termination (`deploy/nginx.conf.example`):
     ```bash
     gunicorn --chdir expense-tracker-flask-main wsgi:app --bind 0.0.0.0:8000 --workers 2 --threads 4 --timeout 60
     ```
4. **Health & Observability**:
   - Liveness: `GET /health`
   - Database readiness & environment diagnostics: `GET /health/db`
   - Operational metrics (requires `Authorization: Bearer <HEALTH_METRICS_TOKEN>` in production): `GET /health/metrics`
   - Optional external error webhook via `ERROR_MONITOR_WEBHOOK_URL` (no PII, tokens, or financial amounts logged).
5. **Rollback**:
   - Redeploy the prior Git commit/container image, and if schema rollback is required, restore the pre-deploy database snapshot (`restore_db.py` for SQLite or `pg_restore` / `psql` for PostgreSQL).
   - **External Integration Disclosure**: Live PostgreSQL server, external SMTP server, live AMFI/equities API feeds, and live payment gateways require external credentials/network access and were not executed live in the offline sandbox.
