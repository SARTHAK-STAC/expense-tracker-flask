from datetime import datetime
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text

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


class User(db.Model):
    __tablename__ = "user"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)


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


def ensure_schema():
    """Create missing tables/indexes and safely migrate legacy SQLite columns."""
    db.create_all()
    if db.engine.dialect.name == "sqlite":
        cols = db.session.execute(text('PRAGMA table_info("transaction")')).fetchall()
        col_names = {row[1] for row in cols}
        if "payment_method" not in col_names:
            db.session.execute(
                text(
                    'ALTER TABLE "transaction" '
                    "ADD COLUMN payment_method VARCHAR(30) NOT NULL DEFAULT 'Other'"
                )
            )

        index_ddls = (
            'CREATE INDEX IF NOT EXISTS ix_txn_user_date ON "transaction" (user_id, date)',
            'CREATE INDEX IF NOT EXISTS ix_txn_user_type ON "transaction" (user_id, type)',
            "CREATE INDEX IF NOT EXISTS ix_budget_user_month ON budget (user_id, month)",
            "CREATE INDEX IF NOT EXISTS ix_goal_user_date ON goal (user_id, target_date)",
            "CREATE INDEX IF NOT EXISTS ix_rec_user_due ON recurring_payment (user_id, next_due_date)",
            "CREATE INDEX IF NOT EXISTS ix_nw_acc_user_kind ON net_worth_account (user_id, kind)",
            "CREATE INDEX IF NOT EXISTS ix_nw_snap_user_month ON net_worth_snapshot (user_id, month)",
        )
        for ddl in index_ddls:
            db.session.execute(text(ddl))
        db.session.commit()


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
