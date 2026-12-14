# FinPulse — AI-Powered Personal Finance Platform

A production-grade personal finance web application built with **Flask**, **SQLAlchemy**, **SQLite**, and **Chart.js** — engineered to work seamlessly on both **phones** and **laptops**.

---

## Overview

FinPulse delivers a cohesive personal finance and wealth workspace featuring multi-user authentication, transaction management, recurring bills & subscriptions, net worth tracking, a monthly financial calendar, budgets, savings goals, financial intelligence scores & predictions, advanced reporting, and portable CSV/JSON data management.

---

## Features

### 1. Premium Fintech UI (Phone & Laptop)
- **Light & Dark Themes** persisted in browser storage with accessible contrast and tabular numbers.
- **Responsive Navigation**: Grouped desktop sidebar (`Overview`, `Cashflow`, `Planning`, `Intelligence`), mobile slide-out drawer, mobile bottom navigation bar, and stacked card views for transaction tables on small screens.

### 2. Dashboard & Transaction Management
- **KPIs**: Total Balance, Total Income, Total Expenses, Monthly Savings, Savings Rate (%), Month-over-Month spending comparison, Net Worth quick chip, and Upcoming Bill alerts.
- **Full Ledger CRUD**: Income/Expense classification, payment methods (`UPI`, `Debit Card`, `Credit Card`, `Bank Transfer`, `Cash`, `Wallet`, `Other`), custom color-coded categories, search, multi-filter (date range, category, type, payment method, min/max amount), and multi-column sorting.

### 3. Advanced Financial Intelligence
- **Scores (0–100)** derived from actual ledger, budget, and goal data: Monthly Financial Health Score, Spending Discipline Score, and Savings Performance Score.
- **Forecasts & Predictions** (clearly labeled separately from historical actuals): Month-end run-rate projection, weighted next-month expense prediction, and per-category spending forecasts.
- **Smart Detection**: Live auto-categorization (`/api/suggest-category`), unusual spending/surge alerts, recurring expense detection from history, habit analysis, and personalized monthly saving targets.
- **Optional AI Advisor**: Uses `OPENAI_API_KEY` securely via environment variables when configured.

### 4. Recurring Payments Manager (`/recurring`)
- Schedule **weekly**, **monthly**, **quarterly**, and **yearly** bills, subscriptions, and recurring income.
- Upcoming 30-day schedule, overdue/due-soon alerts, estimated annual recurring expenses & income, pause/resume controls, and 1-click tracking of detected recurring history.
- **Mark as Paid** advances `next_due_date` without creating duplicate transactions automatically (with an explicit duplicate-checked opt-in to log to the ledger).

### 5. Net Worth Dashboard (`/net-worth`)
- Track **Assets** (`Cash`, `Bank Balance`, `Savings`, `Investments`, `Other Assets`) and **Liabilities** (`Loans`, `Credit Card Liabilities`, `Other Debts`).
- Calculates `Net Worth = Total Assets - Total Liabilities`, debt-to-asset ratio, and monthly net worth snapshots & trend chart — kept cleanly separate from transaction ledger balances.

### 6. Financial Calendar (`/calendar`)
- Monthly grid + mobile-friendly daily agenda showing transactions, upcoming recurring bills, budget cycle deadlines, and savings goal target dates with Prev/Today/Next navigation.

### 7. Budgets, Goals & Advanced Reporting
- **Monthly Budgets** (`/budgets`): Category limits, progress bars, approaching (`>= 80%`) & exceeded (`> 100%`) alerts, Planned vs. Actual chart, and smart budget recommendations.
- **Financial Goals** (`/goals`): Multi-goal progress tracking, completion %, days remaining, and add/withdraw updates.
- **Analytics & Reports** (`/analytics`, `/reports`, `/report/monthly`): Custom date ranges, Daily/Weekly/Monthly/Yearly views, category comparisons vs. prior period, annual summaries, savings history, downloadable CSV reports, and printable PDF-ready monthly statements.

### 8. Data Management & Security
- **Atomic CSV Import**: Validates **all** rows before committing any records to the database.
- **Full JSON Backup & Restore** (v3): Exports and restores transactions, categories, budgets, goals, recurring schedules, and net worth accounts/snapshots strictly scoped to the authenticated user.
- **Security**: Salted password hashing (`Werkzeug`), CSRF verification on every `POST`, `HttpOnly` & `SameSite=Lax` session cookies, strict `user_id` ownership isolation, and safe SQLite schema/index migrations.

---

## Tech Stack

- **Backend**: Python 3.12, Flask 3.1, Flask-SQLAlchemy 3.1, SQLAlchemy 2.0, Werkzeug 3.1
- **Database**: SQLite (`instance/database.db`, configurable via `DATABASE_URL`)
- **Frontend**: Jinja2, CSS3 (custom properties, responsive grid, print media rules), Vanilla JS, Chart.js 4, Font Awesome 6
- **Production Server**: Gunicorn

---

## Installation & Running

### 1. Activate environment & install dependencies
On Windows (PowerShell):
```powershell
.\venv\Scripts\Activate.ps1
pip install -r expense-tracker-flask-main\requirements.txt
```

### 2. Run the application
```powershell
python expense-tracker-flask-main\app.py
```
- **Laptop**: `http://127.0.0.1:5000`
- **Phone (same Wi-Fi)**: `http://<your-laptop-local-ip>:5000`

### 3. Run the test suite
```powershell
python -m unittest discover -s expense-tracker-flask-main\tests -v
```

---

## Environment Variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `SECRET_KEY` | Recommended in prod | Auto-generated in `instance/.secret_key` | Flask session signing key |
| `DATABASE_URL` | No | `sqlite:///database.db` | SQLAlchemy database URI |
| `PORT` | No | `5000` | Server port |
| `FLASK_DEBUG` | No | `0` | Set to `1` for local debug mode |
| `OPENAI_API_KEY` | No | Unset | Optional OpenAI API key for AI Advisor briefs |
| `OPENAI_MODEL` | No | `gpt-4o-mini` | Model used when `OPENAI_API_KEY` is set |

---

## Project Structure

```text
expense-tracker-flask-main/
├── app.py                  # Application factory & entrypoint
├── models.py               # SQLAlchemy models, composite indexes & safe SQLite migrations
├── routes.py               # Auth, dashboard, ledger, recurring, net worth, calendar, reports & API
├── services/
│   ├── analytics.py        # Dashboard KPIs, budgets, goals, analytics & advanced reports
│   ├── smart.py            # Health/discipline/savings scores, forecasts, anomalies & optional OpenAI
│   ├── recurring.py        # Recurring schedules, annual totals & duplicate-safe mark-paid
│   ├── net_worth.py        # Assets/liabilities calculation & monthly snapshots
│   ├── calendar_view.py    # Monthly financial calendar & daily agenda builder
│   └── data_io.py          # Atomic CSV import/export & v3 JSON backup/restore
├── static/
│   ├── style.css           # Light/dark fintech design system & phone/laptop responsive CSS
│   └── script.js           # Theme switcher, mobile drawer, smart auto-categorize & charts
├── templates/              # Base shell, auth, dashboard, ledger, recurring, net worth, calendar, reports
├── tests/test_app.py       # Automated unit & integration tests
├── requirements.txt
└── .env.example
```

---

## Known Limitations

- Printable PDF statements rely on the browser's native **Print → Save as PDF** engine via `@media print` styling rather than a server-side binary PDF dependency (`weasyprint`/`reportlab`).
- Net worth valuations are manually maintained and intentionally decoupled from transaction cashflow balances.
