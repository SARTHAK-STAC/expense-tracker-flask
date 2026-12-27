from datetime import datetime, timedelta, timezone
import json

from models import Plan, Subscription, SubscriptionEvent, db


FREE_FEATURES = {
    "basic_tracking",
    "basic_budgets",
    "savings_goals",
    "basic_analytics",
    "manual_net_worth",
    "basic_insights",
    "ai_assistant_limited",
}

PRO_ANALYSIS_FEATURES = frozenset(
    {
        "pro_ai_insights",
        "pro_forecasts",
        "pro_detailed_reports",
        "pro_investment_analytics",
        "pro_enhanced_intelligence",
    }
)

PRO_FEATURES = FREE_FEATURES | {
    "pro_ai_insights",
    "pro_ai_assistant",
    "pro_forecasts",
    "pro_detailed_reports",
    "pro_investment_analytics",
    "pro_enhanced_intelligence",
    "pro_wealth_twr_xirr",
    "pro_wealth_ai",
    "pro_wealth_extended_reports",
}


def is_pro_analysis_free(config: dict | None = None) -> bool:
    """Return True when the reversible PRO_ANALYSIS_FREE flag unlocks Pro Analysis."""
    if config is not None:
        raw = config.get("PRO_ANALYSIS_FREE", False)
    else:
        try:
            from flask import current_app

            raw = current_app.config.get("PRO_ANALYSIS_FREE", False)
        except RuntimeError:
            raw = False
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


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


def get_or_create_subscription(user_id: int) -> Subscription:
    """Return user's active subscription, handling expiration gracefully."""
    sub = (
        Subscription.query.filter_by(user_id=user_id)
        .order_by(Subscription.id.desc())
        .first()
    )
    if sub is None:
        sub = Subscription(
            user_id=user_id,
            plan_code="free",
            status="active",
            provider="free",
            auto_renew=False,
        )
        db.session.add(sub)
        db.session.add(
            SubscriptionEvent(
                user_id=user_id,
                from_plan=None,
                to_plan="free",
                event_type="created",
                provider="free",
                notes="Initialized default Free plan",
            )
        )
        db.session.commit()
        return sub

    # Graceful expiration handling
    if sub.plan_code != "free" and sub.status == "active" and sub.ends_at:
        ends_dt = _parse_iso(sub.ends_at)
        if ends_dt and ends_dt < _now_utc():
            old_plan = sub.plan_code
            sub.status = "expired"
            sub.updated_at = _now_utc().isoformat(timespec="seconds")
            db.session.add(
                SubscriptionEvent(
                    user_id=user_id,
                    from_plan=old_plan,
                    to_plan="free",
                    event_type="expired",
                    provider=sub.provider,
                    notes=f"{old_plan} subscription expired at {sub.ends_at}; reverted to Free entitlements.",
                )
            )
            db.session.commit()

    return sub


def get_user_entitlements(user_id: int, config: dict | None = None) -> dict:
    """Compute effective plan and server-side feature entitlements."""
    sub = get_or_create_subscription(user_id)
    effective_code = (
        sub.plan_code if (sub.status == "active" and sub.plan_code == "pro") else "free"
    )
    plan = Plan.query.filter_by(code=effective_code).first()

    if plan:
        try:
            plan_features = set(json.loads(plan.features_json or "[]"))
        except ValueError:
            plan_features = PRO_FEATURES if effective_code == "pro" else FREE_FEATURES
        plan_name = plan.name
    else:
        plan_features = PRO_FEATURES if effective_code == "pro" else FREE_FEATURES
        plan_name = "Pro" if effective_code == "pro" else "Free"

    analysis_free = is_pro_analysis_free(config=config)
    effective_features = set(plan_features)
    if analysis_free:
        # Unlock only Pro Analysis features; leave subscription status and other Pro features intact
        effective_features |= PRO_ANALYSIS_FEATURES

    return {
        "subscription": sub,
        "plan_code": effective_code,
        "plan_name": plan_name,
        "status": sub.status,
        "started_at": sub.started_at,
        "ends_at": sub.ends_at,
        "provider": sub.provider,
        "is_pro": effective_code == "pro",
        "pro_analysis_free": analysis_free,
        "can_use_pro_analysis": (effective_code == "pro") or analysis_free,
        "features": effective_features,
    }


def has_entitlement(user_id: int, feature_code: str, config: dict | None = None) -> bool:
    ent = get_user_entitlements(user_id, config=config)
    return feature_code in ent["features"]


def change_subscription_plan(
    user_id: int,
    target_plan: str,
    provider: str = "sandbox",
    duration_days: int = 30,
    notes: str = "",
) -> Subscription:
    """Switch plan cleanly and record audit history without collecting real payments."""
    target = "pro" if target_plan == "pro" else "free"
    sub = get_or_create_subscription(user_id)
    prev_plan = sub.plan_code
    now = _now_utc()

    sub.plan_code = target
    sub.status = "active"
    sub.provider = provider
    sub.started_at = now.isoformat(timespec="seconds")
    sub.ends_at = (
        (now + timedelta(days=duration_days)).isoformat(timespec="seconds")
        if target == "pro"
        else None
    )
    sub.updated_at = now.isoformat(timespec="seconds")

    event_type = "upgraded" if target == "pro" and prev_plan != "pro" else "downgraded"
    if target == prev_plan:
        event_type = "renewed"

    db.session.add(
        SubscriptionEvent(
            user_id=user_id,
            from_plan=prev_plan,
            to_plan=target,
            event_type=event_type,
            provider=provider,
            notes=notes or f"Switched from {prev_plan} to {target} ({provider})",
        )
    )
    db.session.commit()
    return sub
