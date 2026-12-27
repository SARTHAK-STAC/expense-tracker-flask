from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math

from models import (
    AssetValuation,
    BondDetails,
    CorporateAction,
    ExternalPosition,
    FinancialInstrument,
    FixedDepositDetails,
    InvestmentAsset,
    InvestmentIncome,
    InvestmentLot,
    InvestmentTransaction,
    Portfolio,
    db,
)
from services.analytics import parse_date_safe
from services.currency import convert_currency, get_currency_symbol
from services.market_data import MarketDataService


ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")
MONEY_Q = Decimal("0.01")
UNIT_Q = Decimal("0.000001")
PCT_Q = Decimal("0.01")

FIFO_METHODOLOGY = (
    "First-In, First-Out (FIFO): oldest purchase lots are sold first. "
    "Acquisition brokerage fees and taxes are included in lot cost basis; "
    "sale fees and taxes reduce sale proceeds. Tax/TDS is tracked separately in InvestmentIncome."
)

WAC_METHODOLOGY = (
    "Weighted Average Cost (WAC): cost basis is averaged across open units. "
    "Acquisition fees and taxes are capitalized; sale fees and taxes reduce proceeds."
)

PERIOD_PRESET_DAYS = {
    "1m": 30,
    "3m": 90,
    "6m": 180,
    "1y": 365,
    "3y": 1095,
}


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


def get_or_create_canonical_instrument(
    symbol: str,
    name: str,
    asset_class: str,
    exchange: str = "NSE",
    currency: str = "INR",
    isin: str | None = None,
    amfi_code: str | None = None,
    data_source: str = "Manual",
) -> FinancialInstrument:
    """Resolve or create a canonical FinancialInstrument to prevent duplicate definitions."""
    clean_sym = (symbol or "").strip().upper()
    clean_exch = (exchange or "GLOBAL").strip().upper()
    clean_isin = (isin or "").strip().upper() or None
    clean_amfi = (amfi_code or "").strip() or None

    if clean_isin:
        found = FinancialInstrument.query.filter_by(isin=clean_isin).first()
        if found:
            return found
        key = f"ISIN:{clean_isin}"
    elif clean_amfi:
        found = FinancialInstrument.query.filter_by(amfi_code=clean_amfi).first()
        if found:
            return found
        key = f"AMFI:{clean_amfi}"
    else:
        key = f"{clean_exch}:{clean_sym}"
        found = FinancialInstrument.query.filter_by(canonical_key=key).first()
        if found:
            return found

    inst = FinancialInstrument(
        canonical_key=key,
        symbol=clean_sym,
        name=(name or clean_sym)[:140],
        asset_class=asset_class,
        exchange=clean_exch,
        isin=clean_isin,
        amfi_code=clean_amfi,
        currency=(currency or "INR").upper(),
        data_source=data_source,
    )
    db.session.add(inst)
    db.session.flush()
    return inst


def check_asset_ledger_sequence(txns, corporate_actions=None) -> tuple[bool, str | None]:
    """Ensure chronological BUY/SELL/CORPORATE_ACTION sequence never oversells units."""
    events = []
    for t in txns:
        if getattr(t, "is_voided", False):
            continue
        events.append((t.txn_date or "", 1, getattr(t, "id", 0) or 0, "txn", t))
    for ca in (corporate_actions or []):
        if getattr(ca, "applied", True):
            events.append((ca.ex_date or "", 0, getattr(ca, "id", 0) or 0, "ca", ca))

    events.sort(key=lambda e: (e[0], e[1], e[2]))
    units_held = ZERO
    for _, _, _, kind, obj in events:
        if kind == "ca":
            num = to_decimal(obj.ratio_numerator, ONE)
            den = to_decimal(obj.ratio_denominator, ONE)
            if den > ZERO and num > ZERO:
                units_held = units_held * (num / den)
        else:
            u = to_decimal(obj.units)
            if obj.txn_type == "BUY":
                units_held += u
            elif obj.txn_type == "SELL":
                if u > units_held + Decimal("0.000001"):
                    return (
                        False,
                        f"Sale of {q_units(u)} units on {obj.txn_date} exceeds held units ({q_units(units_held)}).",
                    )
                units_held = max(ZERO, units_held - u)
    return True, None


def compute_xirr(cashflows: list[tuple[date, Decimal]]) -> Decimal | None:
    """Compute annualized XIRR (%) from dated cashflows via Newton-Raphson + bisection."""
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


def compute_twr(valuations: list[AssetValuation], external_txns: list[InvestmentTransaction]) -> Decimal | None:
    """Compute Time-Weighted Return (%) across >= 2 dated AssetValuation snapshots."""
    if len(valuations) < 2:
        return None

    # Aggregate valuation by date, preferring whole-portfolio snapshots (asset_id is None)
    # over summed per-asset snapshots on the same date to prevent double counting.
    port_val_by_date = defaultdict(Decimal)
    asset_val_by_date = defaultdict(Decimal)
    for v in valuations:
        dt = parse_date_safe(v.valuation_date)
        if not dt:
            continue
        if v.asset_id is None:
            port_val_by_date[dt] += to_decimal(v.market_value)
        else:
            asset_val_by_date[dt] += to_decimal(v.market_value)

    val_by_date = {}
    for dt in set(port_val_by_date.keys()) | set(asset_val_by_date.keys()):
        if dt in port_val_by_date:
            val_by_date[dt] = port_val_by_date[dt]
        else:
            val_by_date[dt] = asset_val_by_date[dt]

    sorted_dates = sorted(val_by_date.keys())
    if len(sorted_dates) < 2:
        return None

    # External cashflows between dates
    flows_by_date = defaultdict(Decimal)
    for t in external_txns:
        if getattr(t, "is_voided", False):
            continue
        dt = parse_date_safe(t.txn_date)
        if not dt:
            continue
        u = to_decimal(t.units)
        p = to_decimal(t.price_per_unit)
        charges = to_decimal(t.fees) + to_decimal(t.taxes)
        if t.txn_type in ("BUY", "DEPOSIT"):
            amt = (u * p + charges) if t.txn_type == "BUY" else (u * p if u > ZERO else p)
            flows_by_date[dt] += amt
        elif t.txn_type in ("SELL", "WITHDRAW"):
            amt = max(ZERO, u * p - charges) if t.txn_type == "SELL" else (u * p if u > ZERO else p)
            flows_by_date[dt] -= amt

    chained = ONE
    valid_periods = 0
    for i in range(1, len(sorted_dates)):
        d_start = sorted_dates[i - 1]
        d_end = sorted_dates[i]
        v_start = val_by_date[d_start]
        v_end = val_by_date[d_end]
        if v_start <= ZERO:
            continue
        cf_net = sum(
            amt for f_dt, amt in flows_by_date.items() if d_start < f_dt <= d_end
        )
        sub_return = (v_end - cf_net - v_start) / v_start
        if sub_return <= Decimal("-1"):
            return None
        chained *= (ONE + sub_return)
        valid_periods += 1

    if valid_periods == 0:
        return None
    return q_pct((chained - ONE) * HUNDRED)


def compute_fd_metrics(fd: FixedDepositDetails, as_of_date: date | None = None) -> dict:
    """Compute exact Decimal accrued interest, maturity value, and status for a Fixed Deposit."""
    ref = as_of_date or date.today()
    principal = q_money(to_decimal(fd.principal))
    rate_pct = to_decimal(fd.interest_rate)
    rate_dec = rate_pct / HUNDRED
    start_dt = parse_date_safe(fd.start_date) or ref
    mat_dt = parse_date_safe(fd.maturity_date) or ref
    tds = q_money(to_decimal(fd.tds_deducted))

    freq_map = {
        "monthly": Decimal("12"),
        "quarterly": Decimal("4"),
        "half_yearly": Decimal("2"),
        "yearly": Decimal("1"),
    }
    comp = (fd.compounding_frequency or "quarterly").lower()

    def _calc_value(target_dt: date) -> tuple[Decimal, Decimal]:
        if target_dt <= start_dt or principal <= ZERO or rate_dec <= ZERO:
            return principal, ZERO
        days = Decimal((target_dt - start_dt).days)
        years = days / Decimal("365")
        if comp == "simple" or fd.payout_type == "non_cumulative":
            interest = q_money(principal * rate_dec * years)
            if fd.payout_type == "non_cumulative":
                return principal, interest
            return q_money(principal + interest), interest
        n = freq_map.get(comp, Decimal("4"))
        factor = (ONE + (rate_dec / n)) ** (n * years)
        maturity_val = q_money(principal * factor)
        return maturity_val, q_money(maturity_val - principal)

    if fd.premature_closed:
        close_dt = parse_date_safe(fd.premature_close_date) or ref
        if fd.premature_payout_amount is not None:
            cur_val = q_money(to_decimal(fd.premature_payout_amount))
            accrued = q_money(max(ZERO, cur_val - principal))
        else:
            cur_val, accrued = _calc_value(close_dt)
        projected_mat, projected_int = cur_val, accrued
        status = "Prematurely Closed"
        days_left = 0
    else:
        eval_dt = min(ref, mat_dt)
        cur_val, accrued = _calc_value(eval_dt)
        projected_mat, projected_int = _calc_value(mat_dt)
        days_left = (mat_dt - ref).days
        status = "Matured" if ref >= mat_dt else "Active"

    return {
        "principal": principal,
        "interest_rate": rate_pct,
        "compounding_frequency": fd.compounding_frequency,
        "payout_type": fd.payout_type,
        "current_value": cur_val,
        "accrued_interest": accrued,
        "projected_maturity_value": projected_mat,
        "projected_maturity_interest": projected_int,
        "tds_deducted": tds,
        "days_to_maturity": days_left,
        "status": status,
    }


def compute_bond_metrics(bond: BondDetails, units_held: Decimal, as_of_date: date | None = None) -> dict:
    """Compute par value, annual coupon income, and maturity metrics for Bonds/T-Bills/SGBs."""
    ref = as_of_date or date.today()
    face_val = to_decimal(bond.face_value, Decimal("1000"))
    coupon_rate = to_decimal(bond.coupon_rate)
    mat_dt = parse_date_safe(bond.maturity_date)
    days_left = (mat_dt - ref).days if mat_dt else None

    effective_units = units_held if units_held > ZERO else ONE
    total_face_value = q_money(effective_units * face_val)
    annual_coupon = q_money(total_face_value * (coupon_rate / HUNDRED))

    freq_div = {
        "annual": Decimal("1"),
        "semi_annual": Decimal("2"),
        "quarterly": Decimal("4"),
        "zero_coupon": ZERO,
    }.get((bond.coupon_frequency or "semi_annual").lower(), Decimal("2"))
    per_payout = q_money(annual_coupon / freq_div) if freq_div > ZERO else ZERO

    return {
        "bond_category": bond.bond_category,
        "issuer": bond.issuer,
        "face_value": q_money(face_val),
        "total_face_value": total_face_value,
        "coupon_rate": coupon_rate,
        "coupon_frequency": bond.coupon_frequency,
        "annual_coupon_income": annual_coupon,
        "per_payout_coupon": per_payout,
        "maturity_date": bond.maturity_date,
        "days_to_maturity": days_left,
        "status": "Matured" if (days_left is not None and days_left <= 0) else "Active",
        "rbi_reference_note": bond.rbi_reference_note,
    }


def resolve_asset_price(asset: InvestmentAsset, market_service: MarketDataService | None = None):
    """Resolve current unit price without fabricating values or hiding stale data."""
    svc = market_service or MarketDataService()
    lookup_symbol = asset.amfi_code or asset.symbol
    lookup_exch = "AMFI" if asset.amfi_code else asset.exchange
    cached = svc.get_cached_quote(lookup_symbol, lookup_exch)
    if cached is None and lookup_symbol != asset.symbol:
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


def rebuild_asset_lots(asset: InvestmentAsset, method: str = "FIFO"):
    """Synchronize InvestmentLot rows deterministically from ledger transactions & corporate actions."""
    txns = (
        InvestmentTransaction.query.filter_by(
            user_id=asset.user_id, asset_id=asset.id, is_voided=False
        )
        .order_by(InvestmentTransaction.txn_date.asc(), InvestmentTransaction.id.asc())
        .all()
    )
    actions = (
        CorporateAction.query.filter_by(
            user_id=asset.user_id, asset_id=asset.id, applied=True
        )
        .order_by(CorporateAction.ex_date.asc(), CorporateAction.id.asc())
        .all()
    )

    events = []
    for t in txns:
        events.append((t.txn_date or "", 1, t.id, "txn", t))
    for ca in actions:
        events.append((ca.ex_date or "", 0, ca.id, "ca", ca))
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    lots = []
    for _, _, _, kind, obj in events:
        if kind == "ca":
            num = to_decimal(obj.ratio_numerator, ONE)
            den = to_decimal(obj.ratio_denominator, ONE)
            if num > ZERO and den > ZERO:
                ratio = num / den
                for lot in lots:
                    if lot["remaining"] > ZERO:
                        lot["initial"] = q_units(lot["initial"] * ratio)
                        lot["remaining"] = q_units(lot["remaining"] * ratio)
                        lot["unit_cost"] = q_units(lot["unit_cost"] / ratio)
        else:
            t = obj
            u = to_decimal(t.units)
            p = to_decimal(t.price_per_unit)
            charges = to_decimal(t.fees) + to_decimal(t.taxes)
            if t.txn_type == "BUY" and u > ZERO:
                unit_cost = (u * p + charges) / u
                lots.append(
                    {
                        "buy_txn_id": t.id,
                        "date": t.txn_date,
                        "initial": u,
                        "remaining": u,
                        "unit_cost": unit_cost,
                    }
                )
            elif t.txn_type == "SELL" and u > ZERO:
                to_sell = u
                if method == "WAC":
                    total_rem = sum((l["remaining"] for l in lots), ZERO)
                    if total_rem > ZERO:
                        frac = min(ONE, to_sell / total_rem)
                        for l in lots:
                            l["remaining"] = max(ZERO, l["remaining"] * (ONE - frac))
                else:
                    for l in lots:
                        if to_sell <= ZERO:
                            break
                        take = min(l["remaining"], to_sell)
                        l["remaining"] -= take
                        to_sell -= take

    InvestmentLot.query.filter_by(user_id=asset.user_id, asset_id=asset.id).delete()
    for l in lots:
        rem = q_units(max(ZERO, l["remaining"]))
        db.session.add(
            InvestmentLot(
                user_id=asset.user_id,
                portfolio_id=asset.portfolio_id,
                asset_id=asset.id,
                instrument_id=asset.instrument_id,
                buy_txn_id=l["buy_txn_id"],
                acquired_date=l["date"],
                initial_units=q_units(l["initial"]),
                remaining_units=rem,
                unit_cost_basis=q_units(l["unit_cost"]),
                currency=asset.currency,
                status="OPEN" if rem > ZERO else "CLOSED",
            )
        )
    db.session.commit()


def compute_holding_position(
    asset: InvestmentAsset,
    asset_txns: list[InvestmentTransaction],
    corporate_actions: list[CorporateAction] | None = None,
    fd_details: FixedDepositDetails | None = None,
    bond_details: BondDetails | None = None,
    income_rows: list[InvestmentIncome] | None = None,
    cost_basis_method: str = "FIFO",
    market_service: MarketDataService | None = None,
    as_of_date: date | None = None,
    voided_txn_ids: set[int] | None = None,
) -> dict:
    """Compute FIFO/WAC lots, corporate actions, realized/unrealized P&L, and income."""
    ref_dt = as_of_date or date.today()
    method = (cost_basis_method or "FIFO").upper()

    events = []
    for t in asset_txns:
        if getattr(t, "is_voided", False):
            continue
        events.append((t.txn_date or "", 1, getattr(t, "id", 0) or 0, "txn", t))
    for ca in (corporate_actions or []):
        if getattr(ca, "applied", True):
            events.append((ca.ex_date or "", 0, getattr(ca, "id", 0) or 0, "ca", ca))
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    lots = []  # [{"remaining": Decimal, "unit_cost": Decimal, "date": str}]
    total_bought_capital = ZERO
    total_sold_proceeds = ZERO
    total_fees_taxes = ZERO
    realized_gain = ZERO
    dividend_income = ZERO
    interest_coupon_income = ZERO
    tds_total = ZERO
    xirr_flows: list[tuple[date, Decimal]] = []
    first_buy_date: date | None = None

    for _, _, _, kind, obj in events:
        if kind == "ca":
            num = to_decimal(obj.ratio_numerator, ONE)
            den = to_decimal(obj.ratio_denominator, ONE)
            if num > ZERO and den > ZERO:
                ratio = num / den
                for l in lots:
                    if l["remaining"] > ZERO:
                        l["remaining"] = l["remaining"] * ratio
                        l["unit_cost"] = l["unit_cost"] / ratio
            continue

        txn = obj
        u = to_decimal(txn.units)
        p = to_decimal(txn.price_per_unit)
        fees = to_decimal(txn.fees)
        taxes = to_decimal(txn.taxes)
        charges = fees + taxes
        total_fees_taxes += charges
        dt = parse_date_safe(txn.txn_date)

        if txn.txn_type == "BUY" and u > ZERO:
            acq_cost = u * p + charges
            unit_cost = acq_cost / u
            lots.append({"remaining": u, "unit_cost": unit_cost, "date": txn.txn_date})
            total_bought_capital += acq_cost
            if dt:
                xirr_flows.append((dt, -acq_cost))
                if first_buy_date is None:
                    first_buy_date = dt

        elif txn.txn_type == "SELL" and u > ZERO:
            total_rem = sum((l["remaining"] for l in lots), ZERO)
            if total_rem > ZERO:
                sell_units = min(u, total_rem)
                if method == "WAC":
                    total_basis = sum((l["remaining"] * l["unit_cost"] for l in lots), ZERO)
                    avg_cost = total_basis / total_rem
                    basis_sold = avg_cost * sell_units
                    frac = min(ONE, sell_units / total_rem)
                    for l in lots:
                        l["remaining"] = max(ZERO, l["remaining"] * (ONE - frac))
                else:
                    # FIFO: consume oldest open lots first
                    to_sell = sell_units
                    basis_sold = ZERO
                    for l in lots:
                        if to_sell <= ZERO:
                            break
                        if l["remaining"] <= ZERO:
                            continue
                        take = min(l["remaining"], to_sell)
                        basis_sold += take * l["unit_cost"]
                        l["remaining"] -= take
                        to_sell -= take

                net_proceeds = (sell_units * p) - charges
                realized_gain += net_proceeds - basis_sold
                total_sold_proceeds += net_proceeds
                if dt:
                    xirr_flows.append((dt, net_proceeds))

        elif txn.txn_type in ("DIVIDEND", "INTEREST", "COUPON"):
            gross = (u * p) if u > ZERO else p
            net_inc = gross - charges
            if txn.txn_type == "DIVIDEND":
                dividend_income += net_inc
            else:
                interest_coupon_income += net_inc
            realized_gain += net_inc
            if dt and net_inc != ZERO:
                xirr_flows.append((dt, net_inc))

        elif txn.txn_type == "FEE":
            realized_gain -= charges + p
            if dt:
                xirr_flows.append((dt, -(charges + p)))

    # Add dedicated InvestmentIncome rows not linked to a voided txn
    voided_set = voided_txn_ids or set()
    for inc in (income_rows or []):
        if inc.txn_id is not None and inc.txn_id in voided_set:
            continue
        tds_total += to_decimal(inc.tds_amount)
        if inc.txn_id is None:
            net_amt = to_decimal(inc.net_amount)
            if inc.income_type == "DIVIDEND":
                dividend_income += net_amt
            else:
                interest_coupon_income += net_amt
            realized_gain += net_amt
            dt = parse_date_safe(inc.income_date)
            if dt and net_amt != ZERO:
                xirr_flows.append((dt, net_amt))

    units_held = sum((l["remaining"] for l in lots), ZERO)
    cost_basis = sum((l["remaining"] * l["unit_cost"] for l in lots), ZERO)
    if units_held <= Decimal("0.000001"):
        units_held = ZERO
        cost_basis = ZERO

    # Synced provider holdings without fabricated ledger transactions use synced snapshot quantities/basis
    is_synced_snapshot = bool(getattr(asset, "source_provider", None)) and not asset_txns
    if is_synced_snapshot:
        units_held = q_units(max(ZERO, to_decimal(asset.external_units)))
        avg_cost = q_units(max(ZERO, to_decimal(asset.external_avg_price)))
        if asset.external_invested_amount is not None:
            cost_basis = q_money(max(ZERO, to_decimal(asset.external_invested_amount)))
        else:
            cost_basis = q_money(units_held * avg_cost)
        if avg_cost == ZERO and units_held > ZERO and cost_basis > ZERO:
            avg_cost = q_units(cost_basis / units_held)
        total_bought_capital = cost_basis
    else:
        avg_cost = q_units(cost_basis / units_held) if units_held > ZERO else ZERO
    open_lots_count = sum(1 for l in lots if l["remaining"] > Decimal("0.000001"))

    fd_metrics = compute_fd_metrics(fd_details, as_of_date=ref_dt) if fd_details else None
    bond_metrics = compute_bond_metrics(bond_details, units_held, as_of_date=ref_dt) if bond_details else None

    if fd_metrics is not None:
        # Fixed Deposit valuation comes directly from FD principal + accrued interest
        if cost_basis == ZERO and not fd_details.premature_closed:
            cost_basis = fd_metrics["principal"]
            total_bought_capital = max(total_bought_capital, fd_metrics["principal"])
            units_held = ONE
            avg_cost = fd_metrics["principal"]
            start_dt = parse_date_safe(fd_details.start_date)
            if start_dt and not xirr_flows:
                xirr_flows.append((start_dt, -fd_metrics["principal"]))
                first_buy_date = start_dt

        current_value = ZERO if fd_details.premature_closed else fd_metrics["current_value"]
        unit_price = current_value
        unrealized_gain = ZERO if fd_details.premature_closed else fd_metrics["accrued_interest"]
        if fd_details.premature_closed:
            realized_gain = q_money(fd_metrics["accrued_interest"])
        tds_total += fd_metrics["tds_deducted"]
        price_info = {
            "price": unit_price,
            "source": "FD Accrual Schedule",
            "as_of": ref_dt.strftime("%Y-%m-%d"),
            "currency": asset.currency,
            "is_stale": False,
            "is_manual": True,
            "status_label": fd_metrics["status"],
            "history": [],
        }
    else:
        price_info = resolve_asset_price(asset, market_service=market_service)
        unit_price = price_info["price"]
        price_cur = (price_info.get("currency") or asset.currency or "INR").upper()
        asset_cur = (asset.currency or "INR").upper()
        if unit_price is not None and price_cur != asset_cur:
            conv_unit_price, _fx_r, _fx_s = convert_currency(unit_price, price_cur, asset_cur)
            if conv_unit_price is not None:
                unit_price = conv_unit_price
                price_info["currency"] = asset_cur
                price_info["source"] = f"{price_info['source']} (FX-> {asset_cur})"
            else:
                unit_price = None
                price_info["price"] = None
                price_info["status_label"] = f"FX Rate Missing ({price_cur}->{asset_cur})"

        if units_held > ZERO and unit_price is not None:
            current_value = q_money(units_held * unit_price)
            unrealized_gain = q_money(current_value - cost_basis)
        elif (
            is_synced_snapshot
            and units_held > ZERO
            and getattr(asset, "external_market_value", None) is not None
        ):
            current_value = q_money(to_decimal(asset.external_market_value))
            unit_price = q_units(current_value / units_held)
            if getattr(asset, "external_pnl", None) is not None:
                unrealized_gain = q_money(to_decimal(asset.external_pnl))
            else:
                unrealized_gain = q_money(current_value - cost_basis)
            price_info = {
                "price": unit_price,
                "source": f"{(asset.source_provider or 'Provider').title()} Snapshot",
                "as_of": asset.last_synced_at or asset.created_at,
                "currency": asset.currency,
                "is_stale": False,
                "is_manual": False,
                "status_label": "Provider Valuation",
                "history": [],
            }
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
    return_pct = (
        q_pct((total_gain / total_bought_capital) * HUNDRED)
        if total_bought_capital > ZERO
        else ZERO
    )

    asset_xirr = None
    if xirr_flows and (units_held == ZERO or current_value is not None):
        flows = list(xirr_flows)
        if units_held > ZERO and current_value is not None and current_value > ZERO:
            flows.append((ref_dt, current_value))
        asset_xirr = compute_xirr(flows)

    return {
        "asset": asset,
        "id": asset.id,
        "portfolio_id": asset.portfolio_id,
        "instrument_id": asset.instrument_id,
        "symbol": asset.symbol,
        "name": asset.name,
        "asset_type": asset.asset_type,
        "exchange": asset.exchange,
        "currency": asset.currency,
        "source_provider": getattr(asset, "source_provider", None),
        "external_security_id": getattr(asset, "external_security_id", None),
        "isin": getattr(asset, "isin", None),
        "last_synced_at": getattr(asset, "last_synced_at", None),
        "units": q_units(units_held),
        "avg_cost": q_money(avg_cost),
        "cost_basis": q_money(cost_basis),
        "open_lots_count": open_lots_count,
        "cost_basis_method": method,
        "total_bought_capital": q_money(total_bought_capital),
        "total_sold_proceeds": q_money(total_sold_proceeds),
        "total_fees_taxes": q_money(total_fees_taxes),
        "dividend_income": q_money(dividend_income),
        "interest_coupon_income": q_money(interest_coupon_income),
        "total_income": q_money(dividend_income + interest_coupon_income),
        "tds_total": q_money(tds_total),
        "realized_gain": q_money(realized_gain),
        "unrealized_gain": unrealized_gain,
        "total_gain": total_gain,
        "return_pct": return_pct,
        "current_price": unit_price,
        "current_value": current_value,
        "price_info": price_info,
        "fd_metrics": fd_metrics,
        "bond_metrics": bond_metrics,
        "xirr_pct": asset_xirr,
        "xirr_flows": xirr_flows,
        "first_buy_date": first_buy_date,
    }


def compute_wealth_dashboard(
    user_id: int,
    portfolio_id: int | None = None,
    period: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    user_currency: str = "INR",
    market_service: MarketDataService | None = None,
) -> dict:
    """Compute portfolio summaries, FIFO/WAC lots, FDs, Bonds, XIRR, TWR, and FX totals."""
    portfolios = (
        Portfolio.query.filter_by(user_id=user_id).order_by(Portfolio.name.asc()).all()
    )
    port_method_map = {p.id: (p.cost_basis_method or "FIFO") for p in portfolios}

    selected_portfolio = None
    if portfolio_id is not None:
        selected_portfolio = next((p for p in portfolios if p.id == portfolio_id), None)

    period_key = (period or "").strip().lower()
    if period_key in PERIOD_PRESET_DAYS and not start_date:
        end_dt_ref = date.today()
        start_date = (end_dt_ref - timedelta(days=PERIOD_PRESET_DAYS[period_key])).strftime("%Y-%m-%d")
        end_date = end_dt_ref.strftime("%Y-%m-%d")

    asset_query = InvestmentAsset.query.filter_by(user_id=user_id)
    txn_query = InvestmentTransaction.query.filter_by(user_id=user_id)
    val_query = AssetValuation.query.filter_by(user_id=user_id)
    inc_query = InvestmentIncome.query.filter_by(user_id=user_id)

    if selected_portfolio is not None:
        asset_query = asset_query.filter_by(portfolio_id=selected_portfolio.id)
        txn_query = txn_query.filter_by(portfolio_id=selected_portfolio.id)
        val_query = val_query.filter_by(portfolio_id=selected_portfolio.id)
        inc_query = inc_query.filter_by(portfolio_id=selected_portfolio.id)

    assets = asset_query.order_by(InvestmentAsset.symbol.asc()).all()
    all_txns = txn_query.order_by(
        InvestmentTransaction.txn_date.asc(), InvestmentTransaction.id.asc()
    ).all()
    valuations = val_query.order_by(AssetValuation.valuation_date.asc()).all()
    incomes = inc_query.order_by(InvestmentIncome.income_date.desc()).all()

    asset_ids = [a.id for a in assets]
    fd_map = (
        {
            f.asset_id: f
            for f in FixedDepositDetails.query.filter(
                FixedDepositDetails.user_id == user_id,
                FixedDepositDetails.asset_id.in_(asset_ids),
            ).all()
        }
        if asset_ids
        else {}
    )
    bond_map = (
        {
            b.asset_id: b
            for b in BondDetails.query.filter(
                BondDetails.user_id == user_id,
                BondDetails.asset_id.in_(asset_ids),
            ).all()
        }
        if asset_ids
        else {}
    )
    ca_by_asset = defaultdict(list)
    if asset_ids:
        for ca in CorporateAction.query.filter(
            CorporateAction.user_id == user_id,
            CorporateAction.asset_id.in_(asset_ids),
        ).all():
            ca_by_asset[ca.asset_id].append(ca)

    asset_map = {a.id: a for a in assets}
    voided_txn_ids = {t.id for t in all_txns if getattr(t, "is_voided", False)}
    active_incomes = [
        inc for inc in incomes if inc.txn_id is None or inc.txn_id not in voided_txn_ids
    ]

    inc_by_asset = defaultdict(list)
    for inc in active_incomes:
        if inc.asset_id:
            inc_by_asset[inc.asset_id].append(inc)

    start_dt = parse_date_safe(start_date) if start_date else None
    end_dt = parse_date_safe(end_date) if end_date else None

    port_currency_map = {p.id: (p.base_currency or user_currency).upper() for p in portfolios}
    raw_cash_by_port = defaultdict(Decimal)
    portfolio_cash_balance = ZERO
    total_deposits = ZERO
    total_withdrawals = ZERO
    txns_by_asset = defaultdict(list)
    filtered_ledger = []
    monthly_flows = defaultdict(lambda: {"buy": ZERO, "sell": ZERO, "income": ZERO})

    def _in_user_currency_amt(val: Decimal, src_currency: str) -> tuple[Decimal, bool]:
        src = (src_currency or user_currency).upper()
        if src == user_currency.upper():
            return val, False
        conv, _rate, _src = convert_currency(val, src, user_currency)
        if conv is not None:
            return conv, True
        return val, False

    for t in all_txns:
        if getattr(t, "is_voided", False):
            continue
        dt = parse_date_safe(t.txn_date)
        u = to_decimal(t.units)
        p = to_decimal(t.price_per_unit)
        charges = to_decimal(t.fees) + to_decimal(t.taxes)
        p_cur = port_currency_map.get(t.portfolio_id, user_currency)

        if t.txn_type == "DEPOSIT":
            amt = (u * p) if u > ZERO else p
            raw_cash_by_port[t.portfolio_id] += amt
            conv_amt, _ = _in_user_currency_amt(amt, p_cur)
            portfolio_cash_balance += conv_amt
            total_deposits += conv_amt
        elif t.txn_type == "WITHDRAW":
            amt = (u * p) if u > ZERO else p
            raw_cash_by_port[t.portfolio_id] -= amt
            conv_amt, _ = _in_user_currency_amt(amt, p_cur)
            portfolio_cash_balance -= conv_amt
            total_withdrawals += conv_amt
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
                elif t.txn_type in ("DIVIDEND", "INTEREST", "COUPON"):
                    amt = (u * p) if u > ZERO else p
                    monthly_flows[ym]["income"] += max(ZERO, amt - charges)

    svc = market_service or MarketDataService()
    holdings = []
    total_invested_cost_basis = ZERO
    total_bought_capital = ZERO
    total_portfolio_value = ZERO
    total_realized_gain = ZERO
    total_unrealized_gain = ZERO
    total_investment_income = ZERO
    total_tds = ZERO
    total_fees_taxes = ZERO
    unpriced_cost_basis = ZERO
    stale_count = 0
    unpriced_count = 0
    fx_converted_count = 0
    mixed_currencies = set()
    allocation_by_type = defaultdict(Decimal)
    all_xirr_flows: list[tuple[date, Decimal]] = []
    earliest_buy: date | None = None

    def _in_user_currency(val: Decimal, src_currency: str) -> Decimal:
        nonlocal fx_converted_count
        if (src_currency or user_currency).upper() == user_currency.upper():
            return val
        conv, _rate, _src = convert_currency(val, src_currency, user_currency)
        if conv is not None:
            fx_converted_count += 1
            return conv
        return val

    for asset in assets:
        method = port_method_map.get(asset.portfolio_id, "FIFO")
        pos = compute_holding_position(
            asset,
            txns_by_asset.get(asset.id, []),
            corporate_actions=ca_by_asset.get(asset.id, []),
            fd_details=fd_map.get(asset.id),
            bond_details=bond_map.get(asset.id),
            income_rows=inc_by_asset.get(asset.id, []),
            cost_basis_method=method,
            market_service=svc,
            voided_txn_ids=voided_txn_ids,
        )
        holdings.append(pos)
        mixed_currencies.add(asset.currency)

        total_invested_cost_basis += _in_user_currency(pos["cost_basis"], asset.currency)
        total_bought_capital += _in_user_currency(pos["total_bought_capital"], asset.currency)
        total_realized_gain += _in_user_currency(pos["realized_gain"], asset.currency)
        total_investment_income += _in_user_currency(pos["total_income"], asset.currency)
        total_tds += _in_user_currency(pos["tds_total"], asset.currency)
        total_fees_taxes += _in_user_currency(pos["total_fees_taxes"], asset.currency)

        for fl_dt, fl_amt in pos["xirr_flows"]:
            all_xirr_flows.append((fl_dt, _in_user_currency(fl_amt, asset.currency)))

        if pos["first_buy_date"]:
            if earliest_buy is None or pos["first_buy_date"] < earliest_buy:
                earliest_buy = pos["first_buy_date"]

        if pos["price_info"]["is_stale"]:
            stale_count += 1

        if pos["current_value"] is not None:
            val_user = _in_user_currency(pos["current_value"], asset.currency)
            unr_user = _in_user_currency(pos["unrealized_gain"] or ZERO, asset.currency)
            total_portfolio_value += val_user
            total_unrealized_gain += unr_user
            if val_user > ZERO:
                allocation_by_type[asset.asset_type] += val_user
        elif pos["units"] > ZERO:
            unpriced_count += 1
            unpriced_cost_basis += _in_user_currency(pos["cost_basis"], asset.currency)

    total_portfolio_value = q_money(total_portfolio_value)
    total_invested_cost_basis = q_money(total_invested_cost_basis)
    total_realized_gain = q_money(total_realized_gain)
    total_unrealized_gain = q_money(total_unrealized_gain)
    overall_gain = q_money(total_realized_gain + total_unrealized_gain)

    absolute_return_pct = (
        q_pct((overall_gain / total_bought_capital) * HUNDRED)
        if total_bought_capital > ZERO
        else ZERO
    )

    annualized_return_pct = None
    if earliest_buy and total_bought_capital > ZERO:
        span_days = (date.today() - earliest_buy).days
        if span_days >= 30:
            ratio = float((total_bought_capital + overall_gain) / total_bought_capital)
            if ratio > 0:
                cagr = (ratio ** (365.0 / span_days) - 1.0) * 100.0
                if math.isfinite(cagr):
                    annualized_return_pct = q_pct(Decimal(str(cagr)))

    portfolio_xirr = None
    if all_xirr_flows and unpriced_count == 0:
        flows = list(all_xirr_flows)
        if total_portfolio_value > ZERO:
            flows.append((date.today(), total_portfolio_value))
        portfolio_xirr = compute_xirr(flows)

    portfolio_twr = compute_twr(valuations, all_txns)

    allocation_rows = []
    for a_type, val in sorted(
        allocation_by_type.items(), key=lambda x: x[1], reverse=True
    ):
        pct = (
            q_pct((val / total_portfolio_value) * HUNDRED)
            if total_portfolio_value > ZERO
            else ZERO
        )
        allocation_rows.append(
            {"asset_type": a_type, "value": q_money(val), "pct": pct}
        )

    for h in holdings:
        if total_portfolio_value > ZERO and h["current_value"] is not None:
            val_u = _in_user_currency(h["current_value"], h["currency"])
            h["weight_pct"] = q_pct((val_u / total_portfolio_value) * HUNDRED)
        else:
            h["weight_pct"] = ZERO

    priced_active = [
        h for h in holdings if h["units"] > ZERO and h["current_value"] is not None
    ]
    priced_active.sort(key=lambda h: h["return_pct"], reverse=True)
    best_performer = priced_active[0] if priced_active else None
    worst_performer = priced_active[-1] if len(priced_active) >= 2 else None
    top_concentration = (
        max(priced_active, key=lambda h: h["weight_pct"]) if priced_active else None
    )

    sorted_months = sorted(monthly_flows.keys())
    monthly_history = [
        {
            "month": m,
            "label": datetime.strptime(m, "%Y-%m").strftime("%b %Y"),
            "buy": float(q_money(monthly_flows[m]["buy"])),
            "sell": float(q_money(monthly_flows[m]["sell"])),
            "income": float(q_money(monthly_flows[m]["income"])),
        }
        for m in sorted_months[-12:]
    ]

    active_method = (
        selected_portfolio.cost_basis_method
        if selected_portfolio
        else (portfolios[0].cost_basis_method if portfolios else "FIFO")
    )
    methodology = WAC_METHODOLOGY if active_method == "WAC" else FIFO_METHODOLOGY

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

    portfolio_summaries = []
    inv_val_by_port = defaultdict(Decimal)
    cost_basis_by_port = defaultdict(Decimal)
    unpriced_by_port = defaultdict(int)
    stale_by_port = defaultdict(int)
    for h in holdings:
        cost_basis_by_port[h["portfolio_id"]] += _in_user_currency(h["cost_basis"], h["currency"])
        if h["current_value"] is not None:
            inv_val_by_port[h["portfolio_id"]] += _in_user_currency(h["current_value"], h["currency"])
        elif h["units"] > ZERO:
            unpriced_by_port[h["portfolio_id"]] += 1
        if h["price_info"]["is_stale"]:
            stale_by_port[h["portfolio_id"]] += 1

    for port in portfolios:
        inv_u = q_money(inv_val_by_port[port.id])
        basis_u = q_money(cost_basis_by_port[port.id])
        raw_cash = max(ZERO, raw_cash_by_port[port.id])
        cash_u, fx_used = _in_user_currency_amt(raw_cash, port.base_currency)
        if fx_used:
            fx_converted_count += 1
        cash_u = q_money(cash_u)
        portfolio_summaries.append(
            {
                "id": port.id,
                "name": port.name,
                "currency": port.base_currency,
                "source_provider": getattr(port, "source_provider", None),
                "investments_value": float(inv_u),
                "cost_basis_value": float(basis_u),
                "cash_balance": float(cash_u),
                "total_value": float(q_money(inv_u + cash_u)),
                "unpriced_count": unpriced_by_port[port.id],
                "stale_count": stale_by_port[port.id],
            }
        )

    pos_query = ExternalPosition.query.filter_by(user_id=user_id)
    if selected_portfolio is not None:
        pos_query = pos_query.filter_by(portfolio_id=selected_portfolio.id)
    external_positions = pos_query.order_by(
        ExternalPosition.is_active.desc(), ExternalPosition.symbol.asc()
    ).all()

    fx_disclaimer = (
        f"Multi-currency figures converted to {user_currency} using static reference FX rates (estimated, not live market FX)."
        if fx_converted_count > 0
        else None
    )

    return {
        "portfolios": portfolios,
        "portfolio_summaries": portfolio_summaries,
        "selected_portfolio": selected_portfolio,
        "holdings": holdings,
        "external_positions": external_positions,
        "imported_holdings_count": sum(1 for h in holdings if h.get("source_provider") == "indmoney"),
        "ledger": list(reversed(filtered_ledger)),
        "incomes": active_incomes,
        "valuations": list(reversed(valuations)),
        "total_portfolio_value": total_portfolio_value,
        "total_invested_cost_basis": total_invested_cost_basis,
        "total_bought_capital": q_money(total_bought_capital),
        "total_realized_gain": total_realized_gain,
        "total_unrealized_gain": total_unrealized_gain,
        "overall_gain": overall_gain,
        "total_investment_income": q_money(total_investment_income),
        "total_tds": q_money(total_tds),
        "absolute_return_pct": absolute_return_pct,
        "annualized_return_pct": annualized_return_pct,
        "xirr_pct": portfolio_xirr,
        "twr_pct": portfolio_twr,
        "total_fees_taxes": q_money(total_fees_taxes),
        "portfolio_cash_balance": q_money(portfolio_cash_balance),
        "total_deposits": q_money(total_deposits),
        "total_withdrawals": q_money(total_withdrawals),
        "unpriced_cost_basis": q_money(unpriced_cost_basis),
        "stale_count": stale_count,
        "unpriced_count": unpriced_count,
        "fx_converted": fx_converted_count > 0,
        "fx_disclaimer": fx_disclaimer,
        "mixed_currencies": sorted(mixed_currencies),
        "allocation_rows": allocation_rows,
        "allocation_labels": [r["asset_type"] for r in allocation_rows],
        "allocation_values": [float(r["value"]) for r in allocation_rows],
        "monthly_history": monthly_history,
        "best_performer": best_performer,
        "worst_performer": worst_performer,
        "top_concentration": top_concentration,
        "observations": observations,
        "methodology": methodology,
        "active_method": active_method,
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
    """Generate factual, non-advisory portfolio observations."""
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
        fee_pct = q_pct((total_fees_taxes / total_bought_capital) * HUNDRED)
        notes.append(
            f"Cumulative brokerage fees & taxes: {sym}{q_money(total_fees_taxes):,.2f} ({fee_pct}% of deployed capital)."
        )

    if stale_count > 0:
        notes.append(
            f"{stale_count} holding(s) use stale cached quotes and should be refreshed or updated manually."
        )

    if unpriced_count > 0:
        notes.append(
            f"{unpriced_count} active holding(s) have no current price set and are excluded from market valuation."
        )

    return notes


def build_wealth_ai_context(dashboard_data: dict) -> dict:
    """Prepare structured, factual portfolio payload for AI explanation layer."""
    return {
        "disclaimer": (
            "Informational analysis only. Do not fabricate market data, "
            "issue automatic buy/sell instructions, or guarantee future returns."
        ),
        "fx_note": dashboard_data.get("fx_disclaimer"),
        "methodology": dashboard_data["methodology"],
        "totals": {
            "portfolio_market_value": str(dashboard_data["total_portfolio_value"]),
            "invested_cost_basis": str(dashboard_data["total_invested_cost_basis"]),
            "realized_gain": str(dashboard_data["total_realized_gain"]),
            "unrealized_gain": str(dashboard_data["total_unrealized_gain"]),
            "investment_income": str(dashboard_data["total_investment_income"]),
            "tds_recorded": str(dashboard_data["total_tds"]),
            "absolute_return_pct": str(dashboard_data["absolute_return_pct"]),
            "xirr_pct": (
                str(dashboard_data["xirr_pct"])
                if dashboard_data["xirr_pct"] is not None
                else None
            ),
            "twr_pct": (
                str(dashboard_data["twr_pct"])
                if dashboard_data["twr_pct"] is not None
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
                "price_source": h["price_info"]["source"],
                "price_as_of": h["price_info"]["as_of"],
            }
            for h in dashboard_data["holdings"]
            if h["units"] > ZERO
        ],
        "observations": dashboard_data["observations"],
    }
