import calendar
from collections import defaultdict
from datetime import date, datetime

from services.analytics import parse_date_safe
from services.currency import get_currency_symbol


def build_financial_calendar(
    month_str: str,
    transactions,
    recurring_payments,
    budgets,
    goals,
    today: date | None = None,
    currency_code: str = "INR",
):
    """Build a monthly calendar grid with transactions, bills, budgets, and goals."""
    sym = get_currency_symbol(currency_code)
    ref = today or date.today()
    try:
        year = int(month_str[:4])
        month = int(month_str[5:7])
        first_day = date(year, month, 1)
    except (ValueError, IndexError):
        year, month = ref.year, ref.month
        month_str = ref.strftime("%Y-%m")
        first_day = date(year, month, 1)

    days_in_month = calendar.monthrange(year, month)[1]
    prev_total = year * 12 + (month - 1) - 1
    next_total = year * 12 + (month - 1) + 1
    prev_month = f"{prev_total // 12:04d}-{(prev_total % 12) + 1:02d}"
    next_month = f"{next_total // 12:04d}-{(next_total % 12) + 1:02d}"

    events_by_day = defaultdict(list)
    day_totals = defaultdict(lambda: {"income": 0.0, "expense": 0.0})

    for txn in transactions:
        if txn.date and txn.date.startswith(month_str):
            amt = float(txn.amount or 0.0)
            if txn.type == "Income":
                day_totals[txn.date]["income"] += amt
            elif txn.type == "Expense":
                day_totals[txn.date]["expense"] += amt
            events_by_day[txn.date].append(
                {
                    "kind": "income" if txn.type == "Income" else "expense",
                    "title": txn.description,
                    "amount": round(amt, 2),
                    "meta": txn.category,
                }
            )

    for rec in recurring_payments:
        if rec.active and rec.next_due_date and rec.next_due_date.startswith(month_str):
            events_by_day[rec.next_due_date].append(
                {
                    "kind": "bill",
                    "title": f"Bill: {rec.title}" if rec.type == "Expense" else f"Recurring: {rec.title}",
                    "amount": round(float(rec.amount or 0.0), 2),
                    "meta": rec.frequency,
                }
            )

    month_budgets = [b for b in budgets if b.month == month_str]
    if month_budgets:
        last_day_str = f"{month_str}-{days_in_month:02d}"
        total_cap = round(sum(float(b.limit_amount or 0.0) for b in month_budgets), 2)
        events_by_day[last_day_str].append(
            {
                "kind": "budget",
                "title": f"Budget cycle close ({len(month_budgets)} limits)",
                "amount": total_cap,
                "meta": "Budget Deadline",
            }
        )

    for goal in goals:
        if goal.target_date and goal.target_date.startswith(month_str):
            events_by_day[goal.target_date].append(
                {
                    "kind": "goal",
                    "title": f"Goal Due: {goal.title}",
                    "amount": round(float(goal.target_amount or 0.0), 2),
                    "meta": f"Saved {sym}{float(goal.saved_amount or 0.0):,.0f}",
                }
            )

    cal = calendar.Calendar(firstweekday=0)  # Monday start
    weeks = []
    today_str = ref.strftime("%Y-%m-%d")

    for week in cal.monthdatescalendar(year, month):
        week_cells = []
        for day_dt in week:
            iso = day_dt.strftime("%Y-%m-%d")
            in_month = day_dt.month == month
            day_events = events_by_day.get(iso, []) if in_month else []
            week_cells.append(
                {
                    "date": iso,
                    "day": day_dt.day,
                    "in_month": in_month,
                    "is_today": iso == today_str,
                    "income": round(day_totals[iso]["income"], 2),
                    "expense": round(day_totals[iso]["expense"], 2),
                    "events": day_events,
                }
            )
        weeks.append(week_cells)

    agenda = [
        {
            "date": day_str,
            "weekday": parse_date_safe(day_str).strftime("%a, %d %b"),
            "income": round(day_totals[day_str]["income"], 2),
            "expense": round(day_totals[day_str]["expense"], 2),
            "events": evts,
        }
        for day_str, evts in sorted(events_by_day.items())
        if evts
    ]

    return {
        "month": month_str,
        "month_label": first_day.strftime("%B %Y"),
        "prev_month": prev_month,
        "next_month": next_month,
        "today_month": ref.strftime("%Y-%m"),
        "weeks": weeks,
        "agenda": agenda,
        "event_count": sum(len(a["events"]) for a in agenda),
    }
