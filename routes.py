import calendar
from datetime import date, datetime, timedelta
from functools import wraps
import hmac
import json
import math
import secrets

from flask import (
    Response,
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
from werkzeug.security import check_password_hash, generate_password_hash

from models import (
    ALL_NET_WORTH_BUCKETS,
    ASSET_BUCKETS,
    Budget,
    Category,
    Goal,
    LIABILITY_BUCKETS,
    NetWorthAccount,
    NetWorthSnapshot,
    PAYMENT_METHODS,
    RECURRING_FREQUENCIES,
    RecurringPayment,
    Transaction,
    User,
    db,
    get_user_categories,
)
from services.analytics import (
    compute_advanced_report,
    compute_analytics,
    compute_budget_status,
    compute_dashboard_metrics,
    compute_goals_progress,
    parse_date_safe,
)
from services.calendar_view import build_financial_calendar
from services.data_io import (
    export_period_summary_csv,
    export_transactions_csv,
    export_user_backup_json,
    import_transactions_csv,
    restore_user_backup_json,
)
from services.net_worth import compute_net_worth_overview, upsert_current_snapshot
from services.recurring import compute_recurring_overview, mark_recurring_paid
from services.smart import (
    fetch_ai_advisor_summary,
    generate_budget_recommendations,
    generate_spending_insights,
    suggest_category,
)


ALLOWED_TYPES = ("Income", "Expense")


def _get_csrf_token() -> str:
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user_id = session.get("user_id")
        if not user_id:
            return redirect(url_for("login"))
        user = db.session.get(User, user_id)
        if user is None:
            session.pop("user_id", None)
            return redirect(url_for("login"))
        g.current_user = user
        return view(*args, **kwargs)

    return wrapped


def _safe_redirect_target(fallback_endpoint: str = "home") -> str:
    target = (request.form.get("next") or "").strip()
    if target.startswith("/") and not target.startswith("//"):
        return target
    return url_for(fallback_endpoint)


def _parse_transaction_form(form, user_id: int, allowed_categories):
    """Validate and normalize add/edit transaction inputs."""
    description = (form.get("description") or "").strip()
    if not description or len(description) > 100:
        return None, "Description must be between 1 and 100 characters."

    raw_amount = (form.get("amount") or "").strip()
    try:
        amount = float(raw_amount)
    except ValueError:
        return None, "Please enter a valid numeric amount."

    if not math.isfinite(amount) or amount <= 0:
        return None, "Amount must be greater than zero."

    date_str = (form.get("date") or "").strip()
    if not parse_date_safe(date_str):
        return None, "Please enter a valid date (YYYY-MM-DD)."

    txn_type = (form.get("type") or "").strip()
    if txn_type not in ALLOWED_TYPES:
        return None, "Please choose Income or Expense."

    category = (form.get("category") or "").strip()
    if not category or category == "Auto":
        history = (
            Transaction.query.filter_by(user_id=user_id)
            .order_by(Transaction.date.desc(), Transaction.id.desc())
            .limit(100)
            .all()
        )
        category, _, _ = suggest_category(
            description,
            txn_type=txn_type,
            user_history=history,
            available_categories=allowed_categories,
        )
    elif category not in allowed_categories:
        return None, "Please choose a valid category."

    payment_method = (form.get("payment_method") or "Other").strip()
    if payment_method not in PAYMENT_METHODS:
        payment_method = "Other"

    return {
        "description": description,
        "amount": round(amount, 2),
        "date": date_str[:10],
        "category": category,
        "type": txn_type,
        "payment_method": payment_method,
    }, None


def _get_owned_transaction(transaction_id: int) -> Transaction:
    txn = Transaction.query.filter_by(
        id=transaction_id, user_id=session["user_id"]
    ).first()
    if txn is None:
        abort(404)
    return txn


def _filter_and_sort_transactions(user_id: int, args):
    """Apply search, date/category/type/payment/amount filters and sorting."""
    query = Transaction.query.filter_by(user_id=user_id)

    search = (args.get("search") or "").strip()
    category = (args.get("category") or "").strip()
    txn_type = (args.get("type") or "").strip()
    payment_method = (args.get("payment_method") or "").strip()
    start_date = (args.get("start_date") or "").strip()
    end_date = (args.get("end_date") or "").strip()
    min_amount = (args.get("min_amount") or "").strip()
    max_amount = (args.get("max_amount") or "").strip()
    sort_by = (args.get("sort_by") or "date").strip()
    sort_dir = (args.get("sort_dir") or "desc").strip().lower()

    if search:
        query = query.filter(Transaction.description.ilike(f"%{search}%"))
    if category:
        query = query.filter(Transaction.category == category)
    if txn_type in ALLOWED_TYPES:
        query = query.filter(Transaction.type == txn_type)
    if payment_method in PAYMENT_METHODS:
        query = query.filter(Transaction.payment_method == payment_method)
    if parse_date_safe(start_date):
        query = query.filter(Transaction.date >= start_date[:10])
    if parse_date_safe(end_date):
        query = query.filter(Transaction.date <= end_date[:10])

    try:
        if min_amount:
            val = float(min_amount)
            if math.isfinite(val):
                query = query.filter(Transaction.amount >= val)
    except ValueError:
        pass

    try:
        if max_amount:
            val = float(max_amount)
            if math.isfinite(val):
                query = query.filter(Transaction.amount <= val)
    except ValueError:
        pass

    sort_column_map = {
        "date": Transaction.date,
        "amount": Transaction.amount,
        "category": Transaction.category,
        "description": Transaction.description,
        "type": Transaction.type,
    }
    col = sort_column_map.get(sort_by, Transaction.date)
    order_expr = col.asc() if sort_dir == "asc" else col.desc()
    transactions = query.order_by(order_expr, Transaction.id.desc()).all()

    filters = {
        "search": search,
        "category": category,
        "type": txn_type,
        "payment_method": payment_method,
        "start_date": start_date,
        "end_date": end_date,
        "min_amount": min_amount,
        "max_amount": max_amount,
        "sort_by": sort_by if sort_by in sort_column_map else "date",
        "sort_dir": "asc" if sort_dir == "asc" else "desc",
    }
    return transactions, filters


def register_routes(app):
    """Register context processors, CSRF hook, and all application routes."""

    @app.context_processor
    def inject_globals():
        user = getattr(g, "current_user", None)
        if user is None and session.get("user_id"):
            user = db.session.get(User, session["user_id"])
            g.current_user = user
        return {
            "csrf_token": _get_csrf_token,
            "current_user": user,
            "payment_methods": PAYMENT_METHODS,
            "transaction_types": ALLOWED_TYPES,
            "recurring_frequencies": RECURRING_FREQUENCIES,
            "current_year": date.today().year,
        }

    @app.before_request
    def verify_csrf_on_post():
        if request.method == "POST":
            expected = session.get("_csrf_token", "")
            provided = (
                request.form.get("csrf_token")
                or request.headers.get("X-CSRF-Token")
                or ""
            )
            if (
                not expected
                or not provided
                or not hmac.compare_digest(expected, provided)
            ):
                abort(403)

    # -------------------- Authentication --------------------

    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        if session.get("user_id") and db.session.get(User, session["user_id"]):
            return redirect(url_for("home"))

        if request.method == "POST":
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""

            if not username or len(username) > 50:
                flash("Username must be between 1 and 50 characters.", "error")
                return render_template("signup.html", username=username), 400

            if len(password) < 4:
                flash("Password must be at least 4 characters long.", "error")
                return render_template("signup.html", username=username), 400

            if User.query.filter_by(username=username).first():
                flash("Username already exists. Please choose another.", "error")
                return render_template("signup.html", username=username), 409

            user = User(
                username=username,
                password=generate_password_hash(password),
            )
            db.session.add(user)
            db.session.commit()

            flash("Account created! Please log in.", "success")
            return redirect(url_for("login"))

        return render_template("signup.html", username="")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("user_id") and db.session.get(User, session["user_id"]):
            return redirect(url_for("home"))

        if request.method == "POST":
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""

            user = User.query.filter_by(username=username).first()
            authenticated = False
            if user:
                if user.password.startswith(("pbkdf2:", "scrypt:")):
                    authenticated = check_password_hash(user.password, password)
                elif hmac.compare_digest(user.password, password):
                    authenticated = True
                    user.password = generate_password_hash(password)
                    db.session.commit()

            if authenticated:
                session["user_id"] = user.id
                session["_csrf_token"] = secrets.token_urlsafe(32)
                return redirect(url_for("home"))

            flash("Invalid username or password.", "error")
            return render_template("login.html", username=username), 401

        return render_template("login.html", username="")

    @app.route("/logout", methods=["POST"])
    @login_required
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # -------------------- Dashboard --------------------

    @app.route("/")
    @login_required
    def home():
        user_id = session["user_id"]
        all_transactions = (
            Transaction.query.filter_by(user_id=user_id)
            .order_by(Transaction.date.desc(), Transaction.id.desc())
            .all()
        )
        budgets = Budget.query.filter_by(user_id=user_id).all()
        goals = (
            Goal.query.filter_by(user_id=user_id)
            .order_by(Goal.target_date.asc())
            .all()
        )
        recurring = RecurringPayment.query.filter_by(user_id=user_id).all()
        nw_accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        nw_snaps = NetWorthSnapshot.query.filter_by(user_id=user_id).all()
        categories, color_map, _ = get_user_categories(user_id)

        metrics = compute_dashboard_metrics(all_transactions, budgets, goals)
        insights = generate_spending_insights(
            all_transactions,
            budgets,
            goals,
            existing_recurring_titles=[r.title for r in recurring],
        )
        recurring_overview = compute_recurring_overview(recurring)
        nw_overview = compute_net_worth_overview(nw_accounts, nw_snaps)
        category_colors = [
            color_map.get(c, "#6366f1") for c in metrics["category_labels"]
        ]

        return render_template(
            "index.html",
            active_page="dashboard",
            metrics=metrics,
            insights=insights,
            recurring_overview=recurring_overview,
            nw_overview=nw_overview,
            categories=categories,
            category_colors=category_colors,
            today=date.today().strftime("%Y-%m-%d"),
        )

    # -------------------- Transactions & Categories --------------------

    @app.route("/transactions")
    @login_required
    def transactions_page():
        user_id = session["user_id"]
        transactions, filters = _filter_and_sort_transactions(user_id, request.args)
        categories, color_map, custom_categories = get_user_categories(user_id)

        filtered_income = round(
            sum(t.amount for t in transactions if t.type == "Income"), 2
        )
        filtered_expense = round(
            sum(t.amount for t in transactions if t.type == "Expense"), 2
        )

        return render_template(
            "transactions.html",
            active_page="transactions",
            transactions=transactions,
            filters=filters,
            categories=categories,
            color_map=color_map,
            custom_categories=custom_categories,
            filtered_income=filtered_income,
            filtered_expense=filtered_expense,
            today=date.today().strftime("%Y-%m-%d"),
        )

    @app.route("/add", methods=["POST"])
    @login_required
    def add_transaction():
        user_id = session["user_id"]
        categories, _, _ = get_user_categories(user_id)
        data, error = _parse_transaction_form(request.form, user_id, categories)
        if error:
            flash(error, "error")
            return redirect(_safe_redirect_target("home"))

        txn = Transaction(user_id=user_id, **data)
        db.session.add(txn)
        db.session.commit()
        flash(
            f"Added {txn.type.lower()} '{txn.description}' ({txn.category}).",
            "success",
        )
        return redirect(_safe_redirect_target("home"))

    @app.route("/edit/<int:id>", methods=["GET"])
    @login_required
    def edit_transaction(id):
        txn = _get_owned_transaction(id)
        categories, _, _ = get_user_categories(session["user_id"])
        return render_template(
            "edit.html",
            active_page="transactions",
            transaction=txn,
            categories=categories,
        )

    @app.route("/update/<int:id>", methods=["POST"])
    @login_required
    def update_transaction(id):
        user_id = session["user_id"]
        txn = _get_owned_transaction(id)
        categories, _, _ = get_user_categories(user_id)
        data, error = _parse_transaction_form(request.form, user_id, categories)
        if error:
            flash(error, "error")
            return (
                render_template(
                    "edit.html",
                    active_page="transactions",
                    transaction=txn,
                    categories=categories,
                ),
                400,
            )

        txn.description = data["description"]
        txn.amount = data["amount"]
        txn.date = data["date"]
        txn.category = data["category"]
        txn.type = data["type"]
        txn.payment_method = data["payment_method"]
        db.session.commit()

        flash("Transaction updated.", "success")
        return redirect(url_for("transactions_page"))

    @app.route("/delete/<int:id>", methods=["POST"])
    @login_required
    def delete_transaction(id):
        txn = _get_owned_transaction(id)
        db.session.delete(txn)
        db.session.commit()
        flash("Transaction deleted.", "success")
        return redirect(_safe_redirect_target("transactions_page"))

    @app.route("/clear", methods=["POST"])
    @login_required
    def clear_data():
        Transaction.query.filter_by(user_id=session["user_id"]).delete()
        db.session.commit()
        flash("All your transactions have been cleared.", "success")
        return redirect(_safe_redirect_target("transactions_page"))

    @app.route("/categories/add", methods=["POST"])
    @login_required
    def add_category():
        user_id = session["user_id"]
        name = (request.form.get("name") or "").strip()
        kind = (request.form.get("kind") or "Expense").strip()
        color = (request.form.get("color") or "#6366f1").strip()

        if not name or len(name) > 50:
            flash("Category name must be 1–50 characters.", "error")
            return redirect(url_for("transactions_page"))

        if kind not in ("Expense", "Income", "Both"):
            kind = "Expense"
        if not color.startswith("#") or len(color) not in (4, 7):
            color = "#6366f1"

        all_names, _, _ = get_user_categories(user_id)
        if any(existing.lower() == name.lower() for existing in all_names):
            flash(f"Category '{name}' already exists.", "error")
            return redirect(url_for("transactions_page"))

        db.session.add(Category(user_id=user_id, name=name, kind=kind, color=color))
        db.session.commit()
        flash(f"Custom category '{name}' added.", "success")
        return redirect(url_for("transactions_page"))

    @app.route("/categories/delete/<int:id>", methods=["POST"])
    @login_required
    def delete_category(id):
        cat = Category.query.filter_by(id=id, user_id=session["user_id"]).first()
        if cat is None:
            abort(404)
        db.session.delete(cat)
        db.session.commit()
        flash(f"Removed custom category '{cat.name}'.", "success")
        return redirect(url_for("transactions_page"))

    # -------------------- Budgets --------------------

    @app.route("/budgets")
    @login_required
    def budgets_page():
        user_id = session["user_id"]
        month_str = (request.args.get("month") or date.today().strftime("%Y-%m")).strip()
        if len(month_str) != 7 or not parse_date_safe(f"{month_str}-01"):
            month_str = date.today().strftime("%Y-%m")

        transactions = Transaction.query.filter_by(user_id=user_id).all()
        budgets = Budget.query.filter_by(user_id=user_id).all()
        categories, _, _ = get_user_categories(user_id)

        budget_status = compute_budget_status(transactions, budgets, month_str)
        recommendations = generate_budget_recommendations(
            transactions, budgets, month_str
        )

        return render_template(
            "budgets.html",
            active_page="budgets",
            month=month_str,
            budget_status=budget_status,
            recommendations=recommendations,
            categories=categories,
        )

    @app.route("/budgets/save", methods=["POST"])
    @login_required
    def save_budget():
        user_id = session["user_id"]
        month_str = (request.form.get("month") or date.today().strftime("%Y-%m")).strip()
        category = (request.form.get("category") or "").strip()
        raw_limit = (request.form.get("limit_amount") or "").strip()

        if len(month_str) != 7 or not parse_date_safe(f"{month_str}-01"):
            flash("Invalid budget month.", "error")
            return redirect(url_for("budgets_page"))

        categories, _, _ = get_user_categories(user_id)
        if category not in categories:
            flash("Please choose a valid category.", "error")
            return redirect(url_for("budgets_page", month=month_str))

        try:
            limit_amt = float(raw_limit)
        except ValueError:
            flash("Budget limit must be a valid number.", "error")
            return redirect(url_for("budgets_page", month=month_str))

        if not math.isfinite(limit_amt) or limit_amt <= 0:
            flash("Budget limit must be greater than zero.", "error")
            return redirect(url_for("budgets_page", month=month_str))

        existing = Budget.query.filter_by(
            user_id=user_id, month=month_str, category=category
        ).first()
        if existing:
            existing.limit_amount = round(limit_amt, 2)
            flash(f"Updated {category} budget for {month_str}.", "success")
        else:
            db.session.add(
                Budget(
                    user_id=user_id,
                    month=month_str,
                    category=category,
                    limit_amount=round(limit_amt, 2),
                )
            )
            flash(f"Set {category} budget for {month_str}.", "success")

        db.session.commit()
        return redirect(url_for("budgets_page", month=month_str))

    @app.route("/budgets/delete/<int:id>", methods=["POST"])
    @login_required
    def delete_budget(id):
        budget = Budget.query.filter_by(id=id, user_id=session["user_id"]).first()
        if budget is None:
            abort(404)
        month_str = budget.month
        db.session.delete(budget)
        db.session.commit()
        flash("Budget removed.", "success")
        return redirect(url_for("budgets_page", month=month_str))

    # -------------------- Recurring Payments Manager --------------------

    @app.route("/recurring")
    @login_required
    def recurring_page():
        user_id = session["user_id"]
        payments = RecurringPayment.query.filter_by(user_id=user_id).all()
        transactions = Transaction.query.filter_by(user_id=user_id).all()
        categories, _, _ = get_user_categories(user_id)

        overview = compute_recurring_overview(payments)
        from services.smart import detect_recurring_expenses

        detected = detect_recurring_expenses(
            transactions, existing_titles=[p.title for p in payments]
        )

        return render_template(
            "recurring.html",
            active_page="recurring",
            overview=overview,
            detected=detected,
            categories=categories,
            today=date.today().strftime("%Y-%m-%d"),
        )

    @app.route("/recurring/add", methods=["POST"])
    @login_required
    def add_recurring():
        user_id = session["user_id"]
        title = (request.form.get("title") or "").strip()
        raw_amount = (request.form.get("amount") or "").strip()
        category = (request.form.get("category") or "Bills").strip()
        rtype = (request.form.get("type") or "Expense").strip()
        method = (request.form.get("payment_method") or "UPI").strip()
        frequency = (request.form.get("frequency") or "monthly").strip().lower()
        next_due_date = (request.form.get("next_due_date") or "").strip()
        is_subscription = request.form.get("is_subscription") == "1"

        if not title or len(title) > 100:
            flash("Title must be between 1 and 100 characters.", "error")
            return redirect(url_for("recurring_page"))

        try:
            amount = float(raw_amount)
        except ValueError:
            flash("Please enter a valid numeric amount.", "error")
            return redirect(url_for("recurring_page"))

        if not math.isfinite(amount) or amount <= 0:
            flash("Amount must be greater than zero.", "error")
            return redirect(url_for("recurring_page"))

        if frequency not in RECURRING_FREQUENCIES:
            flash("Please choose a valid frequency.", "error")
            return redirect(url_for("recurring_page"))

        if rtype not in ALLOWED_TYPES:
            flash("Please choose Income or Expense.", "error")
            return redirect(url_for("recurring_page"))

        if not parse_date_safe(next_due_date):
            flash("Please choose a valid next due date.", "error")
            return redirect(url_for("recurring_page"))

        categories, _, _ = get_user_categories(user_id)
        if category not in categories:
            category = "Bills" if rtype == "Expense" else "Salary"
        if method not in PAYMENT_METHODS:
            method = "Other"

        db.session.add(
            RecurringPayment(
                user_id=user_id,
                title=title,
                amount=round(amount, 2),
                category=category,
                type=rtype,
                payment_method=method,
                frequency=frequency,
                next_due_date=next_due_date[:10],
                is_subscription=is_subscription,
                active=True,
            )
        )
        db.session.commit()
        flash(f"Scheduled recurring payment '{title}'.", "success")
        return redirect(url_for("recurring_page"))

    @app.route("/recurring/pay/<int:id>", methods=["POST"])
    @login_required
    def pay_recurring(id):
        payment = RecurringPayment.query.filter_by(
            id=id, user_id=session["user_id"]
        ).first()
        if payment is None:
            abort(404)

        log_txn = request.form.get("log_transaction") == "1"
        next_due, logged = mark_recurring_paid(payment, log_transaction=log_txn)
        if log_txn and logged:
            flash(
                f"Marked '{payment.title}' paid and logged transaction. Next due: {next_due}.",
                "success",
            )
        elif log_txn and not logged:
            flash(
                f"Marked '{payment.title}' paid (matching transaction already existed today). Next due: {next_due}.",
                "success",
            )
        else:
            flash(
                f"Marked '{payment.title}' paid. Next due date advanced to {next_due}.",
                "success",
            )
        return redirect(url_for("recurring_page"))

    @app.route("/recurring/toggle/<int:id>", methods=["POST"])
    @login_required
    def toggle_recurring(id):
        payment = RecurringPayment.query.filter_by(
            id=id, user_id=session["user_id"]
        ).first()
        if payment is None:
            abort(404)
        payment.active = not payment.active
        db.session.commit()
        state = "resumed" if payment.active else "paused"
        flash(f"Recurring payment '{payment.title}' {state}.", "success")
        return redirect(url_for("recurring_page"))

    @app.route("/recurring/delete/<int:id>", methods=["POST"])
    @login_required
    def delete_recurring(id):
        payment = RecurringPayment.query.filter_by(
            id=id, user_id=session["user_id"]
        ).first()
        if payment is None:
            abort(404)
        db.session.delete(payment)
        db.session.commit()
        flash("Recurring payment removed.", "success")
        return redirect(url_for("recurring_page"))

    # -------------------- Net Worth Dashboard --------------------

    @app.route("/net-worth")
    @login_required
    def net_worth_page():
        user_id = session["user_id"]
        accounts = (
            NetWorthAccount.query.filter_by(user_id=user_id)
            .order_by(NetWorthAccount.kind.asc(), NetWorthAccount.bucket.asc(), NetWorthAccount.name.asc())
            .all()
        )
        snapshots = (
            NetWorthSnapshot.query.filter_by(user_id=user_id)
            .order_by(NetWorthSnapshot.month.asc())
            .all()
        )
        overview = compute_net_worth_overview(accounts, snapshots)

        return render_template(
            "net_worth.html",
            active_page="net_worth",
            overview=overview,
            asset_buckets=ASSET_BUCKETS,
            liability_buckets=LIABILITY_BUCKETS,
            all_buckets=ALL_NET_WORTH_BUCKETS,
            current_month=date.today().strftime("%Y-%m"),
        )

    @app.route("/net-worth/add", methods=["POST"])
    @login_required
    def add_net_worth_account():
        user_id = session["user_id"]
        name = (request.form.get("name") or "").strip()
        bucket = (request.form.get("bucket") or "").strip()
        raw_balance = (request.form.get("balance") or "").strip()
        notes = (request.form.get("notes") or "").strip()[:160]

        if not name or len(name) > 80:
            flash("Account name must be 1–80 characters.", "error")
            return redirect(url_for("net_worth_page"))

        if bucket not in ALL_NET_WORTH_BUCKETS:
            flash("Please choose a valid asset or liability bucket.", "error")
            return redirect(url_for("net_worth_page"))

        try:
            balance = float(raw_balance)
        except ValueError:
            flash("Balance must be a valid number.", "error")
            return redirect(url_for("net_worth_page"))

        if not math.isfinite(balance) or balance < 0:
            flash("Balance cannot be negative.", "error")
            return redirect(url_for("net_worth_page"))

        kind = "Asset" if bucket in ASSET_BUCKETS else "Liability"
        db.session.add(
            NetWorthAccount(
                user_id=user_id,
                name=name,
                bucket=bucket,
                kind=kind,
                balance=round(balance, 2),
                notes=notes,
            )
        )
        db.session.flush()
        all_accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        upsert_current_snapshot(user_id, all_accounts)
        flash(f"Added {kind.lower()} '{name}'.", "success")
        return redirect(url_for("net_worth_page"))

    @app.route("/net-worth/update/<int:id>", methods=["POST"])
    @login_required
    def update_net_worth_account(id):
        user_id = session["user_id"]
        acc = NetWorthAccount.query.filter_by(id=id, user_id=user_id).first()
        if acc is None:
            abort(404)

        raw_balance = (request.form.get("balance") or "").strip()
        try:
            balance = float(raw_balance)
        except ValueError:
            flash("Balance must be a valid number.", "error")
            return redirect(url_for("net_worth_page"))

        if not math.isfinite(balance) or balance < 0:
            flash("Balance cannot be negative.", "error")
            return redirect(url_for("net_worth_page"))

        acc.balance = round(balance, 2)
        acc.updated_at = date.today().strftime("%Y-%m-%d")
        all_accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        upsert_current_snapshot(user_id, all_accounts)
        flash(f"Updated '{acc.name}' valuation.", "success")
        return redirect(url_for("net_worth_page"))

    @app.route("/net-worth/delete/<int:id>", methods=["POST"])
    @login_required
    def delete_net_worth_account(id):
        user_id = session["user_id"]
        acc = NetWorthAccount.query.filter_by(id=id, user_id=user_id).first()
        if acc is None:
            abort(404)
        db.session.delete(acc)
        db.session.flush()
        all_accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        upsert_current_snapshot(user_id, all_accounts)
        flash("Account removed from Net Worth.", "success")
        return redirect(url_for("net_worth_page"))

    @app.route("/net-worth/snapshot", methods=["POST"])
    @login_required
    def record_net_worth_snapshot():
        user_id = session["user_id"]
        month_str = (request.form.get("month") or date.today().strftime("%Y-%m")).strip()
        if len(month_str) != 7 or not parse_date_safe(f"{month_str}-01"):
            flash("Invalid snapshot month.", "error")
            return redirect(url_for("net_worth_page"))
        accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        upsert_current_snapshot(user_id, accounts, month_str=month_str)
        flash(f"Saved net worth snapshot for {month_str}.", "success")
        return redirect(url_for("net_worth_page"))

    # -------------------- Financial Calendar --------------------

    @app.route("/calendar")
    @login_required
    def calendar_page():
        user_id = session["user_id"]
        month_str = (request.args.get("month") or date.today().strftime("%Y-%m")).strip()
        if len(month_str) != 7 or not parse_date_safe(f"{month_str}-01"):
            month_str = date.today().strftime("%Y-%m")

        transactions = (
            Transaction.query.filter(
                Transaction.user_id == user_id,
                Transaction.date.like(f"{month_str}-%"),
            )
            .order_by(Transaction.date.asc(), Transaction.id.asc())
            .all()
        )
        recurring = RecurringPayment.query.filter_by(user_id=user_id).all()
        budgets = Budget.query.filter_by(user_id=user_id, month=month_str).all()
        goals = Goal.query.filter_by(user_id=user_id).all()

        cal_data = build_financial_calendar(
            month_str, transactions, recurring, budgets, goals
        )
        return render_template(
            "calendar.html",
            active_page="calendar",
            cal=cal_data,
        )

    # -------------------- Analytics --------------------

    @app.route("/analytics")
    @login_required
    def analytics_page():
        user_id = session["user_id"]
        preset = (request.args.get("preset") or "").strip().lower()
        granularity = (request.args.get("granularity") or "monthly").strip().lower()
        if granularity not in ("daily", "weekly", "monthly", "yearly"):
            granularity = "monthly"

        today_dt = date.today()
        start_date = (request.args.get("start_date") or "").strip()
        end_date = (request.args.get("end_date") or "").strip()

        if preset == "7d":
            start_date = (today_dt - timedelta(days=6)).strftime("%Y-%m-%d")
            end_date = today_dt.strftime("%Y-%m-%d")
            granularity = "daily"
        elif preset == "30d":
            start_date = (today_dt - timedelta(days=29)).strftime("%Y-%m-%d")
            end_date = today_dt.strftime("%Y-%m-%d")
            granularity = "daily"
        elif preset == "90d":
            start_date = (today_dt - timedelta(days=89)).strftime("%Y-%m-%d")
            end_date = today_dt.strftime("%Y-%m-%d")
            granularity = "weekly"
        elif preset == "ytd":
            start_date = date(today_dt.year, 1, 1).strftime("%Y-%m-%d")
            end_date = today_dt.strftime("%Y-%m-%d")
            granularity = "monthly"
        elif preset == "all":
            start_date = ""
            end_date = ""

        transactions = (
            Transaction.query.filter_by(user_id=user_id)
            .order_by(Transaction.date.asc())
            .all()
        )
        _, color_map, _ = get_user_categories(user_id)

        analytics = compute_analytics(
            transactions,
            start_date=start_date or None,
            end_date=end_date or None,
            granularity=granularity,
        )
        cat_colors = [
            color_map.get(c, "#6366f1") for c in analytics["category_labels"]
        ]

        return render_template(
            "analytics.html",
            active_page="analytics",
            analytics=analytics,
            cat_colors=cat_colors,
            start_date=start_date,
            end_date=end_date,
            granularity=granularity,
            preset=preset,
        )

    # -------------------- Financial Goals --------------------

    @app.route("/goals")
    @login_required
    def goals_page():
        goals = (
            Goal.query.filter_by(user_id=session["user_id"])
            .order_by(Goal.target_date.asc(), Goal.id.desc())
            .all()
        )
        goals_summary = compute_goals_progress(goals)
        return render_template(
            "goals.html",
            active_page="goals",
            goals_summary=goals_summary,
            today=date.today().strftime("%Y-%m-%d"),
        )

    @app.route("/goals/add", methods=["POST"])
    @login_required
    def add_goal():
        title = (request.form.get("title") or "").strip()
        raw_target = (request.form.get("target_amount") or "").strip()
        raw_saved = (request.form.get("saved_amount") or "0").strip()
        target_date = (request.form.get("target_date") or "").strip()

        if not title or len(title) > 80:
            flash("Goal title must be 1–80 characters.", "error")
            return redirect(url_for("goals_page"))

        try:
            target_amt = float(raw_target)
            saved_amt = float(raw_saved or 0)
        except ValueError:
            flash("Goal amounts must be valid numbers.", "error")
            return redirect(url_for("goals_page"))

        if not math.isfinite(target_amt) or target_amt <= 0:
            flash("Target amount must be positive.", "error")
            return redirect(url_for("goals_page"))

        if not math.isfinite(saved_amt) or saved_amt < 0:
            flash("Initial saved amount cannot be negative.", "error")
            return redirect(url_for("goals_page"))

        if not parse_date_safe(target_date):
            flash("Please choose a valid target date.", "error")
            return redirect(url_for("goals_page"))

        db.session.add(
            Goal(
                user_id=session["user_id"],
                title=title,
                target_amount=round(target_amt, 2),
                saved_amount=round(saved_amt, 2),
                target_date=target_date[:10],
            )
        )
        db.session.commit()
        flash(f"Goal '{title}' created.", "success")
        return redirect(url_for("goals_page"))

    @app.route("/goals/contribute/<int:id>", methods=["POST"])
    @login_required
    def contribute_goal(id):
        goal = Goal.query.filter_by(id=id, user_id=session["user_id"]).first()
        if goal is None:
            abort(404)

        raw_delta = (request.form.get("amount") or "").strip()
        action = (request.form.get("action") or "add").strip()
        try:
            amt = float(raw_delta)
        except ValueError:
            flash("Please enter a valid amount.", "error")
            return redirect(url_for("goals_page"))

        if not math.isfinite(amt) or amt <= 0:
            flash("Contribution amount must be positive.", "error")
            return redirect(url_for("goals_page"))

        if action == "withdraw":
            goal.saved_amount = round(max(goal.saved_amount - amt, 0.0), 2)
            flash(f"Withdrew ₹{amt:,.2f} from '{goal.title}'.", "success")
        else:
            goal.saved_amount = round(goal.saved_amount + amt, 2)
            flash(f"Saved ₹{amt:,.2f} toward '{goal.title}'.", "success")

        db.session.commit()
        return redirect(url_for("goals_page"))

    @app.route("/goals/delete/<int:id>", methods=["POST"])
    @login_required
    def delete_goal(id):
        goal = Goal.query.filter_by(id=id, user_id=session["user_id"]).first()
        if goal is None:
            abort(404)
        db.session.delete(goal)
        db.session.commit()
        flash("Goal deleted.", "success")
        return redirect(url_for("goals_page"))

    # -------------------- Smart Insights & Advanced Reporting --------------------

    @app.route("/insights")
    @login_required
    def insights_page():
        user_id = session["user_id"]
        transactions = (
            Transaction.query.filter_by(user_id=user_id)
            .order_by(Transaction.date.desc(), Transaction.id.desc())
            .all()
        )
        budgets = Budget.query.filter_by(user_id=user_id).all()
        goals = Goal.query.filter_by(user_id=user_id).all()
        recurring = RecurringPayment.query.filter_by(user_id=user_id).all()

        insights = generate_spending_insights(
            transactions,
            budgets,
            goals,
            existing_recurring_titles=[r.title for r in recurring],
        )
        ai_summary = session.pop("ai_advisor_summary", None)

        return render_template(
            "insights.html",
            active_page="insights",
            insights=insights,
            ai_summary=ai_summary,
            today_month=date.today().strftime("%Y-%m"),
            txn_count=len(transactions),
        )

    @app.route("/insights/ai-summary", methods=["POST"])
    @login_required
    def generate_ai_summary():
        user_id = session["user_id"]
        transactions = Transaction.query.filter_by(user_id=user_id).all()
        budgets = Budget.query.filter_by(user_id=user_id).all()
        goals = Goal.query.filter_by(user_id=user_id).all()

        insights = generate_spending_insights(transactions, budgets, goals)
        summary, error = fetch_ai_advisor_summary(insights)
        if error:
            flash(error, "error")
        else:
            session["ai_advisor_summary"] = summary
            flash("Generated AI advisor summary.", "success")
        return redirect(url_for("insights_page"))

    @app.route("/reports")
    @login_required
    def reports_page():
        user_id = session["user_id"]
        start_date = (request.args.get("start_date") or "").strip()
        end_date = (request.args.get("end_date") or "").strip()
        if start_date and not parse_date_safe(start_date):
            start_date = ""
        if end_date and not parse_date_safe(end_date):
            end_date = ""

        transactions = (
            Transaction.query.filter_by(user_id=user_id)
            .order_by(Transaction.date.asc())
            .all()
        )
        report_data = compute_advanced_report(
            transactions,
            start_date=start_date or None,
            end_date=end_date or None,
        )
        return render_template(
            "reports.html",
            active_page="reports",
            report=report_data,
            start_date=start_date,
            end_date=end_date,
            today_month=date.today().strftime("%Y-%m"),
        )

    @app.route("/reports/export/csv")
    @login_required
    def export_report_csv():
        user_id = session["user_id"]
        start_date = (request.args.get("start_date") or "").strip()
        end_date = (request.args.get("end_date") or "").strip()
        if start_date and not parse_date_safe(start_date):
            start_date = ""
        if end_date and not parse_date_safe(end_date):
            end_date = ""

        transactions = Transaction.query.filter_by(user_id=user_id).all()
        report_data = compute_advanced_report(
            transactions,
            start_date=start_date or None,
            end_date=end_date or None,
        )
        csv_text = export_period_summary_csv(
            report_data["analytics"],
            report_data["category_comparison"],
            start_date,
            end_date,
        )
        filename = f"financial_report_{date.today().strftime('%Y-%m-%d')}.csv"
        return Response(
            csv_text,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/export/csv")
    @login_required
    def export_csv():
        transactions, _ = _filter_and_sort_transactions(
            session["user_id"], request.args
        )
        csv_text = export_transactions_csv(transactions)
        filename = f"transactions_{date.today().strftime('%Y-%m-%d')}.csv"
        return Response(
            csv_text,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/import/csv", methods=["POST"])
    @login_required
    def import_csv():
        file = request.files.get("csv_file")
        if not file or not file.filename:
            flash("Please choose a CSV file to import.", "error")
            return redirect(url_for("insights_page"))

        user_id = session["user_id"]
        categories, _, _ = get_user_categories(user_id)
        history = Transaction.query.filter_by(user_id=user_id).all()
        created, errors, skipped = import_transactions_csv(
            file.read(), user_id, categories, user_history=history
        )

        if errors:
            preview = " ".join(errors[:3])
            flash(
                f"Import cancelled — {len(errors)} validation error(s) found (0 rows committed): {preview}",
                "error",
            )
        elif created:
            flash(f"Imported {len(created)} transaction(s) from CSV.", "success")
        else:
            flash("No transactions were imported.", "error")

        return redirect(url_for("insights_page"))

    @app.route("/report/monthly")
    @login_required
    def monthly_report():
        user_id = session["user_id"]
        month_str = (
            request.args.get("month") or date.today().strftime("%Y-%m")
        ).strip()
        if len(month_str) != 7 or not parse_date_safe(f"{month_str}-01"):
            month_str = date.today().strftime("%Y-%m")

        user = db.session.get(User, user_id)
        month_txns = (
            Transaction.query.filter(
                Transaction.user_id == user_id,
                Transaction.date.like(f"{month_str}-%"),
            )
            .order_by(Transaction.date.asc(), Transaction.id.asc())
            .all()
        )
        budgets = Budget.query.filter_by(user_id=user_id, month=month_str).all()
        goals = Goal.query.filter_by(user_id=user_id).all()

        year_num, month_num = int(month_str[:4]), int(month_str[5:7])
        last_day = calendar.monthrange(year_num, month_num)[1]
        analytics = compute_analytics(
            month_txns,
            start_date=f"{month_str}-01",
            end_date=f"{month_str}-{last_day:02d}",
            granularity="daily",
        )
        budget_status = compute_budget_status(month_txns, budgets, month_str)
        goals_summary = compute_goals_progress(goals)

        return render_template(
            "report.html",
            username=user.username,
            month=month_str,
            month_label=datetime.strptime(month_str, "%Y-%m").strftime("%B %Y"),
            transactions=month_txns,
            analytics=analytics,
            budget_status=budget_status,
            goals_summary=goals_summary,
            generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        )

    @app.route("/backup/export")
    @login_required
    def export_backup():
        user_id = session["user_id"]
        user = db.session.get(User, user_id)
        transactions = (
            Transaction.query.filter_by(user_id=user_id)
            .order_by(Transaction.date.asc(), Transaction.id.asc())
            .all()
        )
        categories = Category.query.filter_by(user_id=user_id).all()
        budgets = Budget.query.filter_by(user_id=user_id).all()
        goals = Goal.query.filter_by(user_id=user_id).all()
        recurring = RecurringPayment.query.filter_by(user_id=user_id).all()
        nw_accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        nw_snaps = NetWorthSnapshot.query.filter_by(user_id=user_id).all()

        payload = export_user_backup_json(
            user,
            transactions,
            categories,
            budgets,
            goals,
            recurring_payments=recurring,
            net_worth_accounts=nw_accounts,
            net_worth_snapshots=nw_snaps,
        )
        filename = f"expense_tracker_backup_{date.today().strftime('%Y-%m-%d')}.json"
        return Response(
            json.dumps(payload, indent=2),
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/backup/restore", methods=["POST"])
    @login_required
    def restore_backup():
        file = request.files.get("backup_file")
        if not file or not file.filename:
            flash("Please select a JSON backup file.", "error")
            return redirect(url_for("insights_page"))

        replace_existing = request.form.get("replace_existing") == "1"
        counts, error = restore_user_backup_json(
            file.read(), session["user_id"], replace_existing=replace_existing
        )
        if error:
            flash(error, "error")
        else:
            flash(
                f"Restored {counts['transactions']} transactions, "
                f"{counts['budgets']} budgets, {counts['goals']} goals, "
                f"{counts['recurring_payments']} recurring items, and "
                f"{counts['net_worth_accounts']} net worth accounts.",
                "success",
            )
        return redirect(url_for("insights_page"))

    # -------------------- Smart JSON API --------------------

    @app.route("/api/suggest-category")
    @login_required
    def api_suggest_category():
        user_id = session["user_id"]
        description = (request.args.get("description") or "").strip()
        txn_type = (request.args.get("type") or "Expense").strip()
        if txn_type not in ALLOWED_TYPES:
            txn_type = "Expense"

        categories, _, _ = get_user_categories(user_id)
        history = (
            Transaction.query.filter_by(user_id=user_id)
            .order_by(Transaction.date.desc(), Transaction.id.desc())
            .limit(100)
            .all()
        )
        category, confidence, reason = suggest_category(
            description,
            txn_type=txn_type,
            user_history=history,
            available_categories=categories,
        )
        return jsonify(
            {
                "category": category,
                "confidence": confidence,
                "reason": reason,
            }
        )
