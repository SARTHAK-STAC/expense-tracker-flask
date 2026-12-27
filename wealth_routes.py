from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import urlsplit

from flask import (
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from models import (
    AssetValuation,
    BOND_CATEGORIES,
    BondDetails,
    CORPORATE_ACTION_TYPES,
    COST_BASIS_METHODS,
    CorporateAction,
    FD_COMPOUNDING_FREQUENCIES,
    FixedDepositDetails,
    INVESTMENT_ASSET_TYPES,
    INVESTMENT_TXN_TYPES,
    InvestmentAsset,
    InvestmentIncome,
    InvestmentLot,
    InvestmentTransaction,
    NetWorthAccount,
    Portfolio,
    db,
)
from services.analytics import parse_date_safe
from services.currency import SUPPORTED_CURRENCIES
from services.indstocks_client import INDstocksError
from services.indstocks_sync import (
    disconnect_indmoney,
    generate_indmoney_token,
    get_indmoney_status_summary,
    save_indmoney_credentials,
    sync_indmoney_portfolio,
)
from services.market_data import MarketDataService
from services.net_worth import upsert_current_snapshot
from services.wealth import (
    ONE,
    ZERO,
    build_wealth_ai_context,
    check_asset_ledger_sequence,
    compute_wealth_dashboard,
    get_or_create_canonical_instrument,
    q_money,
    q_units,
    rebuild_asset_lots,
    to_decimal,
)


def register_wealth_routes(app, login_required, require_entitlement):
    """Register all Wealth Management Engine routes."""

    def _sync_net_worth_snapshot(user_id: int, user_currency: str = "INR"):
        accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        upsert_current_snapshot(user_id, accounts, user_currency=user_currency)

    def _get_or_create_default_portfolio(user_id: int, currency: str) -> Portfolio:
        existing = (
            Portfolio.query.filter_by(user_id=user_id, source_provider=None)
            .order_by(Portfolio.id.asc())
            .first()
        )
        if existing:
            return existing
        port = Portfolio(
            user_id=user_id,
            name="Core Portfolio",
            description="Default investment portfolio",
            base_currency=currency,
            cost_basis_method="FIFO",
        )
        db.session.add(port)
        db.session.commit()
        return port

    @app.route("/wealth")
    @login_required
    def wealth_page():
        user = g.current_user
        user_id = user.id
        raw_port_id = (request.args.get("portfolio_id") or "").strip()
        portfolio_id = int(raw_port_id) if raw_port_id.isdigit() else None
        period = (request.args.get("period") or "all").strip().lower()
        start_date = (request.args.get("start_date") or "").strip()
        end_date = (request.args.get("end_date") or "").strip()
        asset_class_filter = (request.args.get("asset_class") or "").strip()

        if start_date and not parse_date_safe(start_date):
            start_date = ""
        if end_date and not parse_date_safe(end_date):
            end_date = ""

        dash = compute_wealth_dashboard(
            user_id=user_id,
            portfolio_id=portfolio_id,
            period=period,
            start_date=start_date or None,
            end_date=end_date or None,
            user_currency=user.currency or "INR",
        )

        # Canonical SGB holdings can be viewed in both Bond and Gold views without duplication
        visible_holdings = dash["holdings"]
        if asset_class_filter == "Gold":
            visible_holdings = [
                h for h in visible_holdings if h["asset_type"] in ("Gold", "SGB")
            ]
        elif asset_class_filter == "Bonds":
            visible_holdings = [
                h
                for h in visible_holdings
                if h["asset_type"]
                in ("Government Bond", "Corporate Bond", "Treasury Bill", "SDL", "SGB")
            ]
        elif asset_class_filter in INVESTMENT_ASSET_TYPES:
            visible_holdings = [
                h for h in visible_holdings if h["asset_type"] == asset_class_filter
            ]

        asset_map = {h["id"]: h["asset"] for h in dash["holdings"]}
        open_lots = (
            InvestmentLot.query.filter_by(user_id=user_id, status="OPEN")
            .order_by(InvestmentLot.acquired_date.asc())
            .all()
        )
        indmoney_status = get_indmoney_status_summary(
            user_id, config=current_app.config
        )
        return render_template(
            "wealth.html",
            active_page="wealth",
            dash=dash,
            visible_holdings=visible_holdings,
            open_lots=open_lots,
            asset_map=asset_map,
            indmoney_status=indmoney_status,
            asset_types=INVESTMENT_ASSET_TYPES,
            txn_types=INVESTMENT_TXN_TYPES,
            cost_basis_methods=COST_BASIS_METHODS,
            corporate_action_types=CORPORATE_ACTION_TYPES,
            selected_portfolio_id=portfolio_id,
            period=period,
            asset_class_filter=asset_class_filter,
            start_date=start_date,
            end_date=end_date,
            today=date.today().strftime("%Y-%m-%d"),
        )

    @app.route("/wealth/portfolios/add", methods=["POST"])
    @login_required
    def add_portfolio():
        user = g.current_user
        name = (request.form.get("name") or "").strip()[:80]
        description = (request.form.get("description") or "").strip()[:200]
        currency = (request.form.get("base_currency") or user.currency or "INR").strip().upper()
        method = (request.form.get("cost_basis_method") or "FIFO").strip().upper()

        if not name:
            flash("Portfolio name is required.", "error")
            return redirect(url_for("wealth_page"))
        if currency not in SUPPORTED_CURRENCIES:
            currency = user.currency or "INR"
        if method not in COST_BASIS_METHODS:
            method = "FIFO"

        if Portfolio.query.filter_by(user_id=user.id, name=name).first():
            flash(f"Portfolio '{name}' already exists.", "error")
            return redirect(url_for("wealth_page"))

        port = Portfolio(
            user_id=user.id,
            name=name,
            description=description,
            base_currency=currency,
            cost_basis_method=method,
        )
        db.session.add(port)
        db.session.commit()
        flash(f"Created portfolio '{name}' ({method}).", "success")
        return redirect(url_for("wealth_page", portfolio_id=port.id))

    @app.route("/wealth/assets/add", methods=["POST"])
    @login_required
    def add_investment_asset():
        user = g.current_user
        user_id = user.id
        raw_port_id = (request.form.get("portfolio_id") or "").strip()
        if raw_port_id.isdigit():
            portfolio = Portfolio.query.filter_by(
                id=int(raw_port_id), user_id=user_id
            ).first()
            if portfolio is None:
                abort(404)
        else:
            portfolio = _get_or_create_default_portfolio(
                user_id, user.currency or "INR"
            )

        symbol = (request.form.get("symbol") or "").strip().upper()[:40]
        name = (request.form.get("name") or "").strip()[:120]
        asset_type = (request.form.get("asset_type") or "Stock").strip()
        exchange = (request.form.get("exchange") or "NSE").strip().upper()[:30]
        currency = (request.form.get("currency") or portfolio.base_currency or "INR").strip().upper()
        isin = (request.form.get("isin") or "").strip().upper()[:30] or None
        amfi_code = (request.form.get("amfi_code") or "").strip()[:30] or None
        raw_manual = (request.form.get("manual_price") or "").strip()
        notes = (request.form.get("notes") or "").strip()[:200]

        if not symbol or not name:
            flash("Asset symbol and name are required.", "error")
            return redirect(url_for("wealth_page", portfolio_id=portfolio.id))

        if asset_type not in INVESTMENT_ASSET_TYPES:
            asset_type = "Other"
        if currency not in SUPPORTED_CURRENCIES:
            currency = portfolio.base_currency or "INR"

        # Canonical instrument & duplicate prevention
        canonical_inst = get_or_create_canonical_instrument(
            symbol=symbol,
            name=name,
            asset_class=asset_type,
            exchange=exchange,
            currency=currency,
            isin=isin,
            amfi_code=amfi_code,
        )

        if InvestmentAsset.query.filter_by(
            portfolio_id=portfolio.id, symbol=symbol, source_provider=None
        ).first() or InvestmentAsset.query.filter_by(
            portfolio_id=portfolio.id, instrument_id=canonical_inst.id, source_provider=None
        ).first():
            flash(
                f"Asset '{symbol}' already exists in '{portfolio.name}'. Record a transaction on the existing holding instead.",
                "error",
            )
            return redirect(url_for("wealth_page", portfolio_id=portfolio.id))

        manual_price = None
        manual_ts = None
        if raw_manual:
            dec_price = to_decimal(raw_manual, default=Decimal("-1"))
            if dec_price <= ZERO:
                flash("Manual price must be greater than zero.", "error")
                return redirect(url_for("wealth_page", portfolio_id=portfolio.id))
            manual_price = q_units(dec_price)
            manual_ts = datetime.now(timezone.utc).isoformat(timespec="seconds")

        db.session.add(
            InvestmentAsset(
                user_id=user_id,
                portfolio_id=portfolio.id,
                instrument_id=canonical_inst.id,
                symbol=symbol,
                name=name,
                asset_type=asset_type,
                exchange=exchange,
                currency=currency,
                isin=isin,
                amfi_code=amfi_code,
                manual_price=manual_price,
                manual_price_updated_at=manual_ts,
                notes=notes,
            )
        )
        db.session.commit()
        flash(f"Added investment asset '{symbol}' to '{portfolio.name}'.", "success")
        return redirect(url_for("wealth_page", portfolio_id=portfolio.id))

    @app.route("/wealth/assets/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_investment_asset(id):
        asset = InvestmentAsset.query.filter_by(
            id=id, user_id=session["user_id"]
        ).first()
        if asset is None:
            abort(404)

        if request.method == "POST":
            name = (request.form.get("name") or "").strip()[:120]
            asset_type = (request.form.get("asset_type") or asset.asset_type).strip()
            exchange = (request.form.get("exchange") or asset.exchange).strip().upper()[:30]
            currency = (request.form.get("currency") or asset.currency).strip().upper()
            isin = (request.form.get("isin") or "").strip().upper()[:30] or None
            amfi_code = (request.form.get("amfi_code") or "").strip()[:30] or None
            notes = (request.form.get("notes") or "").strip()[:200]

            if not name:
                flash("Asset name is required.", "error")
                return (
                    render_template(
                        "wealth_asset_edit.html",
                        active_page="wealth",
                        asset=asset,
                        asset_types=INVESTMENT_ASSET_TYPES,
                    ),
                    400,
                )

            asset.name = name
            if asset_type in INVESTMENT_ASSET_TYPES:
                asset.asset_type = asset_type
            asset.exchange = exchange or "NSE"
            if currency in SUPPORTED_CURRENCIES:
                asset.currency = currency
            asset.isin = isin
            asset.amfi_code = amfi_code
            asset.notes = notes
            db.session.commit()
            _sync_net_worth_snapshot(session["user_id"], g.current_user.currency or "INR")
            flash(f"Updated asset '{asset.symbol}'.", "success")
            return redirect(url_for("wealth_page", portfolio_id=asset.portfolio_id))

        return render_template(
            "wealth_asset_edit.html",
            active_page="wealth",
            asset=asset,
            asset_types=INVESTMENT_ASSET_TYPES,
        )

    @app.route("/wealth/assets/<int:id>/price", methods=["POST"])
    @login_required
    def update_asset_manual_price(id):
        asset = InvestmentAsset.query.filter_by(
            id=id, user_id=session["user_id"]
        ).first()
        if asset is None:
            abort(404)

        raw_price = (request.form.get("manual_price") or "").strip()
        dec_price = to_decimal(raw_price, default=Decimal("-1"))
        if dec_price <= ZERO:
            flash("Manual price must be a positive number.", "error")
            return redirect(url_for("wealth_page", portfolio_id=asset.portfolio_id))

        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        asset.manual_price = q_units(dec_price)
        asset.manual_price_updated_at = now_iso
        db.session.commit()
        _sync_net_worth_snapshot(session["user_id"], g.current_user.currency or "INR")
        flash(f"Updated manual price for {asset.symbol}.", "success")
        return redirect(url_for("wealth_page", portfolio_id=asset.portfolio_id))

    @app.route("/wealth/assets/<int:id>/delete", methods=["POST"])
    @login_required
    def delete_investment_asset(id):
        user_id = session["user_id"]
        asset = InvestmentAsset.query.filter_by(id=id, user_id=user_id).first()
        if asset is None:
            abort(404)
        port_id = asset.portfolio_id
        InvestmentIncome.query.filter_by(asset_id=asset.id, user_id=user_id).delete()
        AssetValuation.query.filter_by(asset_id=asset.id, user_id=user_id).delete()
        CorporateAction.query.filter_by(asset_id=asset.id, user_id=user_id).delete()
        BondDetails.query.filter_by(asset_id=asset.id, user_id=user_id).delete()
        FixedDepositDetails.query.filter_by(asset_id=asset.id, user_id=user_id).delete()
        InvestmentLot.query.filter_by(asset_id=asset.id, user_id=user_id).delete()
        InvestmentTransaction.query.filter_by(asset_id=asset.id, user_id=user_id).delete()
        db.session.delete(asset)
        db.session.commit()
        _sync_net_worth_snapshot(user_id, g.current_user.currency or "INR")
        flash(f"Deleted investment asset '{asset.symbol}'.", "success")
        return redirect(url_for("wealth_page", portfolio_id=port_id))

    @app.route("/wealth/transactions")
    @login_required
    def wealth_transactions_page():
        user = g.current_user
        user_id = user.id
        raw_port_id = (request.args.get("portfolio_id") or "").strip()
        portfolio_id = int(raw_port_id) if raw_port_id.isdigit() else None
        raw_asset_id = (request.args.get("asset_id") or "").strip()
        asset_id = int(raw_asset_id) if raw_asset_id.isdigit() else None
        txn_type = (request.args.get("txn_type") or "").strip().upper()
        start_date = (request.args.get("start_date") or "").strip()
        end_date = (request.args.get("end_date") or "").strip()

        dash = compute_wealth_dashboard(
            user_id=user_id,
            portfolio_id=portfolio_id,
            start_date=start_date or None,
            end_date=end_date or None,
            user_currency=user.currency or "INR",
        )
        ledger = dash["ledger"]
        if asset_id is not None:
            ledger = [t for t in ledger if t.asset_id == asset_id]
        if txn_type in INVESTMENT_TXN_TYPES:
            ledger = [t for t in ledger if t.txn_type == txn_type]

        all_assets = (
            InvestmentAsset.query.filter_by(user_id=user_id)
            .order_by(InvestmentAsset.symbol.asc())
            .all()
        )
        asset_map = {a.id: a for a in all_assets}
        portfolio_currency_map = {p.id: p.base_currency for p in dash["portfolios"]}

        return render_template(
            "wealth_transactions.html",
            active_page="wealth_ledger",
            dash=dash,
            ledger=ledger,
            all_assets=all_assets,
            asset_map=asset_map,
            portfolio_currency_map=portfolio_currency_map,
            txn_types=INVESTMENT_TXN_TYPES,
            selected_portfolio_id=portfolio_id,
            selected_asset_id=asset_id,
            selected_txn_type=txn_type,
            start_date=start_date,
            end_date=end_date,
            today=date.today().strftime("%Y-%m-%d"),
        )

    def _parse_inv_txn_inputs(form, user_id: int):
        txn_type = (form.get("txn_type") or "").strip().upper()
        if txn_type not in INVESTMENT_TXN_TYPES:
            return None, "Invalid investment transaction type."

        raw_asset_id = (form.get("asset_id") or "").strip()
        raw_port_id = (form.get("portfolio_id") or "").strip()

        asset = None
        portfolio = None

        if txn_type in ("BUY", "SELL", "DIVIDEND", "INTEREST", "COUPON", "PREMATURE_WITHDRAWAL"):
            if not raw_asset_id.isdigit():
                return None, "Please select an investment asset."
            asset = InvestmentAsset.query.filter_by(
                id=int(raw_asset_id), user_id=user_id
            ).first()
            if asset is None:
                return None, "Selected asset was not found."
            portfolio = db.session.get(Portfolio, asset.portfolio_id)
            if portfolio is None or portfolio.user_id != user_id:
                return None, "Selected portfolio was not found."
        else:
            if raw_asset_id.isdigit():
                asset = InvestmentAsset.query.filter_by(
                    id=int(raw_asset_id), user_id=user_id
                ).first()
                if asset:
                    portfolio = db.session.get(Portfolio, asset.portfolio_id)
                    if portfolio is None or portfolio.user_id != user_id:
                        return None, "Selected portfolio was not found."
            if portfolio is None and raw_port_id.isdigit():
                portfolio = Portfolio.query.filter_by(
                    id=int(raw_port_id), user_id=user_id
                ).first()
            if portfolio is None:
                portfolio = _get_or_create_default_portfolio(
                    user_id, g.current_user.currency or "INR"
                )

        txn_date = (form.get("txn_date") or "").strip()
        if not parse_date_safe(txn_date):
            return None, "Please enter a valid transaction date (YYYY-MM-DD)."

        units = to_decimal(form.get("units"), default=Decimal("-1"))
        price = to_decimal(form.get("price_per_unit"), default=Decimal("-1"))
        fees = to_decimal(form.get("fees") or "0", default=Decimal("-1"))
        taxes = to_decimal(form.get("taxes") or "0", default=Decimal("-1"))
        tds_amount = to_decimal(form.get("tds_amount") or "0", default=Decimal("-1"))

        if txn_type in ("BUY", "SELL"):
            if units <= ZERO or price <= ZERO:
                return None, "Units and price per unit must be greater than zero."
        elif txn_type in ("DIVIDEND", "INTEREST", "COUPON", "FEE", "PREMATURE_WITHDRAWAL"):
            if units <= ZERO:
                units = ONE
            if price <= ZERO:
                return None, "Amount must be greater than zero."
        else:
            if units <= ZERO:
                units = ONE
            if price <= ZERO:
                return None, "Cash amount must be greater than zero."

        if fees < ZERO or taxes < ZERO or tds_amount < ZERO:
            return None, "Fees, taxes, and TDS cannot be negative."

        notes = (form.get("notes") or "").strip()[:200]
        return {
            "portfolio": portfolio,
            "asset": asset,
            "txn_type": txn_type,
            "units": q_units(units),
            "price_per_unit": q_units(price),
            "fees": fees.quantize(Decimal("0.0001")),
            "taxes": taxes.quantize(Decimal("0.0001")),
            "tds_amount": tds_amount.quantize(Decimal("0.0001")),
            "txn_date": txn_date[:10],
            "notes": notes,
        }, None

    @app.route("/wealth/transactions/add", methods=["POST"])
    @login_required
    def add_investment_transaction():
        user_id = session["user_id"]
        data, err = _parse_inv_txn_inputs(request.form, user_id)
        next_target = (request.form.get("next") or "").strip()
        parsed_next = urlsplit(next_target) if next_target else None
        is_safe_next = bool(
            next_target
            and next_target.startswith("/")
            and not next_target.startswith(("//", "/\\"))
            and "\\" not in next_target
            and parsed_next
            and not parsed_next.scheme
            and not parsed_next.netloc
        )
        redirect_url = next_target if is_safe_next else url_for("wealth_page")
        if err:
            flash(err, "error")
            return redirect(redirect_url)

        new_txn = InvestmentTransaction(
            user_id=user_id,
            portfolio_id=data["portfolio"].id,
            asset_id=data["asset"].id if data["asset"] else None,
            instrument_id=data["asset"].instrument_id if data["asset"] else None,
            txn_type=data["txn_type"],
            units=data["units"],
            price_per_unit=data["price_per_unit"],
            fees=data["fees"],
            taxes=data["taxes"],
            txn_date=data["txn_date"],
            notes=data["notes"],
        )

        if data["asset"] and data["txn_type"] in ("BUY", "SELL"):
            existing_txns = InvestmentTransaction.query.filter_by(
                user_id=user_id, asset_id=data["asset"].id, is_voided=False
            ).all()
            actions = CorporateAction.query.filter_by(
                user_id=user_id, asset_id=data["asset"].id, applied=True
            ).all()
            ok, seq_err = check_asset_ledger_sequence(existing_txns + [new_txn], actions)
            if not ok:
                flash(seq_err, "error")
                return redirect(redirect_url)

        db.session.add(new_txn)
        db.session.flush()

        # Record income entry separately for Dividends / Interest / Coupons (tax separated!)
        if data["txn_type"] in ("DIVIDEND", "INTEREST", "COUPON") and data["asset"]:
            gross = data["units"] * data["price_per_unit"]
            tds = data["tds_amount"]
            charges = data["fees"] + data["taxes"]
            net = max(ZERO, gross - tds - charges)
            db.session.add(
                InvestmentIncome(
                    user_id=user_id,
                    portfolio_id=data["portfolio"].id,
                    asset_id=data["asset"].id,
                    instrument_id=data["asset"].instrument_id,
                    txn_id=new_txn.id,
                    income_type=data["txn_type"],
                    gross_amount=gross,
                    tds_amount=tds,
                    other_charges=charges,
                    net_amount=net,
                    currency=data["asset"].currency,
                    income_date=data["txn_date"],
                    notes=data["notes"],
                )
            )

        db.session.commit()
        if data["asset"] and data["txn_type"] in ("BUY", "SELL"):
            rebuild_asset_lots(data["asset"], method=data["portfolio"].cost_basis_method or "FIFO")

        _sync_net_worth_snapshot(user_id, g.current_user.currency or "INR")
        flash(f"Recorded {data['txn_type']} transaction.", "success")
        return redirect(redirect_url)

    @app.route("/wealth/transactions/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_investment_transaction(id):
        """Audit-safe transaction correction: voids original and records linked replacement."""
        user_id = session["user_id"]
        txn = InvestmentTransaction.query.filter_by(id=id, user_id=user_id).first()
        if txn is None:
            abort(404)

        all_assets = (
            InvestmentAsset.query.filter_by(user_id=user_id)
            .order_by(InvestmentAsset.symbol.asc())
            .all()
        )
        portfolios = (
            Portfolio.query.filter_by(user_id=user_id).order_by(Portfolio.name.asc()).all()
        )

        if request.method == "POST":
            if txn.is_voided:
                flash("Voided transactions cannot be modified again.", "error")
                return redirect(url_for("wealth_transactions_page")), 400
            data, err = _parse_inv_txn_inputs(request.form, user_id)
            reason = (request.form.get("correction_reason") or "User transaction correction").strip()[:200]
            if err:
                flash(err, "error")
                return (
                    render_template(
                        "wealth_txn_edit.html",
                        active_page="wealth_ledger",
                        txn=txn,
                        all_assets=all_assets,
                        portfolios=portfolios,
                        txn_types=INVESTMENT_TXN_TYPES,
                    ),
                    400,
                )

            replacement = InvestmentTransaction(
                user_id=user_id,
                portfolio_id=data["portfolio"].id,
                asset_id=data["asset"].id if data["asset"] else None,
                instrument_id=data["asset"].instrument_id if data["asset"] else None,
                txn_type=data["txn_type"],
                units=data["units"],
                price_per_unit=data["price_per_unit"],
                fees=data["fees"],
                taxes=data["taxes"],
                txn_date=data["txn_date"],
                notes=data["notes"],
                parent_txn_id=txn.id,
                correction_reason=reason,
            )

            affected_asset_ids = {aid for aid in (txn.asset_id, replacement.asset_id) if aid}
            for aid in affected_asset_ids:
                other_txns = InvestmentTransaction.query.filter(
                    InvestmentTransaction.user_id == user_id,
                    InvestmentTransaction.asset_id == aid,
                    InvestmentTransaction.id != txn.id,
                    InvestmentTransaction.is_voided == False,  # noqa: E712
                ).all()
                actions = CorporateAction.query.filter_by(
                    user_id=user_id, asset_id=aid, applied=True
                ).all()
                seq = other_txns + ([replacement] if replacement.asset_id == aid else [])
                ok, seq_err = check_asset_ledger_sequence(seq, actions)
                if not ok:
                    flash(seq_err, "error")
                    return (
                        render_template(
                            "wealth_txn_edit.html",
                            active_page="wealth_ledger",
                            txn=txn,
                            all_assets=all_assets,
                            portfolios=portfolios,
                            txn_types=INVESTMENT_TXN_TYPES,
                        ),
                        400,
                    )

            # Never silently overwrite: void the original entry and append replacement
            txn.is_voided = True
            txn.correction_reason = reason
            db.session.add(replacement)
            db.session.flush()

            if replacement.txn_type in ("DIVIDEND", "INTEREST", "COUPON") and data["asset"]:
                gross = data["units"] * data["price_per_unit"]
                tds = data["tds_amount"]
                charges = data["fees"] + data["taxes"]
                net = max(ZERO, gross - tds - charges)
                db.session.add(
                    InvestmentIncome(
                        user_id=user_id,
                        portfolio_id=data["portfolio"].id,
                        asset_id=data["asset"].id,
                        instrument_id=data["asset"].instrument_id,
                        txn_id=replacement.id,
                        income_type=replacement.txn_type,
                        gross_amount=gross,
                        tds_amount=tds,
                        other_charges=charges,
                        net_amount=net,
                        currency=data["asset"].currency,
                        income_date=replacement.txn_date,
                        notes=replacement.notes,
                    )
                )

            db.session.commit()

            for aid in affected_asset_ids:
                a_obj = db.session.get(InvestmentAsset, aid)
                if a_obj:
                    p_obj = db.session.get(Portfolio, a_obj.portfolio_id)
                    rebuild_asset_lots(a_obj, method=p_obj.cost_basis_method if p_obj else "FIFO")

            _sync_net_worth_snapshot(user_id, g.current_user.currency or "INR")
            flash("Recorded audit-safe transaction correction.", "success")
            return redirect(url_for("wealth_transactions_page"))

        return render_template(
            "wealth_txn_edit.html",
            active_page="wealth_ledger",
            txn=txn,
            all_assets=all_assets,
            portfolios=portfolios,
            txn_types=INVESTMENT_TXN_TYPES,
        )

    @app.route("/wealth/transactions/<int:id>/delete", methods=["POST"])
    @login_required
    def delete_investment_transaction(id):
        user_id = session["user_id"]
        txn = InvestmentTransaction.query.filter_by(id=id, user_id=user_id).first()
        if txn is None:
            abort(404)

        if txn.is_voided:
            flash("Voided audit records cannot be deleted.", "error")
            return redirect(url_for("wealth_transactions_page"))

        if txn.asset_id:
            remaining = InvestmentTransaction.query.filter(
                InvestmentTransaction.user_id == user_id,
                InvestmentTransaction.asset_id == txn.asset_id,
                InvestmentTransaction.id != txn.id,
                InvestmentTransaction.is_voided == False,  # noqa: E712
            ).all()
            actions = CorporateAction.query.filter_by(
                user_id=user_id, asset_id=txn.asset_id, applied=True
            ).all()
            ok, seq_err = check_asset_ledger_sequence(remaining, actions)
            if not ok:
                flash(
                    f"Cannot delete this transaction because it would break later sales: {seq_err}",
                    "error",
                )
                return redirect(url_for("wealth_transactions_page"))

        asset_id = txn.asset_id
        InvestmentIncome.query.filter_by(txn_id=txn.id, user_id=user_id).delete()
        InvestmentLot.query.filter_by(buy_txn_id=txn.id, user_id=user_id).delete()
        db.session.delete(txn)
        db.session.commit()

        if asset_id:
            a_obj = db.session.get(InvestmentAsset, asset_id)
            if a_obj:
                p_obj = db.session.get(Portfolio, a_obj.portfolio_id)
                rebuild_asset_lots(a_obj, method=p_obj.cost_basis_method if p_obj else "FIFO")

        _sync_net_worth_snapshot(user_id, g.current_user.currency or "INR")
        flash("Investment transaction deleted.", "success")
        return redirect(url_for("wealth_transactions_page"))

    # -------------------- Corporate Actions & Valuations --------------------

    @app.route("/wealth/corporate-actions/add", methods=["POST"])
    @login_required
    def add_corporate_action():
        user_id = session["user_id"]
        raw_asset_id = (request.form.get("asset_id") or "").strip()
        action_type = (request.form.get("action_type") or "").strip().upper()
        ex_date = (request.form.get("ex_date") or "").strip()
        num = to_decimal(request.form.get("ratio_numerator"), default=Decimal("-1"))
        den = to_decimal(request.form.get("ratio_denominator"), default=Decimal("-1"))
        notes = (request.form.get("notes") or "").strip()[:200]

        if not raw_asset_id.isdigit():
            flash("Please select an asset.", "error")
            return redirect(url_for("wealth_page"))
        asset = InvestmentAsset.query.filter_by(
            id=int(raw_asset_id), user_id=user_id
        ).first()
        if asset is None:
            abort(404)
        if action_type not in CORPORATE_ACTION_TYPES:
            flash("Invalid corporate action type.", "error")
            return redirect(url_for("wealth_page"))
        if not parse_date_safe(ex_date) or num <= ZERO or den <= ZERO:
            flash("Valid ex-date and positive split/bonus ratio are required.", "error")
            return redirect(url_for("wealth_page"))

        if CorporateAction.query.filter_by(
            user_id=user_id,
            asset_id=asset.id,
            action_type=action_type,
            ex_date=ex_date[:10],
        ).first():
            flash(
                f"Corporate action {action_type} on {ex_date[:10]} for {asset.symbol} is already recorded.",
                "error",
            )
            return redirect(url_for("wealth_page", portfolio_id=asset.portfolio_id))

        ca = CorporateAction(
            user_id=user_id,
            asset_id=asset.id,
            instrument_id=asset.instrument_id,
            action_type=action_type,
            ratio_numerator=q_units(num),
            ratio_denominator=q_units(den),
            ex_date=ex_date[:10],
            notes=notes,
            applied=True,
        )
        txns = InvestmentTransaction.query.filter_by(
            user_id=user_id, asset_id=asset.id, is_voided=False
        ).all()
        existing_cas = CorporateAction.query.filter_by(
            user_id=user_id, asset_id=asset.id, applied=True
        ).all()
        ok, seq_err = check_asset_ledger_sequence(txns, existing_cas + [ca])
        if not ok:
            flash(seq_err, "error")
            return redirect(url_for("wealth_page"))

        db.session.add(ca)
        db.session.commit()
        p_obj = db.session.get(Portfolio, asset.portfolio_id)
        rebuild_asset_lots(asset, method=p_obj.cost_basis_method if p_obj else "FIFO")
        _sync_net_worth_snapshot(user_id, g.current_user.currency or "INR")
        flash(f"Applied {action_type} corporate action on {asset.symbol}.", "success")
        return redirect(url_for("wealth_page", portfolio_id=asset.portfolio_id))

    @app.route("/wealth/valuations/add", methods=["POST"])
    @login_required
    def add_asset_valuation():
        user_id = session["user_id"]
        raw_port_id = (request.form.get("portfolio_id") or "").strip()
        raw_asset_id = (request.form.get("asset_id") or "").strip()
        val_date = (request.form.get("valuation_date") or "").strip()
        market_val = to_decimal(request.form.get("market_value"), default=Decimal("-1"))
        notes = (request.form.get("notes") or "").strip()[:200]

        if not parse_date_safe(val_date) or market_val < ZERO:
            flash("Valid valuation date and non-negative market value are required.", "error")
            return redirect(url_for("wealth_page"))

        portfolio_id = None
        asset_id = None
        instrument_id = None
        if raw_asset_id.isdigit():
            asset = InvestmentAsset.query.filter_by(
                id=int(raw_asset_id), user_id=user_id
            ).first()
            if asset:
                asset_id = asset.id
                portfolio_id = asset.portfolio_id
                instrument_id = asset.instrument_id
        elif raw_port_id.isdigit():
            port = Portfolio.query.filter_by(
                id=int(raw_port_id), user_id=user_id
            ).first()
            if port:
                portfolio_id = port.id

        db.session.add(
            AssetValuation(
                user_id=user_id,
                portfolio_id=portfolio_id,
                asset_id=asset_id,
                instrument_id=instrument_id,
                valuation_date=val_date[:10],
                market_value=q_money(market_val),
                source="Manual Valuation Snapshot",
                is_manual=True,
                notes=notes,
            )
        )
        db.session.commit()
        flash("Recorded valuation snapshot.", "success")
        return redirect(url_for("wealth_page", portfolio_id=portfolio_id))

    # -------------------- Fixed Deposit & Bond Managers --------------------

    @app.route("/wealth/fixed-deposits")
    @login_required
    def fixed_deposits_page():
        user = g.current_user
        dash = compute_wealth_dashboard(
            user_id=user.id, user_currency=user.currency or "INR"
        )
        fd_holdings = [h for h in dash["holdings"] if h["fd_metrics"] is not None]
        return render_template(
            "wealth_fixed_deposits.html",
            active_page="wealth_fd",
            dash=dash,
            fd_holdings=fd_holdings,
            compounding_options=FD_COMPOUNDING_FREQUENCIES,
            today=date.today().strftime("%Y-%m-%d"),
        )

    @app.route("/wealth/fixed-deposits/add", methods=["POST"])
    @login_required
    def add_fixed_deposit():
        user = g.current_user
        user_id = user.id
        bank_name = (request.form.get("bank_name") or "").strip()[:100]
        raw_port_id = (request.form.get("portfolio_id") or "").strip()
        principal = to_decimal(request.form.get("principal"), default=Decimal("-1"))
        rate = to_decimal(request.form.get("interest_rate"), default=Decimal("-1"))
        comp = (request.form.get("compounding_frequency") or "quarterly").strip().lower()
        payout_type = (request.form.get("payout_type") or "cumulative").strip().lower()
        start_date = (request.form.get("start_date") or "").strip()
        maturity_date = (request.form.get("maturity_date") or "").strip()
        tds = to_decimal(request.form.get("tds_deducted") or "0", default=ZERO)

        if not bank_name or principal <= ZERO or rate < ZERO:
            flash("Bank name, positive principal, and valid interest rate are required.", "error")
            return redirect(url_for("fixed_deposits_page"))
        s_dt = parse_date_safe(start_date)
        m_dt = parse_date_safe(maturity_date)
        if not s_dt or not m_dt or m_dt <= s_dt:
            flash("Valid start date and a later maturity date are required.", "error")
            return redirect(url_for("fixed_deposits_page"))
        if comp not in FD_COMPOUNDING_FREQUENCIES:
            comp = "quarterly"
        if payout_type not in ("cumulative", "non_cumulative"):
            payout_type = "cumulative"

        if raw_port_id.isdigit():
            port = Portfolio.query.filter_by(id=int(raw_port_id), user_id=user_id).first()
            if port is None:
                abort(404)
        else:
            port = _get_or_create_default_portfolio(user_id, user.currency or "INR")

        fd_count = FixedDepositDetails.query.filter_by(user_id=user_id).count() + 1
        symbol = f"FD-{bank_name[:12].upper().replace(' ', '')}-{fd_count}"
        inst = get_or_create_canonical_instrument(
            symbol=symbol,
            name=f"{bank_name} Fixed Deposit",
            asset_class="Fixed Deposit",
            exchange="BANK",
            currency=port.base_currency,
            data_source="Manual FD",
        )
        asset = InvestmentAsset(
            user_id=user_id,
            portfolio_id=port.id,
            instrument_id=inst.id,
            symbol=symbol,
            name=f"{bank_name} FD ({rate}%)",
            asset_type="Fixed Deposit",
            exchange="BANK",
            currency=port.base_currency,
        )
        db.session.add(asset)
        db.session.flush()

        db.session.add(
            FixedDepositDetails(
                user_id=user_id,
                asset_id=asset.id,
                bank_name=bank_name,
                principal=principal,
                interest_rate=rate,
                compounding_frequency=comp,
                payout_type=payout_type,
                start_date=start_date[:10],
                maturity_date=maturity_date[:10],
                tds_deducted=max(ZERO, tds),
            )
        )
        db.session.commit()
        _sync_net_worth_snapshot(user_id, user.currency or "INR")
        flash(f"Added Fixed Deposit at {bank_name}.", "success")
        return redirect(url_for("fixed_deposits_page"))

    @app.route("/wealth/fixed-deposits/<int:asset_id>/premature-close", methods=["POST"])
    @login_required
    def premature_close_fd(asset_id):
        user_id = session["user_id"]
        fd = FixedDepositDetails.query.filter_by(asset_id=asset_id, user_id=user_id).first()
        if fd is None:
            abort(404)

        close_date = (request.form.get("close_date") or date.today().strftime("%Y-%m-%d")).strip()
        payout = to_decimal(request.form.get("payout_amount"), default=Decimal("-1"))
        tds = to_decimal(request.form.get("tds_deducted") or "0", default=ZERO)

        if not parse_date_safe(close_date) or payout <= ZERO:
            flash("Valid close date and payout amount are required.", "error")
            return redirect(url_for("fixed_deposits_page"))

        fd.premature_closed = True
        fd.premature_close_date = close_date[:10]
        fd.premature_payout_amount = payout
        fd.tds_deducted = to_decimal(fd.tds_deducted) + max(ZERO, tds)
        db.session.commit()
        _sync_net_worth_snapshot(user_id, g.current_user.currency or "INR")
        flash("Recorded premature Fixed Deposit closure.", "success")
        return redirect(url_for("fixed_deposits_page"))

    @app.route("/wealth/bonds")
    @login_required
    def bonds_page():
        user = g.current_user
        dash = compute_wealth_dashboard(
            user_id=user.id, user_currency=user.currency or "INR"
        )
        bond_holdings = [
            h
            for h in dash["holdings"]
            if h["bond_metrics"] is not None
            or h["asset_type"] in ("Government Bond", "Corporate Bond", "Treasury Bill", "SDL", "SGB")
        ]
        return render_template(
            "wealth_bonds.html",
            active_page="wealth_bonds",
            dash=dash,
            bond_holdings=bond_holdings,
            bond_categories=BOND_CATEGORIES,
            today=date.today().strftime("%Y-%m-%d"),
        )

    @app.route("/wealth/bonds/add", methods=["POST"])
    @login_required
    def add_bond_holding():
        user = g.current_user
        user_id = user.id
        symbol = (request.form.get("symbol") or "").strip().upper()[:40]
        name = (request.form.get("name") or "").strip()[:120]
        bond_category = (request.form.get("bond_category") or "Government Security").strip()
        issuer = (request.form.get("issuer") or "Government of India").strip()[:120]
        face_value = to_decimal(request.form.get("face_value") or "1000", default=Decimal("-1"))
        coupon_rate = to_decimal(request.form.get("coupon_rate") or "0", default=Decimal("-1"))
        coupon_freq = (request.form.get("coupon_frequency") or "semi_annual").strip().lower()
        maturity_date = (request.form.get("maturity_date") or "").strip()
        isin = (request.form.get("isin") or "").strip().upper()[:30] or None
        units = to_decimal(request.form.get("units") or "1", default=Decimal("-1"))
        purchase_price = to_decimal(request.form.get("purchase_price") or "1000", default=Decimal("-1"))
        purchase_date = (request.form.get("purchase_date") or date.today().strftime("%Y-%m-%d")).strip()
        raw_port_id = (request.form.get("portfolio_id") or "").strip()

        if not symbol or not name or face_value <= ZERO or coupon_rate < ZERO or units <= ZERO or purchase_price <= ZERO:
            flash("Valid symbol, name, face value, coupon rate, units, and purchase price are required.", "error")
            return redirect(url_for("bonds_page"))
        if not parse_date_safe(maturity_date) or not parse_date_safe(purchase_date):
            flash("Valid purchase and maturity dates are required.", "error")
            return redirect(url_for("bonds_page"))
        if coupon_freq not in ("annual", "semi_annual", "quarterly", "monthly", "zero_coupon"):
            coupon_freq = "semi_annual"

        if raw_port_id.isdigit():
            port = Portfolio.query.filter_by(id=int(raw_port_id), user_id=user_id).first()
            if port is None:
                abort(404)
        else:
            port = _get_or_create_default_portfolio(user_id, user.currency or "INR")

        asset_type_map = {
            "Government Security": "Government Bond",
            "Treasury Bill": "Treasury Bill",
            "SDL": "SDL",
            "Corporate Bond": "Corporate Bond",
            "NCD": "Corporate Bond",
            "SGB": "SGB",
        }
        mapped_type = asset_type_map.get(bond_category, "Government Bond")

        inst = get_or_create_canonical_instrument(
            symbol=symbol,
            name=name,
            asset_class=mapped_type,
            exchange="RBI" if mapped_type in ("Government Bond", "Treasury Bill", "SDL", "SGB") else "NSE",
            currency=port.base_currency,
            isin=isin,
            data_source="RBI Reference / Manual",
        )

        # Prevent duplicate canonical holding (e.g., SGB) among manual holdings
        if InvestmentAsset.query.filter_by(
            portfolio_id=port.id, symbol=symbol, source_provider=None
        ).first() or InvestmentAsset.query.filter_by(
            portfolio_id=port.id, instrument_id=inst.id, source_provider=None
        ).first():
            flash(f"Canonical holding '{symbol}' already exists in '{port.name}'.", "error")
            return redirect(url_for("bonds_page"))

        asset = InvestmentAsset(
            user_id=user_id,
            portfolio_id=port.id,
            instrument_id=inst.id,
            symbol=symbol,
            name=name,
            asset_type=mapped_type,
            exchange=inst.exchange,
            currency=port.base_currency,
            isin=isin,
            manual_price=q_units(purchase_price),
            manual_price_updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        db.session.add(asset)
        db.session.flush()

        db.session.add(
            BondDetails(
                user_id=user_id,
                asset_id=asset.id,
                bond_category=bond_category if bond_category in BOND_CATEGORIES else "Government Security",
                issuer=issuer,
                face_value=face_value,
                coupon_rate=coupon_rate,
                coupon_frequency=coupon_freq,
                maturity_date=maturity_date[:10],
                isin=isin,
            )
        )
        db.session.add(
            InvestmentTransaction(
                user_id=user_id,
                portfolio_id=port.id,
                asset_id=asset.id,
                instrument_id=inst.id,
                txn_type="BUY",
                units=q_units(units),
                price_per_unit=q_units(purchase_price),
                txn_date=purchase_date[:10],
                notes=f"Initial {bond_category} purchase",
            )
        )
        db.session.commit()
        rebuild_asset_lots(asset, method=port.cost_basis_method or "FIFO")
        _sync_net_worth_snapshot(user_id, user.currency or "INR")
        flash(f"Added {bond_category} '{symbol}'.", "success")
        return redirect(url_for("bonds_page"))

    # -------------------- INDmoney / INDstocks Read-Only Sync --------------------

    @app.route("/wealth/integrations/indmoney/connect", methods=["POST"])
    @login_required
    def indmoney_connect():
        user = g.current_user
        token = request.form.get("access_token") or ""
        client_id = request.form.get("client_id") or ""
        mpin = request.form.get("mpin") or ""
        totp_secret = request.form.get("totp_secret") or ""
        use_env = request.form.get("use_env") == "1"

        try:
            save_indmoney_credentials(
                user_id=user.id,
                access_token=token,
                client_id=client_id,
                mpin=mpin,
                totp_secret=totp_secret,
                use_env_credentials=use_env,
                config=current_app.config,
            )
            flash(
                "INDmoney / INDstocks read-only credentials saved securely. Click Sync Now to import holdings and positions.",
                "success",
            )
        except INDstocksError as exc:
            flash(str(exc), "error")
        return redirect(url_for("wealth_page"))

    @app.route("/wealth/integrations/indmoney/generate-token", methods=["POST"])
    @login_required
    def indmoney_generate_token():
        user = g.current_user
        try:
            generate_indmoney_token(user.id, config=current_app.config)
            flash(
                "Generated fresh INDstocks daily access token (valid until 07:00 IST; any previous token was invalidated).",
                "success",
            )
        except INDstocksError as exc:
            flash(str(exc), "error")
        return redirect(url_for("wealth_page"))

    @app.route("/wealth/integrations/indmoney/sync", methods=["POST"])
    @login_required
    def indmoney_sync():
        user = g.current_user
        try:
            summary = sync_indmoney_portfolio(
                user_id=user.id,
                user_currency=user.currency or "INR",
                config=current_app.config,
            )
            funds = summary.get("funds") or {}
            funds_note = (
                f", broker funds available ₹{float(funds['available_balance']):,.2f}"
                if funds.get("available_balance") is not None
                else ""
            )
            flash(
                f"Synced INDmoney portfolio: {summary['in_holdings_count']} Indian holding(s), "
                f"{summary['in_positions_count']} position(s), {summary['us_holdings_count']} US holding(s){funds_note}.",
                "success",
            )
        except INDstocksError as exc:
            flash(str(exc), "error")
        return redirect(url_for("wealth_page"))

    @app.route("/wealth/integrations/indmoney/disconnect", methods=["POST"])
    @login_required
    def indmoney_disconnect():
        disconnect_indmoney(g.current_user.id)
        flash(
            "Disconnected INDmoney and cleared stored credentials. Existing portfolio history and manual holdings remain preserved.",
            "success",
        )
        return redirect(url_for("wealth_page"))

    # -------------------- Market Data & Pro Intelligence --------------------

    @app.route("/wealth/market/search")
    @login_required
    def wealth_market_search():
        q = (request.args.get("q") or "").strip()
        svc = MarketDataService()
        matches, warning = svc.search_instruments(q)
        return jsonify({"results": matches, "warning": warning})

    @app.route("/wealth/market/refresh", methods=["POST"])
    @login_required
    def wealth_market_refresh():
        user_id = session["user_id"]
        raw_asset_id = (request.form.get("asset_id") or "").strip()
        raw_port_id = (request.form.get("portfolio_id") or "").strip()
        portfolio_id = int(raw_port_id) if raw_port_id.isdigit() else None

        if raw_asset_id.isdigit():
            assets = InvestmentAsset.query.filter_by(
                id=int(raw_asset_id), user_id=user_id
            ).all()
            if not assets:
                abort(404)
        else:
            q = InvestmentAsset.query.filter_by(user_id=user_id)
            if portfolio_id:
                q = q.filter_by(portfolio_id=portfolio_id)
            assets = q.all()

        svc = MarketDataService()
        refreshed = 0
        warnings = []
        for asset in assets:
            if asset.asset_type == "Fixed Deposit":
                continue
            lookup_sym = asset.amfi_code or asset.symbol
            lookup_exch = "AMFI" if asset.amfi_code else asset.exchange
            quote, err = svc.refresh_quote(
                lookup_sym,
                lookup_exch,
                asset_type=asset.asset_type,
                instrument_id=asset.instrument_id,
            )
            if err:
                warnings.append(f"{asset.symbol}: {err}")
            elif quote:
                refreshed += 1

        if refreshed:
            _sync_net_worth_snapshot(user_id, g.current_user.currency or "INR")
            flash(f"Refreshed market quotes for {refreshed} asset(s).", "success")
        if warnings:
            flash(warnings[0], "error")
        elif not refreshed and not assets:
            flash("No assets to refresh.", "error")

        return redirect(url_for("wealth_page", portfolio_id=portfolio_id))

    @app.route("/wealth/ai-context")
    @login_required
    @require_entitlement("pro_wealth_ai")
    def wealth_ai_context():
        user = g.current_user
        dash = compute_wealth_dashboard(
            user_id=user.id, user_currency=user.currency or "INR"
        )
        return jsonify(build_wealth_ai_context(dash))

    @app.route("/api/pro/wealth-metrics")
    @login_required
    @require_entitlement("pro_wealth_twr_xirr")
    def api_pro_wealth_metrics():
        user = g.current_user
        dash = compute_wealth_dashboard(
            user_id=user.id, user_currency=user.currency or "INR"
        )
        return jsonify(
            {
                "currency": user.currency or "INR",
                "xirr_pct": str(dash["xirr_pct"]) if dash["xirr_pct"] is not None else None,
                "twr_pct": str(dash["twr_pct"]) if dash["twr_pct"] is not None else None,
                "absolute_return_pct": str(dash["absolute_return_pct"]),
                "annualized_return_pct": (
                    str(dash["annualized_return_pct"])
                    if dash["annualized_return_pct"] is not None
                    else None
                ),
                "total_investment_income": str(dash["total_investment_income"]),
                "total_tds": str(dash["total_tds"]),
            }
        )
