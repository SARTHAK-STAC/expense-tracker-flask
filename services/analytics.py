from collections import defaultdict
from datetime import date, datetime, timedelta


WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def parse_date_safe(value: str):
    """Parse YYYY-MM-DD into a date object, returning None on invalid input."""
    if not value:
        return None
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _shift_month(year: int, month: int, delta: int):
    """Shift (year, month) by delta months."""
    total = year * 12 + (month - 1) + delta
    new_year = total // 12
    new_month = (total % 12) + 1
    return new_year, new_month


def compute_budget_status(transactions, budgets, month_str: str):
    """Compare actual category expenses against planned monthly budgets."""
    spent_by_cat = defaultdict(float)
    for txn in transactions:
        if txn.type == "Expense" and txn.date and txn.date.startswith(month_str):
            spent_by_cat[txn.category or "Other"] += float(txn.amount or 0.0)

    budget_map = {b.category: b for b in budgets if b.month == month_str}
    rows = []
    warnings = []
    exceeded = []

    total_planned = 0.0
    total_actual_budgeted = 0.0

    for cat, budget_obj in sorted(budget_map.items()):
        limit_amt = round(float(budget_obj.limit_amount or 0.0), 2)
        spent = round(spent_by_cat.get(cat, 0.0), 2)
        remaining = round(limit_amt - spent, 2)
        pct = round((spent / limit_amt) * 100, 1) if limit_amt > 0 else 0.0

        if spent > limit_amt:
            status = "exceeded"
            exceeded.append({"category": cat, "spent": spent, "limit": limit_amt, "pct": pct})
        elif pct >= 80.0:
            status = "warning"
            warnings.append({"category": cat, "spent": spent, "limit": limit_amt, "pct": pct})
        else:
            status = "ok"

        total_planned += limit_amt
        total_actual_budgeted += spent
        rows.append(
            {
                "id": budget_obj.id,
                "category": cat,
                "limit": limit_amt,
                "spent": spent,
                "remaining": remaining,
                "pct": pct,
                "bar_pct": min(pct, 100.0),
                "status": status,
            }
        )

    unbudgeted = [
        {"category": cat, "spent": round(amt, 2)}
        for cat, amt in sorted(spent_by_cat.items(), key=lambda x: x[1], reverse=True)
        if cat not in budget_map and amt > 0
    ]

    overall_pct = (
        round((total_actual_budgeted / total_planned) * 100, 1)
        if total_planned > 0
        else 0.0
    )

    return {
        "month": month_str,
        "rows": rows,
        "unbudgeted": unbudgeted,
        "warnings": warnings,
        "exceeded": exceeded,
        "total_planned": round(total_planned, 2),
        "total_actual": round(total_actual_budgeted, 2),
        "total_remaining": round(total_planned - total_actual_budgeted, 2),
        "overall_pct": overall_pct,
        "overall_bar_pct": min(overall_pct, 100.0),
    }


def compute_goals_progress(goals, today: date | None = None):
    """Compute completion percentage, remaining amount, and status for goals."""
    ref = today or date.today()
    items = []
    total_target = 0.0
    total_saved = 0.0

    for goal in goals:
        target = round(float(goal.target_amount or 0.0), 2)
        saved = round(float(goal.saved_amount or 0.0), 2)
        remaining = round(max(target - saved, 0.0), 2)
        pct = round((saved / target) * 100, 1) if target > 0 else 0.0

        target_dt = parse_date_safe(goal.target_date)
        days_left = (target_dt - ref).days if target_dt else None

        if saved >= target and target > 0:
            status = "completed"
        elif days_left is not None and days_left < 0:
            status = "overdue"
        else:
            status = "active"

        total_target += target
        total_saved += saved
        items.append(
            {
                "id": goal.id,
                "title": goal.title,
                "target_amount": target,
                "saved_amount": saved,
                "remaining": remaining,
                "target_date": goal.target_date,
                "days_left": days_left,
                "pct": pct,
                "bar_pct": min(pct, 100.0),
                "status": status,
            }
        )

    overall_pct = (
        round((total_saved / total_target) * 100, 1) if total_target > 0 else 0.0
    )
    return {
        "goals": items,
        "total_target": round(total_target, 2),
        "total_saved": round(total_saved, 2),
        "overall_pct": overall_pct,
    }


def compute_dashboard_metrics(transactions, budgets, goals, today: date | None = None):
    """Compute all KPIs, trend series, budget status, and goals for the dashboard."""
    ref = today or date.today()
    cur_month = ref.strftime("%Y-%m")
    prev_y, prev_m = _shift_month(ref.year, ref.month, -1)
    prev_month = f"{prev_y:04d}-{prev_m:02d}"

    total_income = 0.0
    total_expense = 0.0
    cur_income = 0.0
    cur_expense = 0.0
    prev_expense = 0.0

    expense_by_category = defaultdict(float)
    monthly_buckets = {}

    for delta in range(-5, 1):
        y, m = _shift_month(ref.year, ref.month, delta)
        key = f"{y:04d}-{m:02d}"
        label = date(y, m, 1).strftime("%b %y")
        monthly_buckets[key] = {"label": label, "income": 0.0, "expense": 0.0}

    for txn in transactions:
        amt = float(txn.amount or 0.0)
        ym = (txn.date or "")[:7]
        if txn.type == "Income":
            total_income += amt
            if ym == cur_month:
                cur_income += amt
            if ym in monthly_buckets:
                monthly_buckets[ym]["income"] += amt
        elif txn.type == "Expense":
            total_expense += amt
            expense_by_category[txn.category or "Other"] += amt
            if ym == cur_month:
                cur_expense += amt
            elif ym == prev_month:
                prev_expense += amt
            if ym in monthly_buckets:
                monthly_buckets[ym]["expense"] += amt

    balance = round(total_income - total_expense, 2)
    monthly_savings = round(cur_income - cur_expense, 2)
    savings_rate = (
        round((monthly_savings / cur_income) * 100, 1) if cur_income > 0 else 0.0
    )

    if prev_expense > 0:
        mom_change_pct = round(((cur_expense - prev_expense) / prev_expense) * 100, 1)
    elif cur_expense > 0:
        mom_change_pct = 100.0
    else:
        mom_change_pct = 0.0

    sorted_cats = sorted(
        expense_by_category.items(), key=lambda x: x[1], reverse=True
    )

    trend_labels = [v["label"] for v in monthly_buckets.values()]
    trend_income = [round(v["income"], 2) for v in monthly_buckets.values()]
    trend_expense = [round(v["expense"], 2) for v in monthly_buckets.values()]
    trend_savings = [
        round(v["income"] - v["expense"], 2) for v in monthly_buckets.values()
    ]

    budget_status = compute_budget_status(transactions, budgets, cur_month)
    goals_summary = compute_goals_progress(goals, today=ref)

    return {
        "total_balance": balance,
        "total_income": round(total_income, 2),
        "total_expense": round(total_expense, 2),
        "monthly_income": round(cur_income, 2),
        "monthly_expense": round(cur_expense, 2),
        "prev_monthly_expense": round(prev_expense, 2),
        "monthly_savings": monthly_savings,
        "savings_rate": savings_rate,
        "mom_change_pct": mom_change_pct,
        "current_month": cur_month,
        "category_labels": [c[0] for c in sorted_cats],
        "category_values": [round(c[1], 2) for c in sorted_cats],
        "trend_labels": trend_labels,
        "trend_income": trend_income,
        "trend_expense": trend_expense,
        "trend_savings": trend_savings,
        "budget_status": budget_status,
        "goals_summary": goals_summary,
        "recent_transactions": transactions[:6],
    }


def compute_analytics(
    transactions,
    start_date: str | None = None,
    end_date: str | None = None,
    granularity: str = "monthly",
):
    """Compute detailed analytics for a custom date range and granularity."""
    start_dt = parse_date_safe(start_date) if start_date else None
    end_dt = parse_date_safe(end_date) if end_date else None

    filtered = []
    parsed_dates = []
    for txn in transactions:
        dt = parse_date_safe(txn.date)
        if dt is None:
            continue
        if start_dt and dt < start_dt:
            continue
        if end_dt and dt > end_dt:
            continue
        filtered.append((txn, dt))
        parsed_dates.append(dt)

    period_income = 0.0
    period_expense = 0.0
    cat_totals = defaultdict(float)
    method_totals = defaultdict(float)
    weekday_totals = [0.0] * 7
    buckets = defaultdict(lambda: {"income": 0.0, "expense": 0.0})

    for txn, dt in filtered:
        amt = float(txn.amount or 0.0)
        if granularity == "daily":
            bucket_key = dt.strftime("%Y-%m-%d")
        elif granularity == "weekly":
            iso = dt.isocalendar()
            bucket_key = f"{iso.year}-W{iso.week:02d}"
        elif granularity == "yearly":
            bucket_key = f"{dt.year:04d}"
        else:
            bucket_key = dt.strftime("%Y-%m")

        if txn.type == "Income":
            period_income += amt
            buckets[bucket_key]["income"] += amt
        elif txn.type == "Expense":
            period_expense += amt
            buckets[bucket_key]["expense"] += amt
            cat_totals[txn.category or "Other"] += amt
            method_totals[getattr(txn, "payment_method", None) or "Other"] += amt
            weekday_totals[dt.weekday()] += amt

    if start_dt and end_dt and end_dt >= start_dt:
        span_days = (end_dt - start_dt).days + 1
    elif parsed_dates:
        span_days = (max(parsed_dates) - min(parsed_dates)).days + 1
    else:
        span_days = 1
    span_days = max(span_days, 1)

    period_savings = round(period_income - period_expense, 2)
    savings_rate = (
        round((period_savings / period_income) * 100, 1) if period_income > 0 else 0.0
    )
    avg_daily_spending = round(period_expense / span_days, 2)

    sorted_cats = sorted(cat_totals.items(), key=lambda x: x[1], reverse=True)
    category_breakdown = [
        {
            "category": name,
            "amount": round(amt, 2),
            "share_pct": round((amt / period_expense) * 100, 1)
            if period_expense > 0
            else 0.0,
        }
        for name, amt in sorted_cats
    ]
    highest_category = category_breakdown[0] if category_breakdown else None

    sorted_methods = sorted(method_totals.items(), key=lambda x: x[1], reverse=True)

    sorted_bucket_keys = sorted(buckets.keys())
    series_labels = []
    for key in sorted_bucket_keys:
        if granularity == "monthly" and len(key) == 7:
            try:
                series_labels.append(datetime.strptime(key, "%Y-%m").strftime("%b %Y"))
                continue
            except ValueError:
                pass
        series_labels.append(key)

    series_income = [round(buckets[k]["income"], 2) for k in sorted_bucket_keys]
    series_expense = [round(buckets[k]["expense"], 2) for k in sorted_bucket_keys]
    series_savings = [
        round(buckets[k]["income"] - buckets[k]["expense"], 2)
        for k in sorted_bucket_keys
    ]

    # Monthly comparison table (always monthly across the filtered span, latest 6 first)
    month_buckets = defaultdict(lambda: {"income": 0.0, "expense": 0.0})
    for txn, dt in filtered:
        ym = dt.strftime("%Y-%m")
        if txn.type == "Income":
            month_buckets[ym]["income"] += float(txn.amount or 0.0)
        elif txn.type == "Expense":
            month_buckets[ym]["expense"] += float(txn.amount or 0.0)

    monthly_rows = []
    prev_exp = None
    for ym in sorted(month_buckets.keys()):
        inc = round(month_buckets[ym]["income"], 2)
        exp = round(month_buckets[ym]["expense"], 2)
        sav = round(inc - exp, 2)
        delta_pct = (
            round(((exp - prev_exp) / prev_exp) * 100, 1)
            if prev_exp and prev_exp > 0
            else None
        )
        monthly_rows.append(
            {
                "month": ym,
                "label": datetime.strptime(ym, "%Y-%m").strftime("%b %Y"),
                "income": inc,
                "expense": exp,
                "savings": sav,
                "delta_pct": delta_pct,
            }
        )
        prev_exp = exp
    monthly_rows.reverse()

    return {
        "count": len(filtered),
        "span_days": span_days,
        "period_income": round(period_income, 2),
        "period_expense": round(period_expense, 2),
        "period_savings": period_savings,
        "savings_rate": savings_rate,
        "avg_daily_spending": avg_daily_spending,
        "highest_category": highest_category,
        "category_breakdown": category_breakdown,
        "category_labels": [c["category"] for c in category_breakdown],
        "category_values": [c["amount"] for c in category_breakdown],
        "method_labels": [m[0] for m in sorted_methods],
        "method_values": [round(m[1], 2) for m in sorted_methods],
        "weekday_labels": list(WEEKDAY_NAMES),
        "weekday_values": [round(v, 2) for v in weekday_totals],
        "series_labels": series_labels,
        "series_income": series_income,
        "series_expense": series_expense,
        "series_savings": series_savings,
        "monthly_comparison": monthly_rows[:12],
    }


def compute_advanced_report(
    transactions,
    start_date: str | None = None,
    end_date: str | None = None,
):
    """Compute annual summaries, category comparisons vs prior period, and savings history."""
    analytics = compute_analytics(
        transactions, start_date=start_date, end_date=end_date, granularity="monthly"
    )

    # Annual summaries across all user transactions
    annual_map = defaultdict(lambda: {"income": 0.0, "expense": 0.0})
    monthly_all = defaultdict(lambda: {"income": 0.0, "expense": 0.0})
    for txn in transactions:
        dt = parse_date_safe(txn.date)
        if not dt:
            continue
        amt = float(txn.amount or 0.0)
        ym = dt.strftime("%Y-%m")
        if txn.type == "Income":
            annual_map[dt.year]["income"] += amt
            monthly_all[ym]["income"] += amt
        elif txn.type == "Expense":
            annual_map[dt.year]["expense"] += amt
            monthly_all[ym]["expense"] += amt

    annual_summaries = []
    for yr in sorted(annual_map.keys(), reverse=True):
        inc = round(annual_map[yr]["income"], 2)
        exp = round(annual_map[yr]["expense"], 2)
        sav = round(inc - exp, 2)
        rate = round((sav / inc) * 100, 1) if inc > 0 else 0.0
        annual_summaries.append(
            {
                "year": yr,
                "income": inc,
                "expense": exp,
                "savings": sav,
                "savings_rate": rate,
            }
        )

    # Savings history (chronological cumulative)
    savings_history = []
    cumulative = 0.0
    for ym in sorted(monthly_all.keys()):
        inc = round(monthly_all[ym]["income"], 2)
        exp = round(monthly_all[ym]["expense"], 2)
        net = round(inc - exp, 2)
        cumulative = round(cumulative + net, 2)
        savings_history.append(
            {
                "month": ym,
                "label": datetime.strptime(ym, "%Y-%m").strftime("%b %Y"),
                "income": inc,
                "expense": exp,
                "savings": net,
                "cumulative_savings": cumulative,
            }
        )

    # Category comparison against immediately preceding period of equal length
    start_dt = parse_date_safe(start_date) if start_date else None
    end_dt = parse_date_safe(end_date) if end_date else None
    if start_dt and end_dt and end_dt >= start_dt:
        span = (end_dt - start_dt).days + 1
        prev_end = start_dt - timedelta(days=1)
        prev_start = prev_end - timedelta(days=span - 1)
    else:
        # Compare last 30 days vs prior 30 days when full history is shown
        ref = date.today()
        end_dt = ref
        start_dt = ref - timedelta(days=29)
        prev_end = start_dt - timedelta(days=1)
        prev_start = prev_end - timedelta(days=29)

    cur_cat = defaultdict(float)
    prev_cat = defaultdict(float)
    for txn in transactions:
        if txn.type != "Expense":
            continue
        dt = parse_date_safe(txn.date)
        if not dt:
            continue
        amt = float(txn.amount or 0.0)
        cat = txn.category or "Other"
        if start_dt <= dt <= end_dt:
            cur_cat[cat] += amt
        elif prev_start <= dt <= prev_end:
            prev_cat[cat] += amt

    all_cats = sorted(set(cur_cat.keys()) | set(prev_cat.keys()))
    category_comparison = []
    for cat in all_cats:
        cur_v = round(cur_cat.get(cat, 0.0), 2)
        prev_v = round(prev_cat.get(cat, 0.0), 2)
        delta = round(cur_v - prev_v, 2)
        delta_pct = round((delta / prev_v) * 100, 1) if prev_v > 0 else None
        category_comparison.append(
            {
                "category": cat,
                "current": cur_v,
                "previous": prev_v,
                "delta": delta,
                "delta_pct": delta_pct,
            }
        )
    category_comparison.sort(key=lambda r: r["current"], reverse=True)

    return {
        "analytics": analytics,
        "annual_summaries": annual_summaries,
        "savings_history": savings_history[-12:],
        "category_comparison": category_comparison,
        "comp_current_range": f"{start_dt.strftime('%Y-%m-%d')} to {end_dt.strftime('%Y-%m-%d')}",
        "comp_previous_range": f"{prev_start.strftime('%Y-%m-%d')} to {prev_end.strftime('%Y-%m-%d')}",
    }

