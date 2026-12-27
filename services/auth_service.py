from datetime import datetime, timedelta, timezone
import hashlib
import secrets

from models import (
    AIUsageLog,
    AssetValuation,
    AuthToken,
    BondDetails,
    BrokerConnection,
    BrokerSyncLog,
    Budget,
    Category,
    CorporateAction,
    ExternalPosition,
    FixedDepositDetails,
    Goal,
    InvestmentAsset,
    InvestmentIncome,
    InvestmentLot,
    InvestmentTransaction,
    NetWorthAccount,
    NetWorthSnapshot,
    Portfolio,
    RecurringPayment,
    Subscription,
    SubscriptionEvent,
    Transaction,
    User,
    UserSession,
    db,
)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def issue_auth_token(user_id: int, purpose: str, ttl_minutes: int = 30) -> str:
    """Create an expiring single-use verification or password-reset token."""
    # Invalidate prior unused tokens for the same purpose
    AuthToken.query.filter_by(
        user_id=user_id, purpose=purpose, used=False
    ).update({"used": True})

    raw_token = secrets.token_urlsafe(32)
    expires_at = (_now_utc() + timedelta(minutes=ttl_minutes)).isoformat(
        timespec="seconds"
    )
    db.session.add(
        AuthToken(
            user_id=user_id,
            purpose=purpose,
            token_hash=hash_token(raw_token),
            expires_at=expires_at,
            used=False,
        )
    )
    db.session.commit()
    return raw_token


def consume_auth_token(raw_token: str, purpose: str) -> User | None:
    """Verify and consume an auth token if valid, unused, and unexpired."""
    if not raw_token:
        return None
    record = AuthToken.query.filter_by(
        token_hash=hash_token(raw_token), purpose=purpose, used=False
    ).first()
    if record is None:
        return None

    exp = _parse_iso(record.expires_at)
    if exp is None or exp < _now_utc():
        record.used = True
        db.session.commit()
        return None

    user = db.session.get(User, record.user_id)
    if user is None:
        return None

    record.used = True
    db.session.commit()
    return user


def create_user_session(
    user_id: int,
    user_agent: str = "",
    ip_address: str = "",
    lifetime: timedelta | None = None,
) -> str:
    """Create a tracked, expiring user session record."""
    raw_token = secrets.token_urlsafe(32)
    ttl = lifetime or timedelta(hours=12)
    expires_at = (_now_utc() + ttl).isoformat(timespec="seconds")

    db.session.add(
        UserSession(
            user_id=user_id,
            token_hash=hash_token(raw_token),
            user_agent=(user_agent or "")[:200],
            ip_address=(ip_address or "")[:64],
            expires_at=expires_at,
            revoked=False,
        )
    )
    db.session.commit()
    return raw_token


def validate_active_session(user_id: int, raw_session_token: str | None) -> bool:
    """Verify session record exists, is not revoked, and has not expired."""
    if not raw_session_token:
        return False
    sess = UserSession.query.filter_by(
        user_id=user_id, token_hash=hash_token(raw_session_token), revoked=False
    ).first()
    if sess is None:
        return False

    exp = _parse_iso(sess.expires_at)
    if exp is None or exp < _now_utc():
        sess.revoked = True
        db.session.commit()
        return False
    return True


def revoke_session_by_token(user_id: int, raw_session_token: str | None):
    if not raw_session_token:
        return
    UserSession.query.filter_by(
        user_id=user_id, token_hash=hash_token(raw_session_token), revoked=False
    ).update({"revoked": True})
    db.session.commit()


def revoke_other_sessions(user_id: int, current_raw_token: str | None) -> int:
    query = UserSession.query.filter_by(user_id=user_id, revoked=False)
    if current_raw_token:
        query = query.filter(UserSession.token_hash != hash_token(current_raw_token))
    count = query.update({"revoked": True})
    db.session.commit()
    return count


def revoke_all_sessions(user_id: int) -> int:
    count = UserSession.query.filter_by(user_id=user_id, revoked=False).update(
        {"revoked": True}
    )
    db.session.commit()
    return count


def is_user_locked(user: User) -> tuple[bool, str | None]:
    if not user or not user.locked_until:
        return False, None
    locked_dt = _parse_iso(user.locked_until)
    if locked_dt and locked_dt > _now_utc():
        remaining_min = max(int((locked_dt - _now_utc()).total_seconds() // 60) + 1, 1)
        return True, f"Account temporarily locked due to failed attempts. Try again in {remaining_min} minute(s)."
    # Clear expired lockout cleanly so subsequent login checks start fresh
    user.locked_until = None
    user.failed_login_attempts = 0
    db.session.commit()
    return False, None


def record_failed_login(user: User, max_attempts: int = 5, lockout_minutes: int = 15):
    user.failed_login_attempts = (user.failed_login_attempts or 0) + 1
    if user.failed_login_attempts >= max_attempts:
        user.locked_until = (
            _now_utc() + timedelta(minutes=lockout_minutes)
        ).isoformat(timespec="seconds")
    db.session.commit()


def reset_failed_logins(user: User):
    user.failed_login_attempts = 0
    user.locked_until = None
    user.last_login_at = _now_utc().isoformat(timespec="seconds")
    db.session.commit()


def delete_user_account_safely(user_id: int) -> bool:
    """Atomically delete ONLY the specified user's account and all owned data."""
    user = db.session.get(User, user_id)
    if user is None:
        return False

    try:
        AIUsageLog.query.filter_by(user_id=user_id).delete()
        BrokerSyncLog.query.filter_by(user_id=user_id).delete()
        ExternalPosition.query.filter_by(user_id=user_id).delete()
        BrokerConnection.query.filter_by(user_id=user_id).delete()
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
        SubscriptionEvent.query.filter_by(user_id=user_id).delete()
        Subscription.query.filter_by(user_id=user_id).delete()
        AuthToken.query.filter_by(user_id=user_id).delete()
        UserSession.query.filter_by(user_id=user_id).delete()
        db.session.delete(user)
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        raise
