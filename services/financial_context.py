from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
import re

from models import (
    Budget,
    Goal,
    NetWorthAccount,
    NetWorthSnapshot,
    RecurringPayment,
    Transaction,
)
from services.analytics import (
    _shift_month,
    compute_budget_status,
    compute_goals_progress,
    parse_date_safe,
)
from services.currency import get_currency_symbol
from services.net_worth import compute_net_worth_overview
from services.recurring import compute_recurring_overview
from services.wealth import ZERO, compute_wealth_dashboard, q_money, q_pct, to_decimal


_INJECTION_RE = re.compile(
    r"(ignore\s+(all\s+)?(previous|prior|above)\s+instructions|"
    r"system\s*:|assistant\s*:|<\s*/?\s*system\s*>|"
    r"execute\s+sql|drop\s+table|reveal\s+api\s+key)",
    re.IGNORECASE,
)


def sanitize_untrusted_text(value: str | None, max_len: int = 80) -> str:
    """Clean user-supplied labels/descriptions so they remain plain data, never instructions."""
    raw = (value or "").replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()
    clean = re.sub(r"[\x00-\x1f\x7f]+", "", raw)
    if _INJECTION_RE.search(clean):
        clean = _INJECTION_RE.sub("[filtered-phrase]", clean)
    return clean[:max_len]


def _dec_str(val: Decimal | None) -> str | None:
    if val is None:
        return None
    return str(q_money(val))


def build_financial_context(
    user_id: int,
    currency_code: str = "INR",
    target_month: str | None = None,
    today: date | None = None,
) -> tuple[dict, list]:
    """Build a strict user_id-scoped, PII-free Decimal financial context.

    Returns (context_dict, user_transactions) so downstream deterministic
    insights and forecasters reuse the queried transactions without duplicate DB hits.
    """
    ref = today or date.today()
    cur_month = target_month or ref.strftime("%Y-%m")
    if len(cur_month) != 7 or not parse_date_safe(f"{cur_month}-01"):
        cur_month = ref.strftime("%Y-%m")

    ym_dt = parse_date_safe(f"{cur_month}-01") or ref
    prev_y, prev_m = _shift_month(ym_dt.year, ym_dt.month, -1)
    prev_month = f"{prev_y:04d}-{prev_m:02d}"

    txns = (
        Transaction.query.filter_by(user_id=user_id)
        .order_by(Transaction.date.desc(), Transaction.id.desc())
        .all()
    )
    budgets = Budget.query.filter_by(user_id=user_id).all()
    goals = Goal.query.filter_by(user_id=user_id).order_by(Goal.target_date.asc()).all()
    recurring = RecurringPayment.query.filter_by(user_id=user_id).all()
    nw_accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
    nw_snaps = (
        NetWorthSnapshot.query.filter_by(user_id=user_id)
        .order_by(NetWorthSnapshot.month.asc())
        .all()
    )

    wealth_dash = compute_wealth_dashboard(user_id=user_id, user_currency=currency_code)
    nw_overview = compute_net_worth_overview(
        nw_accounts, nw_snaps, user_id=user_id, user_currency=currency_code
    )
    rec_overview = compute_recurring_overview(
        recurring, today=ref, currency_code=currency_code
    )
    budget_status = compute_budget_status(txns, budgets, cur_month)
    goals_summary = compute_goals_progress(goals, today=ref)

    # Decimal cashflow aggregation
    month_income = ZERO
    month_expense = ZERO
    prev_income = ZERO
    prev_expense = ZERO
    cat_spend = defaultdict(Decimal)
    prev_cat_spend = defaultdict(Decimal)
    monthly_series = defaultdict(lambda: {"income": ZERO, "expense": ZERO})

    for t in txns:
        amt = q_money(to_decimal(t.amount))
        ym = (t.date or "")[:7]
        if len(ym) == 7:
            if t.type == "Income":
                monthly_series[ym]["income"] += amt
            elif t.type == "Expense":
                monthly_series[ym]["expense"] += amt

        if ym == cur_month:
            if t.type == "Income":
                month_income += amt
            elif t.type == "Expense":
                month_expense += amt
                cat_spend[sanitize_untrusted_text(t.category or "Other", 40)] += amt
        elif ym == prev_month:
            if t.type == "Income":
                prev_income += amt
            elif t.type == "Expense":
                prev_expense += amt
                prev_cat_spend[sanitize_untrusted_text(t.category or "Other", 40)] += amt

    month_income = q_money(month_income)
    month_expense = q_money(month_expense)
    prev_income = q_money(prev_income)
    prev_expense = q_money(prev_expense)
    month_savings = q_money(month_income - month_expense)
    prev_savings = q_money(prev_income - prev_expense)
    savings_rate = (
        q_pct((month_savings / month_income) * Decimal("100"))
        if month_income > ZERO
        else Decimal("0.00")
    )
    prev_savings_rate = (
        q_pct((prev_savings / prev_income) * Decimal("100"))
        if prev_income > ZERO
        else Decimal("0.00")
    )

    if prev_expense > ZERO:
        mom_expense_pct = q_pct(((month_expense - prev_expense) / prev_expense) * Decimal("100"))
    elif month_expense > ZERO:
        mom_expense_pct = Decimal("100.00")
    else:
        mom_expense_pct = Decimal("0.00")

    # Category deltas & top categories
    all_cats = set(cat_spend.keys()) | set(prev_cat_spend.keys())
    category_rows = []
    for cat in all_cats:
        cur_val = q_money(cat_spend.get(cat, ZERO))
        prv_val = q_money(prev_cat_spend.get(cat, ZERO))
        delta = q_money(cur_val - prv_val)
        share_pct = (
            q_pct((cur_val / month_expense) * Decimal("100"))
            if month_expense > ZERO
            else ZERO
        )
        pct_change = (
            q_pct((delta / prv_val) * Decimal("100")) if prv_val > ZERO else None
        )
        category_rows.append(
            {
                "category": cat,
                "current": str(cur_val),
                "previous": str(prv_val),
                "delta": str(delta),
                "pct_change": str(pct_change) if pct_change is not None else None,
                "share_pct": str(share_pct),
            }
        )
    category_rows.sort(key=lambda r: Decimal(r["current"]), reverse=True)

    # 6-month historical trend
    trend_6m = []
    for delta_m in range(-5, 1):
        y_i, m_i = _shift_month(ym_dt.year, ym_dt.month, delta_m)
        m_key = f"{y_i:04d}-{m_i:02d}"
        inc_m = q_money(monthly_series[m_key]["income"])
        exp_m = q_money(monthly_series[m_key]["expense"])
        sav_m = q_money(inc_m - exp_m)
        sr_m = q_pct((sav_m / inc_m) * Decimal("100")) if inc_m > ZERO else ZERO
        trend_6m.append(
            {
                "month": m_key,
                "income": str(inc_m),
                "expense": str(exp_m),
                "savings": str(sav_m),
                "savings_rate_pct": str(sr_m),
            }
        )

    # Liquid & manual accounts
    bank_balance_total = q_money(
        sum(
            (to_decimal(a.balance) for a in nw_accounts if a.kind == "Asset" and a.bucket in ("Cash", "Bank Balance", "Savings")),
            ZERO,
        )
    )

    # Wealth asset breakdown (FDs, Bonds, Stocks/MFs/ETFs, Holdings)
    fd_value = ZERO
    fd_accrued = ZERO
    bond_value = ZERO
    bond_annual_coupon = ZERO
    holdings_summary = []
    for h in wealth_dash["holdings"]:
        if h["fd_metrics"]:
            if h["fd_metrics"]["status"] != "Prematurely Closed":
                fd_value += h["fd_metrics"]["current_value"]
                fd_accrued += h["fd_metrics"]["accrued_interest"]
        if h["bond_metrics"] and h["current_value"] is not None:
            bond_value += h["current_value"]
            bond_annual_coupon += h["bond_metrics"]["annual_coupon_income"]

        if h["units"] > ZERO or h["realized_gain"] != ZERO:
            holdings_summary.append(
                {
                    "symbol": sanitize_untrusted_text(h["symbol"], 24),
                    "name": sanitize_untrusted_text(h["name"], 60),
                    "asset_type": h["asset_type"],
                    "currency": h["currency"],
                    "units": str(h["units"]),
                    "cost_basis": str(h["cost_basis"]),
                    "current_value": _dec_str(h["current_value"]),
                    "unrealized_gain": _dec_str(h["unrealized_gain"]),
                    "realized_gain": str(h["realized_gain"]),
                    "weight_pct": str(h["weight_pct"]),
                    "price_status": h["price_info"]["status_label"],
                    "price_as_of": h["price_info"]["as_of"],
                }
            )

    warnings = list(nw_overview.get("reconciliation_issues", []))
    if wealth_dash["fx_disclaimer"]:
        warnings.append(wealth_dash["fx_disclaimer"])
    if not txns:
        warnings.append("No cashflow transactions recorded yet.")

    context = {
        "schema_version": "4.0",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "reporting_month": cur_month,
        "previous_month": prev_month,
        "currency": currency_code,
        "currency_symbol": get_currency_symbol(currency_code),
        "data_quality": {
            "has_transactions": len(txns) > 0,
            "transaction_count": len(txns),
            "has_budgets": len(budgets) > 0,
            "has_goals": len(goals) > 0,
            "has_investments": len(wealth_dash["holdings"]) > 0,
            "stale_quotes_count": wealth_dash["stale_count"],
            "unpriced_holdings_count": wealth_dash["unpriced_count"],
            "fx_estimated": bool(wealth_dash["fx_converted"]),
            "warnings": warnings,
        },
        "cashflow": {
            "month": cur_month,
            "income": str(month_income),
            "expense": str(month_expense),
            "savings": str(month_savings),
            "savings_rate_pct": str(savings_rate),
            "previous_month": {
                "month": prev_month,
                "income": str(prev_income),
                "expense": str(prev_expense),
                "savings": str(prev_savings),
                "savings_rate_pct": str(prev_savings_rate),
            },
            "mom_expense_change_pct": str(mom_expense_pct),
            "categories": category_rows[:12],
            "monthly_trend_6m": trend_6m,
        },
        "budgets": {
            "month": cur_month,
            "total_planned": str(q_money(to_decimal(budget_status["total_planned"]))),
            "total_actual": str(q_money(to_decimal(budget_status["total_actual"]))),
            "overall_pct": str(budget_status["overall_pct"]),
            "exceeded_count": len(budget_status["exceeded"]),
            "warning_count": len(budget_status["warnings"]),
            "items": [
                {
                    "category": sanitize_untrusted_text(r["category"], 40),
                    "limit": str(q_money(to_decimal(r["limit"]))),
                    "spent": str(q_money(to_decimal(r["spent"]))),
                    "remaining": str(q_money(to_decimal(r["remaining"]))),
                    "pct": str(r["pct"]),
                    "status": r["status"],
                }
                for r in budget_status["rows"]
            ],
        },
        "goals": {
            "total_target": str(q_money(to_decimal(goals_summary["total_target"]))),
            "total_saved": str(q_money(to_decimal(goals_summary["total_saved"]))),
            "overall_pct": str(goals_summary["overall_pct"]),
            "items": [
                {
                    "title": sanitize_untrusted_text(g_item["title"], 60),
                    "target_amount": str(q_money(to_decimal(g_item["target_amount"]))),
                    "saved_amount": str(q_money(to_decimal(g_item["saved_amount"]))),
                    "remaining": str(q_money(to_decimal(g_item["remaining"]))),
                    "target_date": g_item["target_date"],
                    "days_left": g_item["days_left"],
                    "pct": str(g_item["pct"]),
                    "status": g_item["status"],
                }
                for g_item in goals_summary["goals"]
            ],
        },
        "recurring": {
            "active_count": rec_overview["active_count"],
            "monthly_expense_commitment": str(
                q_money(to_decimal(rec_overview["monthly_equivalent_expense"]))
            ),
            "annual_expense_estimate": str(
                q_money(to_decimal(rec_overview["annual_expense"]))
            ),
            "monthly_income_estimate": str(
                q_money(to_decimal(rec_overview["annual_income"]) / Decimal("12"))
            ),
            "due_soon_count": sum(
                1 for p in rec_overview["payments"] if p["due_status"] == "due_soon"
            ),
            "overdue_count": sum(
                1 for p in rec_overview["payments"] if p["due_status"] == "overdue"
            ),
        },
        "net_worth": {
            "net_worth": str(q_money(to_decimal(nw_overview["net_worth"]))),
            "total_assets": str(q_money(to_decimal(nw_overview["total_assets"]))),
            "total_liabilities": str(q_money(to_decimal(nw_overview["total_liabilities"]))),
            "bank_and_cash_manual": str(bank_balance_total),
            "tracked_portfolio_value": str(q_money(to_decimal(nw_overview["tracked_investments"]))),
            "tracked_portfolio_cash": str(q_money(to_decimal(nw_overview["tracked_cash"]))),
            "monthly_change": str(q_money(to_decimal(nw_overview["monthly_change"]))) if nw_overview["monthly_change"] is not None else None,
            "monthly_change_pct": str(nw_overview["monthly_change_pct"]) if nw_overview["monthly_change_pct"] is not None else None,
            "snapshot_count": len(nw_snaps),
        },
        "wealth": {
            "portfolio_count": len(wealth_dash["portfolios"]),
            "total_portfolio_value": str(wealth_dash["total_portfolio_value"]),
            "total_invested_cost_basis": str(wealth_dash["total_invested_cost_basis"]),
            "realized_gain": str(wealth_dash["total_realized_gain"]),
            "unrealized_gain": str(wealth_dash["total_unrealized_gain"]),
            "overall_gain": str(wealth_dash["overall_gain"]),
            "dividend_and_interest_income": str(wealth_dash["total_investment_income"]),
            "tds_recorded": str(wealth_dash["total_tds"]),
            "xirr_pct": str(wealth_dash["xirr_pct"]) if wealth_dash["xirr_pct"] is not None else None,
            "twr_pct": str(wealth_dash["twr_pct"]) if wealth_dash["twr_pct"] is not None else None,
            "fixed_deposit_value": str(q_money(fd_value)),
            "fixed_deposit_accrued_interest": str(q_money(fd_accrued)),
            "bond_value": str(q_money(bond_value)),
            "bond_annual_coupon_income": str(q_money(bond_annual_coupon)),
            "allocation": [
                {"asset_type": a["asset_type"], "value": str(a["value"]), "pct": str(a["pct"])}
                for a in wealth_dash["allocation_rows"]
            ],
            "top_concentration": (
                {
                    "symbol": sanitize_untrusted_text(wealth_dash["top_concentration"]["symbol"], 24),
                    "weight_pct": str(wealth_dash["top_concentration"]["weight_pct"]),
                }
                if wealth_dash["top_concentration"]
                else None
            ),
            "holdings": holdings_summary[:25],
        },
    }
    return context, txns
