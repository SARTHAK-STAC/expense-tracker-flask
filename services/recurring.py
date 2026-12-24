import calendar
from datetime import date, timedelta

from models import Transaction, db
from services.analytics import parse_date_safe
from services.currency import get_currency_symbol


FREQUENCY_ANNUAL_FACTOR = {
    "weekly": 52.0,
    "monthly": 12.0,
    "quarterly": 4.0,
    "yearly": 1.0,
}


def advance_due_date(current_dt: date, frequency: str) -> date:
    """Return the next due date after one frequency interval."""
    if frequency == "weekly":
        return current_dt + timedelta(days=7)
    if frequency == "quarterly":
        months_to_add = 3
    elif frequency == "yearly":
        months_to_add = 12
    else:
        months_to_add = 1

    total_months = (current_dt.year * 12 + (current_dt.month - 1)) + months_to_add
    new_year = total_months // 12
    new_month = (total_months % 12) + 1
    max_day = calendar.monthrange(new_year, new_month)[1]
    return date(new_year, new_month, min(current_dt.day, max_day))


def annualized_amount(amount: float, frequency: str) -> float:
    """Compute annual cost or income from a recurring frequency."""
    factor = FREQUENCY_ANNUAL_FACTOR.get(frequency, 12.0)
    return round(float(amount or 0.0) * factor, 2)


def compute_recurring_overview(
    payments, today: date | None = None, currency_code: str = "INR"
):
    """Build upcoming schedule, notifications, subscriptions, and annual totals."""
    sym = get_currency_symbol(currency_code)
    ref = today or date.today()
    horizon_30 = ref + timedelta(days=30)

    items = []
    due_notifications = []
    upcoming_30 = []
    subscriptions = []
    annual_expense = 0.0
    annual_income = 0.0

    for p in payments:
        due_dt = parse_date_safe(p.next_due_date)
        days_until = (due_dt - ref).days if due_dt else None
        annual_val = annualized_amount(p.amount, p.frequency)

        if p.active:
            if p.type == "Income":
                annual_income += annual_val
            else:
                annual_expense += annual_val

        if p.active and days_until is not None:
            if days_until < 0:
                due_status = "overdue"
                due_notifications.append(
                    {
                        "severity": "danger",
                        "title": f"{p.title} is overdue by {abs(days_until)} day(s)",
                        "detail": f"Due {p.next_due_date} · {sym}{p.amount:,.2f} ({p.frequency})",
                    }
                )
            elif days_until <= 7:
                due_status = "due_soon"
                when = "today" if days_until == 0 else f"in {days_until} day(s)"
                due_notifications.append(
                    {
                        "severity": "warn",
                        "title": f"{p.title} due {when}",
                        "detail": f"{p.next_due_date} · {sym}{p.amount:,.2f} ({p.frequency})",
                    }
                )
            else:
                due_status = "scheduled"
        else:
            due_status = "paused"

        entry = {
            "id": p.id,
            "title": p.title,
            "amount": round(float(p.amount or 0.0), 2),
            "annual_amount": annual_val,
            "category": p.category,
            "type": p.type,
            "payment_method": p.payment_method,
            "frequency": p.frequency,
            "next_due_date": p.next_due_date,
            "last_paid_date": p.last_paid_date,
            "days_until": days_until,
            "due_status": due_status,
            "is_subscription": bool(p.is_subscription),
            "active": bool(p.active),
        }
        items.append(entry)

        if p.active and p.is_subscription and p.type == "Expense":
            subscriptions.append(entry)

        if p.active and due_dt and due_dt <= horizon_30:
            upcoming_30.append(entry)

    items.sort(key=lambda x: (not x["active"], x["next_due_date"]))
    upcoming_30.sort(key=lambda x: x["next_due_date"])

    return {
        "payments": items,
        "upcoming": upcoming_30,
        "notifications": due_notifications,
        "subscriptions": subscriptions,
        "annual_expense": round(annual_expense, 2),
        "monthly_equivalent_expense": round(annual_expense / 12.0, 2),
        "annual_income": round(annual_income, 2),
        "active_count": sum(1 for i in items if i["active"]),
    }


def mark_recurring_paid(
    payment,
    log_transaction: bool = False,
    paid_date: date | None = None,
):
    """Advance next_due_date and optionally record a non-duplicate transaction."""
    ref_paid = paid_date or date.today()
    paid_str = ref_paid.strftime("%Y-%m-%d")

    due_dt = parse_date_safe(payment.next_due_date) or ref_paid
    base_dt = max(due_dt, ref_paid) if due_dt <= ref_paid else due_dt
    next_dt = advance_due_date(base_dt, payment.frequency)

    payment.last_paid_date = paid_str
    payment.next_due_date = next_dt.strftime("%Y-%m-%d")

    logged_txn = False
    if log_transaction:
        duplicate = Transaction.query.filter_by(
            user_id=payment.user_id,
            description=payment.title,
            amount=round(float(payment.amount), 2),
            date=paid_str,
            type=payment.type,
        ).first()
        if duplicate is None:
            db.session.add(
                Transaction(
                    user_id=payment.user_id,
                    description=payment.title,
                    amount=round(float(payment.amount), 2),
                    category=payment.category,
                    type=payment.type,
                    date=paid_str,
                    payment_method=payment.payment_method or "Other",
                )
            )
            logged_txn = True

    db.session.commit()
    return payment.next_due_date, logged_txn
