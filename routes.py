import calendar
from datetime import date, datetime, timedelta
from functools import wraps
import hmac
import json
import math
import os
import secrets
from urllib.parse import urlsplit

from flask import (
    Response,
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
from werkzeug.security import check_password_hash, generate_password_hash

from models import (
    ALL_NET_WORTH_BUCKETS,
    ASSET_BUCKETS,
    AssetValuation,
    BondDetails,
    Budget,
    Category,
    CorporateAction,
    FixedDepositDetails,
    Goal,
    InvestmentAsset,
    InvestmentTransaction,
    LIABILITY_BUCKETS,
    NetWorthAccount,
    NetWorthSnapshot,
    PAYMENT_METHODS,
    Plan,
    Portfolio,
    RECURRING_FREQUENCIES,
    RecurringPayment,
    SubscriptionEvent,
    Transaction,
    User,
    UserSession,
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
from services.auth_service import (
    consume_auth_token,
    create_user_session,
    delete_user_account_safely,
    is_user_locked,
    issue_auth_token,
    record_failed_login,
    reset_failed_logins,
    revoke_all_sessions,
    revoke_other_sessions,
    revoke_session_by_token,
    validate_active_session,
)
from services.calendar_view import build_financial_calendar
from services.currency import (
    SUPPORTED_COUNTRIES,
    SUPPORTED_CURRENCIES,
    SUPPORTED_TIMEZONES,
    format_currency,
    get_currency_symbol,
)
from services.data_io import (
    export_account_profile_json,
    export_period_summary_csv,
    export_transactions_csv,
    export_user_backup_json,
    import_transactions_csv,
    restore_user_backup_json,
)
from services.mailer import send_email
from services.net_worth import compute_net_worth_overview, upsert_current_snapshot
from services.payment_providers import get_payment_providers
from services.recurring import compute_recurring_overview, mark_recurring_paid
from services.smart import (
    detect_recurring_expenses,
    fetch_ai_advisor_summary,
    generate_budget_recommendations,
    generate_spending_insights,
    suggest_category,
)
from services.subscriptions import (
    change_subscription_plan,
    get_or_create_subscription,
    get_user_entitlements,
    has_entitlement,
)
from services.wealth import compute_wealth_dashboard
from ai_routes import register_ai_routes
from wealth_routes import register_wealth_routes


ALLOWED_TYPES = ("Income", "Expense")


def _get_csrf_token() -> str:
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def _load_authenticated_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    user = db.session.get(User, user_id)
    if user is None:
        session.clear()
        return None

    sess_token = session.get("session_token")
    if sess_token and not validate_active_session(user.id, sess_token):
        session.clear()
        return None

    return user


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = _load_authenticated_user()
        if user is None:
            if request.path.startswith("/api/"):
                abort(401)
            return redirect(url_for("login"))
        g.current_user = user
        return view(*args, **kwargs)

    return wrapped


def _get_cached_entitlements(user_id: int) -> dict:
    flag_state = current_app.config.get("PRO_ANALYSIS_FREE", False)
    cached = getattr(g, "current_entitlements", None)
    if (
        cached is not None
        and getattr(g, "_entitlement_user_id", None) == user_id
        and getattr(g, "_entitlement_analysis_flag", None) == flag_state
    ):
        return cached
    ent = get_user_entitlements(user_id, config=current_app.config)
    g.current_entitlements = ent
    g._entitlement_user_id = user_id
    g._entitlement_analysis_flag = flag_state
    return ent


def require_entitlement(feature_code: str):
    """Server-side subscription entitlement guard for Pro features."""

    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = getattr(g, "current_user", None) or _load_authenticated_user()
            if user is None:
                if request.path.startswith("/api/"):
                    abort(401)
                return redirect(url_for("login"))

            ent = _get_cached_entitlements(user.id)
            if feature_code not in ent["features"]:
                if request.path.startswith("/api/"):
                    return (
                        jsonify(
                            {
                                "error": "Pro subscription required",
                                "feature": feature_code,
                                "upgrade_url": url_for("subscription_page"),
                            }
                        ),
                        403,
                    )
                return (
                    render_template(
                        "upgrade_required.html",
                        active_page="subscription",
                        feature_code=feature_code,
                    ),
                    403,
                )
            return view(*args, **kwargs)

        return wrapped

    return decorator


def _safe_redirect_target(fallback_endpoint: str = "home") -> str:
    target = (request.form.get("next") or "").strip()
    if (
        target
        and target.startswith("/")
        and not target.startswith(("//", "/\\"))
        and "\\" not in target
    ):
        parsed = urlsplit(target)
        if not parsed.scheme and not parsed.netloc:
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

        currency_code = (
            user.currency if user and user.currency in SUPPORTED_CURRENCIES else "INR"
        )
        currency_symbol = get_currency_symbol(currency_code)
        entitlements = _get_cached_entitlements(user.id) if user else None

        def fmt_money(val, decimals=2, code=None):
            return format_currency(val, code=code or currency_code, decimals=decimals)

        return {
            "csrf_token": _get_csrf_token,
            "current_user": user,
            "app_name": current_app.config.get("APP_NAME", "Ledger"),
            "app_tagline": current_app.config.get("APP_TAGLINE", "Personal Finance"),
            "currency_code": currency_code,
            "currency_symbol": currency_symbol,
            "fmt_money": fmt_money,
            "entitlements": entitlements,
            "supported_currencies": SUPPORTED_CURRENCIES,
            "supported_countries": SUPPORTED_COUNTRIES,
            "supported_timezones": SUPPORTED_TIMEZONES,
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

    # -------------------- Authentication & Account Recovery --------------------

    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        if _load_authenticated_user():
            return redirect(url_for("home"))

        if request.method == "POST":
            username = (request.form.get("username") or "").strip()
            email = (request.form.get("email") or "").strip().lower() or None
            password = request.form.get("password") or ""
            display_name = (request.form.get("display_name") or "").strip()[:80] or None

            if not username or len(username) > 50:
                flash("Username must be between 1 and 50 characters.", "error")
                return render_template("signup.html", username=username, email=email or ""), 400

            if email and ("@" not in email or "." not in email.split("@")[-1] or len(email) > 120):
                flash("Please enter a valid email address.", "error")
                return render_template("signup.html", username=username, email=email), 400

            if len(password) < 4:
                flash("Password must be at least 4 characters long.", "error")
                return render_template("signup.html", username=username, email=email or ""), 400

            if User.query.filter_by(username=username).first():
                flash("Username already exists. Please choose another.", "error")
                return render_template("signup.html", username=username, email=email or ""), 409

            if email and User.query.filter_by(email=email).first():
                flash("An account with this email already exists.", "error")
                return render_template("signup.html", username=username, email=email), 409

            user = User(
                username=username,
                email=email,
                email_verified=False,
                display_name=display_name or username,
                password=generate_password_hash(password),
                country=current_app.config.get("DEFAULT_COUNTRY", "IN"),
                currency=current_app.config.get("DEFAULT_CURRENCY", "INR"),
                timezone=current_app.config.get("DEFAULT_TIMEZONE", "Asia/Kolkata"),
                onboarding_completed=False,
            )
            db.session.add(user)
            db.session.commit()
            get_or_create_subscription(user.id)

            if email:
                raw_token = issue_auth_token(user.id, "verify_email", ttl_minutes=60)
                verify_url = url_for("verify_email", token=raw_token, _external=True)
                result = send_email(
                    current_app,
                    email,
                    f"Verify your {current_app.config.get('APP_NAME', 'Ledger')} email",
                    f"Welcome {user.display_name},\n\nVerify your email using this link (expires in 60 minutes):\n{verify_url}\n",
                )
                if result.get("sent"):
                    flash("Account created! Verification email sent. Please sign in.", "success")
                else:
                    flash(
                        "Account created! Verification link generated in development mailer. Please sign in.",
                        "success",
                    )
            else:
                flash("Account created! Please log in.", "success")

            return redirect(url_for("login"))

        return render_template("signup.html", username="", email="")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if _load_authenticated_user():
            return redirect(url_for("home"))

        if request.method == "POST":
            identifier = (
                request.form.get("username")
                or request.form.get("identifier")
                or ""
            ).strip()
            password = request.form.get("password") or ""

            user = User.query.filter_by(username=identifier).first()
            if user is None and "@" in identifier:
                user = User.query.filter_by(email=identifier.lower()).first()

            if user:
                locked, lock_msg = is_user_locked(user)
                if locked:
                    flash(lock_msg, "error")
                    return render_template("login.html", username=identifier), 429

            authenticated = False
            if user:
                if user.password.startswith(("pbkdf2:", "scrypt:")):
                    authenticated = check_password_hash(user.password, password)
                elif hmac.compare_digest(user.password, password):
                    authenticated = True
                    user.password = generate_password_hash(password)
                    db.session.commit()

            if authenticated and user:
                reset_failed_logins(user)
                get_or_create_subscription(user.id)
                sess_token = create_user_session(
                    user.id,
                    user_agent=request.headers.get("User-Agent", ""),
                    ip_address=request.remote_addr or "",
                    lifetime=current_app.permanent_session_lifetime,
                )
                session.permanent = True
                session["user_id"] = user.id
                session["session_token"] = sess_token
                session["_csrf_token"] = secrets.token_urlsafe(32)

                # Send browser UI users who registered with email through onboarding once
                if (
                    not user.onboarding_completed
                    and request.form.get("onboarding_flow") == "1"
                ):
                    return redirect(url_for("onboarding_page"))
                return redirect(url_for("home"))

            if user:
                record_failed_login(
                    user,
                    max_attempts=current_app.config.get("LOGIN_MAX_ATTEMPTS", 5),
                    lockout_minutes=current_app.config.get("LOGIN_LOCKOUT_MINUTES", 15),
                )

            flash("Invalid username/email or password.", "error")
            return render_template("login.html", username=identifier), 401

        return render_template("login.html", username="")

    @app.route("/logout", methods=["POST"])
    @login_required
    def logout():
        revoke_session_by_token(session["user_id"], session.get("session_token"))
        session.clear()
        return redirect(url_for("login"))

    @app.route("/verify-email/<token>")
    def verify_email(token):
        user = consume_auth_token(token, "verify_email")
        if user is None:
            flash("Verification link is invalid or has expired.", "error")
            return redirect(url_for("login")), 400

        user.email_verified = True
        db.session.commit()
        flash("Your email address is now verified.", "success")
        if _load_authenticated_user():
            return redirect(url_for("profile_page"))
        return redirect(url_for("login"))

    @app.route("/account/resend-verification", methods=["POST"])
    @login_required
    def resend_verification():
        user = g.current_user
        if not user.email:
            flash("Add an email address in Profile before verifying.", "error")
            return redirect(url_for("profile_page"))
        if user.email_verified:
            flash("Your email is already verified.", "success")
            return redirect(url_for("profile_page"))

        raw_token = issue_auth_token(user.id, "verify_email", ttl_minutes=60)
        verify_url = url_for("verify_email", token=raw_token, _external=True)
        res = send_email(
            current_app,
            user.email,
            f"Verify your {current_app.config.get('APP_NAME', 'Ledger')} email",
            f"Verify your email using this link (expires in 60 minutes):\n{verify_url}\n",
        )
        if res.get("sent"):
            flash("Verification email sent.", "success")
        else:
            flash(
                "SMTP is not configured; verification link logged in the development mailer.",
                "success",
            )
        return redirect(url_for("profile_page"))

    @app.route("/forgot-password", methods=["GET", "POST"])
    def forgot_password():
        if request.method == "POST":
            identifier = (request.form.get("identifier") or "").strip()
            user = User.query.filter_by(username=identifier).first()
            if user is None and "@" in identifier:
                user = User.query.filter_by(email=identifier.lower()).first()

            if user and user.email:
                raw_token = issue_auth_token(user.id, "reset_password", ttl_minutes=30)
                reset_url = url_for("reset_password", token=raw_token, _external=True)
                send_email(
                    current_app,
                    user.email,
                    f"Reset your {current_app.config.get('APP_NAME', 'Ledger')} password",
                    f"Reset your password using this link (expires in 30 minutes):\n{reset_url}\n",
                )

            flash(
                "If a matching account with an email exists, a password reset link has been prepared.",
                "success",
            )
            return redirect(url_for("login"))

        return render_template("forgot_password.html")

    @app.route("/reset-password/<token>", methods=["GET", "POST"])
    def reset_password(token):
        if request.method == "POST":
            new_password = request.form.get("password") or ""
            confirm = request.form.get("confirm_password") or ""

            if len(new_password) < 4:
                flash("Password must be at least 4 characters long.", "error")
                return render_template("reset_password.html", token=token), 400
            if new_password != confirm:
                flash("Passwords do not match.", "error")
                return render_template("reset_password.html", token=token), 400

            user = consume_auth_token(token, "reset_password")
            if user is None:
                flash("Password reset link is invalid or expired.", "error")
                return redirect(url_for("forgot_password")), 400

            user.password = generate_password_hash(new_password)
            user.failed_login_attempts = 0
            user.locked_until = None
            db.session.commit()
            revoke_all_sessions(user.id)

            if user.email:
                send_email(
                    current_app,
                    user.email,
                    f"Password reset for your {current_app.config.get('APP_NAME', 'Ledger')} account",
                    "Your account password was recently reset and all prior sessions were logged out.",
                )

            flash("Password updated! Please sign in with your new password.", "success")
            return redirect(url_for("login"))

        return render_template("reset_password.html", token=token)

    # -------------------- User Onboarding --------------------

    @app.route("/onboarding", methods=["GET", "POST"])
    @login_required
    def onboarding_page():
        user = g.current_user
        if request.method == "POST":
            display_name = (request.form.get("display_name") or "").strip()[:80]
            country = (request.form.get("country") or "IN").strip().upper()
            currency = (request.form.get("currency") or "INR").strip().upper()
            timezone_str = (request.form.get("timezone") or "Asia/Kolkata").strip()
            raw_income_target = (request.form.get("monthly_income_target") or "0").strip()

            if display_name:
                user.display_name = display_name
            user.country = country[:10]
            user.currency = currency if currency in SUPPORTED_CURRENCIES else "INR"
            user.timezone = timezone_str if timezone_str in SUPPORTED_TIMEZONES else "Asia/Kolkata"

            try:
                inc_target = float(raw_income_target or 0)
                if math.isfinite(inc_target) and inc_target >= 0:
                    user.monthly_income_target = round(inc_target, 2)
            except ValueError:
                pass

            # Optional first financial goal
            goal_title = (request.form.get("goal_title") or "").strip()[:80]
            raw_goal_target = (request.form.get("goal_target") or "").strip()
            goal_date = (request.form.get("goal_date") or "").strip()
            if goal_title and raw_goal_target and parse_date_safe(goal_date):
                try:
                    g_amt = float(raw_goal_target)
                    if math.isfinite(g_amt) and g_amt > 0:
                        db.session.add(
                            Goal(
                                user_id=user.id,
                                title=goal_title,
                                target_amount=round(g_amt, 2),
                                saved_amount=0.0,
                                target_date=goal_date[:10],
                            )
                        )
                except ValueError:
                    pass

            # Optional opening balance transaction
            raw_opening = (request.form.get("opening_amount") or "").strip()
            if raw_opening:
                try:
                    open_amt = float(raw_opening)
                    if math.isfinite(open_amt) and open_amt > 0:
                        db.session.add(
                            Transaction(
                                user_id=user.id,
                                description="Opening Balance",
                                amount=round(open_amt, 2),
                                category="Savings",
                                type="Income",
                                date=date.today().strftime("%Y-%m-%d"),
                                payment_method="Bank Transfer",
                            )
                        )
                except ValueError:
                    pass

            user.onboarding_completed = True
            db.session.commit()
            flash("Your workspace is ready!", "success")
            return redirect(url_for("home"))

        return render_template(
            "onboarding.html",
            default_goal_date=(date.today() + timedelta(days=180)).strftime("%Y-%m-%d"),
        )

    @app.route("/onboarding/skip", methods=["POST"])
    @login_required
    def skip_onboarding():
        user = g.current_user
        user.onboarding_completed = True
        db.session.commit()
        return redirect(url_for("home"))

    # -------------------- Dashboard --------------------

    @app.route("/")
    @login_required
    def home():
        user = g.current_user
        user_id = user.id
        cur_code = user.currency or "INR"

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
            currency_code=cur_code,
        )
        recurring_overview = compute_recurring_overview(recurring, currency_code=cur_code)
        nw_overview = compute_net_worth_overview(
            nw_accounts, nw_snaps, user_id=user_id, user_currency=cur_code
        )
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
        all_transactions, filters = _filter_and_sort_transactions(user_id, request.args)
        categories, color_map, custom_categories = get_user_categories(user_id)

        filtered_income = round(
            sum(t.amount for t in all_transactions if t.type == "Income"), 2
        )
        filtered_expense = round(
            sum(t.amount for t in all_transactions if t.type == "Expense"), 2
        )

        per_page = 50
        raw_page = (request.args.get("page") or "1").strip()
        page = int(raw_page) if raw_page.isdigit() and int(raw_page) >= 1 else 1
        total_count = len(all_transactions)
        total_pages = max(1, math.ceil(total_count / per_page))
        page = min(page, total_pages)
        start_idx = (page - 1) * per_page
        transactions = all_transactions[start_idx : start_idx + per_page]

        pagination = {
            "page": page,
            "per_page": per_page,
            "total_count": total_count,
            "total_pages": total_pages,
            "has_prev": page > 1,
            "has_next": page < total_pages,
            "start_item": start_idx + 1 if total_count else 0,
            "end_item": min(start_idx + len(transactions), total_count),
        }
        has_active_filters = any(
            filters.get(k)
            for k in (
                "search",
                "category",
                "type",
                "payment_method",
                "start_date",
                "end_date",
                "min_amount",
                "max_amount",
            )
        )

        active_nav = "transactions"
        if filters["type"] == "Income":
            active_nav = "income"
        elif filters["type"] == "Expense":
            active_nav = "expenses"

        return render_template(
            "transactions.html",
            active_page=active_nav,
            transactions=transactions,
            pagination=pagination,
            has_active_filters=has_active_filters,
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
        user = g.current_user
        user_id = user.id
        month_str = (request.args.get("month") or date.today().strftime("%Y-%m")).strip()
        if len(month_str) != 7 or not parse_date_safe(f"{month_str}-01"):
            month_str = date.today().strftime("%Y-%m")

        transactions = Transaction.query.filter_by(user_id=user_id).all()
        budgets = Budget.query.filter_by(user_id=user_id).all()
        categories, _, _ = get_user_categories(user_id)

        budget_status = compute_budget_status(transactions, budgets, month_str)
        recommendations = generate_budget_recommendations(
            transactions, budgets, month_str, currency_code=user.currency or "INR"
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
        user = g.current_user
        user_id = user.id
        payments = RecurringPayment.query.filter_by(user_id=user_id).all()
        transactions = Transaction.query.filter_by(user_id=user_id).all()
        categories, _, _ = get_user_categories(user_id)

        overview = compute_recurring_overview(
            payments, currency_code=user.currency or "INR"
        )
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

    # -------------------- Net Worth & Pro Investment Analytics --------------------

    @app.route("/net-worth")
    @login_required
    def net_worth_page():
        user_id = session["user_id"]
        accounts = (
            NetWorthAccount.query.filter_by(user_id=user_id)
            .order_by(
                NetWorthAccount.kind.asc(),
                NetWorthAccount.bucket.asc(),
                NetWorthAccount.name.asc(),
            )
            .all()
        )
        snapshots = (
            NetWorthSnapshot.query.filter_by(user_id=user_id)
            .order_by(NetWorthSnapshot.month.asc())
            .all()
        )
        user_cur = (g.current_user.currency or "INR") if g.current_user else "INR"
        overview = compute_net_worth_overview(
            accounts, snapshots, user_id=user_id, user_currency=user_cur
        )

        return render_template(
            "net_worth.html",
            active_page="net_worth",
            overview=overview,
            asset_buckets=ASSET_BUCKETS,
            liability_buckets=LIABILITY_BUCKETS,
            all_buckets=ALL_NET_WORTH_BUCKETS,
            current_month=date.today().strftime("%Y-%m"),
        )

    @app.route("/wealth/investment-analytics")
    @login_required
    @require_entitlement("pro_investment_analytics")
    def investment_analytics_page():
        user = g.current_user
        user_id = user.id
        accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        snapshots = (
            NetWorthSnapshot.query.filter_by(user_id=user_id)
            .order_by(NetWorthSnapshot.month.asc())
            .all()
        )
        user_cur = (g.current_user.currency or "INR") if g.current_user else "INR"
        overview = compute_net_worth_overview(
            accounts, snapshots, user_id=user_id, user_currency=user_cur
        )
        period = (request.args.get("period") or "all").strip().lower()
        wealth_dash = compute_wealth_dashboard(
            user_id=user_id,
            user_currency=user.currency or "INR",
            period=period,
        )
        investment_accounts = [a for a in overview["assets"] if a.bucket == "Investments"]
        manual_inv = sum(float(a.balance or 0.0) for a in investment_accounts)
        total_inv = round(manual_inv + overview["tracked_investments"], 2)
        inv_share = (
            round((total_inv / overview["total_assets"]) * 100, 1)
            if overview["total_assets"] > 0
            else 0.0
        )
        return render_template(
            "investment_analytics.html",
            active_page="wealth",
            overview=overview,
            wealth_dash=wealth_dash,
            investment_accounts=investment_accounts,
            total_investments=total_inv,
            investment_share_pct=inv_share,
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
        user_cur = (g.current_user.currency or "INR") if g.current_user else "INR"
        upsert_current_snapshot(user_id, all_accounts, user_currency=user_cur)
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
        user_cur = (g.current_user.currency or "INR") if g.current_user else "INR"
        upsert_current_snapshot(user_id, all_accounts, user_currency=user_cur)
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
        user_cur = (g.current_user.currency or "INR") if g.current_user else "INR"
        upsert_current_snapshot(user_id, all_accounts, user_currency=user_cur)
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
        user_cur = (g.current_user.currency or "INR") if g.current_user else "INR"
        upsert_current_snapshot(
            user_id, accounts, month_str=month_str, user_currency=user_cur
        )
        flash(f"Saved net worth snapshot for {month_str}.", "success")
        return redirect(url_for("net_worth_page"))

    # -------------------- Financial Calendar --------------------

    @app.route("/calendar")
    @login_required
    def calendar_page():
        user = g.current_user
        user_id = user.id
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
            month_str,
            transactions,
            recurring,
            budgets,
            goals,
            currency_code=user.currency or "INR",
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

        sym = get_currency_symbol(g.current_user.currency)
        if action == "withdraw":
            goal.saved_amount = round(max(goal.saved_amount - amt, 0.0), 2)
            flash(f"Withdrew {sym}{amt:,.2f} from '{goal.title}'.", "success")
        else:
            goal.saved_amount = round(goal.saved_amount + amt, 2)
            flash(f"Saved {sym}{amt:,.2f} toward '{goal.title}'.", "success")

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

    # -------------------- Smart Insights, Pro Endpoints & Reports --------------------

    @app.route("/insights")
    @login_required
    def insights_page():
        user = g.current_user
        user_id = user.id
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
            currency_code=user.currency or "INR",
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
    @require_entitlement("pro_ai_insights")
    def generate_ai_summary():
        user = g.current_user
        user_id = user.id
        transactions = Transaction.query.filter_by(user_id=user_id).all()
        budgets = Budget.query.filter_by(user_id=user_id).all()
        goals = Goal.query.filter_by(user_id=user_id).all()

        insights = generate_spending_insights(
            transactions, budgets, goals, currency_code=user.currency or "INR"
        )
        summary, error = fetch_ai_advisor_summary(
            insights, currency_code=user.currency or "INR"
        )
        if error:
            flash(error, "error")
        else:
            session["ai_advisor_summary"] = summary
            flash("Generated AI advisor summary.", "success")
        return redirect(url_for("insights_page"))

    @app.route("/api/pro/forecasts")
    @login_required
    @require_entitlement("pro_forecasts")
    def api_pro_forecasts():
        user = g.current_user
        transactions = Transaction.query.filter_by(user_id=user.id).all()
        budgets = Budget.query.filter_by(user_id=user.id).all()
        goals = Goal.query.filter_by(user_id=user.id).all()
        insights = generate_spending_insights(
            transactions, budgets, goals, currency_code=user.currency or "INR"
        )
        return jsonify(
            {
                "currency": user.currency or "INR",
                "scores": insights["scores"],
                "predictions": insights["predictions"],
            }
        )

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

    @app.route("/reports/detailed")
    @login_required
    @require_entitlement("pro_detailed_reports")
    def detailed_reports_page():
        user = g.current_user
        transactions = (
            Transaction.query.filter_by(user_id=user.id)
            .order_by(Transaction.date.asc())
            .all()
        )
        report_data = compute_advanced_report(transactions)
        insights = generate_spending_insights(
            transactions,
            Budget.query.filter_by(user_id=user.id).all(),
            Goal.query.filter_by(user_id=user.id).all(),
            currency_code=user.currency or "INR",
        )
        return render_template(
            "reports.html",
            active_page="reports",
            report=report_data,
            insights=insights,
            pro_detailed=True,
            start_date="",
            end_date="",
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

        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in (".csv", ".txt"):
            flash("Only .csv or .txt files are allowed for transaction import.", "error")
            return redirect(url_for("insights_page"))

        raw_bytes = file.read()
        if b"\x00" in raw_bytes:
            flash("Invalid binary content detected in CSV upload.", "error")
            return redirect(url_for("insights_page"))

        user_id = session["user_id"]
        categories, _, _ = get_user_categories(user_id)
        history = Transaction.query.filter_by(user_id=user_id).all()
        created, errors, skipped = import_transactions_csv(
            raw_bytes, user_id, categories, user_history=history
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

        user = g.current_user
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
            username=user.display_name or user.username,
            month=month_str,
            month_label=datetime.strptime(month_str, "%Y-%m").strftime("%B %Y"),
            transactions=month_txns,
            analytics=analytics,
            budget_status=budget_status,
            goals_summary=goals_summary,
            generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        )

    def _collect_user_wealth_export(user_id: int) -> dict:
        portfolios = Portfolio.query.filter_by(user_id=user_id).all()
        assets = InvestmentAsset.query.filter_by(user_id=user_id).all()
        return {
            "portfolios": portfolios,
            "portfolio_names": {p.id: p.name for p in portfolios},
            "assets": assets,
            "asset_symbols": {a.id: a.symbol for a in assets},
            "fixed_deposits": FixedDepositDetails.query.filter_by(user_id=user_id).all(),
            "bonds": BondDetails.query.filter_by(user_id=user_id).all(),
            "corporate_actions": CorporateAction.query.filter_by(user_id=user_id).all(),
            "txns": InvestmentTransaction.query.filter_by(user_id=user_id).all(),
            "valuations": AssetValuation.query.filter_by(user_id=user_id).all(),
        }

    @app.route("/backup/export")
    @login_required
    def export_backup():
        user_id = session["user_id"]
        user = g.current_user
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
            wealth_data=_collect_user_wealth_export(user_id),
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

        ext = os.path.splitext(file.filename)[1].lower()
        if ext != ".json":
            flash("Backup file must have a .json extension.", "error")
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

    # -------------------- Account, Settings, Security, Subscription & Privacy --------------------

    @app.route("/account/profile", methods=["GET", "POST"])
    @login_required
    def profile_page():
        user = g.current_user
        if request.method == "POST":
            display_name = (request.form.get("display_name") or "").strip()[:80]
            email = (request.form.get("email") or "").strip().lower() or None
            country = (request.form.get("country") or "IN").strip().upper()[:10]
            currency = (request.form.get("currency") or "INR").strip().upper()
            tz = (request.form.get("timezone") or "Asia/Kolkata").strip()

            if email and ("@" not in email or "." not in email.split("@")[-1] or len(email) > 120):
                flash("Please enter a valid email address.", "error")
                return render_template("account_profile.html", active_page="profile"), 400

            if email and email != user.email:
                other = User.query.filter(User.email == email, User.id != user.id).first()
                if other:
                    flash("That email address is already in use.", "error")
                    return render_template("account_profile.html", active_page="profile"), 409
                user.email = email
                user.email_verified = False

            user.display_name = display_name or user.username
            user.country = country
            user.currency = currency if currency in SUPPORTED_CURRENCIES else "INR"
            user.timezone = tz if tz in SUPPORTED_TIMEZONES else "Asia/Kolkata"
            db.session.commit()
            flash("Profile updated.", "success")
            return redirect(url_for("profile_page"))

        return render_template("account_profile.html", active_page="profile")

    @app.route("/account/settings", methods=["GET", "POST"])
    @login_required
    def settings_page():
        user = g.current_user
        if request.method == "POST":
            currency = (request.form.get("currency") or user.currency).strip().upper()
            tz = (request.form.get("timezone") or user.timezone).strip()
            raw_income = (request.form.get("monthly_income_target") or "0").strip()
            analytics_opt_in = request.form.get("privacy_analytics_opt_in") == "1"
            raw_retention = (request.form.get("data_retention_days") or "0").strip()

            user.currency = currency if currency in SUPPORTED_CURRENCIES else "INR"
            user.timezone = tz if tz in SUPPORTED_TIMEZONES else "Asia/Kolkata"
            user.privacy_analytics_opt_in = analytics_opt_in

            try:
                inc = float(raw_income or 0)
                if math.isfinite(inc) and inc >= 0:
                    user.monthly_income_target = round(inc, 2)
            except ValueError:
                pass

            try:
                ret_days = int(raw_retention or 0)
                if ret_days >= 0:
                    user.data_retention_days = ret_days
            except ValueError:
                pass

            db.session.commit()
            flash("Preferences & privacy settings saved.", "success")
            return redirect(url_for("settings_page"))

        return render_template("account_settings.html", active_page="settings")

    @app.route("/account/security", methods=["GET", "POST"])
    @login_required
    def security_page():
        user = g.current_user
        if request.method == "POST":
            current_pw = request.form.get("current_password") or ""
            new_pw = request.form.get("new_password") or ""
            confirm_pw = request.form.get("confirm_password") or ""

            if not check_password_hash(user.password, current_pw):
                flash("Current password is incorrect.", "error")
                return redirect(url_for("security_page"))

            if len(new_pw) < 4:
                flash("New password must be at least 4 characters long.", "error")
                return redirect(url_for("security_page"))

            if new_pw != confirm_pw:
                flash("New passwords do not match.", "error")
                return redirect(url_for("security_page"))

            user.password = generate_password_hash(new_pw)
            db.session.commit()
            revoke_other_sessions(user.id, session.get("session_token"))
            if user.email:
                send_email(
                    current_app,
                    user.email,
                    f"Security alert: {current_app.config.get('APP_NAME', 'Ledger')} password changed",
                    "Your account password was changed and other active sessions were logged out.",
                )
            flash("Password changed and other sessions logged out.", "success")
            return redirect(url_for("security_page"))

        active_sessions = (
            UserSession.query.filter_by(user_id=user.id, revoked=False)
            .order_by(UserSession.id.desc())
            .all()
        )
        return render_template(
            "account_security.html",
            active_page="security",
            sessions=active_sessions,
        )

    @app.route("/account/sessions/logout-others", methods=["POST"])
    @login_required
    def logout_other_sessions_route():
        count = revoke_other_sessions(session["user_id"], session.get("session_token"))
        flash(f"Logged out {count} other active session(s).", "success")
        return redirect(url_for("security_page"))

    @app.route("/account/subscription")
    @login_required
    def subscription_page():
        user = g.current_user
        ent = get_user_entitlements(user.id)
        plans = Plan.query.filter_by(active=True).order_by(Plan.id.asc()).all()
        events = (
            SubscriptionEvent.query.filter_by(user_id=user.id)
            .order_by(SubscriptionEvent.id.desc())
            .limit(15)
            .all()
        )
        providers = get_payment_providers()
        return render_template(
            "account_subscription.html",
            active_page="subscription",
            entitlements=ent,
            plans=plans,
            events=events,
            providers=providers,
        )

    @app.route("/account/subscription/downgrade", methods=["POST"])
    @login_required
    def downgrade_subscription():
        change_subscription_plan(
            session["user_id"],
            "free",
            provider="manual",
            notes="User downgraded to Free plan",
        )
        flash("Subscription switched to the Free plan.", "success")
        return redirect(url_for("subscription_page"))

    @app.route("/account/export-profile")
    @login_required
    def export_account_profile():
        user = g.current_user
        ent = get_user_entitlements(user.id)
        events = (
            SubscriptionEvent.query.filter_by(user_id=user.id)
            .order_by(SubscriptionEvent.id.desc())
            .all()
        )
        payload = export_account_profile_json(user, ent, events)
        filename = f"account_info_{date.today().strftime('%Y-%m-%d')}.json"
        return Response(
            json.dumps(payload, indent=2),
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/account/export-data")
    @login_required
    def export_personal_data():
        user = g.current_user
        user_id = user.id
        ent = get_user_entitlements(user_id)
        events = SubscriptionEvent.query.filter_by(user_id=user_id).all()
        transactions = Transaction.query.filter_by(user_id=user_id).all()
        categories = Category.query.filter_by(user_id=user_id).all()
        budgets = Budget.query.filter_by(user_id=user_id).all()
        goals = Goal.query.filter_by(user_id=user_id).all()
        recurring = RecurringPayment.query.filter_by(user_id=user_id).all()
        nw_accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        nw_snaps = NetWorthSnapshot.query.filter_by(user_id=user_id).all()

        backup = export_user_backup_json(
            user,
            transactions,
            categories,
            budgets,
            goals,
            recurring_payments=recurring,
            net_worth_accounts=nw_accounts,
            net_worth_snapshots=nw_snaps,
            wealth_data=_collect_user_wealth_export(user_id),
        )
        account_meta = export_account_profile_json(user, ent, events)
        full_package = {
            **account_meta,
            "financial_data": backup,
        }
        filename = f"personal_data_archive_{date.today().strftime('%Y-%m-%d')}.json"
        return Response(
            json.dumps(full_package, indent=2),
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/account/delete", methods=["POST"])
    @login_required
    def delete_account():
        user = g.current_user
        password = request.form.get("password") or ""
        confirmation = (request.form.get("confirm_text") or "").strip()

        if confirmation != "DELETE":
            flash("Type DELETE in uppercase to confirm account deletion.", "error")
            return redirect(url_for("security_page")), 400

        if not check_password_hash(user.password, password):
            flash("Password is incorrect. Account was not deleted.", "error")
            return redirect(url_for("security_page")), 403

        user_id = user.id
        delete_user_account_safely(user_id)
        session.clear()
        flash("Your account and all personal financial data have been permanently deleted.", "success")
        return redirect(url_for("signup"))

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

    register_wealth_routes(app, login_required, require_entitlement)
    register_ai_routes(app, login_required, require_entitlement)
