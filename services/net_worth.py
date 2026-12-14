from collections import defaultdict
from datetime import date, datetime

from models import (
    ASSET_BUCKETS,
    LIABILITY_BUCKETS,
    NetWorthSnapshot,
    db,
)


def compute_net_worth_overview(accounts, snapshots):
    """Calculate Net Worth = Total Assets - Total Liabilities and historical trends."""
    total_assets = 0.0
    total_liabilities = 0.0
    asset_breakdown = defaultdict(float)
    liability_breakdown = defaultdict(float)

    assets_list = []
    liabilities_list = []

    for acc in accounts:
        bal = round(float(acc.balance or 0.0), 2)
        if acc.kind == "Asset":
            total_assets += bal
            asset_breakdown[acc.bucket] += bal
            assets_list.append(acc)
        else:
            total_liabilities += bal
            liability_breakdown[acc.bucket] += bal
            liabilities_list.append(acc)

    total_assets = round(total_assets, 2)
    total_liabilities = round(total_liabilities, 2)
    net_worth = round(total_assets - total_liabilities, 2)

    debt_ratio = (
        round((total_liabilities / total_assets) * 100, 1)
        if total_assets > 0
        else (100.0 if total_liabilities > 0 else 0.0)
    )

    sorted_snaps = sorted(snapshots, key=lambda s: s.month)
    monthly_change = None
    monthly_change_pct = None
    if len(sorted_snaps) >= 2:
        prev_nw = float(sorted_snaps[-2].net_worth or 0.0)
        cur_nw = float(sorted_snaps[-1].net_worth or 0.0)
        monthly_change = round(cur_nw - prev_nw, 2)
        if prev_nw != 0:
            monthly_change_pct = round(((cur_nw - prev_nw) / abs(prev_nw)) * 100, 1)

    asset_chart_labels = [b for b in ASSET_BUCKETS if asset_breakdown.get(b, 0.0) > 0]
    asset_chart_values = [round(asset_breakdown[b], 2) for b in asset_chart_labels]

    liability_chart_labels = [
        b for b in LIABILITY_BUCKETS if liability_breakdown.get(b, 0.0) > 0
    ]
    liability_chart_values = [
        round(liability_breakdown[b], 2) for b in liability_chart_labels
    ]

    trend_labels = []
    for s in sorted_snaps:
        try:
            trend_labels.append(datetime.strptime(s.month, "%Y-%m").strftime("%b %Y"))
        except ValueError:
            trend_labels.append(s.month)

    return {
        "total_assets": total_assets,
        "total_liabilities": total_liabilities,
        "net_worth": net_worth,
        "debt_ratio": debt_ratio,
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


def upsert_current_snapshot(user_id: int, accounts, month_str: str | None = None):
    """Persist or update the NetWorthSnapshot for the given YYYY-MM month."""
    target_month = month_str or date.today().strftime("%Y-%m")
    total_assets = round(
        sum(float(a.balance or 0.0) for a in accounts if a.kind == "Asset"), 2
    )
    total_liabilities = round(
        sum(float(a.balance or 0.0) for a in accounts if a.kind == "Liability"), 2
    )
    net_worth = round(total_assets - total_liabilities, 2)

    snap = NetWorthSnapshot.query.filter_by(
        user_id=user_id, month=target_month
    ).first()
    if snap:
        snap.total_assets = total_assets
        snap.total_liabilities = total_liabilities
        snap.net_worth = net_worth
        snap.recorded_at = date.today().strftime("%Y-%m-%d")
    else:
        snap = NetWorthSnapshot(
            user_id=user_id,
            month=target_month,
            total_assets=total_assets,
            total_liabilities=total_liabilities,
            net_worth=net_worth,
        )
        db.session.add(snap)

    db.session.commit()
    return snap
