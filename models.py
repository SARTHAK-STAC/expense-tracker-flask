from datetime import datetime, timezone
import json
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text

db = SQLAlchemy()

DEFAULT_EXPENSE_CATEGORIES = (
    ("Food", "#10b981"),
    ("Travel", "#3b82f6"),
    ("Shopping", "#8b5cf6"),
    ("Study", "#f59e0b"),
    ("Bills", "#ef4444"),
    ("Health", "#ec4899"),
    ("Entertainment", "#06b6d4"),
    ("Savings", "#14b8a6"),
    ("Other", "#64748b"),
)

DEFAULT_INCOME_CATEGORIES = (
    ("Salary", "#10b981"),
    ("Freelance", "#3b82f6"),
    ("Savings", "#14b8a6"),
    ("Investment", "#8b5cf6"),
    ("Other", "#64748b"),
)

PAYMENT_METHODS = (
    "UPI",
    "Debit Card",
    "Credit Card",
    "Bank Transfer",
    "Cash",
    "Wallet",
    "Other",
)

RECURRING_FREQUENCIES = ("weekly", "monthly", "quarterly", "yearly")

ASSET_BUCKETS = (
    "Cash",
    "Bank Balance",
    "Savings",
    "Investments",
    "Other Assets",
)

LIABILITY_BUCKETS = (
    "Loans",
    "Credit Card Liabilities",
    "Other Debts",
)

ALL_NET_WORTH_BUCKETS = ASSET_BUCKETS + LIABILITY_BUCKETS

INVESTMENT_ASSET_TYPES = (
    "Stock",
    "Mutual Fund",
    "ETF",
    "Index Fund",
    "Other",
)

INVESTMENT_TXN_TYPES = (
    "BUY",
    "SELL",
    "DEPOSIT",
    "WITHDRAW",
    "DIVIDEND",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class User(db.Model):
    __tablename__ = "user"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    email = db.Column(db.String(120), nullable=True)
    email_verified = db.Column(db.Boolean, nullable=False, default=False)
    display_name = db.Column(db.String(80), nullable=True)
    country = db.Column(db.String(10), nullable=False, default="IN")
    currency = db.Column(db.String(10), nullable=False, default="INR")
    timezone = db.Column(db.String(60), nullable=False, default="Asia/Kolkata")
    monthly_income_target = db.Column(db.Float, nullable=False, default=0.0)
    onboarding_completed = db.Column(db.Boolean, nullable=False, default=False)
    failed_login_attempts = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.String(40), nullable=True)
    privacy_analytics_opt_in = db.Column(db.Boolean, nullable=False, default=True)
    data_retention_days = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.String(40), nullable=True, default=_utc_now_iso)
    last_login_at = db.Column(db.String(40), nullable=True)


class UserSession(db.Model):
    __tablename__ = "user_session"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    token_hash = db.Column(db.String(128), unique=True, nullable=False)
    user_agent = db.Column(db.String(200), nullable=False, default="")
    ip_address = db.Column(db.String(64), nullable=False, default="")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)
    expires_at = db.Column(db.String(40), nullable=False)
    revoked = db.Column(db.Boolean, nullable=False, default=False)

    __table_args__ = (
        db.Index("ix_user_session_user_revoked", "user_id", "revoked"),
    )


class AuthToken(db.Model):
    __tablename__ = "auth_token"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    purpose = db.Column(db.String(30), nullable=False)  # verify_email | reset_password
    token_hash = db.Column(db.String(128), unique=True, nullable=False)
    expires_at = db.Column(db.String(40), nullable=False)
    used = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.Index("ix_auth_token_user_purpose", "user_id", "purpose"),
    )


class Plan(db.Model):
    __tablename__ = "plan"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(30), unique=True, nullable=False)  # free | pro
    name = db.Column(db.String(60), nullable=False)
    description = db.Column(db.String(240), nullable=False, default="")
    price_inr_monthly = db.Column(db.Float, nullable=False, default=0.0)
    price_usd_monthly = db.Column(db.Float, nullable=False, default=0.0)
    features_json = db.Column(db.Text, nullable=False, default="[]")
    active = db.Column(db.Boolean, nullable=False, default=True)


class Subscription(db.Model):
    __tablename__ = "subscription"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    plan_code = db.Column(db.String(30), nullable=False, default="free")
    status = db.Column(db.String(20), nullable=False, default="active")  # active | expired | canceled
    started_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)
    ends_at = db.Column(db.String(40), nullable=True)
    provider = db.Column(db.String(30), nullable=False, default="free")  # free | razorpay | stripe | manual
    provider_subscription_id = db.Column(db.String(120), nullable=True)
    auto_renew = db.Column(db.Boolean, nullable=False, default=False)
    updated_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.Index("ix_sub_user_status", "user_id", "status"),
    )


class SubscriptionEvent(db.Model):
    __tablename__ = "subscription_event"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    from_plan = db.Column(db.String(30), nullable=True)
    to_plan = db.Column(db.String(30), nullable=False)
    event_type = db.Column(db.String(30), nullable=False)
    provider = db.Column(db.String(30), nullable=False, default="free")
    notes = db.Column(db.String(240), nullable=False, default="")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)


class Transaction(db.Model):
    __tablename__ = "transaction"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    description = db.Column(db.String(100), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    category = db.Column(db.String(50), nullable=False)
    type = db.Column(db.String(20), nullable=False)
    date = db.Column(db.String(20), nullable=False, index=True)
    payment_method = db.Column(db.String(30), nullable=False, default="Other")

    __table_args__ = (
        db.Index("ix_txn_user_date", "user_id", "date"),
        db.Index("ix_txn_user_type", "user_id", "type"),
    )


class Category(db.Model):
    __tablename__ = "category"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    name = db.Column(db.String(50), nullable=False)
    kind = db.Column(db.String(20), nullable=False, default="Expense")
    color = db.Column(db.String(20), nullable=False, default="#6366f1")

    __table_args__ = (
        db.UniqueConstraint("user_id", "name", name="uq_user_category_name"),
    )


class Budget(db.Model):
    __tablename__ = "budget"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    month = db.Column(db.String(7), nullable=False, index=True)  # YYYY-MM
    category = db.Column(db.String(50), nullable=False)
    limit_amount = db.Column(db.Float, nullable=False)

    __table_args__ = (
        db.UniqueConstraint(
            "user_id", "month", "category", name="uq_user_month_category_budget"
        ),
        db.Index("ix_budget_user_month", "user_id", "month"),
    )


class Goal(db.Model):
    __tablename__ = "goal"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    title = db.Column(db.String(80), nullable=False)
    target_amount = db.Column(db.Float, nullable=False)
    saved_amount = db.Column(db.Float, nullable=False, default=0.0)
    target_date = db.Column(db.String(20), nullable=False)
    created_at = db.Column(
        db.String(20),
        nullable=False,
        default=lambda: datetime.now().strftime("%Y-%m-%d"),
    )

    __table_args__ = (
        db.Index("ix_goal_user_date", "user_id", "target_date"),
    )


class RecurringPayment(db.Model):
    __tablename__ = "recurring_payment"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    title = db.Column(db.String(100), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    category = db.Column(db.String(50), nullable=False)
    type = db.Column(db.String(20), nullable=False, default="Expense")
    payment_method = db.Column(db.String(30), nullable=False, default="UPI")
    frequency = db.Column(db.String(20), nullable=False, default="monthly")
    next_due_date = db.Column(db.String(20), nullable=False, index=True)
    last_paid_date = db.Column(db.String(20), nullable=True)
    is_subscription = db.Column(db.Boolean, nullable=False, default=False)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(
        db.String(20),
        nullable=False,
        default=lambda: datetime.now().strftime("%Y-%m-%d"),
    )

    __table_args__ = (
        db.Index("ix_rec_user_due", "user_id", "next_due_date"),
    )


class NetWorthAccount(db.Model):
    __tablename__ = "net_worth_account"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    name = db.Column(db.String(80), nullable=False)
    bucket = db.Column(db.String(40), nullable=False)
    kind = db.Column(db.String(20), nullable=False)  # Asset | Liability
    balance = db.Column(db.Float, nullable=False, default=0.0)
    notes = db.Column(db.String(160), nullable=False, default="")
    updated_at = db.Column(
        db.String(20),
        nullable=False,
        default=lambda: datetime.now().strftime("%Y-%m-%d"),
    )

    __table_args__ = (
        db.Index("ix_nw_acc_user_kind", "user_id", "kind"),
    )


class NetWorthSnapshot(db.Model):
    __tablename__ = "net_worth_snapshot"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    month = db.Column(db.String(7), nullable=False)  # YYYY-MM
    total_assets = db.Column(db.Float, nullable=False, default=0.0)
    total_liabilities = db.Column(db.Float, nullable=False, default=0.0)
    net_worth = db.Column(db.Float, nullable=False, default=0.0)
    recorded_at = db.Column(
        db.String(20),
        nullable=False,
        default=lambda: datetime.now().strftime("%Y-%m-%d"),
    )

    __table_args__ = (
        db.UniqueConstraint("user_id", "month", name="uq_nw_snapshot_user_month"),
        db.Index("ix_nw_snap_user_month", "user_id", "month"),
    )


class Portfolio(db.Model):
    __tablename__ = "portfolio"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    name = db.Column(db.String(80), nullable=False)
    description = db.Column(db.String(200), nullable=False, default="")
    base_currency = db.Column(db.String(10), nullable=False, default="INR")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.UniqueConstraint("user_id", "name", name="uq_user_portfolio_name"),
    )


class InvestmentAsset(db.Model):
    __tablename__ = "investment_asset"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    portfolio_id = db.Column(
        db.Integer, db.ForeignKey("portfolio.id"), nullable=False, index=True
    )
    symbol = db.Column(db.String(40), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    asset_type = db.Column(db.String(30), nullable=False, default="Stock")
    exchange = db.Column(db.String(30), nullable=False, default="NSE")
    currency = db.Column(db.String(10), nullable=False, default="INR")
    isin = db.Column(db.String(30), nullable=True)
    manual_price = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=True)
    manual_price_updated_at = db.Column(db.String(40), nullable=True)
    notes = db.Column(db.String(200), nullable=False, default="")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.UniqueConstraint("portfolio_id", "symbol", name="uq_portfolio_asset_symbol"),
        db.Index("ix_inv_asset_user_port", "user_id", "portfolio_id"),
    )


class InvestmentTransaction(db.Model):
    __tablename__ = "investment_transaction"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    portfolio_id = db.Column(
        db.Integer, db.ForeignKey("portfolio.id"), nullable=False, index=True
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("investment_asset.id"), nullable=True, index=True
    )
    txn_type = db.Column(db.String(20), nullable=False)  # BUY | SELL | DEPOSIT | WITHDRAW | DIVIDEND
    units = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False, default=0)
    price_per_unit = db.Column(
        db.Numeric(18, 6, asdecimal=True), nullable=False, default=0
    )
    fees = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False, default=0)
    taxes = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False, default=0)
    txn_date = db.Column(db.String(20), nullable=False, index=True)
    notes = db.Column(db.String(200), nullable=False, default="")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.Index("ix_inv_txn_user_asset_date", "user_id", "asset_id", "txn_date"),
        db.Index("ix_inv_txn_user_port_date", "user_id", "portfolio_id", "txn_date"),
    )


class MarketPriceCache(db.Model):
    __tablename__ = "market_price_cache"

    id = db.Column(db.Integer, primary_key=True)
    symbol = db.Column(db.String(40), nullable=False)
    exchange = db.Column(db.String(30), nullable=False, default="GLOBAL")
    currency = db.Column(db.String(10), nullable=False, default="INR")
    price = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False)
    source = db.Column(db.String(60), nullable=False)
    as_of = db.Column(db.String(40), nullable=False)
    fetched_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)
    history_json = db.Column(db.Text, nullable=False, default="[]")

    __table_args__ = (
        db.UniqueConstraint("symbol", "exchange", name="uq_market_symbol_exchange"),
        db.Index("ix_market_symbol", "symbol", "exchange"),
    )


def _seed_plans():
    """Idempotently ensure Free and Pro plan definitions exist."""
    plans_data = [
        {
            "code": "free",
            "name": "Free",
            "description": "Essential cashflow, budgeting, goals, and net worth tracking.",
            "price_inr_monthly": 0.0,
            "price_usd_monthly": 0.0,
            "features": [
                "basic_tracking",
                "basic_budgets",
                "savings_goals",
                "basic_analytics",
                "manual_net_worth",
                "basic_insights",
            ],
        },
        {
            "code": "pro",
            "name": "Pro",
            "description": "AI financial advisor, advanced forecasts, detailed reports, and investment analytics.",
            "price_inr_monthly": 299.0,
            "price_usd_monthly": 4.99,
            "features": [
                "basic_tracking",
                "basic_budgets",
                "savings_goals",
                "basic_analytics",
                "manual_net_worth",
                "basic_insights",
                "pro_ai_insights",
                "pro_forecasts",
                "pro_detailed_reports",
                "pro_investment_analytics",
                "pro_enhanced_intelligence",
            ],
        },
    ]

    for p in plans_data:
        existing = Plan.query.filter_by(code=p["code"]).first()
        if existing is None:
            db.session.add(
                Plan(
                    code=p["code"],
                    name=p["name"],
                    description=p["description"],
                    price_inr_monthly=p["price_inr_monthly"],
                    price_usd_monthly=p["price_usd_monthly"],
                    features_json=json.dumps(p["features"]),
                    active=True,
                )
            )
    db.session.commit()


def ensure_schema():
    """Create missing tables/indexes and safely migrate existing SQLite & PostgreSQL schemas."""
    db.create_all()
    dialect = db.engine.dialect.name
    inspector = inspect(db.engine)

    user_cols = {c["name"] for c in inspector.get_columns("user")}
    txn_cols = {c["name"] for c in inspector.get_columns("transaction")}

    bool_false = "0" if dialect == "sqlite" else "FALSE"
    bool_true = "1" if dialect == "sqlite" else "TRUE"

    user_migrations = (
        ("email", "VARCHAR(120)"),
        ("email_verified", f"BOOLEAN NOT NULL DEFAULT {bool_false}"),
        ("display_name", "VARCHAR(80)"),
        ("country", "VARCHAR(10) NOT NULL DEFAULT 'IN'"),
        ("currency", "VARCHAR(10) NOT NULL DEFAULT 'INR'"),
        ("timezone", "VARCHAR(60) NOT NULL DEFAULT 'Asia/Kolkata'"),
        ("monthly_income_target", "FLOAT NOT NULL DEFAULT 0.0"),
        ("onboarding_completed", f"BOOLEAN NOT NULL DEFAULT {bool_false}"),
        ("failed_login_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("locked_until", "VARCHAR(40)"),
        ("privacy_analytics_opt_in", f"BOOLEAN NOT NULL DEFAULT {bool_true}"),
        ("data_retention_days", "INTEGER NOT NULL DEFAULT 0"),
        ("created_at", "VARCHAR(40)"),
        ("last_login_at", "VARCHAR(40)"),
    )

    for col_name, col_ddl in user_migrations:
        if col_name not in user_cols:
            db.session.execute(
                text(f'ALTER TABLE "user" ADD COLUMN {col_name} {col_ddl}')
            )

    if "payment_method" not in txn_cols:
        db.session.execute(
            text(
                'ALTER TABLE "transaction" '
                "ADD COLUMN payment_method VARCHAR(30) NOT NULL DEFAULT 'Other'"
            )
        )

    index_ddls = (
        'CREATE UNIQUE INDEX IF NOT EXISTS ix_user_email ON "user" (email) WHERE email IS NOT NULL',
        'CREATE INDEX IF NOT EXISTS ix_txn_user_date ON "transaction" (user_id, date)',
        'CREATE INDEX IF NOT EXISTS ix_txn_user_type ON "transaction" (user_id, type)',
        "CREATE INDEX IF NOT EXISTS ix_budget_user_month ON budget (user_id, month)",
        "CREATE INDEX IF NOT EXISTS ix_goal_user_date ON goal (user_id, target_date)",
        "CREATE INDEX IF NOT EXISTS ix_rec_user_due ON recurring_payment (user_id, next_due_date)",
        "CREATE INDEX IF NOT EXISTS ix_nw_acc_user_kind ON net_worth_account (user_id, kind)",
        "CREATE INDEX IF NOT EXISTS ix_nw_snap_user_month ON net_worth_snapshot (user_id, month)",
        "CREATE INDEX IF NOT EXISTS ix_inv_asset_user_port ON investment_asset (user_id, portfolio_id)",
        "CREATE INDEX IF NOT EXISTS ix_inv_txn_user_asset_date ON investment_transaction (user_id, asset_id, txn_date)",
        "CREATE INDEX IF NOT EXISTS ix_inv_txn_user_port_date ON investment_transaction (user_id, portfolio_id, txn_date)",
        "CREATE INDEX IF NOT EXISTS ix_market_symbol ON market_price_cache (symbol, exchange)",
    )
    for ddl in index_ddls:
        db.session.execute(text(ddl))

    db.session.commit()
    _seed_plans()


def get_user_categories(user_id: int):
    """Return merged list of default and user custom category names and colors."""
    color_map = {name: color for name, color in DEFAULT_EXPENSE_CATEGORIES}
    for name, color in DEFAULT_INCOME_CATEGORIES:
        color_map.setdefault(name, color)

    all_names = []
    seen = set()
    for name, _ in DEFAULT_EXPENSE_CATEGORIES + DEFAULT_INCOME_CATEGORIES:
        if name not in seen:
            seen.add(name)
            all_names.append(name)

    custom_rows = (
        Category.query.filter_by(user_id=user_id).order_by(Category.name.asc()).all()
    )
    for row in custom_rows:
        color_map[row.name] = row.color or "#6366f1"
        if row.name not in seen:
            seen.add(row.name)
            all_names.append(row.name)

    return all_names, color_map, custom_rows
