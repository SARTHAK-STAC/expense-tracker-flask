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
    "Government Bond",
    "Corporate Bond",
    "Treasury Bill",
    "SDL",
    "Fixed Deposit",
    "SGB",
    "Gold",
    "REIT",
    "InvIT",
    "Real Estate",
    "Private Investment",
    "Other",
)

BOND_CATEGORIES = (
    "Government Security",
    "Treasury Bill",
    "SDL",
    "Corporate Bond",
    "NCD",
    "SGB",
)

FD_COMPOUNDING_FREQUENCIES = (
    "monthly",
    "quarterly",
    "half_yearly",
    "yearly",
    "simple",
)

COST_BASIS_METHODS = ("FIFO", "WAC")

CORPORATE_ACTION_TYPES = ("SPLIT", "BONUS", "MERGER", "CONSOLIDATION")

INVESTMENT_TXN_TYPES = (
    "BUY",
    "SELL",
    "DEPOSIT",
    "WITHDRAW",
    "DIVIDEND",
    "INTEREST",
    "COUPON",
    "FEE",
    "CORPORATE_ACTION",
    "PREMATURE_WITHDRAWAL",
    "CORRECTION",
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


class InvestmentPortfolio(db.Model):
    __tablename__ = "portfolio"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    name = db.Column(db.String(80), nullable=False)
    description = db.Column(db.String(200), nullable=False, default="")
    base_currency = db.Column(db.String(10), nullable=False, default="INR")
    cost_basis_method = db.Column(db.String(10), nullable=False, default="FIFO")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.UniqueConstraint("user_id", "name", name="uq_user_portfolio_name"),
    )


Portfolio = InvestmentPortfolio


class FinancialInstrument(db.Model):
    """Canonical instrument master preventing duplicate canonical holdings."""

    __tablename__ = "financial_instrument"

    id = db.Column(db.Integer, primary_key=True)
    canonical_key = db.Column(db.String(100), unique=True, nullable=False)
    symbol = db.Column(db.String(40), nullable=False, index=True)
    name = db.Column(db.String(140), nullable=False)
    asset_class = db.Column(db.String(40), nullable=False, default="Stock")
    exchange = db.Column(db.String(30), nullable=False, default="NSE")
    isin = db.Column(db.String(30), nullable=True)
    amfi_code = db.Column(db.String(30), nullable=True)
    rbi_series = db.Column(db.String(60), nullable=True)
    currency = db.Column(db.String(10), nullable=False, default="INR")
    data_source = db.Column(db.String(60), nullable=False, default="Manual")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.Index("ix_fin_inst_symbol_exch", "symbol", "exchange"),
        db.Index("ix_fin_inst_isin", "isin"),
        db.Index("ix_fin_inst_amfi", "amfi_code"),
    )


class InvestmentAsset(db.Model):
    __tablename__ = "investment_asset"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    portfolio_id = db.Column(
        db.Integer, db.ForeignKey("portfolio.id"), nullable=False, index=True
    )
    instrument_id = db.Column(
        db.Integer, db.ForeignKey("financial_instrument.id"), nullable=True, index=True
    )
    symbol = db.Column(db.String(40), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    asset_type = db.Column(db.String(30), nullable=False, default="Stock")
    exchange = db.Column(db.String(30), nullable=False, default="NSE")
    currency = db.Column(db.String(10), nullable=False, default="INR")
    isin = db.Column(db.String(30), nullable=True)
    amfi_code = db.Column(db.String(30), nullable=True)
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
    instrument_id = db.Column(
        db.Integer, db.ForeignKey("financial_instrument.id"), nullable=True, index=True
    )
    txn_type = db.Column(db.String(30), nullable=False)
    units = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False, default=0)
    price_per_unit = db.Column(
        db.Numeric(18, 6, asdecimal=True), nullable=False, default=0
    )
    fees = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False, default=0)
    taxes = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False, default=0)
    txn_date = db.Column(db.String(20), nullable=False, index=True)
    notes = db.Column(db.String(200), nullable=False, default="")
    parent_txn_id = db.Column(db.Integer, nullable=True)
    is_voided = db.Column(db.Boolean, nullable=False, default=False)
    correction_reason = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.Index("ix_inv_txn_user_asset_date", "user_id", "asset_id", "txn_date"),
        db.Index("ix_inv_txn_user_port_date", "user_id", "portfolio_id", "txn_date"),
    )


class InvestmentLot(db.Model):
    __tablename__ = "investment_lot"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    portfolio_id = db.Column(
        db.Integer, db.ForeignKey("portfolio.id"), nullable=False, index=True
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("investment_asset.id"), nullable=False, index=True
    )
    instrument_id = db.Column(
        db.Integer, db.ForeignKey("financial_instrument.id"), nullable=True
    )
    buy_txn_id = db.Column(
        db.Integer, db.ForeignKey("investment_transaction.id"), nullable=True, index=True
    )
    acquired_date = db.Column(db.String(20), nullable=False)
    initial_units = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False)
    remaining_units = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False)
    unit_cost_basis = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False)
    currency = db.Column(db.String(10), nullable=False, default="INR")
    status = db.Column(db.String(20), nullable=False, default="OPEN")

    __table_args__ = (
        db.Index("ix_inv_lot_user_asset_status", "user_id", "asset_id", "status"),
    )


class AssetPrice(db.Model):
    __tablename__ = "asset_price"

    id = db.Column(db.Integer, primary_key=True)
    instrument_id = db.Column(
        db.Integer, db.ForeignKey("financial_instrument.id"), nullable=True, index=True
    )
    symbol = db.Column(db.String(40), nullable=False)
    exchange = db.Column(db.String(30), nullable=False, default="GLOBAL")
    currency = db.Column(db.String(10), nullable=False, default="INR")
    price = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False)
    source = db.Column(db.String(60), nullable=False)
    as_of = db.Column(db.String(40), nullable=False)
    fetched_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)
    is_verified = db.Column(db.Boolean, nullable=False, default=True)
    history_json = db.Column(db.Text, nullable=False, default="[]")

    __table_args__ = (
        db.Index("ix_asset_price_sym_exch_asof", "symbol", "exchange", "as_of"),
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


class AssetValuation(db.Model):
    __tablename__ = "asset_valuation"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    portfolio_id = db.Column(
        db.Integer, db.ForeignKey("portfolio.id"), nullable=True, index=True
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("investment_asset.id"), nullable=True, index=True
    )
    instrument_id = db.Column(
        db.Integer, db.ForeignKey("financial_instrument.id"), nullable=True
    )
    valuation_date = db.Column(db.String(20), nullable=False, index=True)
    market_value = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False)
    cost_basis = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False, default=0)
    accrued_income = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False, default=0)
    source = db.Column(db.String(60), nullable=False, default="Manual Valuation")
    is_manual = db.Column(db.Boolean, nullable=False, default=True)
    notes = db.Column(db.String(200), nullable=False, default="")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.Index("ix_asset_val_user_date", "user_id", "valuation_date"),
    )


class InvestmentIncome(db.Model):
    __tablename__ = "investment_income"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    portfolio_id = db.Column(
        db.Integer, db.ForeignKey("portfolio.id"), nullable=False, index=True
    )
    asset_id = db.Column(
        db.Integer, db.ForeignKey("investment_asset.id"), nullable=True, index=True
    )
    instrument_id = db.Column(
        db.Integer, db.ForeignKey("financial_instrument.id"), nullable=True
    )
    txn_id = db.Column(
        db.Integer, db.ForeignKey("investment_transaction.id"), nullable=True, index=True
    )
    income_type = db.Column(db.String(30), nullable=False)  # DIVIDEND | INTEREST | COUPON | FD_MATURITY
    gross_amount = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False)
    tds_amount = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False, default=0)
    other_charges = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False, default=0)
    net_amount = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False)
    currency = db.Column(db.String(10), nullable=False, default="INR")
    income_date = db.Column(db.String(20), nullable=False, index=True)
    notes = db.Column(db.String(200), nullable=False, default="")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.Index("ix_inv_inc_user_date", "user_id", "income_date"),
    )


class FixedDepositDetails(db.Model):
    __tablename__ = "fixed_deposit_details"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    asset_id = db.Column(
        db.Integer, db.ForeignKey("investment_asset.id"), unique=True, nullable=False
    )
    bank_name = db.Column(db.String(100), nullable=False)
    principal = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False)
    interest_rate = db.Column(db.Numeric(8, 4, asdecimal=True), nullable=False)
    compounding_frequency = db.Column(db.String(20), nullable=False, default="quarterly")
    payout_type = db.Column(db.String(20), nullable=False, default="cumulative")  # cumulative | non_cumulative
    start_date = db.Column(db.String(20), nullable=False)
    maturity_date = db.Column(db.String(20), nullable=False)
    premature_closed = db.Column(db.Boolean, nullable=False, default=False)
    premature_close_date = db.Column(db.String(20), nullable=True)
    premature_payout_amount = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=True)
    tds_deducted = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False, default=0)


class BondDetails(db.Model):
    __tablename__ = "bond_details"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    asset_id = db.Column(
        db.Integer, db.ForeignKey("investment_asset.id"), unique=True, nullable=False
    )
    bond_category = db.Column(db.String(40), nullable=False, default="Government Security")
    issuer = db.Column(db.String(120), nullable=False, default="Government of India")
    face_value = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=False, default=1000)
    coupon_rate = db.Column(db.Numeric(8, 4, asdecimal=True), nullable=False, default=0)
    coupon_frequency = db.Column(db.String(20), nullable=False, default="semi_annual")
    issue_date = db.Column(db.String(20), nullable=True)
    maturity_date = db.Column(db.String(20), nullable=False)
    isin = db.Column(db.String(30), nullable=True)
    rbi_reference_note = db.Column(db.String(200), nullable=False, default="")


class CorporateAction(db.Model):
    __tablename__ = "corporate_action"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    asset_id = db.Column(
        db.Integer, db.ForeignKey("investment_asset.id"), nullable=False, index=True
    )
    instrument_id = db.Column(
        db.Integer, db.ForeignKey("financial_instrument.id"), nullable=True
    )
    action_type = db.Column(db.String(20), nullable=False)  # SPLIT | BONUS | MERGER | CONSOLIDATION
    ratio_numerator = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False)
    ratio_denominator = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False)
    ex_date = db.Column(db.String(20), nullable=False, index=True)
    notes = db.Column(db.String(200), nullable=False, default="")
    applied = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)


class AIUsageLog(db.Model):
    """Per-user AI request, token, and estimated cost audit log (no raw financial payloads)."""

    __tablename__ = "ai_usage_log"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    feature = db.Column(db.String(40), nullable=False, default="assistant")
    provider = db.Column(db.String(30), nullable=False, default="deterministic")
    model = db.Column(db.String(60), nullable=False, default="deterministic")
    prompt_tokens = db.Column(db.Integer, nullable=False, default=0)
    completion_tokens = db.Column(db.Integer, nullable=False, default=0)
    total_tokens = db.Column(db.Integer, nullable=False, default=0)
    estimated_cost_usd = db.Column(
        db.Numeric(12, 6, asdecimal=True), nullable=False, default=0
    )
    status = db.Column(db.String(20), nullable=False, default="ok")
    usage_date = db.Column(db.String(10), nullable=False, index=True)
    usage_month = db.Column(db.String(7), nullable=False, index=True)
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.Index("ix_ai_usage_user_date", "user_id", "usage_date"),
        db.Index("ix_ai_usage_user_month", "user_id", "usage_month"),
    )


def _seed_plans():
    """Idempotently ensure Free and Pro plan definitions exist."""
    plans_data = [
        {
            "code": "free",
            "name": "Free",
            "description": "Essential cashflow, budgeting, goals, net worth, and rule-based insights.",
            "price_inr_monthly": 0.0,
            "price_usd_monthly": 0.0,
            "features": [
                "basic_tracking",
                "basic_budgets",
                "savings_goals",
                "basic_analytics",
                "manual_net_worth",
                "basic_insights",
                "ai_assistant_limited",
            ],
        },
        {
            "code": "pro",
            "name": "Pro",
            "description": "Full AI assistant, forecasting, wealth intelligence, and detailed monthly reports.",
            "price_inr_monthly": 299.0,
            "price_usd_monthly": 4.99,
            "features": [
                "basic_tracking",
                "basic_budgets",
                "savings_goals",
                "basic_analytics",
                "manual_net_worth",
                "basic_insights",
                "ai_assistant_limited",
                "pro_ai_insights",
                "pro_ai_assistant",
                "pro_forecasts",
                "pro_detailed_reports",
                "pro_investment_analytics",
                "pro_enhanced_intelligence",
                "pro_wealth_twr_xirr",
                "pro_wealth_ai",
                "pro_wealth_extended_reports",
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
        else:
            existing.features_json = json.dumps(p["features"])
    db.session.commit()


def ensure_schema():
    """Create missing tables/indexes and safely migrate existing SQLite & PostgreSQL schemas."""
    db.create_all()
    dialect = db.engine.dialect.name
    inspector = inspect(db.engine)

    user_cols = {c["name"] for c in inspector.get_columns("user")}
    txn_cols = {c["name"] for c in inspector.get_columns("transaction")}
    port_cols = {c["name"] for c in inspector.get_columns("portfolio")}
    inv_asset_cols = {c["name"] for c in inspector.get_columns("investment_asset")}
    inv_txn_cols = {c["name"] for c in inspector.get_columns("investment_transaction")}

    bool_false = "0" if dialect == "sqlite" else "FALSE"
    bool_true = "1" if dialect == "sqlite" else "TRUE"

    if "cost_basis_method" not in port_cols:
        db.session.execute(
            text("ALTER TABLE portfolio ADD COLUMN cost_basis_method VARCHAR(10) NOT NULL DEFAULT 'FIFO'")
        )

    for col_name, col_ddl in (
        ("instrument_id", "INTEGER"),
        ("amfi_code", "VARCHAR(30)"),
    ):
        if col_name not in inv_asset_cols:
            db.session.execute(
                text(f"ALTER TABLE investment_asset ADD COLUMN {col_name} {col_ddl}")
            )

    for col_name, col_ddl in (
        ("instrument_id", "INTEGER"),
        ("parent_txn_id", "INTEGER"),
        ("is_voided", f"BOOLEAN NOT NULL DEFAULT {bool_false}"),
        ("correction_reason", "VARCHAR(200)"),
    ):
        if col_name not in inv_txn_cols:
            db.session.execute(
                text(f"ALTER TABLE investment_transaction ADD COLUMN {col_name} {col_ddl}")
            )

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
        "CREATE INDEX IF NOT EXISTS ix_fin_inst_symbol_exch ON financial_instrument (symbol, exchange)",
        "CREATE INDEX IF NOT EXISTS ix_fin_inst_isin ON financial_instrument (isin)",
        "CREATE INDEX IF NOT EXISTS ix_fin_inst_amfi ON financial_instrument (amfi_code)",
        "CREATE INDEX IF NOT EXISTS ix_inv_lot_user_asset_status ON investment_lot (user_id, asset_id, status)",
        "CREATE INDEX IF NOT EXISTS ix_asset_price_sym_exch_asof ON asset_price (symbol, exchange, as_of)",
        "CREATE INDEX IF NOT EXISTS ix_asset_val_user_date ON asset_valuation (user_id, valuation_date)",
        "CREATE INDEX IF NOT EXISTS ix_inv_inc_user_date ON investment_income (user_id, income_date)",
        "CREATE INDEX IF NOT EXISTS ix_ai_usage_user_date ON ai_usage_log (user_id, usage_date)",
        "CREATE INDEX IF NOT EXISTS ix_ai_usage_user_month ON ai_usage_log (user_id, usage_month)",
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
