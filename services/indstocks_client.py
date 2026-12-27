import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import re
import socket
import struct
import time
import urllib.error
import urllib.parse
import urllib.request

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


IST_TZ = timezone(timedelta(hours=5, minutes=30))

INDIA_BASE_URL_DEFAULT = "https://api.indstocks.com"
GLOBAL_BASE_URL_DEFAULT = "https://api.indmoney.com/global"
TOKEN_GENERATE_URL_DEFAULT = "https://api.indmoney.com/generate/token"

ALLOWED_READONLY_ENDPOINTS = (
    "GET /portfolio/holdings",
    "GET /portfolio/positions",
    "GET /funds",
    "GET /global/v1/portfolio",
)

_SECRET_PATTERN_RE = re.compile(
    r"(Authorization\s*[:=]\s*[^\s,;]+|x-api-key\s*[:=]\s*[^\s,;]+|Bearer\s+[A-Za-z0-9\-._~+/]+=*)",
    re.IGNORECASE,
)


class INDstocksError(Exception):
    """Base error for INDmoney / INDstocks API operations."""


class INDstocksAuthError(INDstocksError):
    """Raised on HTTP 401/403 or expired/invalid/revoked access token."""


class INDstocksRateLimitError(INDstocksError):
    """Raised when the upstream API returns HTTP 429."""


class INDstocksTimeoutError(INDstocksError):
    """Raised when the upstream API times out."""


class INDstocksUnavailableError(INDstocksError):
    """Raised on network failures, HTTP 5xx, or unexpected API payloads."""


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def compute_next_0700_ist_expiry(now_utc: datetime | None = None) -> str:
    """Return the documented daily 07:00 IST token expiration as UTC ISO-8601."""
    ref = now_utc or _now_utc()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    now_ist = ref.astimezone(IST_TZ)
    candidate_ist = now_ist.replace(hour=7, minute=0, second=0, microsecond=0)
    if now_ist >= candidate_ist:
        candidate_ist += timedelta(days=1)
    return candidate_ist.astimezone(timezone.utc).isoformat(timespec="seconds")


def is_token_expired(expires_at_iso: str | None, now_utc: datetime | None = None) -> bool:
    """Return True when a stored token timestamp is missing, invalid, or past expiry."""
    if not expires_at_iso:
        return True
    try:
        dt = datetime.fromisoformat(str(expires_at_iso))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    ref = now_utc or _now_utc()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return ref >= dt


def mask_identifier(value: str | None) -> str | None:
    clean = (value or "").strip()
    if not clean:
        return None
    if len(clean) <= 4:
        return "\u2022" * len(clean)
    return ("\u2022" * min(len(clean) - 4, 8)) + clean[-4:]


def scrub_indstocks_secrets(text: str | None, *secrets: str | None) -> str:
    """Redact credentials, headers, and explicit secret values from error text."""
    clean = str(text or "")
    clean = _SECRET_PATTERN_RE.sub("[REDACTED]", clean)
    for sec in secrets:
        s = (sec or "").strip()
        if len(s) >= 4:
            clean = clean.replace(s, "[REDACTED]")
    return clean[:290]


def _derive_keys(secret_key: str, nonce: bytes) -> tuple[bytes, bytes]:
    master = hashlib.sha256(
        b"indstocks-cred-v1:" + (secret_key or "fallback-dev-key").encode("utf-8")
    ).digest()
    enc_key = hmac.new(master, b"enc:" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(master, b"mac:" + nonce, hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    blocks = []
    counter = 0
    produced = 0
    while produced < length:
        block = hashlib.sha256(enc_key + nonce + struct.pack(">I", counter)).digest()
        blocks.append(block)
        produced += len(block)
        counter += 1
    return b"".join(blocks)[:length]


_FERNET_V2_HKDF_SALT = b"finpulse-indstocks-cred-v2-salt"
_FERNET_V2_HKDF_INFO = b"indstocks-cred-v2"


def _derive_fernet_key(secret_key: str) -> bytes:
    """Derive a deterministic 32-byte Fernet key from SECRET_KEY using HKDF-SHA256."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_FERNET_V2_HKDF_SALT,
        info=_FERNET_V2_HKDF_INFO,
    )
    key_bytes = hkdf.derive((secret_key or "").encode("utf-8"))
    return base64.urlsafe_b64encode(key_bytes)


def encrypt_secret(plaintext: str | None, secret_key: str) -> str | None:
    """Encrypt sensitive broker credentials using Fernet authenticated encryption (v2)."""
    raw = (plaintext or "").strip()
    if not raw:
        return None
    fernet = Fernet(_derive_fernet_key(secret_key))
    token = fernet.encrypt(raw.encode("utf-8")).decode("ascii")
    return f"v2:{token}"


def decrypt_secret(payload: str | None, secret_key: str) -> str | None:
    """Decrypt v2 Fernet payloads and preserve backward-compatible v1 HMAC+stream decryption."""
    if not payload:
        return None
    raw_payload = str(payload)
    if raw_payload.startswith("v2:"):
        token_part = raw_payload[3:]
        if not token_part:
            return None
        try:
            fernet = Fernet(_derive_fernet_key(secret_key))
            pt_bytes = fernet.decrypt(token_part.encode("ascii"))
            return pt_bytes.decode("utf-8")
        except (InvalidToken, ValueError, TypeError, UnicodeEncodeError, UnicodeDecodeError):
            return None

    parts = raw_payload.split(":")
    if len(parts) != 4 or parts[0] != "v1":
        return None
    try:
        nonce = bytes.fromhex(parts[1])
        ct_bytes = bytes.fromhex(parts[2])
        tag = bytes.fromhex(parts[3])
    except ValueError:
        return None

    enc_key, mac_key = _derive_keys(secret_key, nonce)
    expected_tag = hmac.new(mac_key, b"v1:" + nonce + ct_bytes, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        return None
    stream = _keystream(enc_key, nonce, len(ct_bytes))
    pt_bytes = bytes(a ^ b for a, b in zip(ct_bytes, stream))
    try:
        return pt_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None


def generate_totp(secret: str, for_time: int | None = None, step_seconds: int = 30, digits: int = 6) -> str:
    """Generate RFC 6238 TOTP code using standard library without third-party dependencies."""
    cleaned = re.sub(r"[\s\-]+", "", (secret or "").strip()).upper()
    if not cleaned:
        raise INDstocksAuthError("INDSTOCKS_TOTP_SECRET is empty.")
    pad_len = (-len(cleaned)) % 8
    cleaned += "=" * pad_len
    try:
        key = base64.b32decode(cleaned, casefold=True)
    except Exception as exc:
        raise INDstocksAuthError("Invalid Base32 INDSTOCKS_TOTP_SECRET format.") from exc

    ts = int(time.time()) if for_time is None else int(for_time)
    counter = ts // step_seconds
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10 ** digits)).zfill(digits)


class INDstocksClient:
    """Strict read-only HTTP client for documented INDstocks & INDmoney Global portfolio APIs."""

    def __init__(
        self,
        token: str | None = None,
        india_base_url: str = INDIA_BASE_URL_DEFAULT,
        global_base_url: str = GLOBAL_BASE_URL_DEFAULT,
        token_url: str = TOKEN_GENERATE_URL_DEFAULT,
        timeout_seconds: int = 10,
        max_retries: int = 2,
        retry_delay_seconds: float = 0.25,
        opener=None,
    ):
        self.token = (token or "").strip()
        self.india_base_url = (india_base_url or INDIA_BASE_URL_DEFAULT).rstrip("/")
        self.global_base_url = (global_base_url or GLOBAL_BASE_URL_DEFAULT).rstrip("/")
        self.token_url = (token_url or TOKEN_GENERATE_URL_DEFAULT).strip()
        self.timeout_seconds = max(int(timeout_seconds or 10), 1)
        self.max_retries = max(int(max_retries), 0)
        self.retry_delay_seconds = max(float(retry_delay_seconds), 0.0)
        self._opener = opener or urllib.request.urlopen

    def _request_json(
        self,
        method: str,
        url: str,
        headers: dict | None = None,
        body_dict: dict | None = None,
        allow_retry: bool = True,
        sensitive_values: tuple[str, ...] = (),
    ) -> dict:
        req_headers = {"Accept": "application/json", "User-Agent": "FinPulse-ReadOnly/1.0"}
        if headers:
            req_headers.update(headers)
        data_bytes = None
        if body_dict is not None:
            data_bytes = json.dumps(body_dict).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")

        attempts = (self.max_retries + 1) if allow_retry else 1
        last_exc: Exception | None = None

        for attempt in range(attempts):
            req = urllib.request.Request(
                url, data=data_bytes, headers=req_headers, method=method.upper()
            )
            try:
                with self._opener(req, timeout=self.timeout_seconds) as resp:
                    status = getattr(resp, "status", 200)
                    raw = resp.read().decode("utf-8", errors="replace")
                if status in (401, 403):
                    raise INDstocksAuthError(
                        "INDstocks access token is missing, invalid, or expired (re-authenticate before syncing)."
                    )
                if status == 429:
                    raise INDstocksRateLimitError(
                        "INDstocks API rate limit reached (HTTP 429). Please wait and try again."
                    )
                if status >= 500:
                    raise INDstocksUnavailableError(f"INDstocks API returned HTTP {status}.")
                try:
                    payload = json.loads(raw) if raw else {}
                except json.JSONDecodeError as exc:
                    raise INDstocksUnavailableError(
                        "INDstocks API returned malformed JSON."
                    ) from exc
                if not isinstance(payload, dict):
                    raise INDstocksUnavailableError(
                        "INDstocks API returned unexpected non-object response."
                    )
                if str(payload.get("status", "")).lower() in ("error", "failed"):
                    err_code = str(payload.get("error") or payload.get("code") or "")
                    msg = scrub_indstocks_secrets(
                        payload.get("message") or err_code or "API reported an error.",
                        self.token,
                        *sensitive_values,
                    )
                    if "auth" in err_code.lower() or "token" in err_code.lower():
                        raise INDstocksAuthError(msg)
                    raise INDstocksUnavailableError(msg)
                return payload
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                safe_msg = scrub_indstocks_secrets(err_body, self.token, *sensitive_values)
                if exc.code in (401, 403) or "api_authentication_failed" in err_body:
                    raise INDstocksAuthError(
                        "INDstocks authentication failed (token invalid, revoked, or expired at 07:00 IST)."
                    ) from exc
                if exc.code == 429:
                    raise INDstocksRateLimitError(
                        "INDstocks API rate limit reached (HTTP 429). Please wait before syncing again."
                    ) from exc
                if 400 <= exc.code < 500:
                    raise INDstocksUnavailableError(
                        f"INDstocks API rejected request (HTTP {exc.code}): {safe_msg}"
                    ) from exc
                last_exc = INDstocksUnavailableError(
                    f"INDstocks upstream error (HTTP {exc.code})."
                )
            except (TimeoutError, socket.timeout) as exc:
                last_exc = INDstocksTimeoutError(
                    f"INDstocks API request timed out after {self.timeout_seconds}s."
                )
                last_exc.__cause__ = exc
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                    last_exc = INDstocksTimeoutError(
                        f"INDstocks API request timed out after {self.timeout_seconds}s."
                    )
                else:
                    last_exc = INDstocksUnavailableError(
                        scrub_indstocks_secrets(
                            f"Network error contacting INDstocks: {exc.reason}",
                            self.token,
                            *sensitive_values,
                        )
                    )
                last_exc.__cause__ = exc

            if attempt < attempts - 1 and self.retry_delay_seconds > 0:
                time.sleep(self.retry_delay_seconds * (2 ** attempt))

        if last_exc is not None:
            raise last_exc
        raise INDstocksUnavailableError("INDstocks request failed.")

    def _auth_headers(self) -> dict:
        if not self.token:
            raise INDstocksAuthError(
                "INDstocks access token is required. Configure INDSTOCKS_TOKEN or connect in Wealth settings."
            )
        return {"Authorization": self.token}

    def fetch_indian_holdings(self) -> list[dict]:
        """GET /portfolio/holdings (Indian equity Demat + T1 holdings)."""
        url = f"{self.india_base_url}/portfolio/holdings"
        payload = self._request_json("GET", url, headers=self._auth_headers(), allow_retry=True)
        data = payload.get("data")
        if data is None:
            raise INDstocksUnavailableError(
                "INDstocks holdings response missing 'data' payload."
            )
        if not isinstance(data, list):
            raise INDstocksUnavailableError(
                "INDstocks holdings response 'data' is not a list."
            )
        return data

    def fetch_indian_positions(
        self, segment: str | None = None, product: str | None = None
    ) -> list[dict]:
        """GET /portfolio/positions (Indian open equity, F&O, or commodity positions)."""
        params = {}
        if segment:
            params["segment"] = segment
            if product:
                params["product"] = product
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        url = f"{self.india_base_url}/portfolio/positions{query}"
        payload = self._request_json("GET", url, headers=self._auth_headers(), allow_retry=True)
        data = payload.get("data")
        if data is None:
            raise INDstocksUnavailableError(
                "INDstocks positions response missing 'data' payload."
            )
        if not isinstance(data, list):
            raise INDstocksUnavailableError(
                "INDstocks positions response 'data' is not a list."
            )
        return data

    def fetch_indian_funds(self) -> dict:
        """GET /funds (Indian broker trading balance, margin, P&L, and charges)."""
        url = f"{self.india_base_url}/funds"
        payload = self._request_json("GET", url, headers=self._auth_headers(), allow_retry=True)
        data = payload.get("data")
        if data is None:
            raise INDstocksUnavailableError(
                "INDstocks funds response missing 'data' payload."
            )
        if not isinstance(data, dict) or not data:
            raise INDstocksUnavailableError(
                "INDstocks funds response 'data' must be a non-empty JSON object."
            )
        return data

    def fetch_global_portfolio(
        self, is_active: bool | None = None, limit: int = 100, max_pages: int = 25
    ) -> list[dict]:
        """GET /global/v1/portfolio (paginated US/Global equity holdings in USD)."""
        all_rows: list[dict] = []
        offset = 0
        seen_offsets: set[int] = set()

        for _page in range(max_pages):
            if offset in seen_offsets:
                break
            seen_offsets.add(offset)

            params: dict[str, object] = {"limit": limit, "offset": offset}
            if is_active is not None:
                params["is_active"] = "true" if is_active else "false"
            url = f"{self.global_base_url}/v1/portfolio?{urllib.parse.urlencode(params)}"
            payload = self._request_json(
                "GET", url, headers=self._auth_headers(), allow_retry=True
            )
            data = payload.get("data")
            if data is None:
                raise INDstocksUnavailableError(
                    "INDmoney Global portfolio response missing 'data' payload."
                )
            if isinstance(data, list):
                all_rows.extend(data)
                break
            if not isinstance(data, dict):
                raise INDstocksUnavailableError(
                    "INDmoney Global portfolio response 'data' has invalid shape."
                )

            holdings = data.get("holdings")
            if holdings is None:
                raise INDstocksUnavailableError(
                    "INDmoney Global portfolio response missing 'holdings' list."
                )
            if not isinstance(holdings, list):
                raise INDstocksUnavailableError(
                    "INDmoney Global portfolio 'holdings' is not a list."
                )
            all_rows.extend(holdings)

            if not data.get("has_more"):
                break
            next_offset = data.get("next_offset")
            if isinstance(next_offset, int) and next_offset > offset:
                offset = next_offset
            else:
                offset += max(len(holdings), 1)

        return all_rows

    def generate_token_with_totp(
        self, client_id: str, mpin: str, totp_secret: str
    ) -> tuple[str, str]:
        """Generate a fresh daily token via documented POST /generate/token.

        Caller note: Generating a new INDstocks token invalidates any previous token.
        """
        cid = (client_id or "").strip()
        pin = (mpin or "").strip()
        sec = (totp_secret or "").strip()
        if not cid or not pin or not sec:
            raise INDstocksAuthError(
                "INDSTOCKS_CLIENT_ID, INDSTOCKS_MPIN, and INDSTOCKS_TOTP_SECRET are all required for automated token generation."
            )

        otp = generate_totp(sec)
        payload = self._request_json(
            "POST",
            self.token_url,
            headers={"x-api-key": cid},
            body_dict={"mpin": pin, "totp": otp},
            allow_retry=False,
            sensitive_values=(cid, pin, sec, otp),
        )
        token = (
            payload.get("token")
            or (payload.get("data") or {}).get("token")
            or (payload.get("data") or {}).get("access_token")
        )
        if not token or not isinstance(token, str):
            raise INDstocksAuthError(
                "INDstocks token generation response did not include a token."
            )
        expires_at = compute_next_0700_ist_expiry()
        return token.strip(), expires_at
