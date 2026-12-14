import csv
from datetime import datetime
import io
import json
import math

from models import (
    ALL_NET_WORTH_BUCKETS,
    ASSET_BUCKETS,
    AssetValuation,
    BOND_CATEGORIES,
    BondDetails,
    Budget,
    Category,
    CORPORATE_ACTION_TYPES,
    COST_BASIS_METHODS,
    CorporateAction,
    FD_COMPOUNDING_FREQUENCIES,
    FixedDepositDetails,
    Goal,
    INVESTMENT_ASSET_TYPES,
    INVESTMENT_TXN_TYPES,
    InvestmentAsset,
    InvestmentIncome,
    InvestmentLot,
    InvestmentTransaction,
    NetWorthAccount,
    NetWorthSnapshot,
    PAYMENT_METHODS,
    Portfolio,
    RECURRING_FREQUENCIES,
    RecurringPayment,
    Transaction,
    db,
)
from services.analytics import parse_date_safe
from services.smart import suggest_category
from services.wealth import (
    ZERO,
    get_or_create_canonical_instrument,
    q_money,
    q_units,
    rebuild_asset_lots,
    to_decimal,
)


def _safe_csv_cell(value) -> str:
    """Neutralize spreadsheet formula-injection prefixes (=, +, -, @, tab, CR)."""
    s = "" if value is None else str(value)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def export_transactions_csv(transactions) -> str:
    """Serialize transactions to a CSV string."""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        ["date", "description", "amount", "category", "type", "payment_method"]
    )
    for txn in transactions:
        writer.writerow(
            [
                _safe_csv_cell(txn.date),
                _safe_csv_cell(txn.description),
                f"{float(txn.amount):.2f}",
                _safe_csv_cell(txn.category),
                _safe_csv_cell(txn.type),
                _safe_csv_cell(getattr(txn, "payment_method", "Other") or "Other"),
            ]
        )
    return output.getvalue()


def export_period_summary_csv(
    analytics: dict, category_comparison: list, start_date: str, end_date: str
) -> str:
    """Export analytical summary, category comparison, and monthly savings history as CSV."""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Section", "Label", "Primary Value", "Secondary Value", "Notes"])
    writer.writerow(
        [
            "Summary",
            f"Period ({start_date or 'Start'} to {end_date or 'Latest'})",
            f"Income: {analytics['period_income']:.2f}",
            f"Expense: {analytics['period_expense']:.2f}",
            f"Savings: {analytics['period_savings']:.2f} ({analytics['savings_rate']}%)",
        ]
    )
    writer.writerow([])
    writer.writerow(["Category", "Selected Period", "Previous Period", "Delta", "Delta %"])
    for row in category_comparison:
        writer.writerow(
            [
                _safe_csv_cell(row["category"]),
                f"{row['current']:.2f}",
                f"{row['previous']:.2f}",
                f"{row['delta']:.2f}",
                f"{row['delta_pct']}%" if row["delta_pct"] is not None else "N/A",
            ]
        )
    writer.writerow([])
    writer.writerow(["Month", "Income", "Expense", "Savings", "MoM Expense Delta %"])
    for m in analytics.get("monthly_comparison", []):
        writer.writerow(
            [
                m["month"],
                f"{m['income']:.2f}",
                f"{m['expense']:.2f}",
                f"{m['savings']:.2f}",
                f"{m['delta_pct']}%" if m["delta_pct"] is not None else "N/A",
            ]
        )
    return output.getvalue()


def import_transactions_csv(
    raw_bytes: bytes,
    user_id: int,
    allowed_categories,
    user_history=None,
):
    """Validate ALL CSV rows before committing any records to the database."""
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], ["File must be UTF-8 encoded CSV."], 0

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return [], ["CSV file is empty or missing headers."], 0

    normalized_fields = {f.strip().lower(): f for f in reader.fieldnames if f}
    required = {"date", "description", "amount"}
    missing = required - set(normalized_fields.keys())
    if missing:
        return (
            [],
            [f"Missing required CSV column(s): {', '.join(sorted(missing))}."],
            0,
        )

    staged = []
    errors = []
    skipped = 0
    allowed_cat_map = {c.lower(): c for c in allowed_categories}
    allowed_method_map = {m.lower(): m for m in PAYMENT_METHODS}

    for idx, row in enumerate(reader, start=2):
        def _val(col: str) -> str:
            key = normalized_fields.get(col)
            return (row.get(key) or "").strip() if key else ""

        date_str = _val("date")
        description = _val("description")
        raw_amount = _val("amount")
        raw_type = _val("type").title() or "Expense"
        raw_cat = _val("category")
        raw_method = _val("payment_method")

        if not date_str and not description and not raw_amount:
            skipped += 1
            continue

        if not parse_date_safe(date_str):
            errors.append(f"Row {idx}: invalid date '{date_str}' (expected YYYY-MM-DD).")
            skipped += 1
            continue

        if not description or len(description) > 100:
            errors.append(f"Row {idx}: description must be 1–100 characters.")
            skipped += 1
            continue

        try:
            amount = float(raw_amount)
        except ValueError:
            errors.append(f"Row {idx}: invalid amount '{raw_amount}'.")
            skipped += 1
            continue

        if not math.isfinite(amount) or amount <= 0:
            errors.append(f"Row {idx}: amount must be positive.")
            skipped += 1
            continue

        if raw_type not in ("Income", "Expense"):
            errors.append(f"Row {idx}: invalid type '{raw_type}' (expected Income or Expense).")
            skipped += 1
            continue

        if raw_cat:
            category = allowed_cat_map.get(raw_cat.lower(), raw_cat[:50])
        else:
            category, _, _ = suggest_category(
                description,
                txn_type=raw_type,
                user_history=user_history,
                available_categories=allowed_categories,
            )

        payment_method = allowed_method_map.get(raw_method.lower(), "Other")

        staged.append(
            Transaction(
                user_id=user_id,
                description=description,
                amount=round(amount, 2),
                category=category,
                type=raw_type,
                date=date_str[:10],
                payment_method=payment_method,
            )
        )

    # Atomic validation rule: commit nothing if any row failed validation
    if errors:
        return [], errors, skipped

    if staged:
        db.session.add_all(staged)
        db.session.commit()

    return staged, [], skipped


def export_account_profile_json(user, entitlements: dict, subscription_events=None) -> dict:
    """Export non-sensitive account, preference, and subscription metadata."""
    return {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "account": {
            "username": user.username,
            "display_name": user.display_name,
            "email": user.email,
            "email_verified": bool(user.email_verified),
            "country": user.country,
            "currency": user.currency,
            "timezone": user.timezone,
            "monthly_income_target": float(user.monthly_income_target or 0.0),
            "onboarding_completed": bool(user.onboarding_completed),
            "privacy_analytics_opt_in": bool(user.privacy_analytics_opt_in),
            "data_retention_days": int(user.data_retention_days or 0),
            "created_at": user.created_at,
            "last_login_at": user.last_login_at,
        },
        "subscription": {
            "plan": entitlements.get("plan_code"),
            "status": entitlements.get("status"),
            "started_at": entitlements.get("started_at"),
            "ends_at": entitlements.get("ends_at"),
            "provider": entitlements.get("provider"),
        },
        "subscription_history": [
            {
                "from_plan": ev.from_plan,
                "to_plan": ev.to_plan,
                "event_type": ev.event_type,
                "provider": ev.provider,
                "notes": ev.notes,
                "created_at": ev.created_at,
            }
            for ev in (subscription_events or [])
        ],
    }


def export_user_backup_json(
    user,
    transactions,
    categories,
    budgets,
    goals,
    recurring_payments=None,
    net_worth_accounts=None,
    net_worth_snapshots=None,
    wealth_data=None,
) -> dict:
    """Create a portable JSON backup of a user's entire financial workspace."""
    w = wealth_data or {}
    return {
        "app": "ExpenseTracker",
        "version": 3,
        "schema_revision": "phase3b",
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "username": user.username,
        "categories": [
            {"name": c.name, "kind": c.kind, "color": c.color} for c in categories
        ],
        "budgets": [
            {
                "month": b.month,
                "category": b.category,
                "limit_amount": float(b.limit_amount),
            }
            for b in budgets
        ],
        "goals": [
            {
                "title": g.title,
                "target_amount": float(g.target_amount),
                "saved_amount": float(g.saved_amount),
                "target_date": g.target_date,
                "created_at": g.created_at,
            }
            for g in goals
        ],
        "transactions": [
            {
                "date": t.date,
                "description": t.description,
                "amount": float(t.amount),
                "category": t.category,
                "type": t.type,
                "payment_method": getattr(t, "payment_method", "Other") or "Other",
            }
            for t in transactions
        ],
        "recurring_payments": [
            {
                "title": r.title,
                "amount": float(r.amount),
                "category": r.category,
                "type": r.type,
                "payment_method": r.payment_method,
                "frequency": r.frequency,
                "next_due_date": r.next_due_date,
                "last_paid_date": r.last_paid_date,
                "is_subscription": bool(r.is_subscription),
                "active": bool(r.active),
            }
            for r in (recurring_payments or [])
        ],
        "net_worth_accounts": [
            {
                "name": a.name,
                "bucket": a.bucket,
                "kind": a.kind,
                "balance": float(a.balance),
                "notes": a.notes,
            }
            for a in (net_worth_accounts or [])
        ],
        "net_worth_snapshots": [
            {
                "month": s.month,
                "total_assets": float(s.total_assets),
                "total_liabilities": float(s.total_liabilities),
                "net_worth": float(s.net_worth),
            }
            for s in (net_worth_snapshots or [])
        ],
        "portfolios": [
            {
                "name": p.name,
                "description": p.description,
                "base_currency": p.base_currency,
                "cost_basis_method": p.cost_basis_method,
            }
            for p in w.get("portfolios", [])
        ],
        "investment_assets": [
            {
                "portfolio_name": w.get("portfolio_names", {}).get(a.portfolio_id, "Core Portfolio"),
                "symbol": a.symbol,
                "name": a.name,
                "asset_type": a.asset_type,
                "exchange": a.exchange,
                "currency": a.currency,
                "isin": a.isin,
                "amfi_code": a.amfi_code,
                "manual_price": str(a.manual_price) if a.manual_price is not None else None,
                "manual_price_updated_at": a.manual_price_updated_at,
                "notes": a.notes,
            }
            for a in w.get("assets", [])
        ],
        "fixed_deposits": [
            {
                "asset_symbol": w.get("asset_symbols", {}).get(fd.asset_id),
                "bank_name": fd.bank_name,
                "principal": str(fd.principal),
                "interest_rate": str(fd.interest_rate),
                "compounding_frequency": fd.compounding_frequency,
                "payout_type": fd.payout_type,
                "start_date": fd.start_date,
                "maturity_date": fd.maturity_date,
                "premature_closed": bool(fd.premature_closed),
                "premature_close_date": fd.premature_close_date,
                "premature_payout_amount": (
                    str(fd.premature_payout_amount)
                    if fd.premature_payout_amount is not None
                    else None
                ),
                "tds_deducted": str(fd.tds_deducted or 0),
            }
            for fd in w.get("fixed_deposits", [])
        ],
        "bonds": [
            {
                "asset_symbol": w.get("asset_symbols", {}).get(b.asset_id),
                "bond_category": b.bond_category,
                "issuer": b.issuer,
                "face_value": str(b.face_value),
                "coupon_rate": str(b.coupon_rate),
                "coupon_frequency": b.coupon_frequency,
                "issue_date": b.issue_date,
                "maturity_date": b.maturity_date,
                "isin": b.isin,
                "rbi_reference_note": b.rbi_reference_note,
            }
            for b in w.get("bonds", [])
        ],
        "corporate_actions": [
            {
                "asset_symbol": w.get("asset_symbols", {}).get(ca.asset_id),
                "action_type": ca.action_type,
                "ratio_numerator": str(ca.ratio_numerator),
                "ratio_denominator": str(ca.ratio_denominator),
                "ex_date": ca.ex_date,
                "notes": ca.notes,
            }
            for ca in w.get("corporate_actions", [])
        ],
        "investment_transactions": [
            {
                "portfolio_name": w.get("portfolio_names", {}).get(t.portfolio_id, "Core Portfolio"),
                "asset_symbol": w.get("asset_symbols", {}).get(t.asset_id) if t.asset_id else None,
                "txn_type": t.txn_type,
                "units": str(t.units),
                "price_per_unit": str(t.price_per_unit),
                "fees": str(t.fees or 0),
                "taxes": str(t.taxes or 0),
                "txn_date": t.txn_date,
                "notes": t.notes,
                "is_voided": bool(t.is_voided),
                "correction_reason": t.correction_reason,
            }
            for t in w.get("txns", [])
        ],
        "asset_valuations": [
            {
                "portfolio_name": w.get("portfolio_names", {}).get(v.portfolio_id) if v.portfolio_id else None,
                "asset_symbol": w.get("asset_symbols", {}).get(v.asset_id) if v.asset_id else None,
                "valuation_date": v.valuation_date,
                "market_value": str(v.market_value),
                "source": v.source,
                "notes": v.notes,
            }
            for v in w.get("valuations", [])
        ],
    }


def restore_user_backup_json(
    raw_bytes: bytes, user_id: int, replace_existing: bool = False
):
    """Validate and restore a JSON backup strictly scoped to the authenticated user."""
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "Invalid JSON backup file."

    if not isinstance(data, dict) or "transactions" not in data:
        return None, "Backup format not recognized."

    try:
        if replace_existing:
            InvestmentIncome.query.filter_by(user_id=user_id).delete()
            AssetValuation.query.filter_by(user_id=user_id).delete()
            CorporateAction.query.filter_by(user_id=user_id).delete()
            BondDetails.query.filter_by(user_id=user_id).delete()
            FixedDepositDetails.query.filter_by(user_id=user_id).delete()
            InvestmentLot.query.filter_by(user_id=user_id).delete()
            InvestmentTransaction.query.filter_by(user_id=user_id).delete()
            InvestmentAsset.query.filter_by(user_id=user_id).delete()
            Portfolio.query.filter_by(user_id=user_id).delete()
            Transaction.query.filter_by(user_id=user_id).delete()
            Budget.query.filter_by(user_id=user_id).delete()
            Goal.query.filter_by(user_id=user_id).delete()
            Category.query.filter_by(user_id=user_id).delete()
            RecurringPayment.query.filter_by(user_id=user_id).delete()
            NetWorthAccount.query.filter_by(user_id=user_id).delete()
            NetWorthSnapshot.query.filter_by(user_id=user_id).delete()

        existing_cats = {
            c.name.lower() for c in Category.query.filter_by(user_id=user_id).all()
        }
        existing_budgets = {
            (b.month, b.category.lower()): b
            for b in Budget.query.filter_by(user_id=user_id).all()
        }
        existing_snaps = {
            s.month: s for s in NetWorthSnapshot.query.filter_by(user_id=user_id).all()
        }

        counts = {
            "categories": 0,
            "budgets": 0,
            "goals": 0,
            "transactions": 0,
            "recurring_payments": 0,
            "net_worth_accounts": 0,
        }

        for item in data.get("categories", []):
            name = str(item.get("name", "")).strip()[:50]
            if name and name.lower() not in existing_cats:
                db.session.add(
                    Category(
                        user_id=user_id,
                        name=name,
                        kind=str(item.get("kind", "Expense"))[:20],
                        color=str(item.get("color", "#6366f1"))[:20],
                    )
                )
                existing_cats.add(name.lower())
                counts["categories"] += 1

        for item in data.get("budgets", []):
            month = str(item.get("month", "")).strip()[:7]
            cat = str(item.get("category", "")).strip()[:50]
            limit_amt = float(item.get("limit_amount", 0))
            if (
                len(month) == 7
                and parse_date_safe(f"{month}-01")
                and cat
                and math.isfinite(limit_amt)
                and limit_amt > 0
            ):
                key = (month, cat.lower())
                if key in existing_budgets:
                    existing_budgets[key].limit_amount = round(limit_amt, 2)
                else:
                    db.session.add(
                        Budget(
                            user_id=user_id,
                            month=month,
                            category=cat,
                            limit_amount=round(limit_amt, 2),
                        )
                    )
                counts["budgets"] += 1

        for item in data.get("goals", []):
            title = str(item.get("title", "")).strip()[:80]
            target_amt = float(item.get("target_amount", 0))
            saved_amt = max(float(item.get("saved_amount", 0)), 0.0)
            target_date = str(item.get("target_date", "")).strip()[:10]
            if (
                title
                and math.isfinite(target_amt)
                and target_amt > 0
                and math.isfinite(saved_amt)
                and parse_date_safe(target_date)
            ):
                db.session.add(
                    Goal(
                        user_id=user_id,
                        title=title,
                        target_amount=round(target_amt, 2),
                        saved_amount=round(saved_amt, 2),
                        target_date=target_date,
                    )
                )
                counts["goals"] += 1

        for item in data.get("transactions", []):
            desc = str(item.get("description", "")).strip()[:100]
            amt = float(item.get("amount", 0))
            date_str = str(item.get("date", "")).strip()[:10]
            txn_type = str(item.get("type", "Expense")).strip()
            cat = str(item.get("category", "Other")).strip()[:50] or "Other"
            method = str(item.get("payment_method", "Other")).strip()[:30] or "Other"
            if txn_type not in ("Income", "Expense"):
                txn_type = "Expense"
            if desc and math.isfinite(amt) and amt > 0 and parse_date_safe(date_str):
                db.session.add(
                    Transaction(
                        user_id=user_id,
                        description=desc,
                        amount=round(amt, 2),
                        category=cat,
                        type=txn_type,
                        date=date_str,
                        payment_method=method,
                    )
                )
                counts["transactions"] += 1

        for item in data.get("recurring_payments", []):
            title = str(item.get("title", "")).strip()[:100]
            amt = float(item.get("amount", 0))
            due = str(item.get("next_due_date", "")).strip()[:10]
            freq = str(item.get("frequency", "monthly")).strip().lower()
            if freq not in RECURRING_FREQUENCIES:
                freq = "monthly"
            rtype = str(item.get("type", "Expense")).strip()
            if rtype not in ("Income", "Expense"):
                rtype = "Expense"
            if title and math.isfinite(amt) and amt > 0 and parse_date_safe(due):
                db.session.add(
                    RecurringPayment(
                        user_id=user_id,
                        title=title,
                        amount=round(amt, 2),
                        category=str(item.get("category", "Bills")).strip()[:50]
                        or "Bills",
                        type=rtype,
                        payment_method=str(item.get("payment_method", "UPI")).strip()[:30]
                        or "UPI",
                        frequency=freq,
                        next_due_date=due,
                        last_paid_date=item.get("last_paid_date"),
                        is_subscription=bool(item.get("is_subscription", False)),
                        active=bool(item.get("active", True)),
                    )
                )
                counts["recurring_payments"] += 1

        for item in data.get("net_worth_accounts", []):
            name = str(item.get("name", "")).strip()[:80]
            bucket = str(item.get("bucket", "Other Assets")).strip()[:40]
            if bucket not in ALL_NET_WORTH_BUCKETS:
                bucket = "Other Assets"
            kind = "Asset" if bucket in ASSET_BUCKETS else "Liability"
            bal = float(item.get("balance", 0))
            if name and math.isfinite(bal) and bal >= 0:
                db.session.add(
                    NetWorthAccount(
                        user_id=user_id,
                        name=name,
                        bucket=bucket,
                        kind=kind,
                        balance=round(bal, 2),
                        notes=str(item.get("notes", "")).strip()[:160],
                    )
                )
                counts["net_worth_accounts"] += 1

        for item in data.get("net_worth_snapshots", []):
            month = str(item.get("month", "")).strip()[:7]
            assets = float(item.get("total_assets", 0))
            liab = float(item.get("total_liabilities", 0))
            nw = float(item.get("net_worth", assets - liab))
            if (
                len(month) == 7
                and parse_date_safe(f"{month}-01")
                and all(math.isfinite(v) for v in (assets, liab, nw))
            ):
                if month in existing_snaps:
                    existing_snaps[month].total_assets = round(assets, 2)
                    existing_snaps[month].total_liabilities = round(liab, 2)
                    existing_snaps[month].net_worth = round(nw, 2)
                else:
                    db.session.add(
                        NetWorthSnapshot(
                            user_id=user_id,
                            month=month,
                            total_assets=round(assets, 2),
                            total_liabilities=round(liab, 2),
                            net_worth=round(nw, 2),
                        )
                    )

        # Restore wealth portfolios, assets, details, corporate actions & investment ledger (scoped strictly to user_id)
        port_map = {
            p.name: p for p in Portfolio.query.filter_by(user_id=user_id).all()
        }
        for item in data.get("portfolios", []):
            pname = str(item.get("name", "")).strip()[:80]
            if not pname or pname in port_map:
                continue
            method = str(item.get("cost_basis_method", "FIFO")).strip().upper()
            if method not in COST_BASIS_METHODS:
                method = "FIFO"
            port = Portfolio(
                user_id=user_id,
                name=pname,
                description=str(item.get("description", "")).strip()[:200],
                base_currency=str(item.get("base_currency", "INR")).strip().upper()[:10] or "INR",
                cost_basis_method=method,
            )
            db.session.add(port)
            db.session.flush()
            port_map[pname] = port

        asset_by_sym = {
            a.symbol: a for a in InvestmentAsset.query.filter_by(user_id=user_id).all()
        }
        restored_assets = []
        for item in data.get("investment_assets", []):
            sym = str(item.get("symbol", "")).strip().upper()[:40]
            aname = str(item.get("name", "")).strip()[:120]
            pname = str(item.get("portfolio_name", "Core Portfolio")).strip()[:80] or "Core Portfolio"
            if not sym or not aname:
                continue
            port = port_map.get(pname)
            if port is None:
                port = Portfolio(user_id=user_id, name=pname, base_currency="INR", cost_basis_method="FIFO")
                db.session.add(port)
                db.session.flush()
                port_map[pname] = port
            existing_a = InvestmentAsset.query.filter_by(portfolio_id=port.id, symbol=sym).first()
            if existing_a:
                asset_by_sym[sym] = existing_a
                continue
            atype = str(item.get("asset_type", "Other")).strip()
            if atype not in INVESTMENT_ASSET_TYPES:
                atype = "Other"
            exch = str(item.get("exchange", "NSE")).strip().upper()[:30] or "NSE"
            cur = str(item.get("currency", port.base_currency)).strip().upper()[:10] or "INR"
            isin = str(item.get("isin") or "").strip().upper()[:30] or None
            amfi = str(item.get("amfi_code") or "").strip()[:30] or None
            inst = get_or_create_canonical_instrument(sym, aname, atype, exch, cur, isin=isin, amfi_code=amfi)
            mp_raw = item.get("manual_price")
            mp_val = to_decimal(mp_raw, default=None) if mp_raw is not None else None
            new_a = InvestmentAsset(
                user_id=user_id,
                portfolio_id=port.id,
                instrument_id=inst.id,
                symbol=sym,
                name=aname,
                asset_type=atype,
                exchange=exch,
                currency=cur,
                isin=isin,
                amfi_code=amfi,
                manual_price=q_units(mp_val) if mp_val and mp_val > ZERO else None,
                manual_price_updated_at=item.get("manual_price_updated_at"),
                notes=str(item.get("notes", "")).strip()[:200],
            )
            db.session.add(new_a)
            db.session.flush()
            asset_by_sym[sym] = new_a
            restored_assets.append(new_a)

        for item in data.get("fixed_deposits", []):
            a_obj = asset_by_sym.get(str(item.get("asset_symbol") or "").upper())
            if a_obj and not FixedDepositDetails.query.filter_by(asset_id=a_obj.id).first():
                comp = str(item.get("compounding_frequency", "quarterly")).lower()
                if comp not in FD_COMPOUNDING_FREQUENCIES:
                    comp = "quarterly"
                db.session.add(
                    FixedDepositDetails(
                        user_id=user_id,
                        asset_id=a_obj.id,
                        bank_name=str(item.get("bank_name", a_obj.name))[:100],
                        principal=to_decimal(item.get("principal")),
                        interest_rate=to_decimal(item.get("interest_rate")),
                        compounding_frequency=comp,
                        payout_type=str(item.get("payout_type", "cumulative"))[:20],
                        start_date=str(item.get("start_date", ""))[:10],
                        maturity_date=str(item.get("maturity_date", ""))[:10],
                        premature_closed=bool(item.get("premature_closed", False)),
                        premature_close_date=item.get("premature_close_date"),
                        premature_payout_amount=(
                            to_decimal(item.get("premature_payout_amount"))
                            if item.get("premature_payout_amount") is not None
                            else None
                        ),
                        tds_deducted=to_decimal(item.get("tds_deducted", 0)),
                    )
                )

        for item in data.get("bonds", []):
            a_obj = asset_by_sym.get(str(item.get("asset_symbol") or "").upper())
            if a_obj and not BondDetails.query.filter_by(asset_id=a_obj.id).first():
                bcat = str(item.get("bond_category", "Government Security"))
                if bcat not in BOND_CATEGORIES:
                    bcat = "Government Security"
                db.session.add(
                    BondDetails(
                        user_id=user_id,
                        asset_id=a_obj.id,
                        bond_category=bcat,
                        issuer=str(item.get("issuer", "Government of India"))[:120],
                        face_value=to_decimal(item.get("face_value"), to_decimal("1000")),
                        coupon_rate=to_decimal(item.get("coupon_rate")),
                        coupon_frequency=str(item.get("coupon_frequency", "semi_annual"))[:20],
                        issue_date=item.get("issue_date"),
                        maturity_date=str(item.get("maturity_date", ""))[:10],
                        isin=item.get("isin"),
                        rbi_reference_note=str(item.get("rbi_reference_note", ""))[:200],
                    )
                )

        for item in data.get("corporate_actions", []):
            a_obj = asset_by_sym.get(str(item.get("asset_symbol") or "").upper())
            atype = str(item.get("action_type", "")).upper()
            ex_d = str(item.get("ex_date", ""))[:10]
            if a_obj and atype in CORPORATE_ACTION_TYPES and parse_date_safe(ex_d):
                if not CorporateAction.query.filter_by(user_id=user_id, asset_id=a_obj.id, action_type=atype, ex_date=ex_d).first():
                    db.session.add(
                        CorporateAction(
                            user_id=user_id,
                            asset_id=a_obj.id,
                            instrument_id=a_obj.instrument_id,
                            action_type=atype,
                            ratio_numerator=to_decimal(item.get("ratio_numerator"), to_decimal("1")),
                            ratio_denominator=to_decimal(item.get("ratio_denominator"), to_decimal("1")),
                            ex_date=ex_d,
                            notes=str(item.get("notes", ""))[:200],
                        )
                    )

        for item in data.get("investment_transactions", []):
            ttype = str(item.get("txn_type", "")).upper()
            tdate = str(item.get("txn_date", ""))[:10]
            if ttype not in INVESTMENT_TXN_TYPES or not parse_date_safe(tdate):
                continue
            pname = str(item.get("portfolio_name", "Core Portfolio")).strip()[:80] or "Core Portfolio"
            port = port_map.get(pname)
            if port is None:
                port = Portfolio(user_id=user_id, name=pname, base_currency="INR", cost_basis_method="FIFO")
                db.session.add(port)
                db.session.flush()
                port_map[pname] = port
            sym_key = item.get("asset_symbol")
            a_obj = asset_by_sym.get(str(sym_key).upper()) if sym_key else None
            db.session.add(
                InvestmentTransaction(
                    user_id=user_id,
                    portfolio_id=port.id,
                    asset_id=a_obj.id if a_obj else None,
                    instrument_id=a_obj.instrument_id if a_obj else None,
                    txn_type=ttype,
                    units=q_units(to_decimal(item.get("units", 0))),
                    price_per_unit=q_units(to_decimal(item.get("price_per_unit", 0))),
                    fees=to_decimal(item.get("fees", 0)),
                    taxes=to_decimal(item.get("taxes", 0)),
                    txn_date=tdate,
                    notes=str(item.get("notes", ""))[:200],
                    is_voided=bool(item.get("is_voided", False)),
                    correction_reason=item.get("correction_reason"),
                )
            )

        for item in data.get("asset_valuations", []):
            vdate = str(item.get("valuation_date", ""))[:10]
            if not parse_date_safe(vdate):
                continue
            pname = item.get("portfolio_name")
            port = port_map.get(str(pname)) if pname else None
            sym_key = item.get("asset_symbol")
            a_obj = asset_by_sym.get(str(sym_key).upper()) if sym_key else None
            db.session.add(
                AssetValuation(
                    user_id=user_id,
                    portfolio_id=port.id if port else (a_obj.portfolio_id if a_obj else None),
                    asset_id=a_obj.id if a_obj else None,
                    instrument_id=a_obj.instrument_id if a_obj else None,
                    valuation_date=vdate,
                    market_value=q_money(to_decimal(item.get("market_value", 0))),
                    source=str(item.get("source", "Restored Valuation"))[:60],
                    notes=str(item.get("notes", ""))[:200],
                )
            )

        db.session.commit()
        for a_obj in restored_assets:
            p_obj = db.session.get(Portfolio, a_obj.portfolio_id)
            rebuild_asset_lots(a_obj, method=p_obj.cost_basis_method if p_obj else "FIFO")
        return counts, None
    except (TypeError, ValueError) as exc:
        db.session.rollback()
        return None, f"Failed to restore backup: {exc}"
