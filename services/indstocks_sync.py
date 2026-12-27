from datetime import datetime, timezone
import json
import logging
import os

from flask import current_app, has_app_context

from models import (
    BrokerConnection,
    BrokerSyncLog,
    ExternalPosition,
    InvestmentAsset,
    MarketPriceCache,
    NetWorthAccount,
    Portfolio,
    db,
)
from services.indstocks_client import (
    INDstocksAuthError,
    INDstocksClient,
    INDstocksError,
    compute_next_0700_ist_expiry,
    decrypt_secret,
    encrypt_secret,
    is_token_expired,
    mask_identifier,
    scrub_indstocks_secrets,
)
from services.net_worth import upsert_current_snapshot
from services.wealth import ZERO, get_or_create_canonical_instrument, q_money, q_units, to_decimal


logger = logging.getLogger(__name__)

PROVIDER_ID = "indmoney"
INDIA_PORTFOLIO_NAME = "INDmoney India (INR)"
GLOBAL_PORTFOLIO_NAME = "INDmoney Global (USD)"
CREDENTIAL_MODES = ("stored", "env")


def _normalize_credential_mode(conn: BrokerConnection | None) -> str:
    raw = (getattr(conn, "credential_mode", None) or "stored").strip().lower()
    return raw if raw in CREDENTIAL_MODES else "stored"


_DEV_FALLBACK_SECRET_KEY = "dev-indstocks-local-key"
_DISALLOWED_PROD_SECRET_KEYS = {
    _DEV_FALLBACK_SECRET_KEY,
    "replace-with-a-long-random-secret-key",
    "replace-with-a-random-secret-key",
}


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _resolve_config(config: dict | None = None):
    if config is not None:
        return config
    if has_app_context():
        return current_app.config
    return {}


def _app_secret_key(config: dict | None = None) -> str:
    """Resolve encryption key from app config; fail loudly in production if missing."""
    cfg = _resolve_config(config)

    raw_env = (
        cfg.get("ENV_NAME")
        or cfg.get("APP_ENV")
        or cfg.get("ENV")
        or cfg.get("FLASK_ENV")
    )
    is_testing = bool(cfg.get("TESTING"))
    is_debug = bool(cfg.get("DEBUG"))

    if raw_env is not None and str(raw_env).strip():
        env_name = str(raw_env).strip().lower()
    elif is_testing:
        env_name = "testing"
    elif is_debug:
        env_name = "development"
    else:
        env_name = (
            os.environ.get("APP_ENV")
            or os.environ.get("FLASK_ENV")
            or os.environ.get("ENV")
            or ""
        ).strip().lower()
        if not env_name and os.environ.get("FLASK_DEBUG", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        ):
            env_name = "development"

    is_production = env_name in ("production", "prod")
    is_explicit_dev_or_test = (not is_production) and (
        env_name in ("development", "dev", "testing", "test") or is_testing or is_debug
    )

    raw_secret = cfg.get("SECRET_KEY")
    secret = (
        raw_secret
        if isinstance(raw_secret, str)
        else (str(raw_secret) if raw_secret is not None else "")
    )
    clean_secret = secret.strip()

    if is_production:
        if not clean_secret or clean_secret in _DISALLOWED_PROD_SECRET_KEYS:
            raise RuntimeError(
                "SECRET_KEY must be configured with a non-placeholder secret in production for INDmoney credential encryption."
            )
        return secret

    if clean_secret:
        return secret

    if is_explicit_dev_or_test:
        return _DEV_FALLBACK_SECRET_KEY

    raise RuntimeError(
        "SECRET_KEY is not configured and development fallback is only permitted in explicit development or testing environments."
    )


def _parse_nonneg_decimal(value):
    """Parse a finite non-negative Decimal without treating legitimate 0 as missing."""
    if value is None or isinstance(value, bool) or str(value).strip() == "":
        return None
    dec = to_decimal(value, default=None)
    if dec is None or dec < ZERO:
        return None
    return dec


def normalize_indian_holding(item: dict) -> dict:
    """Normalize INDstocks GET /portfolio/holdings qty and avg_price without double counting.

    Official INDstocks semantics:
    - total_qty = dp_qty + t1_qty (never add total_qty + dp_qty + t1_qty).
    - dp_qty / dp_avg_price = settled demat quantity & its average buy price.
    - t1_qty / t1_avg_price = T+1 pending-settlement quantity & its average buy price.
    - avg_price = overall average buy price across total_qty.
    """
    raw_total = _parse_nonneg_decimal(item.get("total_qty"))
    raw_qty_alt = _parse_nonneg_decimal(item.get("quantity"))
    raw_dp = _parse_nonneg_decimal(item.get("dp_qty"))
    raw_t1 = _parse_nonneg_decimal(item.get("t1_qty"))

    has_components = (raw_dp is not None) or (raw_t1 is not None)
    component_sum = ((raw_dp or ZERO) + (raw_t1 or ZERO)) if has_components else None

    qty_conflict = False
    if raw_total is not None:
        if raw_total > ZERO:
            qty = q_units(raw_total)
            qty_source = "total_qty"
            if (
                component_sum is not None
                and component_sum > ZERO
                and q_units(component_sum) != qty
            ):
                qty_conflict = True
        else:
            # raw_total == 0: check whether settled/T1 buckets conflict with zero total_qty
            if component_sum is not None and component_sum > ZERO:
                qty = q_units(component_sum)
                qty_source = "dp_qty+t1_qty"
                qty_conflict = True
            else:
                qty = ZERO
                qty_source = "total_qty"
                if raw_qty_alt is not None and raw_qty_alt > ZERO:
                    qty_conflict = True
    elif has_components:
        qty = q_units(component_sum)
        qty_source = "dp_qty+t1_qty"
        if raw_qty_alt is not None and q_units(raw_qty_alt) != qty:
            qty_conflict = True
    elif raw_qty_alt is not None:
        qty = q_units(raw_qty_alt)
        qty_source = "quantity"
    else:
        qty = ZERO
        qty_source = "missing"

    raw_avg = _parse_nonneg_decimal(item.get("avg_price"))
    raw_dp_avg = _parse_nonneg_decimal(item.get("dp_avg_price"))
    raw_t1_avg = _parse_nonneg_decimal(item.get("t1_avg_price"))

    weighted_pairs = [
        (sub_q, sub_p)
        for sub_q, sub_p in ((raw_dp, raw_dp_avg), (raw_t1, raw_t1_avg))
        if sub_q is not None and sub_q > ZERO and sub_p is not None
    ]
    derived_avg = None
    derived_avg_source = None
    if weighted_pairs:
        w_qty = sum((q for q, _ in weighted_pairs), ZERO)
        w_cost = sum((q * p for q, p in weighted_pairs), ZERO)
        if w_qty > ZERO:
            derived_avg = q_units(w_cost / w_qty)
            derived_avg_source = "dp_t1_weighted_avg"
    elif raw_dp is None and raw_t1 is None:
        if raw_dp_avg is not None and raw_t1_avg is None:
            derived_avg = q_units(raw_dp_avg)
            derived_avg_source = "dp_avg_price"
        elif raw_t1_avg is not None and raw_dp_avg is None:
            derived_avg = q_units(raw_t1_avg)
            derived_avg_source = "t1_avg_price"

    avg_conflict = False
    if raw_avg is not None:
        if raw_avg > ZERO:
            avg_p = q_units(raw_avg)
            avg_source = "avg_price"
            if derived_avg is not None and derived_avg > ZERO and derived_avg != avg_p:
                avg_conflict = True
        else:
            if derived_avg is not None and derived_avg > ZERO:
                avg_p = derived_avg
                avg_source = derived_avg_source or "dp_t1_weighted_avg"
                avg_conflict = True
            else:
                avg_p = ZERO
                avg_source = "avg_price"
    elif derived_avg is not None:
        avg_p = derived_avg
        avg_source = derived_avg_source or "dp_t1_weighted_avg"
    else:
        avg_p = None
        avg_source = "missing"

    invested_raw = _parse_nonneg_decimal(item.get("invested_amount"))
    if invested_raw is not None:
        invested = q_money(invested_raw)
    elif qty == ZERO:
        invested = ZERO
    elif avg_p is not None:
        invested = q_money(qty * avg_p)
    else:
        invested = None

    raw_meta = {
        k: item.get(k)
        for k in (
            "security_id",
            "symbol",
            "isin",
            "exchange",
            "total_qty",
            "quantity",
            "dp_qty",
            "dp_avg_price",
            "t1_qty",
            "t1_avg_price",
            "avg_price",
            "used_qty",
            "collateral_qty",
            "invested_amount",
            "ltp",
            "current_price",
            "last_price",
            "market_price",
            "close_price",
            "market_value",
            "current_value",
            "unrealized_pnl",
            "unrealized_profit",
            "pnl",
        )
        if k in item
    }
    raw_meta["_resolution"] = {
        "quantity": str(qty),
        "quantity_source": qty_source,
        "quantity_conflict": qty_conflict,
        "avg_price": str(avg_p) if avg_p is not None else None,
        "avg_price_source": avg_source,
        "avg_price_conflict": avg_conflict,
    }

    return {
        "qty": qty,
        "avg_price": avg_p,
        "invested": invested,
        "quantity_conflict": qty_conflict,
        "avg_price_conflict": avg_conflict,
        "metadata": raw_meta,
    }


def _extract_reliable_price(item: dict) -> tuple[object, object, object]:
    """Return (unit_price, market_value, pnl) ONLY when reliably present in API payload."""
    unit_price = None
    for key in ("ltp", "current_price", "last_price", "market_price", "close_price"):
        val = item.get(key)
        if val is not None and str(val).strip() != "":
            dec = to_decimal(val, default=None)
            if dec is not None and dec > ZERO:
                unit_price = q_units(dec)
                break

    market_value = None
    for key in ("market_value", "current_value"):
        val = item.get(key)
        if val is not None and str(val).strip() != "":
            dec = to_decimal(val, default=None)
            if dec is not None and dec >= ZERO:
                market_value = q_money(dec)
                break

    pnl = None
    for key in ("unrealized_pnl", "unrealized_profit", "pnl"):
        val = item.get(key)
        if val is not None and str(val).strip() != "":
            dec = to_decimal(val, default=None)
            if dec is not None:
                pnl = q_money(dec)
                break

    return unit_price, market_value, pnl


def _opt_decimal_str(raw_dict: dict, *keys: str) -> str | None:
    """Safely extract a numeric field as Decimal string without treating missing as zero."""
    if not isinstance(raw_dict, dict):
        return None
    for key in keys:
        if key not in raw_dict:
            continue
        val = raw_dict[key]
        if val is None or isinstance(val, bool) or str(val).strip() == "":
            continue
        dec = to_decimal(val, default=None)
        if dec is not None:
            return str(q_money(dec))
    return None


def normalize_indian_funds(raw_funds: dict, updated_at: str) -> dict:
    """Normalize INDstocks GET /funds response without summing distinct balance buckets."""
    detailed_raw = raw_funds.get("detailed_avl_balance")
    detailed_avl = {}
    if isinstance(detailed_raw, dict):
        for seg_key, seg_val in detailed_raw.items():
            if seg_val is not None and not isinstance(seg_val, bool) and str(seg_val).strip() != "":
                dec = to_decimal(seg_val, default=None)
                if dec is not None:
                    detailed_avl[str(seg_key)] = str(q_money(dec))

    available_bal = _opt_decimal_str(
        raw_funds,
        "available_balance",
        "avl_balance",
        "available_cash",
        "cash_available",
    )
    if available_bal is None and detailed_avl:
        for seg_pref in ("eq_cnc", "eq_mis", "option_buy", "future"):
            if seg_pref in detailed_avl:
                available_bal = detailed_avl[seg_pref]
                break

    utilised_bal = _opt_decimal_str(
        raw_funds,
        "utilised_balance",
        "utilized_balance",
        "utilised_amount",
        "utilized_amount",
        "margin_used",
        "used_margin",
        "utilised_margin",
        "utilized_margin",
    )

    withdrawal_bal = _opt_decimal_str(
        raw_funds, "withdrawal_balance", "withdrawable_balance"
    )
    sod_bal = _opt_decimal_str(raw_funds, "sod_balance")
    pledge_received = _opt_decimal_str(raw_funds, "pledge_received")
    pledge_remained = _opt_decimal_str(raw_funds, "pledge_remained")
    funds_added = _opt_decimal_str(raw_funds, "funds_added")
    funds_withdrawn = _opt_decimal_str(raw_funds, "funds_withdrawn")
    realized_pnl = _opt_decimal_str(raw_funds, "realized_pnl", "realised_pnl")
    unrealized_pnl = _opt_decimal_str(raw_funds, "unrealized_pnl", "unrealised_pnl")
    brokerage = _opt_decimal_str(raw_funds, "brokerage")
    eq_charges = _opt_decimal_str(raw_funds, "eq_charges")
    fno_charges = _opt_decimal_str(raw_funds, "fno_charges")

    present_charge_parts = [c for c in (brokerage, eq_charges, fno_charges) if c is not None]
    if present_charge_parts:
        charges_total = str(q_money(sum((to_decimal(c) for c in present_charge_parts), ZERO)))
    else:
        charges_total = _opt_decimal_str(raw_funds, "charges", "total_charges")

    return {
        "currency": "INR",
        "source": "INDmoney / INDstocks (GET /funds)",
        "updated_at": updated_at,
        "available_balance": available_bal,
        "utilised_balance": utilised_bal,
        "withdrawal_balance": withdrawal_bal,
        "sod_balance": sod_bal,
        "pledge_received": pledge_received,
        "pledge_remained": pledge_remained,
        "funds_added": funds_added,
        "funds_withdrawn": funds_withdrawn,
        "realized_pnl": realized_pnl,
        "unrealized_pnl": unrealized_pnl,
        "brokerage": brokerage,
        "eq_charges": eq_charges,
        "fno_charges": fno_charges,
        "charges_total": charges_total,
        "detailed_avl_balance": detailed_avl,
    }


def get_or_create_broker_connection(user_id: int) -> BrokerConnection:
    conn = BrokerConnection.query.filter_by(user_id=user_id, provider=PROVIDER_ID).first()
    if conn is None:
        conn = BrokerConnection(
            user_id=user_id,
            provider=PROVIDER_ID,
            status="disconnected",
            credential_mode="stored",
            last_sync_summary_json="{}",
        )
        db.session.add(conn)
        db.session.commit()
    return conn


def _get_or_create_provider_portfolio(
    user_id: int, name: str, base_currency: str, description: str
) -> Portfolio:
    port = Portfolio.query.filter_by(user_id=user_id, name=name).first()
    if port is None:
        port = Portfolio(
            user_id=user_id,
            name=name,
            description=description,
            base_currency=base_currency,
            cost_basis_method="FIFO",
            source_provider=PROVIDER_ID,
        )
        db.session.add(port)
        db.session.flush()
    elif not port.source_provider:
        port.source_provider = PROVIDER_ID
    return port


def _resolve_credentials(
    conn: BrokerConnection, config: dict | None = None
) -> dict:
    """Resolve INDstocks credentials strictly according to persisted credential_mode."""
    cfg = _resolve_config(config)
    secret_key = _app_secret_key(cfg)

    stored_token = decrypt_secret(conn.encrypted_token, secret_key)
    stored_cid = decrypt_secret(conn.encrypted_client_id, secret_key)
    stored_mpin = decrypt_secret(conn.encrypted_mpin, secret_key)
    stored_totp = decrypt_secret(conn.encrypted_totp_secret, secret_key)

    env_token = (cfg.get("INDSTOCKS_TOKEN") or "").strip()
    env_cid = (cfg.get("INDSTOCKS_CLIENT_ID") or "").strip()
    env_mpin = (cfg.get("INDSTOCKS_MPIN") or "").strip()
    env_totp = (cfg.get("INDSTOCKS_TOTP_SECRET") or "").strip()

    stored_totp_configured = bool(stored_cid and stored_mpin and stored_totp)
    env_totp_configured = bool(env_cid and env_mpin and env_totp)
    mode = _normalize_credential_mode(conn)

    if conn.status == "disconnected":
        return {
            "mode": mode,
            "token": "",
            "token_source": "none",
            "token_expired": False,
            "client_id": "",
            "mpin": "",
            "totp_secret": "",
            "totp_configured": False,
            "has_stored_token": bool(stored_token),
            "stored_totp_configured": stored_totp_configured,
            "env_token_present": bool(env_token),
            "env_totp_present": env_totp_configured,
        }

    if mode == "env":
        return {
            "mode": "env",
            "token": env_token,
            "token_source": "env" if env_token else "none",
            "token_expired": False,
            "client_id": env_cid,
            "mpin": env_mpin if env_totp_configured else "",
            "totp_secret": env_totp if env_totp_configured else "",
            "totp_configured": env_totp_configured,
            "has_stored_token": bool(stored_token),
            "stored_totp_configured": stored_totp_configured,
            "env_token_present": bool(env_token),
            "env_totp_present": env_totp_configured,
        }

    return {
        "mode": "stored",
        "token": stored_token or "",
        "token_source": "stored" if stored_token else "none",
        "token_expired": bool(stored_token and is_token_expired(conn.token_expires_at)),
        "client_id": stored_cid or "",
        "mpin": stored_mpin or "",
        "totp_secret": stored_totp or "",
        "totp_configured": stored_totp_configured,
        "has_stored_token": bool(stored_token),
        "stored_totp_configured": stored_totp_configured,
        "env_token_present": bool(env_token),
        "env_totp_present": env_totp_configured,
    }


def save_indmoney_credentials(
    user_id: int,
    access_token: str | None = None,
    client_id: str | None = None,
    mpin: str | None = None,
    totp_secret: str | None = None,
    use_env_credentials: bool = False,
    config: dict | None = None,
) -> BrokerConnection:
    """Encrypt and store user-supplied credentials or explicitly switch to environment mode."""
    cfg = _resolve_config(config)
    secret_key = _app_secret_key(cfg)
    conn = get_or_create_broker_connection(user_id)
    now_iso = _now_utc_iso()

    tok = (access_token or "").strip()
    cid = (client_id or "").strip()
    pin = (mpin or "").strip()
    totp = (totp_secret or "").strip()

    env_tok = (cfg.get("INDSTOCKS_TOKEN") or "").strip()
    env_cid = (cfg.get("INDSTOCKS_CLIENT_ID") or "").strip()
    env_totp = bool(
        env_cid
        and (cfg.get("INDSTOCKS_MPIN") or "").strip()
        and (cfg.get("INDSTOCKS_TOTP_SECRET") or "").strip()
    )

    if use_env_credentials and not env_tok and not env_totp:
        raise INDstocksAuthError(
            "No INDSTOCKS_TOKEN or complete TOTP environment variables are configured."
        )

    # Validate stored mode BEFORE mutating connection if no usable credentials exist
    if not use_env_credentials:
        existing_tok = decrypt_secret(conn.encrypted_token, secret_key)
        existing_cid = decrypt_secret(conn.encrypted_client_id, secret_key)
        existing_pin = decrypt_secret(conn.encrypted_mpin, secret_key)
        existing_totp = decrypt_secret(conn.encrypted_totp_secret, secret_key)

        effective_tok = tok or existing_tok
        effective_cid = cid or existing_cid
        effective_pin = pin or existing_pin
        effective_totp = totp or existing_totp
        if not effective_tok and not (effective_cid and effective_pin and effective_totp):
            raise INDstocksAuthError(
                "Provide a valid Access Token, or provide Client ID + MPIN + TOTP Secret."
            )

    if tok:
        conn.encrypted_token = encrypt_secret(tok, secret_key)
        conn.token_expires_at = compute_next_0700_ist_expiry()
    if cid:
        conn.encrypted_client_id = encrypt_secret(cid, secret_key)
        conn.client_id_masked = mask_identifier(cid)
    if pin:
        conn.encrypted_mpin = encrypt_secret(pin, secret_key)
    if totp:
        conn.encrypted_totp_secret = encrypt_secret(totp, secret_key)

    if use_env_credentials:
        conn.credential_mode = "env"
        if env_cid:
            conn.client_id_masked = mask_identifier(env_cid)
        conn.status = "connected"
        conn.last_error = None
    else:
        conn.credential_mode = "stored"
        eff_stored_cid = decrypt_secret(conn.encrypted_client_id, secret_key)
        conn.client_id_masked = mask_identifier(eff_stored_cid) if eff_stored_cid else None
        conn.status = "connected"
        conn.last_error = None

    conn.updated_at = now_iso
    db.session.commit()
    return conn


def disconnect_indmoney(user_id: int) -> BrokerConnection:
    """Disconnect INDmoney and erase stored encrypted credentials without deleting manual data."""
    conn = get_or_create_broker_connection(user_id)
    conn.status = "disconnected"
    conn.credential_mode = _normalize_credential_mode(conn)
    conn.client_id_masked = None
    conn.encrypted_token = None
    conn.encrypted_client_id = None
    conn.encrypted_mpin = None
    conn.encrypted_totp_secret = None
    conn.token_expires_at = None
    conn.last_error = None
    conn.updated_at = _now_utc_iso()
    db.session.commit()
    return conn


def _build_client(token: str, config: dict | None = None, client_factory=None) -> INDstocksClient:
    cfg = config or {}
    if client_factory is not None:
        return client_factory(token=token, config=cfg)
    return INDstocksClient(
        token=token,
        india_base_url=str(cfg.get("INDSTOCKS_INDIA_BASE_URL") or "https://api.indstocks.com"),
        global_base_url=str(cfg.get("INDSTOCKS_GLOBAL_BASE_URL") or "https://api.indmoney.com/global"),
        token_url=str(cfg.get("INDSTOCKS_TOKEN_URL") or "https://api.indmoney.com/generate/token"),
        timeout_seconds=int(cfg.get("INDSTOCKS_TIMEOUT_SECONDS") or 10),
    )


def generate_indmoney_token(
    user_id: int, config: dict | None = None, client_factory=None
) -> BrokerConnection:
    """Generate and persist a fresh daily token via documented TOTP flow."""
    cfg = _resolve_config(config)
    secret_key = _app_secret_key(cfg)
    conn = get_or_create_broker_connection(user_id)
    if conn.status == "disconnected":
        raise INDstocksAuthError(
            "INDmoney is not connected. Save stored TOTP credentials first."
        )
    if _normalize_credential_mode(conn) == "env":
        raise INDstocksAuthError(
            "Token refresh saves tokens into stored credentials mode. Switch to stored credentials mode or sync directly with environment TOTP."
        )
    creds = _resolve_credentials(conn, cfg)
    if not creds["totp_configured"]:
        raise INDstocksAuthError(
            "Automated token refresh requires INDSTOCKS_CLIENT_ID, INDSTOCKS_MPIN, and INDSTOCKS_TOTP_SECRET. Paste a manual access token instead."
        )

    client = _build_client("", cfg, client_factory=client_factory)
    new_token, expires_at = client.generate_token_with_totp(
        creds["client_id"], creds["mpin"], creds["totp_secret"]
    )
    conn.encrypted_token = encrypt_secret(new_token, secret_key)
    conn.client_id_masked = mask_identifier(creds["client_id"])
    conn.token_expires_at = expires_at
    conn.status = "connected"
    conn.last_error = None
    conn.updated_at = _now_utc_iso()
    db.session.commit()
    return conn


def get_indmoney_status_summary(user_id: int, config: dict | None = None) -> dict:
    """Return safe, secret-free connection status, sync history, and capability metadata."""
    cfg = _resolve_config(config)
    conn = BrokerConnection.query.filter_by(user_id=user_id, provider=PROVIDER_ID).first()
    env_token_present = bool((cfg.get("INDSTOCKS_TOKEN") or "").strip())
    env_totp_present = bool(
        (cfg.get("INDSTOCKS_CLIENT_ID") or "").strip()
        and (cfg.get("INDSTOCKS_MPIN") or "").strip()
        and (cfg.get("INDSTOCKS_TOTP_SECRET") or "").strip()
    )
    creds = (
        _resolve_credentials(conn, cfg)
        if conn
        else {
            "mode": "stored",
            "token": "",
            "token_source": "none",
            "token_expired": False,
            "totp_configured": False,
            "has_stored_token": False,
            "stored_totp_configured": False,
            "env_token_present": env_token_present,
            "env_totp_present": env_totp_present,
            "client_id": "",
        }
    )

    logs = (
        BrokerSyncLog.query.filter_by(user_id=user_id, provider=PROVIDER_ID)
        .order_by(BrokerSyncLog.id.desc())
        .limit(5)
        .all()
    )

    summary = {}
    if conn and conn.last_sync_summary_json:
        try:
            summary = json.loads(conn.last_sync_summary_json)
        except ValueError:
            summary = {}

    effective_status = conn.status if conn else "disconnected"
    if effective_status == "connected" and creds.get("token_expired"):
        effective_status = "expired"

    active_masked_cid = (
        mask_identifier(creds.get("client_id"))
        if effective_status != "disconnected"
        else None
    )

    return {
        "provider": PROVIDER_ID,
        "status": effective_status,
        "credential_mode": creds["mode"],
        "has_token": bool(creds["token"]),
        "token_source": creds["token_source"],
        "token_expired": bool(creds.get("token_expired")),
        "token_expires_at": conn.token_expires_at if (conn and creds["mode"] == "stored") else None,
        "totp_configured": bool(creds["totp_configured"]),
        "has_stored_credentials": bool(
            creds.get("has_stored_token") or creds.get("stored_totp_configured")
        ),
        "env_available": bool(creds["env_token_present"] or creds["env_totp_present"]),
        "client_id_masked": active_masked_cid,
        "last_synced_at": conn.last_synced_at if conn else None,
        "last_sync_status": conn.last_sync_status if conn else None,
        "last_error": conn.last_error if conn else None,
        "last_summary": summary,
        "funds": summary.get("funds"),
        "sync_logs": logs,
        "supported_scopes": [
            "Indian Equity Holdings (GET /portfolio/holdings)",
            "Indian Open Positions (GET /portfolio/positions)",
            "Indian Broker Funds (GET /funds)",
            "US / Global Equity Portfolio (GET /global/v1/portfolio)",
        ],
        "unsupported_scopes": [
            "Mutual Funds (no documented INDstocks read API)",
            "Fixed Deposits, Bonds & SGBs (no documented INDstocks read API)",
            "Bank Accounts & Historical Order/Trade Ledger",
        ],
    }


def _cache_provider_price(
    symbol: str, exchange: str, currency: str, price, as_of: str
):
    clean_sym = symbol.upper()
    clean_exch = exchange.upper()
    row = MarketPriceCache.query.filter_by(symbol=clean_sym, exchange=clean_exch).first()
    if row:
        row.price = price
        row.currency = currency
        row.source = "INDmoney"
        row.as_of = as_of
        row.fetched_at = as_of
    else:
        db.session.add(
            MarketPriceCache(
                symbol=clean_sym,
                exchange=clean_exch,
                currency=currency,
                price=price,
                source="INDmoney",
                as_of=as_of,
                fetched_at=as_of,
                history_json="[]",
            )
        )


def sync_indmoney_portfolio(
    user_id: int,
    user_currency: str = "INR",
    config: dict | None = None,
    client_factory=None,
) -> dict:
    """Synchronize read-only Indian holdings, Indian positions, and US/Global holdings.

    Transaction-safe: fetches all remote payloads BEFORE mutating synced records,
    never alters manual holdings or historical snapshots, and rolls back cleanly on error.
    """
    cfg = _resolve_config(config)
    secret_key = _app_secret_key(cfg)
    conn = get_or_create_broker_connection(user_id)
    started_at = _now_utc_iso()

    if conn.status == "disconnected":
        raise INDstocksAuthError(
            "INDmoney is not connected. Save stored credentials or connect in environment mode first."
        )

    creds = _resolve_credentials(conn, cfg)
    token = creds["token"]

    # Coordinate token generation: only refresh via TOTP when token is missing or expired
    if (not token or creds["token_expired"]) and creds["totp_configured"]:
        token_client = _build_client("", cfg, client_factory=client_factory)
        token, expires_at = token_client.generate_token_with_totp(
            creds["client_id"], creds["mpin"], creds["totp_secret"]
        )
        if creds["mode"] != "env":
            conn.encrypted_token = encrypt_secret(token, secret_key)
            conn.client_id_masked = mask_identifier(creds["client_id"])
            conn.token_expires_at = expires_at
        conn.status = "connected"
        db.session.commit()
    elif creds["token_expired"] and not creds["totp_configured"]:
        msg = "INDstocks token expired at 07:00 IST. Generate or paste a fresh access token (TOTP auto-refresh is not configured)."
        conn.status = "expired"
        conn.last_sync_status = "expired"
        conn.last_error = msg
        conn.updated_at = started_at
        db.session.add(
            BrokerSyncLog(
                user_id=user_id,
                connection_id=conn.id,
                provider=PROVIDER_ID,
                status="expired",
                error_message=msg,
                started_at=started_at,
                completed_at=_now_utc_iso(),
            )
        )
        db.session.commit()
        raise INDstocksAuthError(msg)

    if not token:
        msg = (
            "Environment credential mode is active, but INDSTOCKS_TOKEN or complete environment TOTP credentials are missing."
            if creds["mode"] == "env"
            else "Missing stored INDstocks access token. Paste a manual token or switch to environment mode."
        )
        conn.status = "disconnected"
        conn.last_sync_status = "failed"
        conn.last_error = msg
        db.session.commit()
        raise INDstocksAuthError(msg)

    client = _build_client(token, cfg, client_factory=client_factory)

    try:
        # 1. Perform ALL read-only API calls BEFORE touching local synced records
        in_holdings = client.fetch_indian_holdings()
        in_positions = client.fetch_indian_positions()
        in_funds = client.fetch_indian_funds()
        us_holdings = client.fetch_global_portfolio()
    except INDstocksAuthError as exc:
        safe_msg = scrub_indstocks_secrets(
            str(exc), token, creds.get("client_id"), creds.get("mpin"), creds.get("totp_secret")
        )
        conn.status = "expired"
        conn.last_sync_status = "expired"
        conn.last_error = safe_msg
        conn.updated_at = _now_utc_iso()
        db.session.add(
            BrokerSyncLog(
                user_id=user_id,
                connection_id=conn.id,
                provider=PROVIDER_ID,
                status="expired",
                error_message=safe_msg,
                started_at=started_at,
                completed_at=_now_utc_iso(),
            )
        )
        db.session.commit()
        logger.warning("INDmoney auth error during sync for user_id=%s", user_id)
        raise
    except INDstocksError as exc:
        safe_msg = scrub_indstocks_secrets(
            str(exc), token, creds.get("client_id"), creds.get("mpin"), creds.get("totp_secret")
        )
        conn.status = "error"
        conn.last_sync_status = "failed"
        conn.last_error = safe_msg
        conn.updated_at = _now_utc_iso()
        db.session.add(
            BrokerSyncLog(
                user_id=user_id,
                connection_id=conn.id,
                provider=PROVIDER_ID,
                status="failed",
                error_message=safe_msg,
                started_at=started_at,
                completed_at=_now_utc_iso(),
            )
        )
        db.session.commit()
        logger.warning("INDmoney sync failed for user_id=%s: %s", user_id, safe_msg)
        raise

    sync_ts = _now_utc_iso()
    in_count = 0
    us_count = 0
    pos_count = 0

    try:
        in_port = _get_or_create_provider_portfolio(
            user_id,
            INDIA_PORTFOLIO_NAME,
            "INR",
            "Read-only synced Indian equity holdings from INDmoney / INDstocks",
        )
        us_port = _get_or_create_provider_portfolio(
            user_id,
            GLOBAL_PORTFOLIO_NAME,
            "USD",
            "Read-only synced US equity holdings from INDmoney Global",
        )

        seen_in_ids: set[str] = set()
        for item in in_holdings:
            if not isinstance(item, dict):
                continue
            sym = (item.get("symbol") or "").strip().upper()[:40]
            sec_id = str(item.get("security_id") or "").strip()[:60] or None
            if not sym:
                continue
            ext_id = f"in_holding:{sec_id or sym}"
            seen_in_ids.add(ext_id)
            isin = (item.get("isin") or "").strip().upper()[:30] or None
            exch = (item.get("exchange") or "NSE").strip().upper()[:30]
            norm = normalize_indian_holding(item)
            qty = norm["qty"]
            avg_p = norm["avg_price"]
            invested = norm["invested"]
            if norm["quantity_conflict"] or norm["avg_price_conflict"]:
                logger.warning(
                    "INDstocks holding field discrepancy for symbol=%s ext_id=%s qty_conflict=%s avg_conflict=%s",
                    sym,
                    ext_id,
                    norm["quantity_conflict"],
                    norm["avg_price_conflict"],
                )
            unit_p, mkt_val, pnl_val = _extract_reliable_price(item)
            if mkt_val is None and unit_p is not None:
                mkt_val = q_money(qty * unit_p)
            if pnl_val is None and mkt_val is not None and invested is not None:
                pnl_val = q_money(mkt_val - invested)

            inst = get_or_create_canonical_instrument(
                symbol=sym,
                name=sym,
                asset_class="Stock",
                exchange=exch,
                currency="INR",
                isin=isin,
                data_source="INDmoney / INDstocks",
            )
            if unit_p is not None:
                _cache_provider_price(sym, exch, "INR", unit_p, sync_ts)

            asset = InvestmentAsset.query.filter_by(
                user_id=user_id, source_provider=PROVIDER_ID, external_record_id=ext_id
            ).first()
            if asset is None:
                asset = InvestmentAsset(
                    user_id=user_id,
                    portfolio_id=in_port.id,
                    instrument_id=inst.id,
                    symbol=sym,
                    name=sym,
                    asset_type="Stock",
                    exchange=exch,
                    currency="INR",
                    isin=isin,
                    source_provider=PROVIDER_ID,
                    external_record_id=ext_id,
                )
                db.session.add(asset)
                db.session.flush()

            asset.portfolio_id = in_port.id
            asset.instrument_id = inst.id
            asset.exchange = exch
            asset.currency = "INR"
            asset.isin = isin or asset.isin
            asset.source_provider = PROVIDER_ID
            asset.external_record_id = ext_id
            asset.external_security_id = sec_id
            asset.external_units = qty
            asset.external_avg_price = avg_p
            asset.external_invested_amount = invested
            asset.external_market_value = mkt_val
            asset.external_pnl = pnl_val
            asset.external_meta_json = json.dumps(norm["metadata"])
            asset.last_synced_at = sync_ts
            in_count += 1

        # Mark omitted synced Indian holdings as zero qty without deleting records or touching manual assets
        for stale_asset in InvestmentAsset.query.filter_by(
            user_id=user_id, source_provider=PROVIDER_ID
        ).all():
            if stale_asset.external_record_id and stale_asset.external_record_id.startswith("in_holding:"):
                if stale_asset.external_record_id not in seen_in_ids:
                    stale_asset.external_units = ZERO
                    stale_asset.external_invested_amount = ZERO
                    stale_asset.external_market_value = ZERO if stale_asset.external_market_value is not None else None
                    stale_asset.last_synced_at = sync_ts

        seen_us_ids: set[str] = set()
        for item in us_holdings:
            if not isinstance(item, dict):
                continue
            sym = (item.get("symbol") or "").strip().upper()[:40]
            sec_id = str(item.get("security_id") or "").strip()[:60] or None
            if not sym:
                continue
            ext_id = f"us_holding:{sec_id or sym}"
            seen_us_ids.add(ext_id)
            is_active = item.get("is_active", True)
            raw_qty = to_decimal(item.get("quantity") or item.get("total_qty") or 0)
            qty = q_units(max(ZERO, raw_qty)) if is_active else ZERO
            avg_p = q_units(max(ZERO, to_decimal(item.get("avg_price") or 0)))
            invested_raw = item.get("invested_amount")
            if invested_raw is not None:
                invested = q_money(max(ZERO, to_decimal(invested_raw)))
            elif is_active and qty > ZERO:
                invested = q_money(qty * avg_p)
            else:
                invested = ZERO

            unit_p, mkt_val, pnl_val = _extract_reliable_price(item)
            if mkt_val is None and unit_p is not None:
                mkt_val = q_money(qty * unit_p)
            if pnl_val is None and mkt_val is not None:
                pnl_val = q_money(mkt_val - invested)

            inst = get_or_create_canonical_instrument(
                symbol=sym,
                name=sym,
                asset_class="Stock",
                exchange="US",
                currency="USD",
                data_source="INDmoney Global",
            )
            if unit_p is not None:
                _cache_provider_price(sym, "US", "USD", unit_p, sync_ts)

            asset = InvestmentAsset.query.filter_by(
                user_id=user_id, source_provider=PROVIDER_ID, external_record_id=ext_id
            ).first()
            if asset is None:
                asset = InvestmentAsset(
                    user_id=user_id,
                    portfolio_id=us_port.id,
                    instrument_id=inst.id,
                    symbol=sym,
                    name=sym,
                    asset_type="Stock",
                    exchange="US",
                    currency="USD",
                    source_provider=PROVIDER_ID,
                    external_record_id=ext_id,
                )
                db.session.add(asset)
                db.session.flush()

            asset.portfolio_id = us_port.id
            asset.instrument_id = inst.id
            asset.exchange = "US"
            asset.currency = "USD"
            asset.source_provider = PROVIDER_ID
            asset.external_record_id = ext_id
            asset.external_security_id = sec_id
            asset.external_units = qty
            asset.external_avg_price = avg_p
            asset.external_invested_amount = invested
            asset.external_market_value = mkt_val
            asset.external_pnl = pnl_val
            asset.last_synced_at = sync_ts
            us_count += 1

        for stale_asset in InvestmentAsset.query.filter_by(
            user_id=user_id, source_provider=PROVIDER_ID
        ).all():
            if stale_asset.external_record_id and stale_asset.external_record_id.startswith("us_holding:"):
                if stale_asset.external_record_id not in seen_us_ids:
                    stale_asset.external_units = ZERO
                    stale_asset.external_invested_amount = ZERO
                    stale_asset.external_market_value = ZERO if stale_asset.external_market_value is not None else None
                    stale_asset.last_synced_at = sync_ts

        seen_pos_ids: set[str] = set()
        for pos_item in in_positions:
            if not isinstance(pos_item, dict):
                continue
            sym = (pos_item.get("symbol") or "").strip().upper()[:60]
            if not sym:
                continue
            sec_id = str(pos_item.get("security_id") or "").strip()[:60] or None
            exch = (pos_item.get("exchange") or "NSE").strip().upper()[:30]
            seg = (pos_item.get("segment") or "EQUITY").strip().upper()[:30]
            prod = (pos_item.get("product") or "CNC").strip().upper()[:30]
            ext_pos_id = f"in_pos:{exch}:{seg}:{prod}:{sec_id or sym}"
            seen_pos_ids.add(ext_pos_id)

            net_q = q_units(to_decimal(pos_item.get("net_qty") or 0))
            avg_p = q_units(to_decimal(pos_item.get("avg_price") or 0))
            buy_q = q_units(to_decimal(pos_item.get("buy_qty") or 0))
            buy_avg = q_units(to_decimal(pos_item.get("buy_avg_price") or 0))
            sell_q = q_units(to_decimal(pos_item.get("sell_qty") or 0))
            sell_avg = q_units(to_decimal(pos_item.get("sell_avg_price") or 0))

            r_raw = pos_item.get("realized_pnl")
            if r_raw is None:
                r_raw = pos_item.get("realized_profit")
            u_raw = pos_item.get("unrealized_pnl")
            if u_raw is None:
                u_raw = pos_item.get("unrealized_profit")

            r_pnl = q_money(to_decimal(r_raw)) if r_raw is not None else None
            u_pnl = q_money(to_decimal(u_raw)) if u_raw is not None else None

            meta = {
                k: pos_item.get(k)
                for k in (
                    "drv_instrument",
                    "drv_expiry_date",
                    "drv_option_type",
                    "drv_strike_price",
                )
                if pos_item.get(k) is not None
            }

            pos_row = ExternalPosition.query.filter_by(
                user_id=user_id, provider=PROVIDER_ID, external_record_id=ext_pos_id
            ).first()
            if pos_row is None:
                pos_row = ExternalPosition(
                    user_id=user_id,
                    connection_id=conn.id,
                    portfolio_id=in_port.id,
                    provider=PROVIDER_ID,
                    external_record_id=ext_pos_id,
                    symbol=sym,
                )
                db.session.add(pos_row)

            pos_row.connection_id = conn.id
            pos_row.portfolio_id = in_port.id
            pos_row.security_id = sec_id
            pos_row.symbol = sym
            pos_row.exchange = exch
            pos_row.segment = seg
            pos_row.product = prod
            pos_row.net_qty = net_q
            pos_row.avg_price = avg_p
            pos_row.buy_qty = buy_q
            pos_row.buy_avg_price = buy_avg
            pos_row.sell_qty = sell_q
            pos_row.sell_avg_price = sell_avg
            pos_row.realized_pnl = r_pnl
            pos_row.unrealized_pnl = u_pnl
            pos_row.currency = "INR"
            pos_row.instrument_meta_json = json.dumps(meta)
            pos_row.is_active = net_q != ZERO
            pos_row.last_synced_at = sync_ts
            pos_count += 1

        for old_pos in ExternalPosition.query.filter_by(
            user_id=user_id, provider=PROVIDER_ID
        ).all():
            if old_pos.external_record_id not in seen_pos_ids:
                old_pos.is_active = False
                old_pos.net_qty = ZERO
                old_pos.last_synced_at = sync_ts

        funds_summary = normalize_indian_funds(in_funds, updated_at=sync_ts)
        summary_obj = {
            "in_holdings_count": in_count,
            "in_positions_count": pos_count,
            "us_holdings_count": us_count,
            "funds": funds_summary,
            "synced_at": sync_ts,
        }
        conn.status = "connected"
        conn.last_synced_at = sync_ts
        conn.last_sync_status = "success"
        conn.last_error = None
        conn.last_sync_summary_json = json.dumps(summary_obj)
        conn.updated_at = sync_ts

        db.session.add(
            BrokerSyncLog(
                user_id=user_id,
                connection_id=conn.id,
                provider=PROVIDER_ID,
                status="success",
                in_holdings_count=in_count,
                in_positions_count=pos_count,
                us_holdings_count=us_count,
                started_at=started_at,
                completed_at=sync_ts,
            )
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        safe_msg = scrub_indstocks_secrets(
            str(exc), token, creds.get("client_id"), creds.get("mpin"), creds.get("totp_secret")
        )
        conn_reload = get_or_create_broker_connection(user_id)
        conn_reload.last_sync_status = "failed"
        conn_reload.last_error = safe_msg
        conn_reload.updated_at = _now_utc_iso()
        db.session.add(
            BrokerSyncLog(
                user_id=user_id,
                connection_id=conn_reload.id,
                provider=PROVIDER_ID,
                status="failed",
                error_message=safe_msg,
                started_at=started_at,
                completed_at=_now_utc_iso(),
            )
        )
        db.session.commit()
        raise

    # Best-effort refresh of current month Net Worth snapshot after portfolio commit;
    # failure here must not invalidate the already-committed broker sync or corrupt session state.
    snapshot_updated = True
    try:
        accounts = NetWorthAccount.query.filter_by(user_id=user_id).all()
        upsert_current_snapshot(user_id, accounts, user_currency=user_currency)
    except Exception:
        db.session.rollback()
        snapshot_updated = False
        logger.warning(
            "INDmoney portfolio sync succeeded, but current Net Worth snapshot refresh failed."
        )

    return {
        "in_holdings_count": in_count,
        "in_positions_count": pos_count,
        "us_holdings_count": us_count,
        "funds": funds_summary,
        "synced_at": sync_ts,
        "snapshot_updated": snapshot_updated,
    }
