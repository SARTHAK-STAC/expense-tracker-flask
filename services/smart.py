import calendar
from collections import Counter, defaultdict
from datetime import date, datetime
import json
import math
import os
import re
import statistics
import urllib.error
import urllib.request

from services.analytics import compute_budget_status, parse_date_safe
from services.currency import get_currency_symbol


EXPENSE_KEYWORD_RULES = {
    "Food": (
        "swiggy",
        "zomato",
        "restaurant",
        "cafe",
        "coffee",
        "tea",
        "lunch",
        "dinner",
        "breakfast",
        "snack",
        "grocery",
        "groceries",
        "supermarket",
        "milk",
        "bakery",
        "pizza",
        "burger",
        "biryani",
        "blinkit",
        "zepto",
        "instamart",
        "bigbasket",
        "food",
    ),
    "Travel": (
        "uber",
        "ola",
        "rapido",
        "metro",
        "bus",
        "train",
        "irctc",
        "flight",
        "airline",
        "indigo",
        "petrol",
        "diesel",
        "fuel",
        "parking",
        "toll",
        "cab",
        "auto",
        "taxi",
        "hotel",
        "trip",
        "travel",
    ),
    "Shopping": (
        "amazon",
        "flipkart",
        "myntra",
        "ajio",
        "nykaa",
        "mall",
        "clothes",
        "shoes",
        "shirt",
        "jeans",
        "electronics",
        "phone",
        "laptop",
        "gadget",
        "ikea",
        "shopping",
        "order",
    ),
    "Study": (
        "book",
        "books",
        "course",
        "udemy",
        "coursera",
        "tuition",
        "college",
        "school",
        "exam",
        "fee",
        "fees",
        "stationery",
        "notebook",
        "pen",
        "study",
        "library",
        "certification",
    ),
    "Bills": (
        "electricity",
        "water",
        "gas",
        "internet",
        "wifi",
        "broadband",
        "recharge",
        "jio",
        "airtel",
        "vi",
        "rent",
        "maintenance",
        "emi",
        "loan",
        "insurance",
        "bill",
        "utility",
        "utilities",
    ),
    "Health": (
        "pharmacy",
        "medicine",
        "doctor",
        "hospital",
        "clinic",
        "apollo",
        "1mg",
        "pharmeasy",
        "gym",
        "fitness",
        "dental",
        "health",
        "medical",
        "checkup",
    ),
    "Entertainment": (
        "netflix",
        "spotify",
        "prime",
        "hotstar",
        "youtube",
        "movie",
        "cinema",
        "pvr",
        "inox",
        "game",
        "gaming",
        "steam",
        "concert",
        "ticket",
        "party",
    ),
    "Savings": (
        "sip",
        "mutual fund",
        "fd",
        "deposit",
        "ppf",
        "nps",
        "gold",
        "savings",
        "reserve",
    ),
}

INCOME_KEYWORD_RULES = {
    "Salary": ("salary", "payroll", "paycheck", "stipend", "wages", "bonus"),
    "Freelance": (
        "freelance",
        "client",
        "consulting",
        "contract",
        "project",
        "invoice",
        "gig",
    ),
    "Investment": ("dividend", "interest", "returns", "stock", "profit", "rental"),
    "Savings": ("refund", "cashback", "reimbursement", "transfer"),
}


def suggest_category(
    description: str,
    txn_type: str = "Expense",
    user_history=None,
    available_categories=None,
):
    """Predict the best category from user history first, then keyword rules."""
    clean = (description or "").strip().lower()
    if not clean:
        default_cat = "Salary" if txn_type == "Income" else "Other"
        return default_cat, 0.0, "Default"

    allowed = set(available_categories) if available_categories else None

    if user_history:
        exact_counts = Counter()
        token_scores = defaultdict(float)
        input_tokens = {tok for tok in clean.split() if len(tok) >= 3}

        for txn in user_history:
            if txn.type != txn_type:
                continue
            if allowed and txn.category not in allowed:
                continue
            hist_desc = (txn.description or "").strip().lower()
            if hist_desc == clean:
                exact_counts[txn.category] += 1
            elif input_tokens:
                hist_tokens = {tok for tok in hist_desc.split() if len(tok) >= 3}
                overlap = input_tokens & hist_tokens
                if overlap:
                    token_scores[txn.category] += len(overlap) / max(
                        len(input_tokens), 1
                    )

        if exact_counts:
            best_cat, count = exact_counts.most_common(1)[0]
            return best_cat, 0.96, f"Matched {count} past transaction(s)"
        if token_scores:
            best_cat, score = max(token_scores.items(), key=lambda x: x[1])
            if score >= 0.45:
                return (
                    best_cat,
                    min(0.88, round(0.55 + score * 0.3, 2)),
                    "Learned from your history",
                )

    rules = INCOME_KEYWORD_RULES if txn_type == "Income" else EXPENSE_KEYWORD_RULES
    best_cat = None
    best_hits = 0
    matched_kw = None

    for cat, keywords in rules.items():
        if allowed and cat not in allowed:
            continue
        hits = 0
        first_kw = None
        for kw in keywords:
            if kw in clean:
                hits += 1
                if first_kw is None:
                    first_kw = kw
        if hits > best_hits:
            best_hits = hits
            best_cat = cat
            matched_kw = first_kw

    if best_cat:
        conf = min(0.92, 0.7 + (best_hits - 1) * 0.1)
        return best_cat, conf, f"Matched keyword '{matched_kw}'"

    fallback = "Salary" if txn_type == "Income" else "Other"
    if allowed and fallback not in allowed:
        fallback = next(iter(allowed), fallback)
    return fallback, 0.3, "Default fallback"


def detect_unusual_spending(
    transactions, today: date | None = None, currency_code: str = "INR"
):
    """Detect statistical transaction outliers and category spending spikes."""
    sym = get_currency_symbol(currency_code)
    ref = today or date.today()
    cur_month = ref.strftime("%Y-%m")

    expenses = [
        t for t in transactions if t.type == "Expense" and t.amount and t.amount > 0
    ]
    if len(expenses) < 3:
        return []

    by_category = defaultdict(list)
    by_month_cat = defaultdict(lambda: defaultdict(float))

    for txn in expenses:
        cat = txn.category or "Other"
        by_category[cat].append(txn)
        if txn.date and len(txn.date) >= 7:
            by_month_cat[txn.date[:7]][cat] += float(txn.amount)

    alerts = []
    all_amounts = [float(t.amount) for t in expenses]
    global_median = statistics.median(all_amounts)

    for txn in expenses[:40]:
        cat = txn.category or "Other"
        cat_txns = by_category[cat]
        amt = float(txn.amount)

        if len(cat_txns) >= 4:
            amounts = [float(t.amount) for t in cat_txns]
            mean_val = statistics.mean(amounts)
            stdev_val = statistics.pstdev(amounts)
            threshold = max(mean_val + 1.5 * stdev_val, mean_val * 1.8)
            if amt > threshold and amt > 0:
                ratio = round(amt / mean_val, 1) if mean_val > 0 else 0
                alerts.append(
                    {
                        "severity": "high" if ratio >= 2.5 else "medium",
                        "kind": "transaction_spike",
                        "title": f"Unusual {cat} expense: {txn.description}",
                        "detail": (
                            f"{sym}{amt:,.2f} on {txn.date} is {ratio}x your "
                            f"{cat} average ({sym}{mean_val:,.2f})."
                        ),
                        "date": txn.date,
                        "amount": round(amt, 2),
                    }
                )
        elif amt > max(global_median * 3.0, 1.0):
            ratio = round(amt / global_median, 1) if global_median > 0 else 0
            alerts.append(
                {
                    "severity": "medium",
                    "kind": "transaction_spike",
                    "title": f"High single expense: {txn.description}",
                    "detail": (
                        f"{sym}{amt:,.2f} on {txn.date} is {ratio}x your "
                        f"typical expense median ({sym}{global_median:,.2f})."
                    ),
                    "date": txn.date,
                    "amount": round(amt, 2),
                }
            )

    past_months = sorted(m for m in by_month_cat.keys() if m < cur_month)
    if past_months:
        recent_past = past_months[-3:]
        for cat, cur_amt in by_month_cat.get(cur_month, {}).items():
            hist_vals = [by_month_cat[m].get(cat, 0.0) for m in recent_past]
            non_zero = [v for v in hist_vals if v > 0]
            if not non_zero:
                continue
            hist_avg = statistics.mean(non_zero)
            if cur_amt >= hist_avg * 1.35 and (cur_amt - hist_avg) >= 200:
                pct_up = round(((cur_amt - hist_avg) / hist_avg) * 100)
                alerts.append(
                    {
                        "severity": "high" if pct_up >= 60 else "medium",
                        "kind": "category_surge",
                        "title": f"{cat} spending up {pct_up}% this month",
                        "detail": (
                            f"Spent {sym}{cur_amt:,.2f} in {cur_month} vs "
                            f"{sym}{hist_avg:,.2f} monthly average."
                        ),
                        "date": cur_month,
                        "amount": round(cur_amt, 2),
                    }
                )

    alerts.sort(key=lambda a: (0 if a["severity"] == "high" else 1, -a["amount"]))
    return alerts[:6]


def detect_recurring_expenses(transactions, existing_titles=None):
    """Detect repeated expenses from historical transactions."""
    existing_norm = {
        re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
        for t in (existing_titles or [])
    }

    groups = defaultdict(list)
    for txn in transactions:
        if txn.type != "Expense" or not txn.description:
            continue
        dt = parse_date_safe(txn.date)
        if not dt:
            continue
        norm = re.sub(r"[^a-z0-9]+", " ", txn.description.lower()).strip()
        if not norm:
            continue
        groups[norm].append((txn, dt))

    detected = []
    for norm, items in groups.items():
        if norm in existing_norm or len(items) < 2:
            continue
        items.sort(key=lambda x: x[1])
        distinct_dates = sorted({dt for _, dt in items})
        if len(distinct_dates) < 2:
            continue

        amounts = [float(t.amount or 0.0) for t, _ in items]
        avg_amt = statistics.mean(amounts)
        if avg_amt <= 0:
            continue

        # Check amount consistency (within 35% of mean)
        max_dev = max(abs(a - avg_amt) / avg_amt for a in amounts)
        if max_dev > 0.35:
            continue

        gaps = [
            (distinct_dates[i] - distinct_dates[i - 1]).days
            for i in range(1, len(distinct_dates))
        ]
        avg_gap = statistics.mean(gaps)
        if avg_gap <= 10:
            freq = "weekly"
        elif avg_gap <= 45:
            freq = "monthly"
        elif avg_gap <= 120:
            freq = "quarterly"
        else:
            freq = "yearly"

        latest_txn, latest_dt = items[-1]
        detected.append(
            {
                "title": latest_txn.description,
                "category": latest_txn.category,
                "payment_method": getattr(latest_txn, "payment_method", "Other")
                or "Other",
                "avg_amount": round(avg_amt, 2),
                "occurrences": len(items),
                "frequency": freq,
                "last_seen": latest_dt.strftime("%Y-%m-%d"),
            }
        )

    detected.sort(key=lambda d: (-d["occurrences"], -d["avg_amount"]))
    return detected[:6]


def compute_financial_scores(
    transactions,
    budgets,
    goals,
    today: date | None = None,
    currency_code: str = "INR",
):
    """Compute Monthly Financial Health, Spending Discipline, and Savings Performance scores."""
    sym = get_currency_symbol(currency_code)
    ref = today or date.today()
    cur_month = ref.strftime("%Y-%m")

    if not transactions:
        return {
            "has_data": False,
            "health_score": 0,
            "discipline_score": 0,
            "savings_score": 0,
            "grade": "N/A",
            "factors": ["Add transactions to generate scores from your actual activity."],
        }

    month_income = 0.0
    month_expense = 0.0
    monthly_nets = defaultdict(lambda: {"inc": 0.0, "exp": 0.0})
    cur_expenses = []

    for txn in transactions:
        amt = float(txn.amount or 0.0)
        ym = (txn.date or "")[:7]
        if txn.type == "Income":
            monthly_nets[ym]["inc"] += amt
            if ym == cur_month:
                month_income += amt
        elif txn.type == "Expense":
            monthly_nets[ym]["exp"] += amt
            if ym == cur_month:
                month_expense += amt
                cur_expenses.append(txn)

    # 1. Savings Performance Score (0 - 100)
    if month_income > 0:
        savings_rate = ((month_income - month_expense) / month_income) * 100.0
        # 25% savings rate -> 100 points, 0% -> 35 points, negative -> scales down to 0
        if savings_rate >= 0:
            rate_score = min(100.0, 35.0 + (savings_rate / 25.0) * 65.0)
        else:
            rate_score = max(0.0, 35.0 + savings_rate * 1.2)
    elif month_expense > 0:
        savings_rate = -100.0
        rate_score = 10.0
    else:
        savings_rate = 0.0
        rate_score = 50.0

    recent_months = sorted(monthly_nets.keys())[-3:]
    positive_months = sum(
        1
        for m in recent_months
        if monthly_nets[m]["inc"] >= monthly_nets[m]["exp"]
        and monthly_nets[m]["inc"] > 0
    )
    consistency_bonus = (
        (positive_months / len(recent_months)) * 100.0 if recent_months else 50.0
    )
    savings_score = round(
        max(0.0, min(100.0, rate_score * 0.75 + consistency_bonus * 0.25))
    )

    # 2. Spending Discipline Score (0 - 100)
    budget_status = compute_budget_status(transactions, budgets, cur_month)
    unusual = detect_unusual_spending(
        transactions, today=ref, currency_code=currency_code
    )
    cur_month_anomalies = sum(
        1 for a in unusual if str(a.get("date", "")).startswith(cur_month)
    )

    if budget_status["rows"]:
        in_limit = sum(1 for r in budget_status["rows"] if r["pct"] <= 100.0)
        adherence_ratio = in_limit / len(budget_status["rows"])
        over_penalty = max(0.0, budget_status["overall_pct"] - 100.0) * 0.6
        discipline_base = adherence_ratio * 100.0 - over_penalty
    elif month_income > 0:
        spend_ratio = month_expense / month_income
        discipline_base = max(15.0, min(95.0, 110.0 - spend_ratio * 70.0))
    else:
        discipline_base = 65.0 if month_expense == 0 else 45.0

    discipline_score = round(
        max(0.0, min(100.0, discipline_base - cur_month_anomalies * 8.0))
    )

    # 3. Goal Momentum Factor (0 - 100)
    if goals:
        goal_pcts = [
            min(float(g.saved_amount or 0) / float(g.target_amount), 1.0) * 100.0
            for g in goals
            if g.target_amount and g.target_amount > 0
        ]
        goal_score = statistics.mean(goal_pcts) if goal_pcts else 50.0
    else:
        goal_score = savings_score  # Neutral fallback when no goals exist

    health_score = round(
        max(
            0.0,
            min(
                100.0,
                savings_score * 0.45 + discipline_score * 0.40 + goal_score * 0.15,
            ),
        )
    )

    if health_score >= 85:
        grade = "Excellent"
    elif health_score >= 70:
        grade = "Strong"
    elif health_score >= 50:
        grade = "Fair"
    else:
        grade = "Needs Attention"

    factors = [
        f"Savings rate this month: {round(savings_rate, 1)}% (Income {sym}{month_income:,.0f} vs Expense {sym}{month_expense:,.0f}).",
        (
            f"Budget adherence: {len(budget_status['rows']) - len(budget_status['exceeded'])}/{len(budget_status['rows'])} category budgets within limit."
            if budget_status["rows"]
            else "No monthly budgets configured yet (scoring based on income-to-expense ratio)."
        ),
        f"Current-month spending spikes flagged: {cur_month_anomalies}.",
    ]

    return {
        "has_data": True,
        "health_score": health_score,
        "discipline_score": discipline_score,
        "savings_score": savings_score,
        "grade": grade,
        "factors": factors,
    }


def compute_expense_predictions(transactions, today: date | None = None):
    """Forecast current month end-of-month run rate and next month category/total spend."""
    ref = today or date.today()
    cur_month = ref.strftime("%Y-%m")
    days_in_month = calendar.monthrange(ref.year, ref.month)[1]
    elapsed_days = max(ref.day, 1)

    by_month_total = defaultdict(float)
    by_month_cat = defaultdict(lambda: defaultdict(float))
    cur_month_spent = 0.0
    cur_month_cat = defaultdict(float)

    for txn in transactions:
        if txn.type != "Expense" or not txn.date or len(txn.date) < 7:
            continue
        amt = float(txn.amount or 0.0)
        ym = txn.date[:7]
        cat = txn.category or "Other"
        by_month_total[ym] += amt
        by_month_cat[ym][cat] += amt
        if ym == cur_month:
            cur_month_spent += amt
            cur_month_cat[cat] += amt

    # Current month run-rate projection
    daily_burn = cur_month_spent / elapsed_days if cur_month_spent > 0 else 0.0
    projected_eom_expense = round(daily_burn * days_in_month, 2)

    # Next-month weighted forecast from up to last 4 months
    hist_months = sorted(m for m in by_month_total.keys() if m <= cur_month)[-4:]
    if not hist_months:
        return {
            "has_predictions": False,
            "current_month": cur_month,
            "actual_month_to_date": 0.0,
            "projected_eom_expense": 0.0,
            "predicted_next_month_expense": 0.0,
            "trend_direction": "flat",
            "category_forecasts": [],
            "note": "Insufficient expense history for trend forecasting.",
        }

    weights = list(range(1, len(hist_months) + 1))
    total_w = sum(weights)
    weighted_total = (
        sum(by_month_total[m] * w for m, w in zip(hist_months, weights)) / total_w
    )

    # Simple linear slope adjustment if >= 2 months exist
    if len(hist_months) >= 2:
        first_val = by_month_total[hist_months[0]]
        last_val = by_month_total[hist_months[-1]]
        slope = (last_val - first_val) / max(len(hist_months) - 1, 1)
        predicted_next = max(0.0, weighted_total + slope * 0.35)
        if slope > first_val * 0.05:
            direction = "rising"
        elif slope < -first_val * 0.05:
            direction = "falling"
        else:
            direction = "stable"
    else:
        predicted_next = weighted_total
        direction = "stable"

    all_cats = set()
    for m in hist_months:
        all_cats.update(by_month_cat[m].keys())

    cat_forecasts = []
    for cat in sorted(all_cats):
        cat_vals = [by_month_cat[m].get(cat, 0.0) for m in hist_months]
        if sum(cat_vals) <= 0:
            continue
        w_avg = sum(v * w for v, w in zip(cat_vals, weights)) / total_w
        cat_forecasts.append(
            {
                "category": cat,
                "actual_this_month": round(cur_month_cat.get(cat, 0.0), 2),
                "predicted_next_month": round(w_avg, 2),
                "historical_avg": round(statistics.mean(cat_vals), 2),
            }
        )

    cat_forecasts.sort(key=lambda x: x["predicted_next_month"], reverse=True)

    return {
        "has_predictions": True,
        "current_month": cur_month,
        "actual_month_to_date": round(cur_month_spent, 2),
        "daily_burn_rate": round(daily_burn, 2),
        "projected_eom_expense": projected_eom_expense,
        "predicted_next_month_expense": round(predicted_next, 2),
        "trend_direction": direction,
        "category_forecasts": cat_forecasts[:6],
        "note": f"Forecast derived from {len(hist_months)} month(s) of actual expense data (weighted recency model).",
    }


def generate_budget_recommendations(
    transactions,
    existing_budgets,
    target_month: str,
    currency_code: str = "INR",
):
    """Recommend monthly category budgets from prior spending history."""
    sym = get_currency_symbol(currency_code)
    by_month_cat = defaultdict(lambda: defaultdict(float))
    for txn in transactions:
        if txn.type == "Expense" and txn.date and len(txn.date) >= 7:
            ym = txn.date[:7]
            if ym <= target_month:
                by_month_cat[ym][txn.category or "Other"] += float(txn.amount or 0.0)

    past_months = sorted(m for m in by_month_cat.keys() if m < target_month)[-3:]
    sample_months = (
        past_months or ([target_month] if target_month in by_month_cat else [])
    )
    if not sample_months:
        return []

    budget_map = {
        b.category: float(b.limit_amount)
        for b in existing_budgets
        if b.month == target_month
    }

    all_cats = set()
    for ym in sample_months:
        all_cats.update(by_month_cat[ym].keys())

    recommendations = []
    for cat in sorted(all_cats):
        vals = [
            by_month_cat[ym].get(cat, 0.0)
            for ym in sample_months
            if by_month_cat[ym].get(cat, 0.0) > 0
        ]
        if not vals:
            continue
        avg_spend = statistics.mean(vals)
        raw_target = avg_spend * 1.05
        step = 100.0 if raw_target >= 500 else 50.0
        suggested = round(math.ceil(raw_target / step) * step, 2)
        current_limit = budget_map.get(cat)

        if current_limit is None:
            reason = f"No budget set yet; {len(vals)}-month average is {sym}{avg_spend:,.2f}."
        elif current_limit < avg_spend * 0.9:
            reason = f"Current limit ({sym}{current_limit:,.2f}) is below your {sym}{avg_spend:,.2f} average."
        elif current_limit > avg_spend * 1.4:
            suggested = round(math.ceil((avg_spend * 1.1) / step) * step, 2)
            reason = f"You usually spend {sym}{avg_spend:,.2f}; tightening frees {sym}{current_limit - suggested:,.2f}."
        else:
            continue

        recommendations.append(
            {
                "category": cat,
                "avg_spend": round(avg_spend, 2),
                "current_limit": round(current_limit, 2)
                if current_limit is not None
                else None,
                "recommended_limit": suggested,
                "reason": reason,
            }
        )

    recommendations.sort(key=lambda r: r["avg_spend"], reverse=True)
    return recommendations[:6]


def generate_spending_insights(
    transactions,
    budgets,
    goals,
    existing_recurring_titles=None,
    today: date | None = None,
    currency_code: str = "INR",
):
    """Build monthly summary, scores, predictions, habit analysis, and suggestions."""
    sym = get_currency_symbol(currency_code)
    ref = today or date.today()
    cur_month = ref.strftime("%Y-%m")

    cur_income = 0.0
    cur_expense = 0.0
    cur_cat_spend = defaultdict(float)
    weekend_spend = 0.0
    weekend_days = set()
    weekday_spend = 0.0
    weekday_days = set()
    desc_counter = Counter()
    desc_totals = defaultdict(float)
    method_counts = Counter()
    small_txns_count = 0
    small_txns_total = 0.0

    for txn in transactions:
        amt = float(txn.amount or 0.0)
        dt = parse_date_safe(txn.date)
        ym = (txn.date or "")[:7]

        if ym == cur_month:
            if txn.type == "Income":
                cur_income += amt
            elif txn.type == "Expense":
                cur_expense += amt
                cur_cat_spend[txn.category or "Other"] += amt

        if txn.type == "Expense":
            clean_desc = (txn.description or "").strip()
            if clean_desc:
                desc_counter[clean_desc.lower()] += 1
                desc_totals[clean_desc.lower()] += amt
            method_counts[getattr(txn, "payment_method", "Other") or "Other"] += 1
            if 0 < amt <= 300:
                small_txns_count += 1
                small_txns_total += amt
            if dt:
                if dt.weekday() >= 5:
                    weekend_spend += amt
                    weekend_days.add(dt)
                else:
                    weekday_spend += amt
                    weekday_days.add(dt)

    cur_savings = round(cur_income - cur_expense, 2)
    cur_rate = round((cur_savings / cur_income) * 100, 1) if cur_income > 0 else 0.0

    top_cat = None
    if cur_cat_spend:
        cat_name, cat_amt = max(cur_cat_spend.items(), key=lambda x: x[1])
        top_cat = {
            "name": cat_name,
            "amount": round(cat_amt, 2),
            "share_pct": round((cat_amt / cur_expense) * 100, 1)
            if cur_expense > 0
            else 0.0,
        }

    patterns = []
    if weekend_days and weekday_days:
        avg_wknd = weekend_spend / len(weekend_days)
        avg_wkdy = weekday_spend / len(weekday_days)
        if avg_wknd > avg_wkdy * 1.15:
            patterns.append(
                f"Weekend spending averages {sym}{avg_wknd:,.2f}/day vs {sym}{avg_wkdy:,.2f}/day on weekdays."
            )
        elif avg_wkdy > avg_wknd * 1.15:
            patterns.append(
                f"Weekday spending averages {sym}{avg_wkdy:,.2f}/day vs {sym}{avg_wknd:,.2f}/day on weekends."
            )

    recurring_freq = [
        (desc, count, round(desc_totals[desc], 2))
        for desc, count in desc_counter.most_common(5)
        if count >= 2
    ]
    if recurring_freq:
        top_desc, cnt, total_amt = recurring_freq[0]
        patterns.append(
            f"Most frequent expense: '{top_desc.title()}' ({cnt} times, {sym}{total_amt:,.2f} total)."
        )

    if method_counts:
        top_method, m_count = method_counts.most_common(1)[0]
        patterns.append(
            f"Primary payment method: {top_method} ({m_count} expense transactions)."
        )

    if small_txns_count >= 3:
        patterns.append(
            f"Micro-purchases (<= {sym}300): {small_txns_count} transactions totaling {sym}{small_txns_total:,.2f}."
        )

    if top_cat:
        patterns.append(
            f"Top category this month is {top_cat['name']} at {sym}{top_cat['amount']:,.2f} ({top_cat['share_pct']}% of monthly spend)."
        )

    suggestions = []
    personalized_saving_target = round(max(cur_income * 0.20, 0.0), 2)
    if cur_income > 0 and cur_rate < 20:
        gap = round(personalized_saving_target - cur_savings, 2)
        if gap > 0:
            suggestions.append(
                f"Personalized monthly saving target: {sym}{personalized_saving_target:,.2f} (20% of income). "
                f"Saving {sym}{gap:,.2f} more meets this target."
            )
    elif cur_income > 0 and cur_rate >= 20:
        suggestions.append(
            f"You exceeded your 20% monthly saving target ({sym}{personalized_saving_target:,.2f}) "
            f"with {sym}{cur_savings:,.2f} saved ({cur_rate}%)."
        )

    if top_cat and top_cat["amount"] > 0:
        trim_15 = round(top_cat["amount"] * 0.15, 2)
        suggestions.append(
            f"Trimming {top_cat['name']} by 15% would save roughly {sym}{trim_15:,.2f} per month."
        )

    for goal in goals:
        rem = float(goal.target_amount or 0) - float(goal.saved_amount or 0)
        target_dt = parse_date_safe(goal.target_date)
        if rem > 0 and target_dt and target_dt > ref:
            months_left = max((target_dt - ref).days / 30.0, 1.0)
            per_month = round(rem / months_left, 2)
            suggestions.append(
                f"Goal '{goal.title}': set aside ~{sym}{per_month:,.2f}/month to hit {sym}{goal.target_amount:,.2f} by {goal.target_date}."
            )

    if not suggestions:
        suggestions.append(
            "Add at least a few income and expense transactions to unlock personalized saving targets."
        )

    unusual = detect_unusual_spending(
        transactions, today=ref, currency_code=currency_code
    )
    budget_recs = generate_budget_recommendations(
        transactions, budgets, cur_month, currency_code=currency_code
    )
    scores = compute_financial_scores(
        transactions, budgets, goals, today=ref, currency_code=currency_code
    )
    predictions = compute_expense_predictions(transactions, today=ref)
    recurring_candidates = detect_recurring_expenses(
        transactions, existing_titles=existing_recurring_titles
    )

    return {
        "month": cur_month,
        "monthly_income": round(cur_income, 2),
        "monthly_expense": round(cur_expense, 2),
        "monthly_savings": cur_savings,
        "savings_rate": cur_rate,
        "personalized_saving_target": personalized_saving_target,
        "top_category": top_cat,
        "patterns": patterns,
        "suggestions": suggestions[:5],
        "unusual": unusual,
        "budget_recommendations": budget_recs,
        "scores": scores,
        "predictions": predictions,
        "recurring_candidates": recurring_candidates,
        "ai_configured": bool(os.environ.get("OPENAI_API_KEY")),
    }


def fetch_ai_advisor_summary(insights: dict, currency_code: str = "INR"):
    """Optionally call OpenAI Chat Completions if OPENAI_API_KEY is configured."""
    sym = get_currency_symbol(currency_code)
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        return None, "OPENAI_API_KEY is not configured in the environment."

    model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
    context = {
        "month": insights.get("month"),
        "monthly_income": insights.get("monthly_income"),
        "monthly_expense": insights.get("monthly_expense"),
        "monthly_savings": insights.get("monthly_savings"),
        "savings_rate_pct": insights.get("savings_rate"),
        "health_score": insights.get("scores", {}).get("health_score"),
        "predicted_next_month_expense": insights.get("predictions", {}).get(
            "predicted_next_month_expense"
        ),
        "top_category": insights.get("top_category"),
        "patterns": insights.get("patterns"),
        "unusual_alerts": [
            {"title": u["title"], "detail": u["detail"]}
            for u in insights.get("unusual", [])
        ],
    }

    payload = json.dumps(
        {
            "model": model,
            "temperature": 0.4,
            "max_tokens": 280,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a concise, practical personal finance advisor. "
                        f"Use {currency_code} ({sym}) formatting and base advice strictly on the JSON metrics provided. "
                        "Distinguish actual figures from forecasts. Return 3 short bullet points."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Analyze these monthly finance metrics:\n{json.dumps(context)}",
                },
            ],
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        text = body["choices"][0]["message"]["content"].strip()
        return text, None
    except (urllib.error.URLError, KeyError, IndexError, TimeoutError, ValueError) as exc:
        return None, f"Could not reach OpenAI API: {exc}"
