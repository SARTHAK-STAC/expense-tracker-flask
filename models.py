from datetime import datetime, timezone
import json
import os
import sqlite3
from flask import current_app, has_app_context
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
    source_provider = db.Column(db.String(40), nullable=True)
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
    source_provider = db.Column(db.String(40), nullable=True, index=True)
    external_record_id = db.Column(db.String(120), nullable=True)
    external_security_id = db.Column(db.String(60), nullable=True)
    external_units = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=True)
    external_avg_price = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=True)
    external_invested_amount = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=True)
    external_market_value = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=True)
    external_pnl = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=True)
    external_meta_json = db.Column(db.Text, nullable=True)
    last_synced_at = db.Column(db.String(40), nullable=True)
    notes = db.Column(db.String(200), nullable=False, default="")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.Index(
            "ix_inv_asset_manual_port_sym",
            "portfolio_id",
            "symbol",
            unique=True,
            sqlite_where=text("source_provider IS NULL"),
            postgresql_where=text("source_provider IS NULL"),
        ),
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


class BrokerConnection(db.Model):
    """Per-user read-only broker/provider connection storing encrypted credentials only."""

    __tablename__ = "broker_connection"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    provider = db.Column(db.String(40), nullable=False, default="indmoney")
    status = db.Column(db.String(30), nullable=False, default="disconnected")
    credential_mode = db.Column(db.String(20), nullable=False, default="stored")
    client_id_masked = db.Column(db.String(40), nullable=True)
    encrypted_token = db.Column(db.Text, nullable=True)
    encrypted_client_id = db.Column(db.Text, nullable=True)
    encrypted_mpin = db.Column(db.Text, nullable=True)
    encrypted_totp_secret = db.Column(db.Text, nullable=True)
    token_expires_at = db.Column(db.String(40), nullable=True)
    last_synced_at = db.Column(db.String(40), nullable=True)
    last_sync_status = db.Column(db.String(30), nullable=True)
    last_error = db.Column(db.String(300), nullable=True)
    last_sync_summary_json = db.Column(db.Text, nullable=False, default="{}")
    created_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)
    updated_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.UniqueConstraint("user_id", "provider", name="uq_broker_conn_user_prov"),
    )


class ExternalPosition(db.Model):
    """Open trading/equity/derivative positions synced read-only from an external broker."""

    __tablename__ = "external_position"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    connection_id = db.Column(
        db.Integer, db.ForeignKey("broker_connection.id"), nullable=True, index=True
    )
    portfolio_id = db.Column(
        db.Integer, db.ForeignKey("portfolio.id"), nullable=True, index=True
    )
    provider = db.Column(db.String(40), nullable=False, default="indmoney")
    external_record_id = db.Column(db.String(120), nullable=False)
    security_id = db.Column(db.String(60), nullable=True)
    symbol = db.Column(db.String(60), nullable=False)
    exchange = db.Column(db.String(30), nullable=False, default="NSE")
    segment = db.Column(db.String(30), nullable=False, default="EQUITY")
    product = db.Column(db.String(30), nullable=False, default="CNC")
    net_qty = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False, default=0)
    avg_price = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False, default=0)
    buy_qty = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False, default=0)
    buy_avg_price = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False, default=0)
    sell_qty = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False, default=0)
    sell_avg_price = db.Column(db.Numeric(18, 6, asdecimal=True), nullable=False, default=0)
    realized_pnl = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=True)
    unrealized_pnl = db.Column(db.Numeric(18, 4, asdecimal=True), nullable=True)
    currency = db.Column(db.String(10), nullable=False, default="INR")
    instrument_meta_json = db.Column(db.Text, nullable=False, default="{}")
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    last_synced_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)

    __table_args__ = (
        db.UniqueConstraint(
            "user_id", "provider", "external_record_id", name="uq_ext_pos_user_prov_rec"
        ),
        db.Index("ix_ext_pos_user_active", "user_id", "is_active"),
    )


class BrokerSyncLog(db.Model):
    """Audit history for external broker synchronization attempts (never logs secrets)."""

    __tablename__ = "broker_sync_log"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    connection_id = db.Column(
        db.Integer, db.ForeignKey("broker_connection.id"), nullable=True, index=True
    )
    provider = db.Column(db.String(40), nullable=False, default="indmoney")
    status = db.Column(db.String(30), nullable=False, default="success")
    in_holdings_count = db.Column(db.Integer, nullable=False, default=0)
    in_positions_count = db.Column(db.Integer, nullable=False, default=0)
    us_holdings_count = db.Column(db.Integer, nullable=False, default=0)
    error_message = db.Column(db.String(300), nullable=True)
    started_at = db.Column(db.String(40), nullable=False, default=_utc_now_iso)
    completed_at = db.Column(db.String(40), nullable=True)

    __table_args__ = (
        db.Index("ix_broker_sync_log_user_start", "user_id", "started_at"),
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


def _quote_sqlite_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _tokenize_sqlite_sql(sql_text: str):
    """Yield SQLite tokens (kind, value, start, end) respecting quotes, brackets, and comments."""
    n = len(sql_text)
    i = 0
    while i < n:
        ch = sql_text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql_text[i + 1] == "-":
            start = i
            i += 2
            while i < n and sql_text[i] not in ("\n", "\r"):
                i += 1
            if i < n:
                if sql_text[i] == "\r" and i + 1 < n and sql_text[i + 1] == "\n":
                    i += 2
                else:
                    i += 1
            yield ("comment", sql_text[start:i], start, i)
            continue
        if ch == "/" and i + 1 < n and sql_text[i + 1] == "*":
            start = i
            end = sql_text.find("*/", i + 2)
            if end == -1:
                raise RuntimeError("Unterminated SQLite block comment in DDL.")
            i = end + 2
            yield ("comment", sql_text[start:i], start, i)
            continue
        if ch == "'":
            start = i
            i += 1
            closed = False
            while i < n:
                if sql_text[i] == "'":
                    if i + 1 < n and sql_text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise RuntimeError("Unterminated SQLite string literal in DDL.")
            yield ("string", sql_text[start:i], start, i)
            continue
        if ch in ('"', "`"):
            quote = ch
            start = i
            i += 1
            closed = False
            while i < n:
                if sql_text[i] == quote:
                    if i + 1 < n and sql_text[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise RuntimeError("Unterminated SQLite quoted identifier in DDL.")
            yield ("ident", sql_text[start:i], start, i)
            continue
        if ch == "[":
            start = i
            end = sql_text.find("]", i + 1)
            if end == -1:
                raise RuntimeError("Unterminated SQLite bracket identifier in DDL.")
            i = end + 1
            yield ("ident", sql_text[start:i], start, i)
            continue
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (sql_text[i].isalnum() or sql_text[i] in ("_", "$")):
                i += 1
            yield ("word", sql_text[start:i], start, i)
            continue
        yield ("punct", ch, i, i + 1)
        i += 1


def _unquote_sqlite_ident(kind: str, val: str) -> str:
    if kind == "ident" and len(val) >= 2:
        if val[0] == '"' and val[-1] == '"':
            return val[1:-1].replace('""', '"')
        if val[0] == "`" and val[-1] == "`":
            return val[1:-1].replace("``", "`")
        if val[0] == "[" and val[-1] == "]":
            return val[1:-1]
    return val


def _split_sqlite_create_table(orig_sql: str) -> tuple[str, list[str], str]:
    """Split CREATE TABLE DDL into (prefix_with_open_paren, top_level_items, close_paren_and_suffix)."""
    depth = 0
    open_idx = None
    close_idx = None
    split_points: list[int] = []

    for kind, val, start, _end in _tokenize_sqlite_sql(orig_sql):
        if kind == "comment":
            continue
        if kind == "punct" and val == "(":
            if depth == 0 and open_idx is None:
                open_idx = start
            depth += 1
        elif kind == "punct" and val == ")" and depth > 0:
            depth -= 1
            if depth == 0 and open_idx is not None:
                close_idx = start
                break
        elif kind == "punct" and val == "," and depth == 1:
            split_points.append(start)

    if open_idx is None or close_idx is None:
        raise RuntimeError("Could not parse CREATE TABLE parentheses for investment_asset.")

    items: list[str] = []
    cursor = open_idx + 1
    for pt in split_points:
        items.append(orig_sql[cursor:pt])
        cursor = pt + 1
    items.append(orig_sql[cursor:close_idx])

    return orig_sql[: open_idx + 1], items, orig_sql[close_idx:]


def _replace_create_table_name(prefix: str, new_table_name: str) -> str:
    """Replace the target table identifier in CREATE TABLE prefix while preserving options."""
    toks = [t for t in _tokenize_sqlite_sql(prefix) if t[0] != "comment"]
    idx = 0
    if idx >= len(toks) or toks[idx][0] != "word" or toks[idx][1].upper() != "CREATE":
        raise RuntimeError("Unexpected CREATE TABLE syntax for investment_asset: missing CREATE.")
    idx += 1

    if (
        idx < len(toks)
        and toks[idx][0] == "word"
        and toks[idx][1].upper() in ("TEMP", "TEMPORARY")
    ):
        raise RuntimeError(
            "Temporary table DDL (CREATE TEMP/TEMPORARY TABLE) is not supported for investment_asset migration."
        )

    if idx >= len(toks) or toks[idx][0] != "word" or toks[idx][1].upper() != "TABLE":
        raise RuntimeError("Unexpected CREATE TABLE syntax for investment_asset: missing TABLE.")
    idx += 1

    if idx < len(toks) and toks[idx][0] == "word" and toks[idx][1].upper() == "IF":
        if (
            idx + 2 >= len(toks)
            or toks[idx + 1][0] != "word"
            or toks[idx + 1][1].upper() != "NOT"
            or toks[idx + 2][0] != "word"
            or toks[idx + 2][1].upper() != "EXISTS"
        ):
            raise RuntimeError("Unexpected IF clause in CREATE TABLE prefix for investment_asset.")
        idx += 3

    if idx >= len(toks) or toks[idx][0] not in ("word", "ident"):
        raise RuntimeError("Unexpected CREATE TABLE syntax for investment_asset.")

    tbl_tok = toks[idx]
    after_idx = idx + 1
    if after_idx < len(toks) and toks[after_idx][:2] == ("punct", "."):
        if idx + 2 >= len(toks) or toks[idx + 2][0] not in ("word", "ident"):
            raise RuntimeError("Unexpected schema qualification in CREATE TABLE syntax for investment_asset.")
        schema_name = _unquote_sqlite_ident(toks[idx][0], toks[idx][1]).lower()
        if schema_name != "main":
            raise RuntimeError(
                f"Unsupported attached-schema qualification in investment_asset DDL: {schema_name!r}"
            )
        tbl_tok = toks[idx + 2]
        after_idx = idx + 3

    if after_idx != len(toks) - 1 or toks[after_idx][:2] != ("punct", "("):
        raise RuntimeError(
            "Unexpected tokens between table name and '(' in CREATE TABLE syntax for investment_asset."
        )

    return (
        prefix[: tbl_tok[2]]
        + _quote_sqlite_ident(new_table_name)
        + prefix[tbl_tok[3] :]
    )


def _is_legacy_portfolio_symbol_unique_item(item: str) -> bool:
    """Return True iff top-level DDL item is table-level UNIQUE(portfolio_id, symbol)."""
    toks = [t for t in _tokenize_sqlite_sql(item) if t[0] != "comment"]
    if not toks:
        return False

    idx = 0
    if toks[0][0] == "word" and toks[0][1].upper() == "CONSTRAINT":
        if len(toks) < 4 or toks[1][0] not in ("word", "ident"):
            return False
        name_kind, name_val = toks[1][0], toks[1][1]
        if name_kind == "ident" and not (
            (len(name_val) >= 2 and name_val[0] == '"' and name_val[-1] == '"')
            or (len(name_val) >= 2 and name_val[0] == "`" and name_val[-1] == "`")
            or (len(name_val) >= 2 and name_val[0] == "[" and name_val[-1] == "]")
        ):
            return False
        if not _unquote_sqlite_ident(name_kind, name_val):
            return False
        idx = 2

    if idx >= len(toks) or toks[idx][0] != "word" or toks[idx][1].upper() != "UNIQUE":
        return False
    idx += 1

    if idx >= len(toks) or toks[idx][0] != "punct" or toks[idx][1] != "(":
        return False
    idx += 1

    depth = 1
    inner_groups: list[list[tuple]] = [[]]
    while idx < len(toks) and depth > 0:
        tok = toks[idx]
        if tok[0] == "punct" and tok[1] == "(":
            depth += 1
            inner_groups[-1].append(tok)
        elif tok[0] == "punct" and tok[1] == ")":
            depth -= 1
            if depth > 0:
                inner_groups[-1].append(tok)
        elif tok[0] == "punct" and tok[1] == "," and depth == 1:
            inner_groups.append([])
        else:
            inner_groups[-1].append(tok)
        idx += 1

    # Reject unclosed parentheses or any trailing clause (e.g. ON CONFLICT ...)
    if depth != 0 or idx != len(toks):
        return False

    if len(inner_groups) != 2:
        return False

    cols: list[str] = []
    for grp in inner_groups:
        # Require strictly a single plain column reference (reject COLLATE, ASC/DESC, expressions)
        if len(grp) != 1 or grp[0][0] not in ("word", "ident"):
            return False
        col_kind, col_val = grp[0][0], grp[0][1]
        if col_kind == "ident" and not (
            (len(col_val) >= 2 and col_val[0] == '"' and col_val[-1] == '"')
            or (len(col_val) >= 2 and col_val[0] == "`" and col_val[-1] == "`")
            or (len(col_val) >= 2 and col_val[0] == "[" and col_val[-1] == "]")
        ):
            return False
        cols.append(_unquote_sqlite_ident(col_kind, col_val).lower())

    return set(cols) == {"portfolio_id", "symbol"}


def _extract_retained_comments_around_dropped_item(
    dropped_item: str, is_first: bool
) -> tuple[str, str]:
    """Preserve comments belonging to retained items or table footer around a dropped item."""
    non_comments = [t for t in _tokenize_sqlite_sql(dropped_item) if t[0] != "comment"]
    if not non_comments:
        return "", ""

    leading = dropped_item[: non_comments[0][2]]
    trailing = dropped_item[non_comments[-1][3] :]

    def _has_comment(text: str) -> bool:
        return any(k == "comment" for k, _, _, _ in _tokenize_sqlite_sql(text))

    kept_head = ""
    if is_first:
        if _has_comment(leading):
            kept_head = leading
    else:
        nl = leading.find("\n")
        same_line_leading = leading if nl == -1 else leading[: nl + 1]
        if _has_comment(same_line_leading):
            kept_head = same_line_leading

    kept_tail = ""
    t_nl = trailing.find("\n")
    if t_nl != -1:
        after_line_trailing = trailing[t_nl:]
        if _has_comment(after_line_trailing):
            kept_tail = after_line_trailing

    return kept_head, kept_tail


def _terminate_line_comment_if_needed(text: str) -> str:
    if not text or text.endswith(("\n", "\r")):
        return text
    toks = list(_tokenize_sqlite_sql(text))
    if toks and toks[-1][0] == "comment" and toks[-1][1].startswith("--"):
        return text + "\n"
    return text


def _rewrite_sqlite_create_table_drop_symbol_uq(
    orig_sql: str, new_table_name: str = "investment_asset__new"
) -> str:
    """Remove only table-level UNIQUE(portfolio_id, symbol) from original CREATE TABLE DDL."""
    prefix, items, suffix = _split_sqlite_create_table(orig_sql)
    matched_indices = [
        idx for idx, item in enumerate(items) if _is_legacy_portfolio_symbol_unique_item(item)
    ]
    if len(matched_indices) != 1:
        raise RuntimeError(
            "Expected exactly one legacy UNIQUE(portfolio_id, symbol) constraint in investment_asset DDL."
        )
    drop_idx = matched_indices[0]
    kept_items = [item for idx, item in enumerate(items) if idx != drop_idx]
    if not kept_items:
        raise RuntimeError("Invalid investment_asset DDL after removing unique constraint.")

    kept_head, kept_tail = _extract_retained_comments_around_dropped_item(
        items[drop_idx], is_first=(drop_idx == 0)
    )
    preserved_comments = kept_head + kept_tail
    if preserved_comments:
        if drop_idx < len(kept_items):
            nxt = kept_items[drop_idx]
            comment_chunk = preserved_comments
            if comment_chunk.endswith("\r\n") and nxt.startswith("\r\n"):
                comment_chunk = comment_chunk[:-2]
            elif comment_chunk.endswith("\n") and nxt.startswith("\n"):
                comment_chunk = comment_chunk[:-1]
            elif not nxt.startswith(("\n", "\r")):
                comment_chunk = _terminate_line_comment_if_needed(comment_chunk)
                if comment_chunk.endswith((" ", "\t")) and nxt.startswith((" ", "\t")):
                    comment_chunk = comment_chunk.rstrip(" \t")
            kept_items[drop_idx] = comment_chunk + nxt
        else:
            combined = kept_items[-1] + preserved_comments
            kept_items[-1] = _terminate_line_comment_if_needed(combined)

    new_prefix = _replace_create_table_name(prefix, new_table_name)
    new_body = ",".join(kept_items)
    orig_body = ",".join(items)
    if orig_body.endswith("\r\n") and not new_body.endswith(("\n", "\r")):
        new_body += "\r\n"
    elif orig_body.endswith("\n") and not new_body.endswith("\n"):
        new_body += "\n"
    return f"{new_prefix}{new_body}{suffix}"


def _resolve_sqlite_db_file(sqlite_conn: sqlite3.Connection) -> tuple[bool, str | None]:
    """Verify whether connection is in-memory or file-backed and resolve its actual path."""
    db_url = db.engine.url
    url_db = db_url.database
    db_list = sqlite_conn.execute("PRAGMA database_list").fetchall()
    main_file = ""
    for _seq, name, file_path in db_list:
        if name == "main":
            main_file = (file_path or "").strip()
            break

    is_explicit_memory = (url_db in (None, "", ":memory:")) and not main_file
    if is_explicit_memory:
        return True, None

    resolved = main_file or (url_db or "")
    if not resolved or not os.path.isfile(resolved):
        raise RuntimeError(
            f"Cannot verify SQLite database file path for backup before migration: {resolved!r}"
        )
    return False, os.path.abspath(resolved)


def _create_verified_sqlite_backup(
    src_conn: sqlite3.Connection, db_file: str, expected_asset_count: int
) -> str:
    """Create and integrity-verify an online SQLite backup before table rebuild."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
    candidate = ""
    for suffix in range(10000):
        name = (
            f"{db_file}.pre_inv_asset_mig_{ts}.bak"
            if suffix == 0
            else f"{db_file}.pre_inv_asset_mig_{ts}_{suffix}.bak"
        )
        try:
            fd = os.open(name, flags, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        candidate = name
        break
    if not candidate:
        raise RuntimeError("Could not allocate a unique SQLite backup filename.")

    bak_conn: sqlite3.Connection | None = None
    try:
        bak_conn = sqlite3.connect(candidate)
        src_conn.backup(bak_conn)
        integrity = bak_conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or str(integrity[0]).lower() != "ok":
            raise RuntimeError(f"Backup integrity check failed: {integrity}")
        bak_count = bak_conn.execute("SELECT COUNT(*) FROM investment_asset").fetchone()[0]
        if bak_count != expected_asset_count:
            raise RuntimeError(
                f"Backup investment_asset row count mismatch: expected {expected_asset_count}, got {bak_count}"
            )
    except BaseException:
        if bak_conn is not None:
            try:
                bak_conn.close()
            except Exception:
                pass
        if os.path.exists(candidate):
            try:
                os.remove(candidate)
            except OSError:
                pass
        raise
    bak_conn.close()
    return candidate


def _migrate_sqlite_investment_asset_drop_symbol_uq():
    """Safely rebuild SQLite investment_asset preserving exact DDL except UNIQUE(portfolio_id, symbol)."""
    if db.engine.dialect.name != "sqlite":
        return

    db.session.commit()
    raw_conn = db.engine.raw_connection()
    sqlite_conn = getattr(raw_conn, "driver_connection", None) or getattr(
        raw_conn, "connection", raw_conn
    )
    prev_isolation = getattr(sqlite_conn, "isolation_level", "")
    prev_fk = 1
    fk_disabled = False
    in_tx = False
    primary_exc: BaseException | None = None
    try:
        sqlite_conn.rollback()
        sqlite_conn.isolation_level = None

        cur = sqlite_conn.cursor()
        prev_fk = cur.execute("PRAGMA foreign_keys").fetchone()[0]
        indexes = cur.execute("PRAGMA index_list('investment_asset')").fetchall()

        drop_legacy_uq = False
        for _seq, idx_name, _unique, origin, _partial in indexes:
            if origin != "u":
                continue
            escaped_idx = idx_name.replace("'", "''")
            cols = [
                r[2]
                for r in cur.execute(f"PRAGMA index_info('{escaped_idx}')").fetchall()
                if r[2] is not None
            ]
            if set(cols) == {"portfolio_id", "symbol"} and len(cols) == 2:
                drop_legacy_uq = True
                break

        if not drop_legacy_uq:
            return

        orig_row = cur.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'investment_asset'"
        ).fetchone()
        if not orig_row or not orig_row[0]:
            raise RuntimeError("Missing original CREATE TABLE DDL for investment_asset.")
        orig_create_sql = orig_row[0]

        create_new_sql = _rewrite_sqlite_create_table_drop_symbol_uq(
            orig_create_sql, new_table_name="investment_asset__new"
        )

        orig_count = cur.execute("SELECT COUNT(*) FROM investment_asset").fetchone()[0]
        orig_ids = {
            r[0] for r in cur.execute("SELECT id FROM investment_asset").fetchall()
        }

        is_memory_db, db_file = _resolve_sqlite_db_file(sqlite_conn)
        if not is_memory_db:
            assert db_file is not None
            _create_verified_sqlite_backup(sqlite_conn, db_file, orig_count)

        # table_xinfo excludes virtual/stored generated columns (hidden != 0) from INSERT list
        xinfo_rows = cur.execute("PRAGMA table_xinfo('investment_asset')").fetchall()
        insert_cols = [_quote_sqlite_ident(r[1]) for r in xinfo_rows if r[6] == 0]
        if not insert_cols:
            raise RuntimeError("No insertable columns found for investment_asset.")
        quoted_cols_csv = ", ".join(insert_cols)

        has_sqlite_sequence = bool(
            cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
            ).fetchone()
        )
        old_seq: int | None = None
        if has_sqlite_sequence:
            seq_row = cur.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'investment_asset'"
            ).fetchone()
            if seq_row is not None:
                old_seq = int(seq_row[0])

        explicit_objects = cur.execute(
            """
            SELECT type, sql
            FROM sqlite_master
            WHERE tbl_name = 'investment_asset'
              AND type IN ('index', 'trigger')
              AND sql IS NOT NULL
            ORDER BY CASE WHEN type = 'index' THEN 0 ELSE 1 END, name
            """
        ).fetchall()

        # Must disable foreign_keys outside transaction before rebuilding referenced parent table
        cur.execute("PRAGMA foreign_keys = OFF")
        fk_disabled = True
        if cur.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
            raise RuntimeError("Could not disable SQLite foreign_keys before table rebuild.")

        cur.execute("BEGIN IMMEDIATE")
        in_tx = True

        cur.execute('DROP TABLE IF EXISTS "investment_asset__new"')
        cur.execute(create_new_sql)
        cur.execute(
            f'INSERT INTO "investment_asset__new" ({quoted_cols_csv}) '
            f'SELECT {quoted_cols_csv} FROM "investment_asset"'
        )
        cur.execute('DROP TABLE "investment_asset"')
        cur.execute('ALTER TABLE "investment_asset__new" RENAME TO "investment_asset"')

        if old_seq is not None:
            new_seq_row = cur.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'investment_asset'"
            ).fetchone()
            if new_seq_row is not None:
                cur.execute(
                    "UPDATE sqlite_sequence SET seq = ? WHERE name = 'investment_asset'",
                    (max(old_seq, int(new_seq_row[0])),),
                )
            else:
                cur.execute(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES ('investment_asset', ?)",
                    (old_seq,),
                )

        for _obj_type, obj_sql in explicit_objects:
            cur.execute(obj_sql)

        new_count = cur.execute("SELECT COUNT(*) FROM investment_asset").fetchone()[0]
        new_ids = {
            r[0] for r in cur.execute("SELECT id FROM investment_asset").fetchall()
        }
        if new_count != orig_count or new_ids != orig_ids:
            raise RuntimeError(
                f"Row verification failed during investment_asset migration: "
                f"before={orig_count}, after={new_count}"
            )

        fk_violations = cur.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            raise RuntimeError(
                f"Foreign-key violations detected after investment_asset migration: {fk_violations}"
            )

        cur.execute("COMMIT")
        in_tx = False
    except BaseException as exc:
        primary_exc = exc
        if in_tx:
            try:
                sqlite_conn.execute("ROLLBACK")
            except BaseException:
                if hasattr(raw_conn, "invalidate"):
                    raw_conn.invalidate()
        raise
    finally:
        restore_error: BaseException | None = None
        if fk_disabled:
            try:
                target_fk_sql = "ON" if prev_fk else "OFF"
                sqlite_conn.execute(f"PRAGMA foreign_keys = {target_fk_sql}")
                actual_fk = sqlite_conn.execute("PRAGMA foreign_keys").fetchone()[0]
                expected_fk = 1 if prev_fk else 0
                if actual_fk != expected_fk:
                    raise RuntimeError(
                        f"Failed to restore PRAGMA foreign_keys (expected={expected_fk}, actual={actual_fk})."
                    )
            except BaseException as exc:
                restore_error = exc
                if hasattr(raw_conn, "invalidate"):
                    raw_conn.invalidate()
        try:
            sqlite_conn.isolation_level = prev_isolation
        except BaseException:
            if hasattr(raw_conn, "invalidate"):
                raw_conn.invalidate()
        raw_conn.close()
        if restore_error is not None and primary_exc is None:
            raise restore_error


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
    broker_conn_cols = {c["name"] for c in inspector.get_columns("broker_connection")}

    bool_false = "0" if dialect == "sqlite" else "FALSE"
    bool_true = "1" if dialect == "sqlite" else "TRUE"

    if "credential_mode" not in broker_conn_cols:
        db.session.execute(
            text(
                "ALTER TABLE broker_connection "
                "ADD COLUMN credential_mode VARCHAR(20) NOT NULL DEFAULT 'stored'"
            )
        )

    if "cost_basis_method" not in port_cols:
        db.session.execute(
            text("ALTER TABLE portfolio ADD COLUMN cost_basis_method VARCHAR(10) NOT NULL DEFAULT 'FIFO'")
        )
    if "source_provider" not in port_cols:
        db.session.execute(
            text("ALTER TABLE portfolio ADD COLUMN source_provider VARCHAR(40)")
        )

    for col_name, col_ddl in (
        ("instrument_id", "INTEGER"),
        ("amfi_code", "VARCHAR(30)"),
        ("source_provider", "VARCHAR(40)"),
        ("external_record_id", "VARCHAR(120)"),
        ("external_security_id", "VARCHAR(60)"),
        ("external_units", "NUMERIC(18, 6)"),
        ("external_avg_price", "NUMERIC(18, 6)"),
        ("external_invested_amount", "NUMERIC(18, 4)"),
        ("external_market_value", "NUMERIC(18, 4)"),
        ("external_pnl", "NUMERIC(18, 4)"),
        ("external_meta_json", "TEXT"),
        ("last_synced_at", "VARCHAR(40)"),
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

    if dialect == "postgresql":
        db.session.execute(
            text(
                "ALTER TABLE investment_asset DROP CONSTRAINT IF EXISTS uq_portfolio_asset_symbol"
            )
        )
    elif dialect == "sqlite":
        _migrate_sqlite_investment_asset_drop_symbol_uq()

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
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_inv_asset_manual_port_sym ON investment_asset (portfolio_id, symbol) WHERE source_provider IS NULL",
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
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_inv_asset_user_ext ON investment_asset (user_id, source_provider, external_record_id) WHERE source_provider IS NOT NULL AND external_record_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS ix_ext_pos_user_active ON external_position (user_id, is_active)",
        "CREATE INDEX IF NOT EXISTS ix_broker_sync_log_user_start ON broker_sync_log (user_id, started_at)",
    )
    for ddl in index_ddls:
        db.session.execute(text(ddl))

    db.session.commit()
    if not (has_app_context() and bool(current_app.config.get("SKIP_PLAN_SEEDING", False))):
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
