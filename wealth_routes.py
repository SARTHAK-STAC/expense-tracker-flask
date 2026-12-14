from datetime import date, datetime, timezone
from decimal import Decimal

from flask import (
    abort,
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
    INVESTMENT_ASSET_TYPES,
    INVESTMENT_TXN_TYPES,
    InvestmentAsset,
    InvestmentTransaction,
    NetWorthAccount,
    Portfolio,
    db,
)
from services.analytics import parse_date_safe
from services.currency import SUPPORTED_CURRENCIES
from services.market_data import MarketDataService
from services.net_worth import upsert_current_snapshot
from services.wealth import (
    ZERO,
    build_wealth_ai_context,
    check_asset_ledger_sequence,
    compute_wealth_dashboard,
    q_money,
    q_units,
    to_decimal,
)


def register_wealth_routes(app, login_required, require_entitlement):
    """Register investment portfolio, ledger, and market data routes."""

    def _sync_net_worth_snapshot(user_id: int):
        accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        upsert_current_snapshot(user_id, accounts)

    def _get_or_create_default_portfolio(user_id: int, currency: str) -> Portfolio:
        existing = (
            Portfolio.query.filter_by(user_id=user_id)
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
        start_date = (request.args.get("start_date") or "").strip()
        end_date = (request.args.get("end_date") or "").strip()
        if start_date and not parse_date_safe(start_date):
            start_date = ""
        if end_date and not parse_date_safe(end_date):
            end_date = ""

        dash = compute_wealth_dashboard(
            user_id=user_id,
            portfolio_id=portfolio_id,
            start_date=start_date or None,
            end_date=end_date or None,
            user_currency=user.currency or "INR",
        )
        asset_map = {h["id"]: h["asset"] for h in dash["holdings"]}
        return render_template(
            "wealth.html",
            active_page="wealth",
            dash=dash,
            asset_map=asset_map,
            asset_types=INVESTMENT_ASSET_TYPES,
            txn_types=INVESTMENT_TXN_TYPES,
            selected_portfolio_id=portfolio_id,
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

        if not name:
            flash("Portfolio name is required.", "error")
            return redirect(url_for("wealth_page"))
        if currency not in SUPPORTED_CURRENCIES:
            currency = user.currency or "INR"

        if Portfolio.query.filter_by(user_id=user.id, name=name).first():
            flash(f"Portfolio '{name}' already exists.", "error")
            return redirect(url_for("wealth_page"))

        port = Portfolio(
            user_id=user.id,
            name=name,
            description=description,
            base_currency=currency,
        )
        db.session.add(port)
        db.session.commit()
        flash(f"Created portfolio '{name}'.", "success")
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
        raw_manual = (request.form.get("manual_price") or "").strip()
        notes = (request.form.get("notes") or "").strip()[:200]

        if not symbol or not name:
            flash("Asset symbol and name are required.", "error")
            return redirect(url_for("wealth_page", portfolio_id=portfolio.id))

        if asset_type not in INVESTMENT_ASSET_TYPES:
            asset_type = "Other"
        if currency not in SUPPORTED_CURRENCIES:
            currency = portfolio.base_currency or "INR"

        # Duplicate asset prevention within the same portfolio
        if InvestmentAsset.query.filter_by(
            portfolio_id=portfolio.id, symbol=symbol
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
                symbol=symbol,
                name=name,
                asset_type=asset_type,
                exchange=exchange,
                currency=currency,
                isin=isin,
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
            asset.notes = notes
            db.session.commit()
            _sync_net_worth_snapshot(session["user_id"])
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

        asset.manual_price = q_units(dec_price)
        asset.manual_price_updated_at = datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        )
        db.session.commit()
        _sync_net_worth_snapshot(session["user_id"])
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
        InvestmentTransaction.query.filter_by(
            asset_id=asset.id, user_id=user_id
        ).delete()
        db.session.delete(asset)
        db.session.commit()
        _sync_net_worth_snapshot(user_id)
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

        return render_template(
            "wealth_transactions.html",
            active_page="wealth_ledger",
            dash=dash,
            ledger=ledger,
            all_assets=all_assets,
            asset_map=asset_map,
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

        if txn_type in ("BUY", "SELL", "DIVIDEND"):
            if not raw_asset_id.isdigit():
                return None, "Please select an investment asset."
            asset = InvestmentAsset.query.filter_by(
                id=int(raw_asset_id), user_id=user_id
            ).first()
            if asset is None:
                return None, "Selected asset was not found."
            portfolio = db.session.get(Portfolio, asset.portfolio_id)
        else:
            if raw_port_id.isdigit():
                portfolio = Portfolio.query.filter_by(
                    id=int(raw_port_id), user_id=user_id
                ).first()
            elif raw_asset_id.isdigit():
                asset_obj = InvestmentAsset.query.filter_by(
                    id=int(raw_asset_id), user_id=user_id
                ).first()
                if asset_obj:
                    portfolio = db.session.get(Portfolio, asset_obj.portfolio_id)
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

        if txn_type in ("BUY", "SELL"):
            if units <= ZERO or price <= ZERO:
                return None, "Units and price per unit must be greater than zero."
        elif txn_type == "DIVIDEND":
            if units < ZERO:
                units = Decimal("1")
            if units == ZERO:
                units = Decimal("1")
            if price <= ZERO:
                return None, "Dividend amount/price must be greater than zero."
        else:
            # DEPOSIT / WITHDRAW: units defaults to 1, price_per_unit holds cash amount
            if units <= ZERO:
                units = Decimal("1")
            if price <= ZERO:
                return None, "Cash amount must be greater than zero."

        if fees < ZERO or taxes < ZERO:
            return None, "Brokerage fees and taxes cannot be negative."

        notes = (form.get("notes") or "").strip()[:200]
        return {
            "portfolio": portfolio,
            "asset": asset,
            "txn_type": txn_type,
            "units": q_units(units),
            "price_per_unit": q_units(price),
            "fees": fees.quantize(Decimal("0.0001")),
            "taxes": taxes.quantize(Decimal("0.0001")),
            "txn_date": txn_date[:10],
            "notes": notes,
        }, None

    @app.route("/wealth/transactions/add", methods=["POST"])
    @login_required
    def add_investment_transaction():
        user_id = session["user_id"]
        data, err = _parse_inv_txn_inputs(request.form, user_id)
        next_target = (request.form.get("next") or "").strip()
        redirect_url = (
            next_target
            if next_target.startswith("/") and not next_target.startswith("//")
            else url_for("wealth_page")
        )
        if err:
            flash(err, "error")
            return redirect(redirect_url)

        new_txn = InvestmentTransaction(
            user_id=user_id,
            portfolio_id=data["portfolio"].id,
            asset_id=data["asset"].id if data["asset"] else None,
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
                user_id=user_id, asset_id=data["asset"].id
            ).all()
            ok, seq_err = check_asset_ledger_sequence(existing_txns + [new_txn])
            if not ok:
                flash(seq_err, "error")
                return redirect(redirect_url)

        db.session.add(new_txn)
        db.session.commit()
        _sync_net_worth_snapshot(user_id)
        flash(f"Recorded {data['txn_type']} transaction.", "success")
        return redirect(redirect_url)

    @app.route("/wealth/transactions/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_investment_transaction(id):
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
            data, err = _parse_inv_txn_inputs(request.form, user_id)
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

            candidate = InvestmentTransaction(
                id=txn.id,
                user_id=user_id,
                portfolio_id=data["portfolio"].id,
                asset_id=data["asset"].id if data["asset"] else None,
                txn_type=data["txn_type"],
                units=data["units"],
                price_per_unit=data["price_per_unit"],
                fees=data["fees"],
                taxes=data["taxes"],
                txn_date=data["txn_date"],
                notes=data["notes"],
            )

            # Validate affected asset(s) chronological sequence
            affected_asset_ids = {aid for aid in (txn.asset_id, candidate.asset_id) if aid}
            for aid in affected_asset_ids:
                other_txns = InvestmentTransaction.query.filter(
                    InvestmentTransaction.user_id == user_id,
                    InvestmentTransaction.asset_id == aid,
                    InvestmentTransaction.id != txn.id,
                ).all()
                seq = other_txns + ([candidate] if candidate.asset_id == aid else [])
                ok, seq_err = check_asset_ledger_sequence(seq)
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

            txn.portfolio_id = candidate.portfolio_id
            txn.asset_id = candidate.asset_id
            txn.txn_type = candidate.txn_type
            txn.units = candidate.units
            txn.price_per_unit = candidate.price_per_unit
            txn.fees = candidate.fees
            txn.taxes = candidate.taxes
            txn.txn_date = candidate.txn_date
            txn.notes = candidate.notes
            db.session.commit()
            _sync_net_worth_snapshot(user_id)
            flash("Investment transaction updated.", "success")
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

        if txn.asset_id:
            remaining = InvestmentTransaction.query.filter(
                InvestmentTransaction.user_id == user_id,
                InvestmentTransaction.asset_id == txn.asset_id,
                InvestmentTransaction.id != txn.id,
            ).all()
            ok, seq_err = check_asset_ledger_sequence(remaining)
            if not ok:
                flash(
                    f"Cannot delete this transaction because it would break later sales: {seq_err}",
                    "error",
                )
                return redirect(url_for("wealth_transactions_page"))

        db.session.delete(txn)
        db.session.commit()
        _sync_net_worth_snapshot(user_id)
        flash("Investment transaction deleted.", "success")
        return redirect(url_for("wealth_transactions_page"))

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
            quote, err = svc.refresh_quote(asset.symbol, asset.exchange)
            if err:
                warnings.append(f"{asset.symbol}: {err}")
            elif quote:
                refreshed += 1

        if refreshed:
            _sync_net_worth_snapshot(user_id)
            flash(f"Refreshed market quotes for {refreshed} asset(s).", "success")
        if warnings:
            flash(warnings[0], "error")
        elif not refreshed and not assets:
            flash("No assets to refresh.", "error")

        return redirect(url_for("wealth_page", portfolio_id=portfolio_id))

    @app.route("/wealth/ai-context")
    @login_required
    @require_entitlement("pro_investment_analytics")
    def wealth_ai_context():
        user = g.current_user
        dash = compute_wealth_dashboard(
            user_id=user.id, user_currency=user.currency or "INR"
        )
        return jsonify(build_wealth_ai_context(dash))
