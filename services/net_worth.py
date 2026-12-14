from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP

from models import (
    ASSET_BUCKETS,
    LIABILITY_BUCKETS,
    NetWorthSnapshot,
    Portfolio,
    db,
)
from services.wealth import ZERO, compute_wealth_dashboard, q_money, q_pct, to_decimal


def _compute_tracked_portfolios_summary(
    user_id: int | None, user_currency: str = "INR"
) -> dict:
    """Compute authoritative valuations from Investment Ledger (single source of truth)."""
    if not user_id:
        return {
            "portfolios": [],
            "tracked_investments": ZERO,
            "tracked_cash": ZERO,
        }

    portfolios = (
        Portfolio.query.filter_by(user_id=user_id).order_by(Portfolio.name.asc()).all()
    )
    if not portfolios:
        return {
            "portfolios": [],
            "tracked_investments": ZERO,
            "tracked_cash": ZERO,
        }

    rows = []
    total_inv = ZERO
    total_cash = ZERO
    for port in portfolios:
        dash = compute_wealth_dashboard(
            user_id, portfolio_id=port.id, user_currency=user_currency
        )
        inv_val = dash["total_portfolio_value"]
        cash_val = max(ZERO, dash["portfolio_cash_balance"])
        total_inv += inv_val
        total_cash += cash_val
        rows.append(
            {
                "id": port.id,
                "name": port.name,
                "currency": port.base_currency,
                "investments_value": float(inv_val),
                "cash_balance": float(cash_val),
                "total_value": float(q_money(inv_val + cash_val)),
                "unpriced_count": dash["unpriced_count"],
                "stale_count": dash["stale_count"],
            }
        )

    return {
        "portfolios": rows,
        "tracked_investments": q_money(total_inv),
        "tracked_cash": q_money(total_cash),
    }


def compute_net_worth_overview(
    accounts, snapshots, user_id: int | None = None, user_currency: str = "INR"
):
    """Calculate Net Worth = Total Assets - Total Liabilities using Decimal precision."""
    if user_id is None and accounts:
        user_id = accounts[0].user_id

    tracked = _compute_tracked_portfolios_summary(user_id, user_currency=user_currency)

    manual_assets = ZERO
    total_liabilities = ZERO
    asset_breakdown = defaultdict(Decimal)
    liability_breakdown = defaultdict(Decimal)

    assets_list = []
    liabilities_list = []

    for acc in accounts:
        bal = q_money(to_decimal(acc.balance))
        if acc.kind == "Asset":
            manual_assets += bal
            asset_breakdown[acc.bucket] += bal
            assets_list.append(acc)
        else:
            total_liabilities += bal
            liability_breakdown[acc.bucket] += bal
            liabilities_list.append(acc)

    manual_investments = asset_breakdown.get("Investments", ZERO)
    tracked_investments = tracked["tracked_investments"]
    tracked_cash = tracked["tracked_cash"]

    if tracked_investments > ZERO:
        asset_breakdown["Investments"] += tracked_investments
    if tracked_cash > ZERO:
        asset_breakdown["Cash"] += tracked_cash

    total_assets = q_money(manual_assets + tracked_investments + tracked_cash)
    total_liabilities = q_money(total_liabilities)
    net_worth = q_money(total_assets - total_liabilities)

    if total_assets > ZERO:
        debt_ratio = float(
            (total_liabilities / total_assets * Decimal("100")).quantize(
                Decimal("0.1"), rounding=ROUND_HALF_UP
            )
        )
        total_inv_all = manual_investments + tracked_investments
        total_cash_all = (
            asset_breakdown.get("Cash", ZERO)
            + asset_breakdown.get("Bank Balance", ZERO)
            + asset_breakdown.get("Savings", ZERO)
        )
        investment_allocation_pct = float(
            (total_inv_all / total_assets * Decimal("100")).quantize(
                Decimal("0.1"), rounding=ROUND_HALF_UP
            )
        )
        cash_allocation_pct = float(
            (total_cash_all / total_assets * Decimal("100")).quantize(
                Decimal("0.1"), rounding=ROUND_HALF_UP
            )
        )
    else:
        debt_ratio = 100.0 if total_liabilities > ZERO else 0.0
        investment_allocation_pct = 0.0
        cash_allocation_pct = 0.0

    sorted_snaps = sorted(snapshots, key=lambda s: s.month)
    monthly_change = None
    monthly_change_pct = None
    if len(sorted_snaps) >= 2:
        prev_nw = to_decimal(sorted_snaps[-2].net_worth)
        cur_nw = to_decimal(sorted_snaps[-1].net_worth)
        monthly_change = float(q_money(cur_nw - prev_nw))
        if prev_nw != ZERO:
            monthly_change_pct = float(
                ((cur_nw - prev_nw) / abs(prev_nw) * Decimal("100")).quantize(
                    Decimal("0.1"), rounding=ROUND_HALF_UP
                )
            )

    asset_chart_labels = [b for b in ASSET_BUCKETS if asset_breakdown.get(b, ZERO) > ZERO]
    asset_chart_values = [float(q_money(asset_breakdown[b])) for b in asset_chart_labels]

    liability_chart_labels = [
        b for b in LIABILITY_BUCKETS if liability_breakdown.get(b, ZERO) > ZERO
    ]
    liability_chart_values = [
        float(q_money(liability_breakdown[b])) for b in liability_chart_labels
    ]

    trend_labels = []
    for s in sorted_snaps:
        try:
            trend_labels.append(datetime.strptime(s.month, "%Y-%m").strftime("%b %Y"))
        except ValueError:
            trend_labels.append(s.month)

    reconciliation_issues = []
    if manual_investments > ZERO and tracked_investments > ZERO:
        reconciliation_issues.append(
            "Manual 'Investments' accounts and tracked Portfolios both have balances. Verify they represent distinct holdings."
        )
    for tp in tracked["portfolios"]:
        if tp["unpriced_count"] > 0:
            reconciliation_issues.append(
                f"Portfolio '{tp['name']}' has {tp['unpriced_count']} unpriced holding(s) excluded from Net Worth."
            )
        if tp["stale_count"] > 0:
            reconciliation_issues.append(
                f"Portfolio '{tp['name']}' has {tp['stale_count']} holding(s) using stale cached prices."
            )

    return {
        "total_assets": float(total_assets),
        "manual_assets": float(q_money(manual_assets)),
        "tracked_investments": float(tracked_investments),
        "tracked_cash": float(tracked_cash),
        "tracked_portfolios": tracked["portfolios"],
        "has_manual_and_tracked_investments": bool(
            manual_investments > ZERO and tracked_investments > ZERO
        ),
        "reconciliation_issues": reconciliation_issues,
        "total_liabilities": float(total_liabilities),
        "net_worth": float(net_worth),
        "debt_ratio": debt_ratio,
        "investment_allocation_pct": investment_allocation_pct,
        "cash_allocation_pct": cash_allocation_pct,
        "monthly_change": monthly_change,
        "monthly_change_pct": monthly_change_pct,
        "assets": assets_list,
        "liabilities": liabilities_list,
        "asset_chart_labels": asset_chart_labels,
        "asset_chart_values": asset_chart_values,
        "liability_chart_labels": liability_chart_labels,
        "liability_chart_values": liability_chart_values,
        "snapshots": list(reversed(sorted_snaps)),
        "trend_labels": trend_labels,
        "trend_assets": [round(float(s.total_assets), 2) for s in sorted_snaps],
        "trend_liabilities": [
            round(float(s.total_liabilities), 2) for s in sorted_snaps
        ],
        "trend_net_worth": [round(float(s.net_worth), 2) for s in sorted_snaps],
    }


def upsert_current_snapshot(
    user_id: int, accounts, month_str: str | None = None, user_currency: str = "INR"
):
    """Persist or update the NetWorthSnapshot including tracked portfolio valuations."""
    target_month = month_str or date.today().strftime("%Y-%m")
    tracked = _compute_tracked_portfolios_summary(user_id, user_currency=user_currency)

    manual_assets = sum(
        (to_decimal(a.balance) for a in accounts if a.kind == "Asset"), ZERO
    )
    total_assets = q_money(
        manual_assets + tracked["tracked_investments"] + tracked["tracked_cash"]
    )
    total_liabilities = q_money(
        sum((to_decimal(a.balance) for a in accounts if a.kind == "Liability"), ZERO)
    )
    net_worth = q_money(total_assets - total_liabilities)

    snap = NetWorthSnapshot.query.filter_by(
        user_id=user_id, month=target_month
    ).first()
    if snap:
        snap.total_assets = float(total_assets)
        snap.total_liabilities = float(total_liabilities)
        snap.net_worth = float(net_worth)
        snap.recorded_at = date.today().strftime("%Y-%m-%d")
    else:
        snap = NetWorthSnapshot(
            user_id=user_id,
            month=target_month,
            total_assets=float(total_assets),
            total_liabilities=float(total_liabilities),
            net_worth=float(net_worth),
        )
        db.session.add(snap)

    db.session.commit()
    return snap
