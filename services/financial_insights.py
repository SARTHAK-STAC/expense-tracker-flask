import calendar
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from services.analytics import parse_date_safe
from services.smart import detect_unusual_spending
from services.wealth import ZERO, q_money, q_pct, to_decimal


def _d(val) -> Decimal:
    return to_decimal(val, ZERO)


def generate_deterministic_insights(context: dict, transactions=None) -> list[dict]:
    """Generate rule-based, audit-backed financial insights strictly from stored data."""
    insights = []
    sym = context.get("currency_symbol", "₹")
    month = context.get("reporting_month", "")
    prev_month = context.get("previous_month", "")
    cf = context.get("cashflow", {})
    inc = _d(cf.get("income"))
    exp = _d(cf.get("expense"))
    prev_exp = _d(cf.get("previous_month", {}).get("expense"))
    prev_inc = _d(cf.get("previous_month", {}).get("income"))
    sr = _d(cf.get("savings_rate_pct"))
    prev_sr = _d(cf.get("previous_month", {}).get("savings_rate_pct"))
    dq = context.get("data_quality", {})

    if not dq.get("has_transactions") and not dq.get("has_investments"):
        insights.append(
            {
                "insight_type": "data_availability",
                "severity": "info",
                "title": "Add financial records to activate insights",
                "summary": "No transactions or investment holdings were found for your account yet.",
                "supporting_calculations": {"transaction_count": 0},
                "period": month,
                "source_refs": ["transactions", "investment_assets"],
                "limitations": "Insufficient stored data for trend or anomaly comparisons.",
            }
        )
        return insights

    # 1. Month-over-month spending shift
    if prev_exp > ZERO and exp > ZERO:
        delta = q_money(exp - prev_exp)
        pct = q_pct((delta / prev_exp) * Decimal("100"))
        if abs(pct) >= Decimal("10"):
            direction = "increased" if delta > ZERO else "decreased"
            insights.append(
                {
                    "insight_type": "spending_change",
                    "severity": "warning" if delta > ZERO else "info",
                    "title": f"Monthly expenses {direction} by {abs(pct)}%",
                    "summary": f"{month} spending ({sym}{exp:,.2f}) vs {prev_month} ({sym}{prev_exp:,.2f}), a difference of {sym}{abs(delta):,.2f}.",
                    "supporting_calculations": {
                        "current_expense": str(exp),
                        "previous_expense": str(prev_exp),
                        "delta": str(delta),
                        "change_pct": str(pct),
                    },
                    "period": f"{prev_month} vs {month}",
                    "source_refs": ["transaction"],
                    "limitations": "Compares recorded calendar-month Expense totals; mid-month reports reflect month-to-date progress.",
                }
            )

    # 2. Savings rate shift
    if inc > ZERO and prev_inc > ZERO:
        sr_delta = q_pct(sr - prev_sr)
        if abs(sr_delta) >= Decimal("3"):
            insights.append(
                {
                    "insight_type": "savings_rate_change",
                    "severity": "warning" if sr_delta < ZERO or sr < Decimal("10") else "info",
                    "title": f"Savings rate {'fell' if sr_delta < ZERO else 'improved'} by {abs(sr_delta)} pts",
                    "summary": f"{month} savings rate is {sr}% compared to {prev_sr}% in {prev_month}.",
                    "supporting_calculations": {
                        "current_savings_rate_pct": str(sr),
                        "previous_savings_rate_pct": str(prev_sr),
                        "delta_pct_points": str(sr_delta),
                    },
                    "period": f"{prev_month} vs {month}",
                    "source_refs": ["transaction"],
                    "limitations": "Computed as (Monthly Income - Monthly Expense) / Monthly Income.",
                }
            )
    elif exp > inc and exp > ZERO:
        insights.append(
            {
                "insight_type": "negative_cashflow",
                "severity": "alert",
                "title": "Expenses exceed recorded income this month",
                "summary": f"{month} expenses ({sym}{exp:,.2f}) exceed recorded income ({sym}{inc:,.2f}) by {sym}{q_money(exp - inc):,.2f}.",
                "supporting_calculations": {"income": str(inc), "expense": str(exp)},
                "period": month,
                "source_refs": ["transaction"],
                "limitations": "Verify whether salary/income deposits for the period have been logged.",
            }
        )

    # 3. Budget utilization limits
    for b in context.get("budgets", {}).get("items", []):
        pct_used = _d(b.get("pct"))
        if b.get("status") == "exceeded":
            insights.append(
                {
                    "insight_type": "budget_exceeded",
                    "severity": "alert",
                    "title": f"{b['category']} budget exceeded ({pct_used}%)",
                    "summary": f"Spent {sym}{_d(b['spent']):,.2f} against a {sym}{_d(b['limit']):,.2f} limit for {month}.",
                    "supporting_calculations": b,
                    "period": month,
                    "source_refs": ["budget", "transaction"],
                    "limitations": "Applies only to explicitly configured monthly category budgets.",
                }
            )
        elif b.get("status") == "warning":
            insights.append(
                {
                    "insight_type": "budget_approaching_limit",
                    "severity": "warning",
                    "title": f"{b['category']} budget at {pct_used}% utilization",
                    "summary": f"{sym}{_d(b['remaining']):,.2f} remaining out of {sym}{_d(b['limit']):,.2f}.",
                    "supporting_calculations": b,
                    "period": month,
                    "source_refs": ["budget", "transaction"],
                    "limitations": "Triggered at >= 80% monthly budget utilization.",
                }
            )

    # 4. Recurring commitments share
    rec = context.get("recurring", {})
    rec_mo = _d(rec.get("monthly_expense_commitment"))
    if rec_mo > ZERO and inc > ZERO:
        rec_share = q_pct((rec_mo / inc) * Decimal("100"))
        if rec_share >= Decimal("30"):
            insights.append(
                {
                    "insight_type": "recurring_burden",
                    "severity": "warning",
                    "title": f"Fixed recurring obligations absorb {rec_share}% of income",
                    "summary": f"Estimated recurring monthly outflow is {sym}{rec_mo:,.2f} across {rec.get('active_count', 0)} active schedule(s).",
                    "supporting_calculations": {
                        "monthly_recurring": str(rec_mo),
                        "income": str(inc),
                        "share_pct": str(rec_share),
                    },
                    "period": month,
                    "source_refs": ["recurring_payment"],
                    "limitations": "Weekly/quarterly/yearly schedules normalized to monthly equivalents.",
                }
            )

    # 5. Goal schedule checks
    for g_item in context.get("goals", {}).get("items", []):
        days_left = g_item.get("days_left")
        pct_done = _d(g_item.get("pct"))
        if g_item.get("status") == "overdue":
            insights.append(
                {
                    "insight_type": "goal_behind_schedule",
                    "severity": "alert",
                    "title": f"Goal '{g_item['title']}' past target date",
                    "summary": f"{pct_done}% funded ({sym}{_d(g_item['remaining']):,.2f} remaining) with target date {g_item['target_date']}.",
                    "supporting_calculations": g_item,
                    "period": g_item["target_date"],
                    "source_refs": ["goal"],
                    "limitations": "Assumes target date requires full 100% completion.",
                }
            )
        elif days_left is not None and 0 <= days_left <= 60 and pct_done < Decimal("75"):
            insights.append(
                {
                    "insight_type": "goal_behind_schedule",
                    "severity": "warning",
                    "title": f"Goal '{g_item['title']}' at {pct_done}% with {days_left} days left",
                    "summary": f"{sym}{_d(g_item['remaining']):,.2f} left to save before {g_item['target_date']}.",
                    "supporting_calculations": g_item,
                    "period": g_item["target_date"],
                    "source_refs": ["goal"],
                    "limitations": "Pace warning based on remaining calendar days vs funded percentage.",
                }
            )

    # 6. Investment concentration & stale market data
    wealth = context.get("wealth", {})
    top_conc = wealth.get("top_concentration")
    if top_conc and _d(top_conc.get("weight_pct")) >= Decimal("35"):
        insights.append(
            {
                "insight_type": "portfolio_concentration",
                "severity": "warning",
                "title": f"Portfolio concentration: {top_conc['symbol']} is {top_conc['weight_pct']}% of value",
                "summary": f"Single-holding weight exceeds 35% of priced portfolio market value.",
                "supporting_calculations": top_conc,
                "period": month,
                "source_refs": ["investment_asset", "investment_transaction"],
                "limitations": "Excludes unpriced holdings from denominator; factual exposure notice only, not buy/sell advice.",
            }
        )

    if dq.get("stale_quotes_count", 0) > 0:
        insights.append(
            {
                "insight_type": "stale_market_data",
                "severity": "warning",
                "title": f"{dq['stale_quotes_count']} holding(s) priced using stale cached quotes",
                "summary": "Portfolio valuation includes market prices past the cache freshness threshold.",
                "supporting_calculations": {"stale_quotes_count": dq["stale_quotes_count"]},
                "period": month,
                "source_refs": ["market_price_cache"],
                "limitations": "Refresh market quotes or enter verified manual prices for accurate current valuation.",
            }
        )

    # 7. Net Worth snapshot change
    nw = context.get("net_worth", {})
    if nw.get("monthly_change") is not None:
        nw_delta = _d(nw["monthly_change"])
        insights.append(
            {
                "insight_type": "net_worth_change",
                "severity": "warning" if nw_delta < ZERO else "info",
                "title": f"Net worth {'increased' if nw_delta >= ZERO else 'decreased'} by {sym}{abs(nw_delta):,.2f}",
                "summary": f"Latest recorded net worth snapshot is {sym}{_d(nw['net_worth']):,.2f} ({nw.get('monthly_change_pct')}% vs prior snapshot).",
                "supporting_calculations": {
                    "net_worth": nw["net_worth"],
                    "monthly_change": nw["monthly_change"],
                    "monthly_change_pct": nw.get("monthly_change_pct"),
                },
                "period": month,
                "source_refs": ["net_worth_snapshot", "portfolio"],
                "limitations": "Compares the last two stored monthly net worth snapshots.",
            }
        )

    # 8. Statistical unusual spending detection
    if transactions:
        unusual_list = detect_unusual_spending(transactions, currency_code=context.get("currency", "INR"))
        for alert in unusual_list[:3]:
            insights.append(
                {
                    "insight_type": alert.get("kind", "unusual_spending"),
                    "severity": "warning" if alert.get("severity") != "high" else "alert",
                    "title": alert["title"],
                    "summary": alert["detail"],
                    "supporting_calculations": {"amount": alert.get("amount"), "date": alert.get("date")},
                    "period": str(alert.get("date", month)),
                    "source_refs": ["transaction"],
                    "limitations": "Statistical outlier compared with your category mean + 1.5 sigma or 3x median.",
                }
            )

    return insights


def compute_financial_forecasts(
    context: dict,
    transactions=None,
    today: date | None = None,
) -> dict:
    """Compute explainable, deterministic estimates for cashflow, budgets, goals, and net worth."""
    ref = today or date.today()
    cur_month = context.get("reporting_month") or ref.strftime("%Y-%m")
    cf = context.get("cashflow", {})
    trend = cf.get("monthly_trend_6m", [])

    # Extract months with actual expense history (excluding current incomplete month if prior months exist)
    prior_with_spend = [
        row for row in trend[:-1] if _d(row["expense"]) > ZERO or _d(row["income"]) > ZERO
    ]
    all_with_spend = [
        row for row in trend if _d(row["expense"]) > ZERO or _d(row["income"]) > ZERO
    ]
    sample_rows = prior_with_spend if len(prior_with_spend) >= 2 else all_with_spend
    insufficient = len(sample_rows) < 2

    if sample_rows:
        recent = sample_rows[-3:]
        weights = [Decimal(str(i + 1)) for i in range(len(recent))]
        w_sum = sum(weights, ZERO)
        proj_exp = q_money(sum((_d(r["expense"]) * w for r, w in zip(recent, weights)), ZERO) / w_sum)
        proj_inc = q_money(sum((_d(r["income"]) * w for r, w in zip(recent, weights)), ZERO) / w_sum)
        exp_vals = [_d(r["expense"]) for r in recent]
        exp_low = q_money(min(exp_vals) * Decimal("0.92"))
        exp_high = q_money(max(exp_vals) * Decimal("1.08"))
    else:
        proj_exp = ZERO
        proj_inc = ZERO
        exp_low = ZERO
        exp_high = ZERO

    proj_sav = q_money(proj_inc - proj_exp)
    proj_sr = q_pct((proj_sav / proj_inc) * Decimal("100")) if proj_inc > ZERO else ZERO

    # Budget EOM pace projection
    ym_dt = parse_date_safe(f"{cur_month}-01") or ref
    days_in_month = calendar.monthrange(ym_dt.year, ym_dt.month)[1]
    elapsed_days = max(ref.day if ref.strftime("%Y-%m") == cur_month else days_in_month, 1)
    pace_factor = Decimal(str(days_in_month)) / Decimal(str(elapsed_days))

    budget_forecasts = []
    for b in context.get("budgets", {}).get("items", []):
        spent = _d(b["spent"])
        limit_amt = _d(b["limit"])
        proj_eom = q_money(spent * pace_factor)
        proj_pct = q_pct((proj_eom / limit_amt) * Decimal("100")) if limit_amt > ZERO else ZERO
        budget_forecasts.append(
            {
                "category": b["category"],
                "actual_mtd": str(spent),
                "limit": str(limit_amt),
                "projected_eom_spend": str(proj_eom),
                "projected_utilization_pct": str(proj_pct),
                "will_exceed": proj_eom > limit_amt,
            }
        )

    # Goal ETA estimates based on average positive monthly savings
    avg_monthly_sav = max(proj_sav, ZERO)
    goal_forecasts = []
    for g_item in context.get("goals", {}).get("items", []):
        rem = _d(g_item["remaining"])
        if rem <= ZERO:
            est_months = 0
            note = "Goal already fully funded."
        elif avg_monthly_sav > ZERO:
            est_months = int((rem / avg_monthly_sav).quantize(Decimal("1"))) + (
                1 if rem % avg_monthly_sav > ZERO else 0
            )
            note = f"Estimated ~{est_months} month(s) at baseline monthly net savings rate."
        else:
            est_months = None
            note = "Insufficient positive monthly net savings trend to estimate completion."

        goal_forecasts.append(
            {
                "title": g_item["title"],
                "remaining": str(rem),
                "estimated_months": est_months,
                "target_date": g_item["target_date"],
                "note": note,
            }
        )

    # 12-Month Net Worth Deterministic Scenarios (not guaranteed outcomes)
    current_nw = _d(context.get("net_worth", {}).get("net_worth"))
    annual_savings = q_money(avg_monthly_sav * Decimal("12"))
    nw_scenarios = [
        {
            "scenario": "Conservative Baseline (4% p.a. asset growth on net worth + baseline savings)",
            "projected_12m_net_worth": str(
                q_money(current_nw * Decimal("1.04") + annual_savings)
            ),
        },
        {
            "scenario": "Steady Savings (0% market appreciation, actual savings trend only)",
            "projected_12m_net_worth": str(q_money(current_nw + annual_savings)),
        },
        {
            "scenario": "Accelerated Savings (+15% monthly savings discipline, 4% base rate)",
            "projected_12m_net_worth": str(
                q_money(current_nw * Decimal("1.04") + annual_savings * Decimal("1.15"))
            ),
        },
    ]

    window_months = [r["month"] for r in sample_rows]
    return {
        "is_estimate": True,
        "label": "ESTIMATE — Deterministic statistical projection (not a guaranteed financial outcome)",
        "historical_window": (
            f"{window_months[0]} to {window_months[-1]} ({len(sample_rows)} month(s))"
            if window_months
            else "No historical months available"
        ),
        "insufficient_data": insufficient,
        "uncertainty_note": (
            "Fewer than 2 completed historical months available; treat estimates with high uncertainty."
            if insufficient
            else "Projection weights recent 3 months (3:2:1) with a +/-8% historical dispersion band; actual spending and market returns can vary significantly."
        ),
        "assumptions": [
            "Weighted recency average over available non-zero monthly ledgers (recent month weighted highest).",
            f"Budget pace scales month-to-date spend across day {elapsed_days}/{days_in_month}.",
            "Net worth scenarios apply constant illustrative rates (0% and 4% p.a.) and make no stock market price predictions.",
        ],
        "monthly_cashflow": {
            "projected_income": str(proj_inc),
            "projected_expense": str(proj_exp),
            "expense_range_low": str(exp_low),
            "expense_range_high": str(exp_high),
            "projected_savings": str(proj_sav),
            "projected_savings_rate_pct": str(proj_sr),
        },
        "budget_utilization": budget_forecasts,
        "goal_completion": goal_forecasts,
        "net_worth_scenarios_12m": nw_scenarios,
    }
