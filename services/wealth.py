from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math

from models import INVESTMENT_ASSET_TYPES, InvestmentAsset, InvestmentTransaction, Portfolio
from services.analytics import parse_date_safe
from services.currency import get_currency_symbol
from services.market_data import MarketDataService


ZERO = Decimal("0")
MONEY_Q = Decimal("0.01")
UNIT_Q = Decimal("0.000001")
PCT_Q = Decimal("0.01")

COST_BASIS_METHODOLOGY = (
    "Weighted Average Cost (WAC): acquisition brokerage fees and taxes are added "
    "to cost basis; sale fees and taxes are deducted from sale proceeds. "
    "Cash deposits and withdrawals are tracked separately and excluded from investment gains."
)


def to_decimal(value, default: Decimal = ZERO) -> Decimal:
    if isinstance(value, Decimal):
        return value if value.is_finite() else default
    if value is None or value == "":
        return default
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else default
    except (InvalidOperation, ValueError, TypeError):
        return default


def q_money(val: Decimal) -> Decimal:
    return val.quantize(MONEY_Q, rounding=ROUND_HALF_UP)


def q_units(val: Decimal) -> Decimal:
    return val.quantize(UNIT_Q, rounding=ROUND_HALF_UP)


def q_pct(val: Decimal) -> Decimal:
    return val.quantize(PCT_Q, rounding=ROUND_HALF_UP)


def check_asset_ledger_sequence(txns) -> tuple[bool, str | None]:
    """Ensure chronological BUY/SELL sequence never results in negative units."""
    ordered = sorted(txns, key=lambda t: (t.txn_date or "", getattr(t, "id", 0) or 0))
    units_held = ZERO
    for t in ordered:
        u = to_decimal(t.units)
        if t.txn_type == "BUY":
            units_held += u
        elif t.txn_type == "SELL":
            if u > units_held:
                return (
                    False,
                    f"Sale of {q_units(u)} units on {t.txn_date} exceeds held units ({q_units(units_held)}).",
                )
            units_held -= u
    return True, None


def compute_xirr(cashflows: list[tuple[date, Decimal]]) -> Decimal | None:
    """Compute annualized XIRR (%) from dated cashflows using Newton-Raphson + bisection."""
    if len(cashflows) < 2:
        return None
    has_neg = any(amt < ZERO for _, amt in cashflows)
    has_pos = any(amt > ZERO for _, amt in cashflows)
    if not (has_neg and has_pos):
        return None

    dates = [d for d, _ in cashflows]
    d0 = min(dates)
    d_max = max(dates)
    if (d_max - d0).days < 1:
        return None

    flows = [((d - d0).days / 365.0, float(amt)) for d, amt in cashflows]

    def npv(rate: float) -> float:
        base = 1.0 + rate
        if base <= 0.0:
            return float("inf")
        total = 0.0
        for years, amt in flows:
            try:
                total += amt / (base ** years)
            except OverflowError:
                return float("nan")
        return total

    def d_npv(rate: float) -> float:
        base = 1.0 + rate
        if base <= 0.0:
            return float("nan")
        total = 0.0
        for years, amt in flows:
            if years == 0:
                continue
            try:
                total -= years * amt / (base ** (years + 1.0))
            except OverflowError:
                return float("nan")
        return total

    # Newton-Raphson first
    guess = 0.12
    for _ in range(60):
        f_val = npv(guess)
        df_val = d_npv(guess)
        if not math.isfinite(f_val) or not math.isfinite(df_val) or abs(df_val) < 1e-12:
            break
        if abs(f_val) < 1e-6:
            return q_pct(Decimal(str(guess * 100.0)))
        next_guess = guess - f_val / df_val
        if next_guess <= -0.99 or next_guess > 50.0:
            break
        if abs(next_guess - guess) < 1e-7:
            return q_pct(Decimal(str(next_guess * 100.0)))
        guess = next_guess

    # Bisection fallback across [-0.95, 10.0]
    lo, hi = -0.95, 10.0
    f_lo, f_hi = npv(lo), npv(hi)
    if not (math.isfinite(f_lo) and math.isfinite(f_hi)) or f_lo * f_hi > 0:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2.0
        f_mid = npv(mid)
        if not math.isfinite(f_mid):
            return None
        if abs(f_mid) < 1e-6 or (hi - lo) < 1e-7:
            return q_pct(Decimal(str(mid * 100.0)))
        if f_lo * f_mid <= 0:
            hi = mid
            f_hi = f_mid
        else:
            lo = mid
            f_lo = f_mid
    return None


def resolve_asset_price(asset: InvestmentAsset, market_service: MarketDataService | None = None):
    """Resolve current unit price without fabricating values or hiding stale data."""
    svc = market_service or MarketDataService()
    cached = svc.get_cached_quote(asset.symbol, asset.exchange)

    manual_price = to_decimal(asset.manual_price) if asset.manual_price is not None else None
    manual_ts = asset.manual_price_updated_at or ""

    if cached and not cached["is_stale"]:
        return {
            "price": cached["price"],
            "source": cached["source"],
            "as_of": cached["as_of"],
            "currency": cached["currency"],
            "is_stale": False,
            "is_manual": False,
            "status_label": "Cached Live",
            "history": cached["history"],
        }

    if manual_price is not None and manual_price > ZERO:
        if cached is None or manual_ts >= (cached.get("fetched_at") or ""):
            return {
                "price": manual_price,
                "source": "Manual Price",
                "as_of": manual_ts or asset.created_at,
                "currency": asset.currency,
                "is_stale": False,
                "is_manual": True,
                "status_label": "Manual",
                "history": cached["history"] if cached else [],
            }

    if cached:
        return {
            "price": cached["price"],
            "source": cached["source"],
            "as_of": cached["as_of"],
            "currency": cached["currency"],
            "is_stale": True,
            "is_manual": False,
            "status_label": f"Stale ({cached['age_minutes']}m old)",
            "history": cached["history"],
        }

    return {
        "price": None,
        "source": "No Price",
        "as_of": None,
        "currency": asset.currency,
        "is_stale": False,
        "is_manual": False,
        "status_label": "Unpriced",
        "history": [],
    }


def compute_holding_position(
    asset: InvestmentAsset,
    asset_txns: list[InvestmentTransaction],
    market_service: MarketDataService | None = None,
    as_of_date: date | None = None,
) -> dict:
    """Compute WAC cost basis, units held, realized/unrealized P&L, and cashflows."""
    ordered = sorted(
        asset_txns, key=lambda t: (t.txn_date or "", getattr(t, "id", 0) or 0)
    )

    units_held = ZERO
    cost_basis = ZERO
    total_bought_capital = ZERO
    total_sold_proceeds = ZERO
    total_fees_taxes = ZERO
    realized_gain = ZERO
    dividend_income = ZERO
    xirr_flows: list[tuple[date, Decimal]] = []
    first_buy_date: date | None = None

    for txn in ordered:
        u = to_decimal(txn.units)
        p = to_decimal(txn.price_per_unit)
        fees = to_decimal(txn.fees)
        taxes = to_decimal(txn.taxes)
        charges = fees + taxes
        total_fees_taxes += charges
        dt = parse_date_safe(txn.txn_date)

        if txn.txn_type == "BUY":
            gross = u * p
            acq_cost = gross + charges
            units_held += u
            cost_basis += acq_cost
            total_bought_capital += acq_cost
            if dt:
                xirr_flows.append((dt, -acq_cost))
                if first_buy_date is None:
                    first_buy_date = dt

        elif txn.txn_type == "SELL":
            if units_held > ZERO and u > ZERO:
                sell_units = min(u, units_held)
                avg_cost = cost_basis / units_held
                basis_sold = avg_cost * sell_units
                net_proceeds = (sell_units * p) - charges
                realized_gain += net_proceeds - basis_sold
                total_sold_proceeds += net_proceeds
                units_held -= sell_units
                cost_basis = max(ZERO, cost_basis - basis_sold)
                if units_held == ZERO:
                    cost_basis = ZERO
                if dt:
                    xirr_flows.append((dt, net_proceeds))

        elif txn.txn_type == "DIVIDEND":
            gross_div = (u * p) if u > ZERO else p
            net_div = gross_div - charges
            dividend_income += net_div
            realized_gain += net_div
            if dt and net_div != ZERO:
                xirr_flows.append((dt, net_div))

    avg_cost = q_units(cost_basis / units_held) if units_held > ZERO else ZERO
    price_info = resolve_asset_price(asset, market_service=market_service)
    unit_price = price_info["price"]

    if units_held > ZERO and unit_price is not None:
        current_value = q_money(units_held * unit_price)
        unrealized_gain = q_money(current_value - cost_basis)
    elif units_held == ZERO:
        current_value = ZERO
        unrealized_gain = ZERO
    else:
        current_value = None
        unrealized_gain = None

    total_gain = (
        q_money(realized_gain + unrealized_gain)
        if unrealized_gain is not None
        else q_money(realized_gain)
    )

    if total_bought_capital > ZERO:
        return_pct = q_pct((total_gain / total_bought_capital) * Decimal("100"))
    else:
        return_pct = ZERO

    # Asset XIRR when priced
    asset_xirr = None
    ref_dt = as_of_date or date.today()
    if xirr_flows and (units_held == ZERO or current_value is not None):
        flows = list(xirr_flows)
        if units_held > ZERO and current_value is not None:
            flows.append((ref_dt, current_value))
        asset_xirr = compute_xirr(flows)

    return {
        "asset": asset,
        "id": asset.id,
        "portfolio_id": asset.portfolio_id,
        "symbol": asset.symbol,
        "name": asset.name,
        "asset_type": asset.asset_type,
        "exchange": asset.exchange,
        "currency": asset.currency,
        "units": q_units(units_held),
        "avg_cost": q_money(avg_cost),
        "cost_basis": q_money(cost_basis),
        "total_bought_capital": q_money(total_bought_capital),
        "total_sold_proceeds": q_money(total_sold_proceeds),
        "total_fees_taxes": q_money(total_fees_taxes),
        "dividend_income": q_money(dividend_income),
        "realized_gain": q_money(realized_gain),
        "unrealized_gain": unrealized_gain,
        "total_gain": total_gain,
        "return_pct": return_pct,
        "current_price": unit_price,
        "current_value": current_value,
        "price_info": price_info,
        "xirr_pct": asset_xirr,
        "xirr_flows": xirr_flows,
        "first_buy_date": first_buy_date,
    }


def compute_wealth_dashboard(
    user_id: int,
    portfolio_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    user_currency: str = "INR",
    market_service: MarketDataService | None = None,
) -> dict:
    """Compute portfolio summaries, holdings, allocation, XIRR, and monthly history."""
    portfolios = (
        Portfolio.query.filter_by(user_id=user_id).order_by(Portfolio.name.asc()).all()
    )
    selected_portfolio = None
    if portfolio_id is not None:
        selected_portfolio = next(
            (p for p in portfolios if p.id == portfolio_id), None
        )

    asset_query = InvestmentAsset.query.filter_by(user_id=user_id)
    txn_query = InvestmentTransaction.query.filter_by(user_id=user_id)
    if selected_portfolio is not None:
        asset_query = asset_query.filter_by(portfolio_id=selected_portfolio.id)
        txn_query = txn_query.filter_by(portfolio_id=selected_portfolio.id)

    assets = asset_query.order_by(InvestmentAsset.symbol.asc()).all()
    all_txns = txn_query.order_by(
        InvestmentTransaction.txn_date.asc(), InvestmentTransaction.id.asc()
    ).all()

    start_dt = parse_date_safe(start_date) if start_date else None
    end_dt = parse_date_safe(end_date) if end_date else None

    # Cash deposits & withdrawals tracked separately from investment returns
    portfolio_cash_balance = ZERO
    total_deposits = ZERO
    total_withdrawals = ZERO
    txns_by_asset = defaultdict(list)
    filtered_ledger = []
    monthly_flows = defaultdict(lambda: {"buy": ZERO, "sell": ZERO, "dividend": ZERO})

    for t in all_txns:
        dt = parse_date_safe(t.txn_date)
        u = to_decimal(t.units)
        p = to_decimal(t.price_per_unit)
        charges = to_decimal(t.fees) + to_decimal(t.taxes)

        if t.txn_type == "DEPOSIT":
            amt = (u * p) if u > ZERO else p
            portfolio_cash_balance += amt
            total_deposits += amt
        elif t.txn_type == "WITHDRAW":
            amt = (u * p) if u > ZERO else p
            portfolio_cash_balance -= amt
            total_withdrawals += amt
        elif t.asset_id is not None:
            txns_by_asset[t.asset_id].append(t)

        in_range = True
        if start_dt and (dt is None or dt < start_dt):
            in_range = False
        if end_dt and (dt is None or dt > end_dt):
            in_range = False
        if in_range:
            filtered_ledger.append(t)
            if dt:
                ym = dt.strftime("%Y-%m")
                if t.txn_type == "BUY":
                    monthly_flows[ym]["buy"] += u * p + charges
                elif t.txn_type == "SELL":
                    monthly_flows[ym]["sell"] += max(ZERO, u * p - charges)
                elif t.txn_type == "DIVIDEND":
                    amt = (u * p) if u > ZERO else p
                    monthly_flows[ym]["dividend"] += max(ZERO, amt - charges)

    svc = market_service or MarketDataService()
    holdings = []
    total_invested_cost_basis = ZERO
    total_bought_capital = ZERO
    total_portfolio_value = ZERO
    total_realized_gain = ZERO
    total_unrealized_gain = ZERO
    total_fees_taxes = ZERO
    unpriced_cost_basis = ZERO
    stale_count = 0
    unpriced_count = 0
    mixed_currencies = set()
    allocation_by_type = defaultdict(Decimal)
    all_xirr_flows: list[tuple[date, Decimal]] = []
    earliest_buy: date | None = None

    for asset in assets:
        pos = compute_holding_position(
            asset, txns_by_asset.get(asset.id, []), market_service=svc
        )
        holdings.append(pos)
        mixed_currencies.add(asset.currency)

        total_invested_cost_basis += pos["cost_basis"]
        total_bought_capital += pos["total_bought_capital"]
        total_realized_gain += pos["realized_gain"]
        total_fees_taxes += pos["total_fees_taxes"]
        all_xirr_flows.extend(pos["xirr_flows"])

        if pos["first_buy_date"]:
            if earliest_buy is None or pos["first_buy_date"] < earliest_buy:
                earliest_buy = pos["first_buy_date"]

        if pos["price_info"]["is_stale"]:
            stale_count += 1

        if pos["current_value"] is not None:
            total_portfolio_value += pos["current_value"]
            total_unrealized_gain += pos["unrealized_gain"] or ZERO
            if pos["current_value"] > ZERO:
                allocation_by_type[asset.asset_type] += pos["current_value"]
        elif pos["units"] > ZERO:
            unpriced_count += 1
            unpriced_cost_basis += pos["cost_basis"]

    total_portfolio_value = q_money(total_portfolio_value)
    total_invested_cost_basis = q_money(total_invested_cost_basis)
    total_realized_gain = q_money(total_realized_gain)
    total_unrealized_gain = q_money(total_unrealized_gain)
    overall_gain = q_money(total_realized_gain + total_unrealized_gain)

    if total_bought_capital > ZERO:
        absolute_return_pct = q_pct(
            (overall_gain / total_bought_capital) * Decimal("100")
        )
    else:
        absolute_return_pct = ZERO

    # Annualized return (CAGR approximation across holding span >= 30 days)
    annualized_return_pct = None
    if earliest_buy and total_bought_capital > ZERO:
        span_days = (date.today() - earliest_buy).days
        if span_days >= 30:
            ratio = float((total_bought_capital + overall_gain) / total_bought_capital)
            if ratio > 0:
                cagr = (ratio ** (365.0 / span_days) - 1.0) * 100.0
                if math.isfinite(cagr):
                    annualized_return_pct = q_pct(Decimal(str(cagr)))

    # Portfolio XIRR
    portfolio_xirr = None
    if all_xirr_flows and unpriced_count == 0:
        flows = list(all_xirr_flows)
        if total_portfolio_value > ZERO:
            flows.append((date.today(), total_portfolio_value))
        portfolio_xirr = compute_xirr(flows)

    # Allocation percentages & concentration
    allocation_rows = []
    for a_type, val in sorted(
        allocation_by_type.items(), key=lambda x: x[1], reverse=True
    ):
        pct = (
            q_pct((val / total_portfolio_value) * Decimal("100"))
            if total_portfolio_value > ZERO
            else ZERO
        )
        allocation_rows.append(
            {"asset_type": a_type, "value": q_money(val), "pct": pct}
        )

    for h in holdings:
        if total_portfolio_value > ZERO and h["current_value"] is not None:
            h["weight_pct"] = q_pct(
                (h["current_value"] / total_portfolio_value) * Decimal("100")
            )
        else:
            h["weight_pct"] = ZERO

    priced_active = [
        h for h in holdings if h["units"] > ZERO and h["current_value"] is not None
    ]
    priced_active.sort(key=lambda h: h["return_pct"], reverse=True)
    best_performer = priced_active[0] if priced_active else None
    worst_performer = priced_active[-1] if len(priced_active) >= 2 else None

    top_concentration = (
        max(priced_active, key=lambda h: h["weight_pct"])
        if priced_active
        else None
    )

    sorted_months = sorted(monthly_flows.keys())
    monthly_history = [
        {
            "month": m,
            "label": datetime.strptime(m, "%Y-%m").strftime("%b %Y"),
            "buy": float(q_money(monthly_flows[m]["buy"])),
            "sell": float(q_money(monthly_flows[m]["sell"])),
            "dividend": float(q_money(monthly_flows[m]["dividend"])),
        }
        for m in sorted_months[-12:]
    ]

    observations = _build_portfolio_observations(
        holdings=holdings,
        allocation_rows=allocation_rows,
        top_concentration=top_concentration,
        total_fees_taxes=total_fees_taxes,
        total_bought_capital=total_bought_capital,
        stale_count=stale_count,
        unpriced_count=unpriced_count,
        currency_code=user_currency,
    )

    return {
        "portfolios": portfolios,
        "selected_portfolio": selected_portfolio,
        "holdings": holdings,
        "ledger": list(reversed(filtered_ledger)),
        "total_portfolio_value": total_portfolio_value,
        "total_invested_cost_basis": total_invested_cost_basis,
        "total_bought_capital": q_money(total_bought_capital),
        "total_realized_gain": total_realized_gain,
        "total_unrealized_gain": total_unrealized_gain,
        "overall_gain": overall_gain,
        "absolute_return_pct": absolute_return_pct,
        "annualized_return_pct": annualized_return_pct,
        "xirr_pct": portfolio_xirr,
        "total_fees_taxes": q_money(total_fees_taxes),
        "portfolio_cash_balance": q_money(portfolio_cash_balance),
        "total_deposits": q_money(total_deposits),
        "total_withdrawals": q_money(total_withdrawals),
        "unpriced_cost_basis": q_money(unpriced_cost_basis),
        "stale_count": stale_count,
        "unpriced_count": unpriced_count,
        "mixed_currencies": sorted(mixed_currencies),
        "allocation_rows": allocation_rows,
        "allocation_labels": [r["asset_type"] for r in allocation_rows],
        "allocation_values": [float(r["value"]) for r in allocation_rows],
        "monthly_history": monthly_history,
        "best_performer": best_performer,
        "worst_performer": worst_performer,
        "top_concentration": top_concentration,
        "observations": observations,
        "methodology": COST_BASIS_METHODOLOGY,
    }


def _build_portfolio_observations(
    holdings,
    allocation_rows,
    top_concentration,
    total_fees_taxes: Decimal,
    total_bought_capital: Decimal,
    stale_count: int,
    unpriced_count: int,
    currency_code: str = "INR",
) -> list[str]:
    """Generate factual, non-advisory portfolio observations (no buy/sell instructions)."""
    sym = get_currency_symbol(currency_code)
    notes = []

    if not holdings:
        return ["Add an investment asset and record transactions to generate portfolio analytics."]

    if allocation_rows:
        top_alloc = allocation_rows[0]
        notes.append(
            f"Largest asset class is {top_alloc['asset_type']} at {top_alloc['pct']}% of priced portfolio value."
        )

    if top_concentration and top_concentration["weight_pct"] >= Decimal("40"):
        notes.append(
            f"Concentration notice: {top_concentration['symbol']} represents {top_concentration['weight_pct']}% of priced holdings."
        )

    if total_bought_capital > ZERO and total_fees_taxes > ZERO:
        fee_pct = q_pct((total_fees_taxes / total_bought_capital) * Decimal("100"))
        notes.append(
            f"Cumulative brokerage fees & taxes: {sym}{q_money(total_fees_taxes):,.2f} ({fee_pct}% of deployed capital)."
        )

    if stale_count > 0:
        notes.append(
            f"{stale_count} holding(s) are valued using stale cached market quotes and should be refreshed or updated manually."
        )

    if unpriced_count > 0:
        notes.append(
            f"{unpriced_count} active holding(s) have no current price set and are excluded from market valuation."
        )

    return notes


def build_wealth_ai_context(dashboard_data: dict) -> dict:
    """Prepare structured, factual portfolio payload for future AI explanations."""
    return {
        "disclaimer": (
            "Informational analysis only. Do not fabricate market data, "
            "issue buy/sell instructions, or guarantee future returns."
        ),
        "methodology": dashboard_data["methodology"],
        "totals": {
            "portfolio_market_value": str(dashboard_data["total_portfolio_value"]),
            "invested_cost_basis": str(dashboard_data["total_invested_cost_basis"]),
            "realized_gain": str(dashboard_data["total_realized_gain"]),
            "unrealized_gain": str(dashboard_data["total_unrealized_gain"]),
            "absolute_return_pct": str(dashboard_data["absolute_return_pct"]),
            "xirr_pct": (
                str(dashboard_data["xirr_pct"])
                if dashboard_data["xirr_pct"] is not None
                else None
            ),
            "portfolio_cash_balance": str(dashboard_data["portfolio_cash_balance"]),
        },
        "allocation": [
            {"type": r["asset_type"], "value": str(r["value"]), "pct": str(r["pct"])}
            for r in dashboard_data["allocation_rows"]
        ],
        "holdings": [
            {
                "symbol": h["symbol"],
                "type": h["asset_type"],
                "currency": h["currency"],
                "weight_pct": str(h["weight_pct"]),
                "return_pct": str(h["return_pct"]),
                "price_status": h["price_info"]["status_label"],
            }
            for h in dashboard_data["holdings"]
            if h["units"] > ZERO
        ],
        "observations": dashboard_data["observations"],
    }
