from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import base64
import hashlib
import hmac
import io
import json
import os
import re
import glob
import socket
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from sqlalchemy.exc import IntegrityError  # noqa: E402
from app import create_app  # noqa: E402
from models import (  # noqa: E402
    BrokerConnection,
    BrokerSyncLog,
    ExternalPosition,
    FinancialInstrument,
    InvestmentAsset,
    InvestmentLot,
    InvestmentTransaction,
    NetWorthAccount,
    NetWorthSnapshot,
    Portfolio,
    User,
    db,
    ensure_schema,
)
from services.indstocks_client import (  # noqa: E402
    INDstocksAuthError,
    INDstocksClient,
    INDstocksTimeoutError,
    INDstocksUnavailableError,
    _derive_fernet_key,
    _derive_keys,
    _keystream,
    compute_next_0700_ist_expiry,
    decrypt_secret,
    encrypt_secret,
    generate_totp,
    mask_identifier,
)
from services.indstocks_sync import (  # noqa: E402
    _app_secret_key,
    _resolve_credentials,
    disconnect_indmoney,
    get_indmoney_status_summary,
    normalize_indian_funds,
    normalize_indian_holding,
    save_indmoney_credentials,
    sync_indmoney_portfolio,
)
from services.net_worth import compute_net_worth_overview  # noqa: E402
from services.wealth import compute_wealth_dashboard  # noqa: E402


class _MockHTTPResponse:
    def __init__(self, payload: dict, status: int = 200):
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class INDmoneyIntegrationTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "unit-test-indmoney-secret-key-123456",
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
                "MAIL_BACKEND": "memory",
            }
        )
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        os.close(self.db_fd)
        for suf in ("", "-wal", "-shm"):
            p = self.db_path + suf
            if os.path.exists(p):
                os.remove(p)

    def _get_csrf(self, client=None, path="/login"):
        c = client or self.client
        resp = c.get(path)
        match = re.search(
            r'name="csrf_token"\s+value="([^"]+)"', resp.get_data(as_text=True)
        )
        if match:
            return match.group(1)
        with c.session_transaction() as sess:
            return sess.get("_csrf_token", "")

    def _register_and_login(self, username="indinvestor", client=None):
        c = client or self.client
        csrf = self._get_csrf(c, "/signup")
        c.post(
            "/signup",
            data={
                "csrf_token": csrf,
                "username": username,
                "email": f"{username}@example.com",
                "password": "StrongPassword!123",
            },
            follow_redirects=True,
        )
        csrf = self._get_csrf(c, "/login")
        c.post(
            "/login",
            data={"csrf_token": csrf, "username": username, "password": "StrongPassword!123"},
            follow_redirects=True,
        )
        return self._get_csrf(c, "/")

    def test_successful_indian_holdings_positions_and_paginated_global_sync(self):
        csrf = self._register_and_login("ind_full")

        # Save manual token via UI POST (encrypted at rest, never plaintext)
        secret_tok = "indstocks-secret-token-xyz987"
        conn_resp = self.client.post(
            "/wealth/integrations/indmoney/connect",
            data={"csrf_token": csrf, "access_token": secret_tok},
            follow_redirects=True,
        )
        self.assertEqual(conn_resp.status_code, 200)
        self.assertNotIn(secret_tok, conn_resp.get_data(as_text=True))

        with self.app.app_context():
            user = User.query.filter_by(username="ind_full").first()
            user_id = user.id
            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            self.assertEqual(bc.status, "connected")
            self.assertNotEqual(bc.encrypted_token, secret_tok)
            self.assertTrue(bc.encrypted_token.startswith("v2:"))
            self.assertEqual(
                decrypt_secret(bc.encrypted_token, self.app.config["SECRET_KEY"]),
                secret_tok,
            )

        observed_requests = []

        def fake_urlopen(req, timeout=10):
            observed_requests.append((req.get_method(), req.full_url, req.get_header("Authorization")))
            if "/portfolio/holdings" in req.full_url:
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": [
                            {
                                "security_id": "18520",
                                "symbol": "CUPID",
                                "isin": "INE509F01011",
                                "total_qty": 10,
                                "avg_price": 200.0,
                                "t1_qty": 2,
                                "dp_qty": 8,
                            },
                            {
                                "security_id": "2885",
                                "symbol": "RELIANCE",
                                "isin": "INE002A01018",
                                "total_qty": 5,
                                "avg_price": 2400.0,
                                "ltp": 2600.0,
                            },
                        ],
                    }
                )
            if "/portfolio/positions" in req.full_url:
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": [
                            {
                                "security_id": "2885",
                                "symbol": "RELIANCE",
                                "exchange": "NSE",
                                "segment": "EQUITY",
                                "product": "INTRADAY",
                                "net_qty": 25,
                                "avg_price": 2550.0,
                                "buy_qty": 25,
                                "buy_avg_price": 2550.0,
                                "sell_qty": 0,
                                "sell_avg_price": 0.0,
                                "realized_pnl": 150.0,
                                "unrealized_pnl": 400.0,
                            }
                        ],
                    }
                )
            if req.full_url.rstrip("/").endswith("/funds"):
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": {
                            "sod_balance": 25000.5,
                            "pledge_received": 0.0,
                            "pledge_remained": 0.0,
                            "detailed_avl_balance": {
                                "option_sell": 12000.0,
                                "future": 12000.0,
                                "option_buy": 12500.25,
                                "comm_option_buy": 12500.25,
                                "eq_mis": 12500.25,
                                "eq_cnc": 12500.25,
                                "eq_mtf": 12500.25,
                            },
                            "withdrawal_balance": 10000.0,
                            "funds_added": 5000.0,
                            "funds_withdrawn": 0.0,
                            "realized_pnl": 350.0,
                            "unrealized_pnl": -120.5,
                            "brokerage": 40.0,
                            "eq_charges": 12.25,
                            "fno_charges": 0.0,
                        },
                    }
                )
            if "/global/v1/portfolio" in req.full_url:
                if "offset=0" in req.full_url:
                    return _MockHTTPResponse(
                        {
                            "status": "success",
                            "data": {
                                "holdings": [
                                    {
                                        "security_id": "116532",
                                        "symbol": "VTI",
                                        "quantity": 2.0,
                                        "avg_price": 250.0,
                                        "invested_amount": 500.0,
                                        "is_active": True,
                                        "current_price": 300.0,
                                    }
                                ],
                                "limit": 100,
                                "offset": 0,
                                "next_offset": 1,
                                "has_more": True,
                            },
                        }
                    )
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": {
                            "holdings": [
                                {
                                    "security_id": "99001",
                                    "symbol": "AAPL",
                                    "quantity": 1.0,
                                    "avg_price": 180.0,
                                    "invested_amount": 180.0,
                                    "is_active": True,
                                }
                            ],
                            "limit": 100,
                            "offset": 1,
                            "has_more": False,
                        },
                    }
                )
            raise AssertionError(f"Unexpected URL requested: {req.full_url}")

        with patch("services.indstocks_client.urllib.request.urlopen", side_effect=fake_urlopen):
            sync_resp = self.client.post(
                "/wealth/integrations/indmoney/sync",
                data={"csrf_token": csrf},
                follow_redirects=True,
            )
            self.assertEqual(sync_resp.status_code, 200)
            # Duplicate sync must remain idempotent with zero duplicate records
            sync_resp2 = self.client.post(
                "/wealth/integrations/indmoney/sync",
                data={"csrf_token": csrf},
                follow_redirects=True,
            )
            self.assertEqual(sync_resp2.status_code, 200)

        # Verify read-only GET requests with Authorization header
        self.assertTrue(all(method == "GET" for method, _u, _h in observed_requests))
        self.assertTrue(all(auth == secret_tok for _m, _u, auth in observed_requests))
        self.assertFalse(hasattr(INDstocksClient, "place_order"))
        self.assertFalse(hasattr(INDstocksClient, "modify_order"))
        self.assertFalse(hasattr(INDstocksClient, "cancel_order"))

        with self.app.app_context():
            # Never fabricate BUY/SELL InvestmentTransaction history from current holdings
            self.assertEqual(InvestmentTransaction.query.filter_by(user_id=user_id).count(), 0)
            self.assertEqual(InvestmentAsset.query.filter_by(user_id=user_id).count(), 4)
            self.assertEqual(ExternalPosition.query.filter_by(user_id=user_id).count(), 1)
            self.assertEqual(BrokerSyncLog.query.filter_by(user_id=user_id, status="success").count(), 2)
            self.assertEqual(
                FinancialInstrument.query.filter_by(isin="INE509F01011").count(), 1
            )

            dash = compute_wealth_dashboard(user_id, user_currency="INR")
            # RELIANCE value = 5 * 2600 = 13000 INR; VTI value = 2 * 300 = $600 * 84 = 50400 INR; total = 63400 INR
            # CUPID & AAPL have no reliable market LTP -> unpriced (cost basis tracked without faking market value)
            self.assertEqual(dash["total_portfolio_value"], Decimal("63400.00"))
            self.assertEqual(dash["unpriced_count"], 2)
            self.assertTrue(dash["fx_converted"])

            nw = compute_net_worth_overview([], [], user_id=user_id, user_currency="INR")
            self.assertEqual(nw["tracked_investments"], 63400.0)
            self.assertEqual(nw["total_assets"], 63400.0)

            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            summary = json.loads(bc.last_sync_summary_json or "{}")
            funds = summary.get("funds") or {}
            self.assertEqual(funds.get("currency"), "INR")
            self.assertEqual(funds.get("available_balance"), "12500.25")
            self.assertIsNone(funds.get("utilised_balance"))
            self.assertEqual(funds.get("withdrawal_balance"), "10000.00")
            self.assertEqual(funds.get("sod_balance"), "25000.50")
            self.assertEqual(funds.get("charges_total"), "52.25")
            self.assertTrue(bool(funds.get("updated_at")))

        wealth_html = self.client.get("/wealth").get_data(as_text=True)
        self.assertIn("CUPID", wealth_html)
        self.assertIn("RELIANCE", wealth_html)
        self.assertIn("VTI", wealth_html)
        self.assertIn("AAPL", wealth_html)
        self.assertIn("INDmoney", wealth_html)
        self.assertIn("Broker Funds", wealth_html)
        self.assertIn("Available Balance", wealth_html)
        self.assertIn("Utilised Balance", wealth_html)
        self.assertIn("Withdrawal Balance", wealth_html)
        self.assertIn("Unavailable", wealth_html)
        self.assertIn("Open Positions (INDmoney / INDstocks)", wealth_html)
        self.assertNotIn(secret_tok, wealth_html)

        nw_html = self.client.get("/net-worth").get_data(as_text=True)
        self.assertIn("INDmoney India (INR)", nw_html)
        self.assertIn("INDmoney Global (USD)", nw_html)

    def test_expired_token_timeout_and_failed_sync_preserve_existing_and_manual_data(self):
        csrf = self._register_and_login("resilient_user")

        # 1. Create manual portfolio asset + manual BUY transaction + historical snapshot
        self.client.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf,
                "symbol": "TCS",
                "name": "Tata Consultancy Services",
                "asset_type": "Stock",
                "exchange": "NSE",
                "currency": "INR",
                "manual_price": "4000",
            },
        )
        with self.app.app_context():
            user = User.query.filter_by(username="resilient_user").first()
            user_id = user.id
            tcs = InvestmentAsset.query.filter_by(user_id=user_id, symbol="TCS").first()
            tcs_id = tcs.id
            db.session.add(
                NetWorthSnapshot(
                    user_id=user_id,
                    month="2025-11",
                    total_assets=100000.0,
                    total_liabilities=0.0,
                    net_worth=100000.0,
                    recorded_at="2025-11-30",
                )
            )
            db.session.commit()

        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(tcs_id),
                "txn_type": "BUY",
                "units": "2",
                "price_per_unit": "3800",
                "txn_date": "2026-01-15",
            },
        )

        # 2. Initial successful INDmoney sync
        save_payload = {
            "csrf_token": csrf,
            "access_token": "tok-day-1",
        }
        self.client.post("/wealth/integrations/indmoney/connect", data=save_payload)

        def ok_open(req, timeout=10):
            if "/portfolio/holdings" in req.full_url:
                return _MockHTTPResponse(
                    {"status": "success", "data": [{"security_id": "101", "symbol": "INFY", "isin": "INE009A01021", "total_qty": 4, "avg_price": 1500.0, "ltp": 1600.0}]}
                )
            if "/portfolio/positions" in req.full_url:
                return _MockHTTPResponse({"status": "success", "data": []})
            if req.full_url.rstrip("/").endswith("/funds"):
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": {
                            "available_balance": 9500.0,
                            "utilised_balance": 1200.0,
                            "withdrawal_balance": 8000.0,
                        },
                    }
                )
            return _MockHTTPResponse({"status": "success", "data": {"holdings": [], "has_more": False}})

        with patch("services.indstocks_client.urllib.request.urlopen", side_effect=ok_open):
            self.client.post("/wealth/integrations/indmoney/sync", data={"csrf_token": csrf})

        # 3. API Timeout must preserve existing synced INFY, manual TCS, and 2025-11 snapshot
        def timeout_open(req, timeout=10):
            raise TimeoutError("timed out")

        with patch("services.indstocks_client.urllib.request.urlopen", side_effect=timeout_open):
            resp_to = self.client.post(
                "/wealth/integrations/indmoney/sync",
                data={"csrf_token": csrf},
                follow_redirects=True,
            )
            self.assertIn("timed out", resp_to.get_data(as_text=True).lower())

        # 4. Expired / HTTP 401 token must mark connection expired and preserve existing holdings
        def auth_fail_open(req, timeout=10):
            raise urllib.error.HTTPError(
                req.full_url,
                401,
                "Unauthorized",
                hdrs={},
                fp=io.BytesIO(b'{"error":"api_authentication_failed"}'),
            )

        with patch("services.indstocks_client.urllib.request.urlopen", side_effect=auth_fail_open):
            resp_401 = self.client.post(
                "/wealth/integrations/indmoney/sync",
                data={"csrf_token": csrf},
                follow_redirects=True,
            )
            self.assertEqual(resp_401.status_code, 200)

        with self.app.app_context():
            infy = InvestmentAsset.query.filter_by(user_id=user_id, symbol="INFY").first()
            self.assertIsNotNone(infy)
            self.assertEqual(infy.external_units, Decimal("4.000000"))

            tcs_after = db.session.get(InvestmentAsset, tcs_id)
            self.assertIsNone(tcs_after.source_provider)

            hist_snap = NetWorthSnapshot.query.filter_by(user_id=user_id, month="2025-11").first()
            self.assertEqual(hist_snap.net_worth, 100000.0)

            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            self.assertEqual(bc.status, "expired")
            self.assertGreaterEqual(BrokerSyncLog.query.filter_by(user_id=user_id, status="failed").count(), 1)
            self.assertGreaterEqual(BrokerSyncLog.query.filter_by(user_id=user_id, status="expired").count(), 1)

        # Disconnect clears stored token cleanly without deleting manual TCS
        self.client.post("/wealth/integrations/indmoney/disconnect", data={"csrf_token": csrf})
        with self.app.app_context():
            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            self.assertEqual(bc.status, "disconnected")
            self.assertIsNone(bc.encrypted_token)
            self.assertIsNotNone(db.session.get(InvestmentAsset, tcs_id))

    def test_totp_token_generation_and_0700_ist_expiry(self):
        # Verify deterministic RFC 6238 TOTP and IST 07:00 expiry calculation
        code = generate_totp("JBSWY3DPEHPK3PXP", for_time=1700000000)
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())

        # Before 07:00 IST (00:30 UTC == 06:00 IST) -> expires 07:00 IST same day (01:30 UTC)
        exp1 = compute_next_0700_ist_expiry(datetime(2026, 5, 10, 0, 30, tzinfo=timezone.utc))
        self.assertEqual(exp1, "2026-05-10T01:30:00+00:00")
        # After 07:00 IST (03:00 UTC == 08:30 IST) -> expires 07:00 IST next day (01:30 UTC next day)
        exp2 = compute_next_0700_ist_expiry(datetime(2026, 5, 10, 3, 0, tzinfo=timezone.utc))
        self.assertEqual(exp2, "2026-05-11T01:30:00+00:00")

        csrf = self._register_and_login("totp_user")
        self.client.post(
            "/wealth/integrations/indmoney/connect",
            data={
                "csrf_token": csrf,
                "client_id": "client-1234",
                "mpin": "4321",
                "totp_secret": "JBSWY3DPEHPK3PXP",
            },
        )

        def token_open(req, timeout=10):
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual(req.get_header("X-api-key"), "client-1234")
            return _MockHTTPResponse({"status": "success", "token": "fresh-totp-token-888"})

        with patch("services.indstocks_client.urllib.request.urlopen", side_effect=token_open):
            resp = self.client.post(
                "/wealth/integrations/indmoney/generate-token",
                data={"csrf_token": csrf},
                follow_redirects=True,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("fresh-totp-token-888", resp.get_data(as_text=True))

    def test_auth_csrf_and_cross_user_isolation_for_indmoney(self):
        # Unauthenticated access blocked (even when submitting a session CSRF token)
        anon_csrf = self._get_csrf(path="/login")
        for path in (
            "/wealth/integrations/indmoney/connect",
            "/wealth/integrations/indmoney/sync",
            "/wealth/integrations/indmoney/generate-token",
            "/wealth/integrations/indmoney/disconnect",
        ):
            r_no_csrf = self.client.post(path, data={})
            self.assertEqual(r_no_csrf.status_code, 403)
            r_with_csrf = self.client.post(path, data={"csrf_token": anon_csrf})
            self.assertEqual(r_with_csrf.status_code, 302)
            self.assertIn("/login", r_with_csrf.headers.get("Location", ""))

        c_a = self.app.test_client()
        c_b = self.app.test_client()
        csrf_a = self._register_and_login("alice_ind", client=c_a)
        csrf_b = self._register_and_login("bob_ind", client=c_b)

        # Missing CSRF rejected even when logged in
        self.assertEqual(
            c_a.post("/wealth/integrations/indmoney/sync", data={"access_token": "x"}).status_code,
            403,
        )

        c_a.post(
            "/wealth/integrations/indmoney/connect",
            data={"csrf_token": csrf_a, "access_token": "alice-token-secret"},
        )

        def alice_open(req, timeout=10):
            if "/portfolio/holdings" in req.full_url:
                return _MockHTTPResponse(
                    {"status": "success", "data": [{"security_id": "555", "symbol": "ALICEONLY", "total_qty": 3, "avg_price": 100.0}]}
                )
            if "/portfolio/positions" in req.full_url:
                return _MockHTTPResponse({"status": "success", "data": []})
            if req.full_url.rstrip("/").endswith("/funds"):
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": {
                            "available_balance": 77777.0,
                            "utilised_balance": 11111.0,
                            "withdrawal_balance": 55555.0,
                        },
                    }
                )
            return _MockHTTPResponse({"status": "success", "data": {"holdings": [], "has_more": False}})

        with patch("services.indstocks_client.urllib.request.urlopen", side_effect=alice_open):
            c_a.post("/wealth/integrations/indmoney/sync", data={"csrf_token": csrf_a})

        bob_wealth = c_b.get("/wealth").get_data(as_text=True)
        self.assertNotIn("ALICEONLY", bob_wealth)
        self.assertNotIn("alice-token-secret", bob_wealth)
        self.assertNotIn("77777", bob_wealth)
        self.assertNotIn("55555", bob_wealth)
        self.assertIn("Disconnected", bob_wealth)

        with self.app.app_context():
            alice = User.query.filter_by(username="alice_ind").first()
            bob = User.query.filter_by(username="bob_ind").first()
            alice_status = get_indmoney_status_summary(alice.id)
            bob_status = get_indmoney_status_summary(bob.id)
            self.assertEqual(alice_status["funds"]["available_balance"], "77777.00")
            self.assertIsNone(bob_status["funds"])

    def test_indstocks_funds_client_parsing_and_error_handling(self):
        def valid_funds_open(req, timeout=10):
            self.assertEqual(req.get_method(), "GET")
            self.assertEqual(req.get_header("Authorization"), "unit-test-token")
            self.assertTrue(req.full_url.endswith("/funds"))
            return _MockHTTPResponse(
                {
                    "status": "success",
                    "data": {
                        "available_balance": 18250.75,
                        "utilised_balance": 4100.25,
                        "withdrawal_balance": 15000.0,
                        "sod_balance": 22351.0,
                        "realized_pnl": 420.5,
                        "brokerage": 20.0,
                    },
                }
            )

        client_ok = INDstocksClient(
            token="unit-test-token",
            retry_delay_seconds=0.0,
            opener=valid_funds_open,
        )
        raw = client_ok.fetch_indian_funds()
        norm = normalize_indian_funds(raw, updated_at="2026-06-01T10:00:00+00:00")
        self.assertEqual(norm["currency"], "INR")
        self.assertEqual(norm["available_balance"], "18250.75")
        self.assertEqual(norm["utilised_balance"], "4100.25")
        self.assertEqual(norm["withdrawal_balance"], "15000.00")
        self.assertEqual(norm["sod_balance"], "22351.00")
        self.assertEqual(norm["charges_total"], "20.00")
        # Missing optional fields stay None rather than defaulting to zero
        self.assertIsNone(norm["pledge_received"])
        self.assertIsNone(norm["eq_charges"])
        self.assertIsNone(norm["fno_charges"])

        # Malformed payloads rejected cleanly
        for bad_payload in (
            {"status": "success", "data": []},
            {"status": "success", "data": {}},
            {"status": "success", "data": None},
            {"status": "error", "message": "bad"},
        ):
            bad_client = INDstocksClient(
                token="unit-test-token",
                retry_delay_seconds=0.0,
                opener=lambda req, timeout=10, p=bad_payload: _MockHTTPResponse(p),
            )
            with self.assertRaises(INDstocksUnavailableError):
                bad_client.fetch_indian_funds()

        # Expired token -> INDstocksAuthError
        def expired_open(req, timeout=10):
            raise urllib.error.HTTPError(
                req.full_url,
                401,
                "Unauthorized",
                hdrs={},
                fp=io.BytesIO(b'{"error":"token_expired"}'),
            )

        expired_client = INDstocksClient(
            token="unit-test-token",
            retry_delay_seconds=0.0,
            opener=expired_open,
        )
        with self.assertRaises(INDstocksAuthError):
            expired_client.fetch_indian_funds()

        # Socket/network timeout -> INDstocksTimeoutError
        def timeout_open(req, timeout=10):
            raise TimeoutError("timed out")

        timeout_client = INDstocksClient(
            token="unit-test-token",
            retry_delay_seconds=0.0,
            opener=timeout_open,
        )
        with self.assertRaises(INDstocksTimeoutError):
            timeout_client.fetch_indian_funds()

    def test_funds_failure_preserves_previous_funds_summary_and_does_not_affect_net_worth(self):
        csrf = self._register_and_login("funds_resilience_user")
        with self.app.app_context():
            user = User.query.filter_by(username="funds_resilience_user").first()
            user_id = user.id
            # Manual bank account + manual stock asset + historical snapshot
            db.session.add(
                NetWorthAccount(
                    user_id=user_id,
                    name="HDFC Savings Bank",
                    bucket="Bank Balance",
                    kind="Asset",
                    balance=50000.0,
                    notes="Manual bank balance",
                )
            )
            db.session.add(
                NetWorthSnapshot(
                    user_id=user_id,
                    month="2025-12",
                    total_assets=50000.0,
                    total_liabilities=0.0,
                    net_worth=50000.0,
                    recorded_at="2025-12-31",
                )
            )
            db.session.commit()
            save_indmoney_credentials(
                user_id=user_id,
                access_token="funds-resilience-token",
                config=self.app.config,
            )

        # 1. First sync succeeds with holdings + funds
        def sync1_open(req, timeout=10):
            if "/portfolio/holdings" in req.full_url:
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": [
                            {
                                "security_id": "301",
                                "symbol": "HDFCBANK",
                                "isin": "INE040A01034",
                                "total_qty": 10,
                                "avg_price": 1500.0,
                                "ltp": 1700.0,
                            }
                        ],
                    }
                )
            if "/portfolio/positions" in req.full_url:
                return _MockHTTPResponse({"status": "success", "data": []})
            if req.full_url.rstrip("/").endswith("/funds"):
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": {
                            "available_balance": 45000.0,
                            "utilised_balance": 5000.0,
                            "withdrawal_balance": 40000.0,
                        },
                    }
                )
            return _MockHTTPResponse({"status": "success", "data": {"holdings": [], "has_more": False}})

        with self.app.app_context():
            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=sync1_open):
                res1 = sync_indmoney_portfolio(user_id=user_id, config=self.app.config)
            self.assertEqual(res1["in_holdings_count"], 1)
            self.assertEqual(res1["funds"]["available_balance"], "45000.00")
            self.assertEqual(res1["funds"]["utilised_balance"], "5000.00")

            # Net Worth includes HDFC Bank (50,000) + HDFCBANK equity (10 * 1700 = 17,000) = 67,000.
            # Broker funds (45,000 available / 5,000 utilised / 40,000 withdrawal) must NOT be added!
            nw_before = compute_net_worth_overview(
                NetWorthAccount.query.filter_by(user_id=user_id).all(),
                [],
                user_id=user_id,
                user_currency="INR",
            )
            self.assertEqual(nw_before["total_assets"], 67000.0)
            self.assertEqual(nw_before["tracked_investments"], 17000.0)

        # 2. Second sync succeeds on holdings/positions (even returning a different holding),
        #    but /funds fails with timeout -> existing holdings & previous funds MUST be preserved.
        def sync2_funds_fail_open(req, timeout=10):
            if "/portfolio/holdings" in req.full_url:
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": [
                            {
                                "security_id": "999",
                                "symbol": "SHOULD_NOT_REPLACE",
                                "total_qty": 1,
                                "avg_price": 100.0,
                                "ltp": 100.0,
                            }
                        ],
                    }
                )
            if "/portfolio/positions" in req.full_url:
                return _MockHTTPResponse({"status": "success", "data": []})
            if "/global/v1/portfolio" in req.full_url:
                return _MockHTTPResponse({"status": "success", "data": {"holdings": [], "has_more": False}})
            if req.full_url.rstrip("/").endswith("/funds"):
                raise TimeoutError("funds endpoint timed out")
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with self.app.app_context():
            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=sync2_funds_fail_open):
                with self.assertRaises(INDstocksTimeoutError):
                    sync_indmoney_portfolio(user_id=user_id, config=self.app.config)

            # Previous HDFCBANK holding remains untouched; SHOULD_NOT_REPLACE was NOT committed
            self.assertIsNotNone(InvestmentAsset.query.filter_by(user_id=user_id, symbol="HDFCBANK").first())
            self.assertIsNone(InvestmentAsset.query.filter_by(user_id=user_id, symbol="SHOULD_NOT_REPLACE").first())

            # Previous successful funds summary preserved cleanly
            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            preserved_summary = json.loads(bc.last_sync_summary_json or "{}")
            self.assertEqual(preserved_summary["funds"]["available_balance"], "45000.00")
            self.assertEqual(preserved_summary["funds"]["utilised_balance"], "5000.00")
            self.assertEqual(preserved_summary["funds"]["withdrawal_balance"], "40000.00")

            # Manual bank account and historical snapshot remain untouched
            bank = NetWorthAccount.query.filter_by(user_id=user_id, name="HDFC Savings Bank").first()
            self.assertEqual(bank.balance, 50000.0)
            hist_snap = NetWorthSnapshot.query.filter_by(user_id=user_id, month="2025-12").first()
            self.assertEqual(hist_snap.net_worth, 50000.0)

    def test_app_secret_key_environment_guards_and_key_compatibility(self):
        # 1. Production requires a properly configured non-placeholder SECRET_KEY
        prod_key = "prod-strong-secret-key-0123456789"
        self.assertEqual(
            _app_secret_key({"ENV_NAME": "production", "SECRET_KEY": prod_key}),
            prod_key,
        )
        # Existing credentials encrypted with production SECRET_KEY remain readable
        legacy_ct = encrypt_secret("tok-already-encrypted", prod_key)
        self.assertEqual(
            decrypt_secret(
                legacy_ct,
                _app_secret_key({"ENV_NAME": "production", "SECRET_KEY": prod_key}),
            ),
            "tok-already-encrypted",
        )

        # Missing, whitespace, or placeholder SECRET_KEY must fail clearly in production
        for bad_prod_cfg in (
            {"ENV_NAME": "production"},
            {"ENV_NAME": "production", "SECRET_KEY": ""},
            {"ENV_NAME": "production", "SECRET_KEY": "   "},
            {"ENV_NAME": "production", "SECRET_KEY": "dev-indstocks-local-key"},
            {
                "ENV_NAME": "production",
                "SECRET_KEY": "replace-with-a-long-random-secret-key",
            },
            {"ENV_NAME": "production", "TESTING": True},
        ):
            with self.assertRaises(RuntimeError):
                _app_secret_key(bad_prod_cfg)

        with patch.dict(os.environ, {"APP_ENV": "production"}, clear=False):
            with self.assertRaises(RuntimeError):
                _app_secret_key({})
            with self.assertRaises(RuntimeError):
                _app_secret_key({"SECRET_KEY": "dev-indstocks-local-key"})
            self.assertEqual(_app_secret_key({"SECRET_KEY": prod_key}), prod_key)

        # 2. Unspecified environment (not explicitly development/test) fails closed if SECRET_KEY missing
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("APP_ENV", "FLASK_ENV", "ENV", "FLASK_DEBUG")
        }
        with patch.dict(os.environ, clean_env, clear=True):
            with self.assertRaises(RuntimeError):
                _app_secret_key({})

        # 3. Explicitly identified development environment allows fallback & configured SECRET_KEY
        dev_fallback = _app_secret_key({"ENV_NAME": "development"})
        self.assertEqual(dev_fallback, "dev-indstocks-local-key")
        self.assertEqual(_app_secret_key({"DEBUG": True}), "dev-indstocks-local-key")
        dev_legacy_ct = encrypt_secret("tok-dev-legacy", "dev-indstocks-local-key")
        self.assertEqual(decrypt_secret(dev_legacy_ct, dev_fallback), "tok-dev-legacy")
        self.assertEqual(
            _app_secret_key({"ENV_NAME": "development", "SECRET_KEY": "dev-custom-key"}),
            "dev-custom-key",
        )
        with patch.dict(os.environ, {"APP_ENV": "development"}, clear=False):
            self.assertEqual(_app_secret_key({}), "dev-indstocks-local-key")

        # 4. Explicitly identified testing environment allows configured key or test fallback
        self.assertEqual(_app_secret_key({"ENV_NAME": "testing"}), "dev-indstocks-local-key")
        self.assertEqual(_app_secret_key({"TESTING": True}), "dev-indstocks-local-key")
        self.assertEqual(
            _app_secret_key({"TESTING": True, "SECRET_KEY": "test-custom-key"}),
            "test-custom-key",
        )
        with self.app.app_context():
            self.assertEqual(
                _app_secret_key(),
                self.app.config["SECRET_KEY"],
            )

    def test_indian_holdings_quantity_avg_price_and_metadata_mapping(self):
        # 1. Direct unit checks covering official INDstocks semantics & edge cases
        # NIFTYBEES with dp_qty=22, dp_avg_price=278.53 (missing total_qty & avg_price)
        nb_missing = normalize_indian_holding(
            {
                "security_id": "10576",
                "symbol": "NIFTYBEES",
                "dp_qty": 22,
                "dp_avg_price": 278.53,
                "t1_qty": 0,
                "t1_avg_price": 0,
            }
        )
        self.assertEqual(nb_missing["qty"], Decimal("22.000000"))
        self.assertEqual(nb_missing["avg_price"], Decimal("278.530000"))
        self.assertEqual(nb_missing["invested"], Decimal("6127.66"))

        # NIFTYBEES with zeroed total_qty/avg_price vs positive dp_qty/dp_avg_price
        nb_zero_header = normalize_indian_holding(
            {
                "security_id": "10576",
                "symbol": "NIFTYBEES",
                "total_qty": 0,
                "avg_price": 0,
                "dp_qty": 22,
                "dp_avg_price": 278.53,
                "t1_qty": 0,
                "t1_avg_price": 0,
            }
        )
        self.assertEqual(nb_zero_header["qty"], Decimal("22.000000"))
        self.assertEqual(nb_zero_header["avg_price"], Decimal("278.530000"))
        self.assertTrue(nb_zero_header["quantity_conflict"])
        self.assertTrue(nb_zero_header["avg_price_conflict"])

        # Both demat and T1 present alongside total_qty: must NOT double-count (10, not 20)
        both_with_total = normalize_indian_holding(
            {
                "symbol": "CUPID",
                "total_qty": 10,
                "avg_price": 200.0,
                "dp_qty": 8,
                "dp_avg_price": 195.0,
                "t1_qty": 2,
                "t1_avg_price": 220.0,
            }
        )
        self.assertEqual(both_with_total["qty"], Decimal("10.000000"))
        self.assertEqual(both_with_total["avg_price"], Decimal("200.000000"))
        self.assertFalse(both_with_total["quantity_conflict"])

        # Both demat and T1 without total_qty/avg_price: sums dp+t1 and computes weighted avg
        both_weighted = normalize_indian_holding(
            {
                "symbol": "TATAELXSI",
                "dp_qty": 8,
                "dp_avg_price": 200.0,
                "t1_qty": 2,
                "t1_avg_price": 250.0,
            }
        )
        self.assertEqual(both_weighted["qty"], Decimal("10.000000"))
        self.assertEqual(both_weighted["avg_price"], Decimal("210.000000"))
        self.assertEqual(both_weighted["invested"], Decimal("2100.00"))

        # Missing average price stays None rather than fabricating zero cost basis
        missing_avg = normalize_indian_holding({"symbol": "NOAVG", "total_qty": 5})
        self.assertEqual(missing_avg["qty"], Decimal("5.000000"))
        self.assertIsNone(missing_avg["avg_price"])
        self.assertIsNone(missing_avg["invested"])

        # Legitimate zero quantity (even if stale legacy 'quantity' is non-zero)
        zero_qty = normalize_indian_holding(
            {"symbol": "ZEROED", "total_qty": 0, "dp_qty": 0, "t1_qty": 0, "quantity": 5, "avg_price": 0}
        )
        self.assertEqual(zero_qty["qty"], Decimal("0.000000"))
        self.assertEqual(zero_qty["avg_price"], Decimal("0.000000"))
        self.assertEqual(zero_qty["invested"], Decimal("0.00"))

        # Conflicting positive quantity fields (never adds total + dp + t1)
        conflict_qty = normalize_indian_holding(
            {"symbol": "CONFLICT", "total_qty": 12, "dp_qty": 8, "t1_qty": 2, "avg_price": 100.0}
        )
        self.assertEqual(conflict_qty["qty"], Decimal("12.000000"))
        self.assertTrue(conflict_qty["quantity_conflict"])

        # Legacy shape without dp_qty/t1_qty & malformed values handled gracefully
        legacy_qty = normalize_indian_holding({"symbol": "LEGACY", "quantity": 7, "avg_price": 150.0})
        self.assertEqual(legacy_qty["qty"], Decimal("7.000000"))
        self.assertEqual(legacy_qty["avg_price"], Decimal("150.000000"))
        malformed = normalize_indian_holding(
            {"symbol": "BAD", "total_qty": "NaN", "dp_qty": -4, "t1_qty": True, "avg_price": "abc"}
        )
        self.assertEqual(malformed["qty"], Decimal("0.000000"))
        self.assertIsNone(malformed["avg_price"])

        # 2. End-to-end sync preserves external_record_id, manual holdings, and raw metadata
        self._register_and_login("holdings_edge_user")
        with self.app.app_context():
            user = User.query.filter_by(username="holdings_edge_user").first()
            user_id = user.id
            manual_port = Portfolio(
                user_id=user_id,
                name="Core Manual",
                base_currency="INR",
                cost_basis_method="FIFO",
            )
            db.session.add(manual_port)
            db.session.flush()
            manual_asset = InvestmentAsset(
                user_id=user_id,
                portfolio_id=manual_port.id,
                symbol="NIFTYBEES",
                name="Manual NIFTYBEES",
                asset_type="ETF",
                exchange="NSE",
                currency="INR",
            )
            db.session.add(manual_asset)
            db.session.commit()
            manual_asset_id = manual_asset.id

            save_indmoney_credentials(
                user_id=user_id,
                access_token="holdings-edge-tok",
                config=self.app.config,
            )

            def edge_open(req, timeout=10):
                if "/portfolio/holdings" in req.full_url:
                    return _MockHTTPResponse(
                        {
                            "status": "success",
                            "data": [
                                {
                                    "security_id": "10576",
                                    "symbol": "NIFTYBEES",
                                    "isin": "INF204KB14I2",
                                    "dp_qty": 22,
                                    "dp_avg_price": 278.53,
                                    "t1_qty": 0,
                                    "t1_avg_price": 0,
                                    "used_qty": 0,
                                },
                                {
                                    "security_id": "20001",
                                    "symbol": "MISSINGAVG",
                                    "total_qty": 5,
                                    "ltp": 300.0,
                                },
                                {
                                    "security_id": "20002",
                                    "symbol": "CONFLICTING",
                                    "total_qty": 12,
                                    "dp_qty": 8,
                                    "t1_qty": 2,
                                    "avg_price": 100.0,
                                },
                            ],
                        }
                    )
                if "/portfolio/positions" in req.full_url:
                    return _MockHTTPResponse({"status": "success", "data": []})
                if req.full_url.rstrip("/").endswith("/funds"):
                    return _MockHTTPResponse({"status": "success", "data": {"sod_balance": 1000.0}})
                return _MockHTTPResponse({"status": "success", "data": {"holdings": [], "has_more": False}})

            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=edge_open):
                sync_indmoney_portfolio(user_id=user_id, config=self.app.config)

            nb = InvestmentAsset.query.filter_by(
                user_id=user_id,
                source_provider="indmoney",
                external_record_id="in_holding:10576",
            ).first()
            self.assertIsNotNone(nb)
            self.assertEqual(nb.external_units, Decimal("22.000000"))
            self.assertEqual(nb.external_avg_price, Decimal("278.530000"))
            self.assertEqual(nb.external_invested_amount, Decimal("6127.6600"))
            nb_meta = json.loads(nb.external_meta_json or "{}")
            self.assertEqual(nb_meta.get("dp_qty"), 22)
            self.assertEqual(nb_meta.get("dp_avg_price"), 278.53)

            m_avg = InvestmentAsset.query.filter_by(
                user_id=user_id,
                source_provider="indmoney",
                external_record_id="in_holding:20001",
            ).first()
            self.assertEqual(m_avg.external_units, Decimal("5.000000"))
            self.assertIsNone(m_avg.external_avg_price)
            self.assertIsNone(m_avg.external_invested_amount)
            self.assertEqual(m_avg.external_market_value, Decimal("1500.0000"))
            self.assertIsNone(m_avg.external_pnl)

            conf = InvestmentAsset.query.filter_by(
                user_id=user_id,
                source_provider="indmoney",
                external_record_id="in_holding:20002",
            ).first()
            self.assertEqual(conf.external_units, Decimal("12.000000"))
            conf_meta = json.loads(conf.external_meta_json or "{}")
            self.assertTrue(conf_meta["_resolution"]["quantity_conflict"])

            # Existing manual NIFTYBEES in manual portfolio remains completely untouched
            manual_after = db.session.get(InvestmentAsset, manual_asset_id)
            self.assertIsNone(manual_after.source_provider)
            self.assertIsNone(manual_after.external_meta_json)

    def test_fernet_v2_encryption_legacy_v1_compat_and_masking(self):
        test_key = "unit-test-fernet-secret-key-abcdef"
        wrong_key = "wrong-fernet-secret-key-999999"

        # 0. HKDF-SHA256 derivation is deterministic, 32 raw bytes URL-safe Base64 encoded,
        #    sensitive to SECRET_KEY changes, and distinct from bare SHA-256
        derived_a = _derive_fernet_key(test_key)
        derived_b = _derive_fernet_key(test_key)
        self.assertEqual(derived_a, derived_b)
        self.assertEqual(len(base64.urlsafe_b64decode(derived_a)), 32)
        self.assertNotEqual(derived_a, _derive_fernet_key(wrong_key))
        self.assertNotEqual(
            derived_a,
            base64.urlsafe_b64encode(
                hashlib.sha256(b"indstocks-cred-v2:" + test_key.encode("utf-8")).digest()
            ),
        )

        # 1 & 2 & 7. New encryption produces v2: (never v1:) and round-trips cleanly
        enc_v2 = encrypt_secret("test-token-payload-123", test_key)
        self.assertIsNotNone(enc_v2)
        self.assertTrue(enc_v2.startswith("v2:"))
        self.assertFalse(enc_v2.startswith("v1:"))
        self.assertEqual(decrypt_secret(enc_v2, test_key), "test-token-payload-123")

        # 3. Incorrect encryption keys fail safely
        self.assertIsNone(decrypt_secret(enc_v2, wrong_key))
        self.assertIsNone(decrypt_secret(enc_v2, ""))

        # 4. Modified ciphertext / HMAC fails authentication
        idx = len(enc_v2) - 4
        tampered_char = "A" if enc_v2[idx] != "A" else "B"
        tampered_v2 = enc_v2[:idx] + tampered_char + enc_v2[idx + 1 :]
        self.assertIsNone(decrypt_secret(tampered_v2, test_key))

        # 5. Malformed v2 / unknown payloads return None
        for malformed in (
            "v2:",
            "v2:not-a-valid-fernet-token",
            "v2:part1:part2",
            "v3:unknown-version",
            "plaintext-not-encrypted",
        ):
            self.assertIsNone(decrypt_secret(malformed, test_key))

        # 6. Legacy v1 ciphertext remains decryptable (and rejects wrong key / tampered tag)
        nonce = b"0123456789abcdef"
        enc_key, mac_key = _derive_keys(test_key, nonce)
        legacy_plain = b"legacy-v1-token-value"
        stream = _keystream(enc_key, nonce, len(legacy_plain))
        ct_bytes = bytes(a ^ b for a, b in zip(legacy_plain, stream))
        tag = hmac.new(mac_key, b"v1:" + nonce + ct_bytes, hashlib.sha256).digest()
        legacy_v1 = f"v1:{nonce.hex()}:{ct_bytes.hex()}:{tag.hex()}"

        self.assertEqual(decrypt_secret(legacy_v1, test_key), "legacy-v1-token-value")
        self.assertIsNone(decrypt_secret(legacy_v1, wrong_key))
        tampered_v1 = legacy_v1[:-1] + ("0" if legacy_v1[-1] != "0" else "1")
        self.assertIsNone(decrypt_secret(tampered_v1, test_key))

        # 8. Empty credentials return None on both encrypt and decrypt
        for empty_val in (None, "", "   "):
            self.assertIsNone(encrypt_secret(empty_val, test_key))
            self.assertIsNone(decrypt_secret(empty_val, test_key))

        # 9. Unicode bullet masking behavior for empty, short, and long identifiers
        self.assertIsNone(mask_identifier(None))
        self.assertIsNone(mask_identifier("   "))
        self.assertEqual(mask_identifier("ab"), "\u2022\u2022")
        self.assertEqual(mask_identifier("1234"), "\u2022" * 4)
        self.assertEqual(mask_identifier("client123456"), ("\u2022" * 8) + "3456")
        self.assertEqual(mask_identifier("very-long-client-id-9876"), ("\u2022" * 8) + "9876")
        self.assertNotIn("â€¢", mask_identifier("client123456"))

    def test_credential_mode_resolution_switching_persistence_and_disconnect(self):
        csrf = self._register_and_login("cred_mode_user")
        stored_tok = "stored-secret-token-alpha"
        stored_cid = "stored-cid-1111"
        env_tok = "env-secret-token-beta"
        env_cid = "env-cid-9999"
        env_mpin = "4321"
        env_totp = "JBSWY3DPEHPK3PXP"

        with self.app.app_context():
            user = User.query.filter_by(username="cred_mode_user").first()
            user_id = user.id

            # Pre-seed an investment asset to confirm disconnect never deletes portfolio data
            port = Portfolio(
                user_id=user_id,
                name="Manual Equity",
                base_currency="INR",
                cost_basis_method="FIFO",
            )
            db.session.add(port)
            db.session.flush()
            manual_asset = InvestmentAsset(
                user_id=user_id,
                portfolio_id=port.id,
                symbol="TCS",
                name="TCS",
                asset_type="Stock",
                exchange="NSE",
                currency="INR",
            )
            db.session.add(manual_asset)
            db.session.commit()
            manual_asset_id = manual_asset.id

            # A. Stored credentials mode: env variables must NOT override stored credentials
            save_indmoney_credentials(
                user_id=user_id,
                access_token=stored_tok,
                client_id=stored_cid,
                config={**self.app.config, "INDSTOCKS_TOKEN": env_tok, "INDSTOCKS_CLIENT_ID": env_cid},
            )
            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            self.assertEqual(bc.credential_mode, "stored")

            resolved_stored = _resolve_credentials(
                bc,
                {**self.app.config, "INDSTOCKS_TOKEN": env_tok, "INDSTOCKS_CLIENT_ID": env_cid},
            )
            self.assertEqual(resolved_stored["mode"], "stored")
            self.assertEqual(resolved_stored["token"], stored_tok)
            self.assertEqual(resolved_stored["token_source"], "stored")
            self.assertEqual(resolved_stored["client_id"], stored_cid)

            seen_tokens = []

            def track_token_open(req, timeout=10):
                seen_tokens.append(req.get_header("Authorization"))
                if "/portfolio/holdings" in req.full_url:
                    return _MockHTTPResponse({"status": "success", "data": []})
                if "/portfolio/positions" in req.full_url:
                    return _MockHTTPResponse({"status": "success", "data": []})
                if req.full_url.rstrip("/").endswith("/funds"):
                    return _MockHTTPResponse({"status": "success", "data": {"sod_balance": 100.0}})
                return _MockHTTPResponse({"status": "success", "data": {"holdings": [], "has_more": False}})

            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=track_token_open):
                sync_indmoney_portfolio(
                    user_id=user_id,
                    config={**self.app.config, "INDSTOCKS_TOKEN": env_tok},
                )
            self.assertTrue(all(t == stored_tok for t in seen_tokens))
            seen_tokens.clear()

            # B. Transition 1: Stored -> Environment mode preserves stored encrypted credentials
            save_indmoney_credentials(
                user_id=user_id,
                use_env_credentials=True,
                config={**self.app.config, "INDSTOCKS_TOKEN": env_tok, "INDSTOCKS_CLIENT_ID": env_cid},
            )
            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            self.assertEqual(bc.credential_mode, "env")
            self.assertIsNotNone(bc.encrypted_token)
            self.assertEqual(
                decrypt_secret(bc.encrypted_token, self.app.config["SECRET_KEY"]),
                stored_tok,
            )

            env_cfg = {
                **self.app.config,
                "INDSTOCKS_TOKEN": env_tok,
                "INDSTOCKS_CLIENT_ID": env_cid,
                "INDSTOCKS_MPIN": env_mpin,
                "INDSTOCKS_TOTP_SECRET": env_totp,
            }
            resolved_env = _resolve_credentials(bc, env_cfg)
            self.assertEqual(resolved_env["mode"], "env")
            self.assertEqual(resolved_env["token"], env_tok)
            self.assertEqual(resolved_env["token_source"], "env")
            self.assertEqual(resolved_env["client_id"], env_cid)

            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=track_token_open):
                sync_indmoney_portfolio(user_id=user_id, config=env_cfg)
            self.assertTrue(all(t == env_tok for t in seen_tokens))
            seen_tokens.clear()

            # Transition 6: status summary in env mode with both token and TOTP never leaks secrets
            status_env = get_indmoney_status_summary(user_id, config=env_cfg)
            self.assertEqual(status_env["credential_mode"], "env")
            self.assertEqual(status_env["token_source"], "env")
            self.assertEqual(status_env["client_id_masked"], mask_identifier(env_cid))
            self.assertTrue(status_env["totp_configured"])
            status_dump = json.dumps({k: v for k, v in status_env.items() if k != "sync_logs"})
            for secret_val in (stored_tok, stored_cid, env_tok, env_cid, env_mpin, env_totp):
                self.assertNotIn(secret_val, status_dump)

        # Persisted credential_mode survives an app restart against the same DB
        restarted_app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": self.app.config["SECRET_KEY"],
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
                "MAIL_BACKEND": "memory",
                "INDSTOCKS_TOKEN": env_tok,
                "INDSTOCKS_CLIENT_ID": env_cid,
            }
        )
        try:
            with restarted_app.app_context():
                bc_restarted = BrokerConnection.query.filter_by(
                    user_id=user_id, provider="indmoney"
                ).first()
                self.assertEqual(bc_restarted.credential_mode, "env")
                st_restarted = get_indmoney_status_summary(user_id, config=restarted_app.config)
                self.assertEqual(st_restarted["credential_mode"], "env")
                self.assertEqual(st_restarted["token_source"], "env")
        finally:
            with restarted_app.app_context():
                db.session.remove()
                db.engine.dispose()

        with self.app.app_context():
            # Environment TOTP-only mode (no INDSTOCKS_TOKEN) mints ephemerally without overwriting stored token
            totp_only_env_cfg = {
                **self.app.config,
                "INDSTOCKS_TOKEN": "",
                "INDSTOCKS_CLIENT_ID": env_cid,
                "INDSTOCKS_MPIN": env_mpin,
                "INDSTOCKS_TOTP_SECRET": env_totp,
            }

            def env_totp_open(req, timeout=10):
                if "/generate/token" in req.full_url:
                    self.assertEqual(req.get_header("X-api-key"), env_cid)
                    return _MockHTTPResponse({"status": "success", "token": "env-ephemeral-totp-tok"})
                self.assertEqual(req.get_header("Authorization"), "env-ephemeral-totp-tok")
                if "/portfolio/holdings" in req.full_url:
                    return _MockHTTPResponse({"status": "success", "data": []})
                if "/portfolio/positions" in req.full_url:
                    return _MockHTTPResponse({"status": "success", "data": []})
                if req.full_url.rstrip("/").endswith("/funds"):
                    return _MockHTTPResponse({"status": "success", "data": {"sod_balance": 100.0}})
                return _MockHTTPResponse({"status": "success", "data": {"holdings": [], "has_more": False}})

            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=env_totp_open):
                sync_indmoney_portfolio(user_id=user_id, config=totp_only_env_cfg)

            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            self.assertEqual(
                decrypt_secret(bc.encrypted_token, self.app.config["SECRET_KEY"]),
                stored_tok,
            )

            # Transition 5: env mode with missing token & incomplete TOTP fails safely without using stored creds
            incomplete_env_cfg = {
                **self.app.config,
                "INDSTOCKS_TOKEN": "",
                "INDSTOCKS_CLIENT_ID": env_cid,
                "INDSTOCKS_MPIN": "",
                "INDSTOCKS_TOTP_SECRET": "",
            }
            with self.assertRaises(INDstocksAuthError) as ctx_err:
                sync_indmoney_portfolio(user_id=user_id, config=incomplete_env_cfg)
            self.assertNotIn(stored_tok, str(ctx_err.exception))
            self.assertNotIn(env_cid, str(ctx_err.exception))

            with self.assertRaises(INDstocksAuthError):
                save_indmoney_credentials(
                    user_id=user_id,
                    use_env_credentials=True,
                    config=incomplete_env_cfg,
                )

            # Transition 2: Environment -> Stored mode restores existing preserved encrypted credentials
            save_indmoney_credentials(
                user_id=user_id,
                use_env_credentials=False,
                config=env_cfg,
            )
            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            self.assertEqual(bc.credential_mode, "stored")
            self.assertEqual(bc.client_id_masked, mask_identifier(stored_cid))
            re_stored = _resolve_credentials(bc, env_cfg)
            self.assertEqual(re_stored["mode"], "stored")
            self.assertEqual(re_stored["token"], stored_tok)
            self.assertEqual(re_stored["token_source"], "stored")

            # Transition 3: Stored -> Disconnect clears all secrets, keeps credential_mode valid & preserves assets
            disconnect_indmoney(user_id)
            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            self.assertEqual(bc.status, "disconnected")
            self.assertEqual(bc.credential_mode, "stored")
            self.assertIsNone(bc.encrypted_token)
            self.assertIsNone(bc.encrypted_client_id)
            self.assertIsNone(bc.encrypted_mpin)
            self.assertIsNone(bc.encrypted_totp_secret)
            self.assertIsNone(bc.token_expires_at)
            self.assertIsNone(bc.client_id_masked)
            self.assertIsNotNone(db.session.get(InvestmentAsset, manual_asset_id))

            # Switching back to stored after disconnect (empty stored creds) fails cleanly even if env vars exist
            with self.assertRaises(INDstocksAuthError):
                save_indmoney_credentials(
                    user_id=user_id,
                    use_env_credentials=False,
                    config=env_cfg,
                )

            # Transition 4: Environment -> Disconnect stops syncing even while env vars remain configured
            save_indmoney_credentials(
                user_id=user_id,
                use_env_credentials=True,
                config=env_cfg,
            )
            self.assertEqual(
                BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first().credential_mode,
                "env",
            )
            disconnect_indmoney(user_id)
            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            self.assertEqual(bc.status, "disconnected")
            self.assertEqual(bc.credential_mode, "env")
            with self.assertRaises(INDstocksAuthError):
                sync_indmoney_portfolio(user_id=user_id, config=env_cfg)

    def test_pre_migration_broker_connection_defaults_safely_to_stored(self):
        # Simulate an existing DB created before BrokerConnection.credential_mode existed
        fd, pre_db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        legacy_app = None
        try:
            conn_raw = sqlite3.connect(pre_db_path)
            conn_raw.execute(
                """
                CREATE TABLE broker_connection (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    provider VARCHAR(40) NOT NULL DEFAULT 'indmoney',
                    status VARCHAR(30) NOT NULL DEFAULT 'disconnected',
                    client_id_masked VARCHAR(40),
                    encrypted_token TEXT,
                    encrypted_client_id TEXT,
                    encrypted_mpin TEXT,
                    encrypted_totp_secret TEXT,
                    token_expires_at VARCHAR(40),
                    last_synced_at VARCHAR(40),
                    last_sync_status VARCHAR(30),
                    last_error VARCHAR(300),
                    last_sync_summary_json TEXT NOT NULL DEFAULT '{}',
                    created_at VARCHAR(40) NOT NULL DEFAULT '2026-01-01T00:00:00+00:00',
                    updated_at VARCHAR(40) NOT NULL DEFAULT '2026-01-01T00:00:00+00:00'
                )
                """
            )
            legacy_secret_key = "pre-migration-secret-key-123456"
            future_exp = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat(timespec="seconds")
            legacy_ct = encrypt_secret("pre-migrated-token", legacy_secret_key)
            conn_raw.execute(
                """
                INSERT INTO broker_connection
                    (id, user_id, provider, status, encrypted_token, token_expires_at, last_sync_summary_json)
                VALUES (1, 1, 'indmoney', 'connected', ?, ?, '{}')
                """,
                (legacy_ct, future_exp),
            )
            conn_raw.commit()
            conn_raw.close()

            legacy_app = create_app(
                {
                    "TESTING": True,
                    "SECRET_KEY": legacy_secret_key,
                    "SQLALCHEMY_DATABASE_URI": f"sqlite:///{pre_db_path}",
                    "MAIL_BACKEND": "memory",
                    "INDSTOCKS_TOKEN": "unrelated-env-token",
                }
            )
            with legacy_app.app_context():
                # Idempotent re-run of ensure_schema() succeeds cleanly
                ensure_schema()
                bc = BrokerConnection.query.filter_by(user_id=1, provider="indmoney").first()
                self.assertIsNotNone(bc)
                self.assertEqual(bc.credential_mode, "stored")
                resolved = _resolve_credentials(bc, legacy_app.config)
                self.assertEqual(resolved["mode"], "stored")
                self.assertEqual(resolved["token"], "pre-migrated-token")
                self.assertEqual(resolved["token_source"], "stored")
        finally:
            if legacy_app is not None:
                with legacy_app.app_context():
                    db.session.remove()
                    db.engine.dispose()
            for suf in ("", "-wal", "-shm"):
                p = pre_db_path + suf
                if os.path.exists(p):
                    os.remove(p)

    def test_snapshot_failure_after_commit_preserves_sync_and_session(self):
        self._register_and_login("snap_resilient_user")
        with self.app.app_context():
            user = User.query.filter_by(username="snap_resilient_user").first()
            user_id = user.id
            db.session.add(
                NetWorthAccount(
                    user_id=user_id,
                    name="Manual Bank",
                    bucket="Bank Balance",
                    kind="Asset",
                    balance=25000.0,
                )
            )
            db.session.add(
                NetWorthSnapshot(
                    user_id=user_id,
                    month="2025-10",
                    total_assets=25000.0,
                    total_liabilities=0.0,
                    net_worth=25000.0,
                    recorded_at="2025-10-31",
                )
            )
            db.session.commit()

            save_indmoney_credentials(
                user_id=user_id,
                access_token="snap-resilience-token",
                config=self.app.config,
            )

            def sync_ok_open(req, timeout=10):
                if "/portfolio/holdings" in req.full_url:
                    return _MockHTTPResponse(
                        {
                            "status": "success",
                            "data": [
                                {
                                    "security_id": "101",
                                    "symbol": "INFY",
                                    "isin": "INE009A01021",
                                    "total_qty": 3,
                                    "avg_price": 1500.0,
                                    "ltp": 1600.0,
                                }
                            ],
                        }
                    )
                if "/portfolio/positions" in req.full_url:
                    return _MockHTTPResponse({"status": "success", "data": []})
                if req.full_url.rstrip("/").endswith("/funds"):
                    return _MockHTTPResponse(
                        {"status": "success", "data": {"available_balance": 1500.0}}
                    )
                return _MockHTTPResponse(
                    {"status": "success", "data": {"holdings": [], "has_more": False}}
                )

            def failing_upsert(*_args, **_kwargs):
                # Trigger a real unique-constraint IntegrityError so db.session.rollback() must recover session state
                db.session.add(
                    NetWorthSnapshot(
                        user_id=user_id,
                        month="2025-10",
                        total_assets=0.0,
                        total_liabilities=0.0,
                        net_worth=0.0,
                    )
                )
                db.session.flush()

            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=sync_ok_open):
                with patch(
                    "services.indstocks_sync.upsert_current_snapshot",
                    side_effect=failing_upsert,
                ):
                    res = sync_indmoney_portfolio(user_id=user_id, config=self.app.config)

            self.assertFalse(res["snapshot_updated"])
            self.assertEqual(res["in_holdings_count"], 1)
            self.assertEqual(res["funds"]["available_balance"], "1500.00")

            # Portfolio commit, connection status, and success BrokerSyncLog remain intact
            bc = BrokerConnection.query.filter_by(user_id=user_id, provider="indmoney").first()
            self.assertEqual(bc.status, "connected")
            self.assertEqual(bc.last_sync_status, "success")
            self.assertIsNone(bc.last_error)
            self.assertEqual(
                BrokerSyncLog.query.filter_by(user_id=user_id, status="success").count(), 1
            )
            self.assertEqual(
                BrokerSyncLog.query.filter_by(user_id=user_id, status="failed").count(), 0
            )
            infy = InvestmentAsset.query.filter_by(user_id=user_id, symbol="INFY").first()
            self.assertIsNotNone(infy)
            self.assertEqual(infy.external_units, Decimal("3.000000"))

            # Session remains completely usable for new queries & commits after rollback
            db.session.add(
                NetWorthAccount(
                    user_id=user_id,
                    name="Post Sync Cash",
                    bucket="Cash",
                    kind="Asset",
                    balance=1000.0,
                )
            )
            db.session.commit()
            self.assertEqual(NetWorthAccount.query.filter_by(user_id=user_id).count(), 2)

            # Historical snapshot remains untouched
            hist_snap = NetWorthSnapshot.query.filter_by(user_id=user_id, month="2025-10").first()
            self.assertEqual(hist_snap.net_worth, 25000.0)

            # Subsequent healthy sync returns snapshot_updated=True
            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=sync_ok_open):
                res_ok = sync_indmoney_portfolio(user_id=user_id, config=self.app.config)
            self.assertTrue(res_ok["snapshot_updated"])

    def test_indian_manual_asset_collision_keeps_manual_and_creates_separate_imported_asset(self):
        self._register_and_login("in_collision_user")
        with self.app.app_context():
            user = User.query.filter_by(username="in_collision_user").first()
            user_id = user.id

            in_port = Portfolio(
                user_id=user_id,
                name="INDmoney India (INR)",
                base_currency="INR",
                cost_basis_method="FIFO",
                source_provider="indmoney",
            )
            db.session.add(in_port)
            db.session.flush()

            manual_asset = InvestmentAsset(
                user_id=user_id,
                portfolio_id=in_port.id,
                symbol="RELIANCE",
                name="Manual Reliance Holding",
                asset_type="Stock",
                exchange="NSE",
                currency="INR",
                manual_price=Decimal("2100.000000"),
                notes="Manual note",
                source_provider=None,
                external_record_id=None,
            )
            db.session.add(manual_asset)
            db.session.flush()
            manual_id = manual_asset.id

            manual_txn = InvestmentTransaction(
                user_id=user_id,
                portfolio_id=in_port.id,
                asset_id=manual_id,
                txn_type="BUY",
                units=Decimal("3.000000"),
                price_per_unit=Decimal("2050.000000"),
                txn_date="2026-01-10",
                notes="Manual purchase",
            )
            db.session.add(manual_txn)
            db.session.commit()

            save_indmoney_credentials(
                user_id=user_id,
                access_token="in-collision-token",
                config=self.app.config,
            )

            def in_open(req, timeout=10):
                if "/portfolio/holdings" in req.full_url:
                    return _MockHTTPResponse(
                        {
                            "status": "success",
                            "data": [
                                {
                                    "security_id": "2885",
                                    "symbol": "RELIANCE",
                                    "isin": "INE002A01018",
                                    "total_qty": 5,
                                    "avg_price": 2400.0,
                                    "ltp": 2600.0,
                                }
                            ],
                        }
                    )
                if "/portfolio/positions" in req.full_url:
                    return _MockHTTPResponse({"status": "success", "data": []})
                if req.full_url.rstrip("/").endswith("/funds"):
                    return _MockHTTPResponse({"status": "success", "data": {"sod_balance": 100.0}})
                return _MockHTTPResponse({"status": "success", "data": {"holdings": [], "has_more": False}})

            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=in_open):
                sync_indmoney_portfolio(user_id=user_id, config=self.app.config)

            # Manual asset must remain untouched
            manual_after = db.session.get(InvestmentAsset, manual_id)
            self.assertIsNone(manual_after.source_provider)
            self.assertIsNone(manual_after.external_record_id)
            self.assertEqual(manual_after.name, "Manual Reliance Holding")
            self.assertEqual(manual_after.manual_price, Decimal("2100.000000"))
            self.assertEqual(manual_after.notes, "Manual note")
            self.assertIsNone(manual_after.external_units)
            self.assertEqual(
                InvestmentTransaction.query.filter_by(user_id=user_id, asset_id=manual_id).count(),
                1,
            )

            # Separate imported asset created with exact external record ID
            imported = InvestmentAsset.query.filter_by(
                user_id=user_id,
                source_provider="indmoney",
                external_record_id="in_holding:2885",
            ).first()
            self.assertIsNotNone(imported)
            self.assertNotEqual(imported.id, manual_id)
            self.assertEqual(imported.symbol, "RELIANCE")
            self.assertEqual(imported.external_units, Decimal("5.000000"))
            self.assertEqual(
                InvestmentAsset.query.filter_by(portfolio_id=in_port.id, symbol="RELIANCE").count(),
                2,
            )

    def test_us_manual_asset_collision_keeps_manual_and_creates_separate_imported_asset(self):
        self._register_and_login("us_collision_user")
        with self.app.app_context():
            user = User.query.filter_by(username="us_collision_user").first()
            user_id = user.id

            us_port = Portfolio(
                user_id=user_id,
                name="INDmoney Global (USD)",
                base_currency="USD",
                cost_basis_method="FIFO",
                source_provider="indmoney",
            )
            db.session.add(us_port)
            db.session.flush()

            manual_asset = InvestmentAsset(
                user_id=user_id,
                portfolio_id=us_port.id,
                symbol="VTI",
                name="Manual Vanguard ETF",
                asset_type="ETF",
                exchange="US",
                currency="USD",
                manual_price=Decimal("240.000000"),
                notes="Manual US note",
                source_provider=None,
                external_record_id=None,
            )
            db.session.add(manual_asset)
            db.session.flush()
            manual_id = manual_asset.id
            db.session.commit()

            save_indmoney_credentials(
                user_id=user_id,
                access_token="us-collision-token",
                config=self.app.config,
            )

            def us_open(req, timeout=10):
                if "/portfolio/holdings" in req.full_url:
                    return _MockHTTPResponse({"status": "success", "data": []})
                if "/portfolio/positions" in req.full_url:
                    return _MockHTTPResponse({"status": "success", "data": []})
                if req.full_url.rstrip("/").endswith("/funds"):
                    return _MockHTTPResponse({"status": "success", "data": {"sod_balance": 100.0}})
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": {
                            "holdings": [
                                {
                                    "security_id": "116532",
                                    "symbol": "VTI",
                                    "quantity": 2.0,
                                    "avg_price": 250.0,
                                    "invested_amount": 500.0,
                                    "is_active": True,
                                    "current_price": 300.0,
                                }
                            ],
                            "has_more": False,
                        },
                    }
                )

            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=us_open):
                sync_indmoney_portfolio(user_id=user_id, config=self.app.config)

            manual_after = db.session.get(InvestmentAsset, manual_id)
            self.assertIsNone(manual_after.source_provider)
            self.assertIsNone(manual_after.external_record_id)
            self.assertEqual(manual_after.name, "Manual Vanguard ETF")
            self.assertEqual(manual_after.manual_price, Decimal("240.000000"))
            self.assertEqual(manual_after.notes, "Manual US note")
            self.assertIsNone(manual_after.external_units)

            imported = InvestmentAsset.query.filter_by(
                user_id=user_id,
                source_provider="indmoney",
                external_record_id="us_holding:116532",
            ).first()
            self.assertIsNotNone(imported)
            self.assertNotEqual(imported.id, manual_id)
            self.assertEqual(imported.symbol, "VTI")
            self.assertEqual(imported.external_units, Decimal("2.000000"))
            self.assertEqual(
                InvestmentAsset.query.filter_by(portfolio_id=us_port.id, symbol="VTI").count(),
                2,
            )

    def test_repeated_sync_and_existing_imported_records_dedup_by_exact_external_id(self):
        self._register_and_login("exact_ext_sync_user")
        with self.app.app_context():
            user = User.query.filter_by(username="exact_ext_sync_user").first()
            user_id = user.id

            in_port = Portfolio(
                user_id=user_id,
                name="INDmoney India (INR)",
                base_currency="INR",
                cost_basis_method="FIFO",
                source_provider="indmoney",
            )
            us_port = Portfolio(
                user_id=user_id,
                name="INDmoney Global (USD)",
                base_currency="USD",
                cost_basis_method="FIFO",
                source_provider="indmoney",
            )
            db.session.add_all([in_port, us_port])
            db.session.flush()

            # Pre-seed existing imported records (Test D)
            existing_in = InvestmentAsset(
                user_id=user_id,
                portfolio_id=in_port.id,
                symbol="RELIANCE",
                name="RELIANCE",
                asset_type="Stock",
                exchange="NSE",
                currency="INR",
                source_provider="indmoney",
                external_record_id="in_holding:2885",
                external_units=Decimal("2.000000"),
                external_avg_price=Decimal("2000.000000"),
            )
            existing_us = InvestmentAsset(
                user_id=user_id,
                portfolio_id=us_port.id,
                symbol="VTI",
                name="VTI",
                asset_type="Stock",
                exchange="US",
                currency="USD",
                source_provider="indmoney",
                external_record_id="us_holding:116532",
                external_units=Decimal("1.000000"),
                external_avg_price=Decimal("220.000000"),
            )
            db.session.add_all([existing_in, existing_us])
            db.session.flush()
            existing_in_id = existing_in.id
            existing_us_id = existing_us.id
            db.session.commit()

            save_indmoney_credentials(
                user_id=user_id,
                access_token="exact-ext-sync-token",
                config=self.app.config,
            )

            def sync_payload_open(req, timeout=10):
                if "/portfolio/holdings" in req.full_url:
                    return _MockHTTPResponse(
                        {
                            "status": "success",
                            "data": [
                                {
                                    "security_id": "2885",
                                    "symbol": "RELIANCE",
                                    "isin": "INE002A01018",
                                    "total_qty": 6,
                                    "avg_price": 2350.0,
                                    "ltp": 2650.0,
                                }
                            ],
                        }
                    )
                if "/portfolio/positions" in req.full_url:
                    return _MockHTTPResponse({"status": "success", "data": []})
                if req.full_url.rstrip("/").endswith("/funds"):
                    return _MockHTTPResponse({"status": "success", "data": {"sod_balance": 200.0}})
                return _MockHTTPResponse(
                    {
                        "status": "success",
                        "data": {
                            "holdings": [
                                {
                                    "security_id": "116532",
                                    "symbol": "VTI",
                                    "quantity": 4.0,
                                    "avg_price": 255.0,
                                    "invested_amount": 1020.0,
                                    "is_active": True,
                                    "current_price": 305.0,
                                }
                            ],
                            "has_more": False,
                        },
                    }
                )

            # Test D + Test C: run sync twice and verify exact records updated with zero duplicates
            with patch("services.indstocks_client.urllib.request.urlopen", side_effect=sync_payload_open):
                sync_indmoney_portfolio(user_id=user_id, config=self.app.config)
                sync_indmoney_portfolio(user_id=user_id, config=self.app.config)

            self.assertEqual(
                InvestmentAsset.query.filter_by(user_id=user_id, source_provider="indmoney").count(),
                2,
            )
            updated_in = db.session.get(InvestmentAsset, existing_in_id)
            updated_us = db.session.get(InvestmentAsset, existing_us_id)
            self.assertEqual(updated_in.external_units, Decimal("6.000000"))
            self.assertEqual(updated_in.external_avg_price, Decimal("2350.000000"))
            self.assertEqual(updated_us.external_units, Decimal("4.000000"))
            self.assertEqual(updated_us.external_avg_price, Decimal("255.000000"))

    def test_legacy_sqlite_investment_asset_unique_constraint_migration(self):
        fd, legacy_db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        legacy_app = None
        created_apps = []
        supports_generated = sqlite3.sqlite_version_info >= (3, 31, 0)
        generated_col_ddl = (
            ",\n                    computed_cost NUMERIC(18, 4) GENERATED ALWAYS AS "
            "(COALESCE(external_units, 0) * COALESCE(external_avg_price, 0)) VIRTUAL"
            if supports_generated
            else ""
        )
        try:
            # 1. Build a temporary legacy SQLite database with rich schema features + old UNIQUE(portfolio_id, symbol)
            raw = sqlite3.connect(legacy_db_path)
            try:
                raw.execute("PRAGMA foreign_keys = ON")
                raw.executescript(
                    f"""
                CREATE TABLE user (
                    id INTEGER NOT NULL PRIMARY KEY,
                    username VARCHAR(80) NOT NULL UNIQUE,
                    password VARCHAR(255) NOT NULL,
                    currency VARCHAR(10) NOT NULL DEFAULT 'INR'
                );
                CREATE TABLE portfolio (
                    id INTEGER NOT NULL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES user(id),
                    name VARCHAR(80) NOT NULL,
                    description VARCHAR(200) NOT NULL DEFAULT '',
                    base_currency VARCHAR(10) NOT NULL DEFAULT 'INR',
                    cost_basis_method VARCHAR(10) NOT NULL DEFAULT 'FIFO',
                    source_provider VARCHAR(40),
                    created_at VARCHAR(40) NOT NULL DEFAULT '2026-01-01T00:00:00+00:00'
                );
                CREATE TABLE financial_instrument (
                    id INTEGER NOT NULL PRIMARY KEY,
                    canonical_key VARCHAR(100) NOT NULL UNIQUE,
                    symbol VARCHAR(40) NOT NULL,
                    name VARCHAR(140) NOT NULL,
                    asset_class VARCHAR(40) NOT NULL DEFAULT 'Stock',
                    exchange VARCHAR(30) NOT NULL DEFAULT 'NSE',
                    isin VARCHAR(30),
                    amfi_code VARCHAR(30),
                    rbi_series VARCHAR(60),
                    currency VARCHAR(10) NOT NULL DEFAULT 'INR',
                    data_source VARCHAR(60) NOT NULL DEFAULT 'Manual',
                    created_at VARCHAR(40) NOT NULL DEFAULT '2026-01-01T00:00:00+00:00'
                );
                CREATE TABLE investment_asset_audit (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    asset_id INTEGER NOT NULL,
                    symbol VARCHAR(40) NOT NULL
                );
                CREATE TABLE investment_asset (
                    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    portfolio_id INTEGER NOT NULL,
                    instrument_id INTEGER,
                    symbol VARCHAR(40) NOT NULL COLLATE NOCASE,
                    name VARCHAR(120) NOT NULL CHECK (length(trim(name)) > 0),
                    asset_type VARCHAR(30) NOT NULL DEFAULT 'Stock',
                    exchange VARCHAR(30) NOT NULL DEFAULT 'NSE',
                    currency VARCHAR(10) NOT NULL DEFAULT 'INR',
                    isin VARCHAR(30),
                    amfi_code VARCHAR(30),
                    manual_price NUMERIC(18, 6),
                    manual_price_updated_at VARCHAR(40),
                    source_provider VARCHAR(40),
                    external_record_id VARCHAR(120),
                    external_security_id VARCHAR(60),
                    external_units NUMERIC(18, 6),
                    external_avg_price NUMERIC(18, 6),
                    external_invested_amount NUMERIC(18, 4),
                    external_market_value NUMERIC(18, 4),
                    external_pnl NUMERIC(18, 4),
                    last_synced_at VARCHAR(40),
                    notes VARCHAR(200) NOT NULL DEFAULT '',
                    created_at VARCHAR(40) NOT NULL DEFAULT '2026-01-01T00:00:00+00:00'{generated_col_ddl},
                    FOREIGN KEY (user_id) REFERENCES user (id) ON DELETE CASCADE,
                    FOREIGN KEY (portfolio_id) REFERENCES portfolio (id) MATCH SIMPLE DEFERRABLE INITIALLY DEFERRED,
                    FOREIGN KEY (instrument_id) REFERENCES financial_instrument (id),
                    CHECK (symbol <> ''),
                    CONSTRAINT uq_portfolio_asset_symbol UNIQUE (portfolio_id, symbol)
                );
                CREATE UNIQUE INDEX ix_inv_asset_manual_port_sym
                    ON investment_asset (portfolio_id, symbol) WHERE source_provider IS NULL;
                CREATE UNIQUE INDEX ix_inv_asset_user_ext
                    ON investment_asset (user_id, source_provider, external_record_id)
                    WHERE source_provider IS NOT NULL AND external_record_id IS NOT NULL;
                CREATE INDEX ix_inv_asset_user_port ON investment_asset (user_id, portfolio_id);
                CREATE INDEX ix_inv_asset_custom_isin ON investment_asset (isin) WHERE isin IS NOT NULL;
                CREATE TRIGGER trg_inv_asset_audit AFTER INSERT ON investment_asset
                BEGIN
                    INSERT INTO investment_asset_audit (asset_id, symbol) VALUES (NEW.id, NEW.symbol);
                END;
                CREATE TABLE investment_transaction (
                    id INTEGER NOT NULL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES user(id),
                    portfolio_id INTEGER NOT NULL REFERENCES portfolio(id),
                    asset_id INTEGER REFERENCES investment_asset(id),
                    instrument_id INTEGER REFERENCES financial_instrument(id),
                    txn_type VARCHAR(30) NOT NULL,
                    units NUMERIC(18, 6) NOT NULL DEFAULT 0,
                    price_per_unit NUMERIC(18, 6) NOT NULL DEFAULT 0,
                    fees NUMERIC(18, 4) NOT NULL DEFAULT 0,
                    taxes NUMERIC(18, 4) NOT NULL DEFAULT 0,
                    txn_date VARCHAR(20) NOT NULL,
                    notes VARCHAR(200) NOT NULL DEFAULT '',
                    created_at VARCHAR(40) NOT NULL DEFAULT '2026-01-01T00:00:00+00:00'
                );
                CREATE TABLE investment_lot (
                    id INTEGER NOT NULL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES user(id),
                    portfolio_id INTEGER NOT NULL REFERENCES portfolio(id),
                    asset_id INTEGER NOT NULL REFERENCES investment_asset(id),
                    instrument_id INTEGER REFERENCES financial_instrument(id),
                    buy_txn_id INTEGER REFERENCES investment_transaction(id),
                    acquired_date VARCHAR(20) NOT NULL,
                    initial_units NUMERIC(18, 6) NOT NULL,
                    remaining_units NUMERIC(18, 6) NOT NULL,
                    unit_cost_basis NUMERIC(18, 6) NOT NULL,
                    currency VARCHAR(10) NOT NULL DEFAULT 'INR',
                    status VARCHAR(20) NOT NULL DEFAULT 'OPEN'
                );
                """
                )
                # 2. Insert manual & imported assets with non-contiguous PKs + advance sqlite_sequence to 40
                raw.execute(
                    "INSERT INTO user (id, username, password, currency) VALUES (1, 'legacy_user', 'hash', 'INR')"
                )
                raw.execute(
                    "INSERT INTO portfolio (id, user_id, name, base_currency, source_provider) VALUES "
                    "(1, 1, 'INDmoney India (INR)', 'INR', 'indmoney')"
                )
                raw.execute(
                    "INSERT INTO financial_instrument (id, canonical_key, symbol, name) VALUES "
                    "(1, 'NSE:RELIANCE', 'RELIANCE', 'Reliance Industries')"
                )
                raw.execute(
                    "INSERT INTO investment_asset "
                    "(id, user_id, portfolio_id, instrument_id, symbol, name, manual_price, source_provider, external_record_id, notes) "
                    "VALUES (10, 1, 1, 1, 'RELIANCE', 'Manual Reliance', 2100.0, NULL, NULL, 'Manual keep')"
                )
                raw.execute(
                    "INSERT INTO investment_asset "
                    "(id, user_id, portfolio_id, instrument_id, symbol, name, source_provider, external_record_id, external_security_id, external_units, external_avg_price) "
                    "VALUES (25, 1, 1, 1, 'TCS', 'TCS', 'indmoney', 'in_holding:11536', '11536', 4.0, 3500.0)"
                )
                raw.execute(
                    "INSERT INTO investment_asset "
                    "(id, user_id, portfolio_id, instrument_id, symbol, name) "
                    "VALUES (40, 1, 1, 1, 'TEMP_DEL', 'Deleted High ID')"
                )
                raw.execute("DELETE FROM investment_asset WHERE id = 40")
                raw.execute(
                    "INSERT INTO investment_transaction (id, user_id, portfolio_id, asset_id, instrument_id, txn_type, units, price_per_unit, txn_date, notes) "
                    "VALUES (100, 1, 1, 10, 1, 'BUY', 3.0, 2050.0, '2026-01-05', 'Legacy buy')"
                )
                raw.execute(
                    "INSERT INTO investment_lot (id, user_id, portfolio_id, asset_id, instrument_id, buy_txn_id, acquired_date, initial_units, remaining_units, unit_cost_basis) "
                    "VALUES (200, 1, 1, 10, 1, 100, '2026-01-05', 3.0, 3.0, 2050.0)"
                )
                pre_trigger_sql = raw.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'trg_inv_asset_audit'"
                ).fetchone()[0]
                pre_seq = raw.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name = 'investment_asset'"
                ).fetchone()[0]
                self.assertEqual(pre_seq, 40)
                raw.commit()
            finally:
                raw.close()

            # 2b. Fail-closed check: backup failure must block migration and preserve schema, constraint & rows
            captured_pre_backup: dict[str, str] = {}

            def _fail_backup_after_capture(src_conn, _db_file, _expected_count):
                captured_pre_backup["sql"] = src_conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'investment_asset'"
                ).fetchone()[0]
                raise RuntimeError("simulated backup write error")

            with patch(
                "models._create_verified_sqlite_backup",
                side_effect=_fail_backup_after_capture,
            ):
                with self.assertRaises(RuntimeError):
                    created_apps.append(
                        create_app(
                            {
                                "TESTING": True,
                                "SECRET_KEY": "legacy-sqlite-migration-test-key-1234",
                                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{legacy_db_path}",
                                "MAIL_BACKEND": "memory",
                            }
                        )
                    )
            self.assertIn("sql", captured_pre_backup)
            check_abort = sqlite3.connect(legacy_db_path)
            try:
                aborted_sql = check_abort.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'investment_asset'"
                ).fetchone()[0]
                self.assertEqual(aborted_sql, captured_pre_backup["sql"])
                self.assertIn("uq_portfolio_asset_symbol", aborted_sql)
                self.assertIsNone(
                    check_abort.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'investment_asset__new'"
                    ).fetchone()
                )
                aborted_rows = check_abort.execute(
                    "SELECT id, symbol, source_provider, external_record_id, notes "
                    "FROM investment_asset ORDER BY id"
                ).fetchall()
                self.assertEqual(
                    aborted_rows,
                    [
                        (10, "RELIANCE", None, None, "Manual keep"),
                        (25, "TCS", "indmoney", "in_holding:11536", ""),
                    ],
                )
                aborted_u = [
                    r[1]
                    for r in check_abort.execute("PRAGMA index_list('investment_asset')").fetchall()
                    if r[3] == "u"
                ]
                self.assertEqual(len(aborted_u), 1)
                aborted_u_cols = {
                    r[2]
                    for r in check_abort.execute(f"PRAGMA index_info('{aborted_u[0]}')").fetchall()
                }
                self.assertEqual(aborted_u_cols, {"portfolio_id", "symbol"})
            finally:
                check_abort.close()

            # 3. Run schema migration cleanly via app initialization
            legacy_app = create_app(
                {
                    "TESTING": True,
                    "SECRET_KEY": "legacy-sqlite-migration-test-key-1234",
                    "SQLALCHEMY_DATABASE_URI": f"sqlite:///{legacy_db_path}",
                    "MAIL_BACKEND": "memory",
                }
            )
            created_apps.append(legacy_app)

            # Verified backup created prior to table rebuild
            backups = glob.glob(f"{legacy_db_path}.pre_inv_asset_mig_*.bak")
            self.assertEqual(len(backups), 1)
            bak_conn = sqlite3.connect(backups[0])
            try:
                self.assertEqual(bak_conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(
                    bak_conn.execute("SELECT COUNT(*) FROM investment_asset").fetchone()[0], 2
                )
            finally:
                bak_conn.close()

            with legacy_app.app_context():
                # 4. Original rows, PK IDs, nullable metadata, and dependent records preserved
                manual_row = db.session.get(InvestmentAsset, 10)
                imported_row = db.session.get(InvestmentAsset, 25)
                self.assertIsNotNone(manual_row)
                self.assertIsNotNone(imported_row)
                self.assertEqual(manual_row.notes, "Manual keep")
                self.assertIsNone(manual_row.source_provider)
                self.assertIsNone(manual_row.external_meta_json)
                self.assertEqual(imported_row.external_record_id, "in_holding:11536")
                self.assertEqual(imported_row.external_units, Decimal("4.000000"))

                txn_row = db.session.get(InvestmentTransaction, 100)
                self.assertEqual(txn_row.asset_id, 10)
                lot_row = db.session.get(InvestmentLot, 200)
                self.assertEqual(lot_row.asset_id, 10)

                # Compare pre- and post-migration SQLite DDL & schema features
                insp = sqlite3.connect(legacy_db_path)
                try:
                    post_create_sql = insp.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'investment_asset'"
                    ).fetchone()[0]
                    post_trigger_sql = insp.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'trg_inv_asset_audit'"
                    ).fetchone()[0]
                    post_seq = insp.execute(
                        "SELECT seq FROM sqlite_sequence WHERE name = 'investment_asset'"
                    ).fetchone()[0]

                    self.assertNotIn("uq_portfolio_asset_symbol", post_create_sql)
                    self.assertIn("AUTOINCREMENT", post_create_sql)
                    self.assertIn("COLLATE NOCASE", post_create_sql)
                    self.assertIn("CHECK (length(trim(name)) > 0)", post_create_sql)
                    self.assertIn("CHECK (symbol <> '')", post_create_sql)
                    self.assertIn(
                        "MATCH SIMPLE DEFERRABLE INITIALLY DEFERRED", post_create_sql
                    )
                    self.assertIn("ON DELETE CASCADE", post_create_sql)
                    if supports_generated:
                        self.assertIn("GENERATED ALWAYS AS", post_create_sql)
                        gen_val = insp.execute(
                            "SELECT computed_cost FROM investment_asset WHERE id = 25"
                        ).fetchone()[0]
                        self.assertAlmostEqual(float(gen_val), 14000.0)
                    self.assertEqual(post_trigger_sql, pre_trigger_sql)
                    self.assertEqual(post_seq, 40)

                    idx_rows = insp.execute("PRAGMA index_list('investment_asset')").fetchall()
                    origin_u_names = [r[1] for r in idx_rows if r[3] == "u"]
                    self.assertEqual(origin_u_names, [])
                    idx_names = {r[1] for r in idx_rows}
                    self.assertIn("ix_inv_asset_manual_port_sym", idx_names)
                    self.assertIn("ix_inv_asset_user_ext", idx_names)
                    self.assertIn("ix_inv_asset_user_port", idx_names)
                    self.assertIn("ix_inv_asset_custom_isin", idx_names)
                    # Zero FK violations
                    self.assertEqual(insp.execute("PRAGMA foreign_key_check").fetchall(), [])
                finally:
                    insp.close()

                # PRAGMA foreign_keys remains ON on SQLAlchemy pooled connection
                fk_state = db.session.execute(db.text("PRAGMA foreign_keys")).scalar()
                self.assertEqual(fk_state, 1)

                # 5. Manual & INDmoney-imported asset with same (portfolio_id, symbol) can coexist,
                #    AUTOINCREMENT resumes > 40, COLLATE NOCASE matches case-insensitively, and trigger fires
                coexist = InvestmentAsset(
                    user_id=1,
                    portfolio_id=1,
                    instrument_id=1,
                    symbol="reliance",
                    name="RELIANCE",
                    source_provider="indmoney",
                    external_record_id="in_holding:2885",
                    external_security_id="2885",
                    external_units=Decimal("7.000000"),
                )
                db.session.add(coexist)
                db.session.commit()
                self.assertEqual(coexist.id, 41)

                coexist2 = InvestmentAsset(
                    user_id=1,
                    portfolio_id=1,
                    instrument_id=1,
                    symbol="INFY",
                    name="Infosys",
                    source_provider="indmoney",
                    external_record_id="in_holding:1594",
                    external_security_id="1594",
                    external_units=Decimal("2.000000"),
                )
                db.session.add(coexist2)
                db.session.commit()
                self.assertEqual(coexist2.id, 42)
                seq_after_inserts = db.session.execute(
                    db.text("SELECT seq FROM sqlite_sequence WHERE name = 'investment_asset'")
                ).scalar()
                self.assertEqual(seq_after_inserts, 42)

                # Case-insensitive COLLATE NOCASE comparison finds both manual ('RELIANCE') & imported ('reliance')
                nocase_ids = sorted(
                    a.id
                    for a in InvestmentAsset.query.filter_by(
                        portfolio_id=1, symbol="rElIaNcE"
                    ).all()
                )
                self.assertEqual(nocase_ids, [10, 41])

                # Audit trigger fired for post-migration inserts
                audit_rows = db.session.execute(
                    db.text(
                        "SELECT asset_id, symbol FROM investment_asset_audit "
                        "WHERE asset_id IN (41, 42) ORDER BY asset_id"
                    )
                ).fetchall()
                self.assertEqual(audit_rows, [(41, "reliance"), (42, "INFY")])

                # 6. Duplicate manual asset (case-insensitive COLLATE NOCASE) remains prohibited
                db.session.add(
                    InvestmentAsset(
                        user_id=1,
                        portfolio_id=1,
                        symbol="rElIaNcE",
                        name="Duplicate Manual",
                        source_provider=None,
                    )
                )
                with self.assertRaises(IntegrityError):
                    db.session.commit()
                db.session.rollback()

                # 6b. Preserved CHECK constraints reject blank name and blank symbol
                db.session.add(
                    InvestmentAsset(
                        user_id=1,
                        portfolio_id=1,
                        symbol="TCS_CHK",
                        name="   ",
                        source_provider="indmoney",
                        external_record_id="in_holding:check_name",
                    )
                )
                with self.assertRaises(IntegrityError):
                    db.session.commit()
                db.session.rollback()

                db.session.add(
                    InvestmentAsset(
                        user_id=1,
                        portfolio_id=1,
                        symbol="",
                        name="Blank Symbol Test",
                        source_provider="indmoney",
                        external_record_id="in_holding:check_symbol",
                    )
                )
                with self.assertRaises(IntegrityError):
                    db.session.commit()
                db.session.rollback()

                # 7. Duplicate imported external record remains prohibited
                db.session.add(
                    InvestmentAsset(
                        user_id=1,
                        portfolio_id=1,
                        symbol="RELIANCE_DUP",
                        name="Duplicate Imported",
                        source_provider="indmoney",
                        external_record_id="in_holding:2885",
                    )
                )
                with self.assertRaises(IntegrityError):
                    db.session.commit()
                db.session.rollback()

                # 7b. Foreign-key relationships remain functional after rebuild
                new_txn = InvestmentTransaction(
                    user_id=1,
                    portfolio_id=1,
                    asset_id=coexist.id,
                    instrument_id=1,
                    txn_type="BUY",
                    units=Decimal("7.000000"),
                    price_per_unit=Decimal("2500.000000"),
                    txn_date="2026-02-01",
                    notes="Post-migration FK buy",
                )
                db.session.add(new_txn)
                db.session.commit()
                self.assertEqual(new_txn.asset_id, 41)

                db.session.add(
                    InvestmentAsset(
                        user_id=1,
                        portfolio_id=99999,
                        symbol="BAD_FK_PORT",
                        name="Bad Portfolio FK",
                        source_provider=None,
                    )
                )
                with self.assertRaises(IntegrityError):
                    db.session.commit()
                db.session.rollback()

                db.session.add(
                    InvestmentTransaction(
                        user_id=1,
                        portfolio_id=1,
                        asset_id=99999,
                        txn_type="BUY",
                        units=Decimal("1.000000"),
                        price_per_unit=Decimal("100.000000"),
                        txn_date="2026-02-02",
                    )
                )
                with self.assertRaises(IntegrityError):
                    db.session.commit()
                db.session.rollback()

                # 7c. Tightened parser only matches plain (portfolio_id, symbol) table UNIQUE constraints
                from models import _is_legacy_portfolio_symbol_unique_item

                self.assertTrue(_is_legacy_portfolio_symbol_unique_item("UNIQUE (portfolio_id, symbol)"))
                self.assertTrue(
                    _is_legacy_portfolio_symbol_unique_item(
                        'CONSTRAINT uq_ps UNIQUE ("symbol", [portfolio_id])'
                    )
                )
                self.assertFalse(
                    _is_legacy_portfolio_symbol_unique_item(
                        "UNIQUE (portfolio_id, symbol COLLATE NOCASE)"
                    )
                )
                self.assertFalse(
                    _is_legacy_portfolio_symbol_unique_item("UNIQUE (portfolio_id, symbol DESC)")
                )
                self.assertFalse(
                    _is_legacy_portfolio_symbol_unique_item("UNIQUE (portfolio_id, lower(symbol))")
                )
                self.assertFalse(
                    _is_legacy_portfolio_symbol_unique_item(
                        "UNIQUE (portfolio_id, symbol) ON CONFLICT IGNORE"
                    )
                )

                # 8. Re-running migration is idempotent, creates no extra backup, and keeps DDL identical
                ensure_schema()
                self.assertEqual(len(glob.glob(f"{legacy_db_path}.pre_inv_asset_mig_*.bak")), 1)
                self.assertEqual(InvestmentAsset.query.count(), 4)
                insp2 = sqlite3.connect(legacy_db_path)
                try:
                    self.assertEqual(
                        insp2.execute(
                            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'investment_asset'"
                        ).fetchone()[0],
                        post_create_sql,
                    )
                    self.assertEqual(insp2.execute("PRAGMA foreign_key_check").fetchall(), [])
                finally:
                    insp2.close()
        finally:
            for test_app in reversed(created_apps):
                with test_app.app_context():
                    db.session.remove()
                    db.engine.dispose()
            for p in [legacy_db_path, f"{legacy_db_path}-wal", f"{legacy_db_path}-shm"] + glob.glob(
                f"{legacy_db_path}.pre_inv_asset_mig_*.bak"
            ):
                if os.path.exists(p):
                    os.remove(p)

    def test_wealth_page_displays_native_currency_for_usd_and_inr_holdings(self):
        csrf = self._register_and_login("multi_ccy_wealth")
        with self.app.app_context():
            user = User.query.filter_by(username="multi_ccy_wealth").first()
            user.currency = "INR"
            in_port = Portfolio(
                user_id=user.id,
                name="INDmoney India (INR)",
                base_currency="INR",
                source_provider="indmoney",
            )
            us_port = Portfolio(
                user_id=user.id,
                name="INDmoney US (USD)",
                base_currency="USD",
                source_provider="indmoney",
            )
            manual_usd_port = Portfolio(
                user_id=user.id,
                name="US Manual",
                base_currency="USD",
                source_provider=None,
            )
            db.session.add_all([in_port, us_port, manual_usd_port])
            db.session.flush()

            in_asset = InvestmentAsset(
                user_id=user.id,
                portfolio_id=in_port.id,
                symbol="RELIANCE",
                name="Reliance Industries",
                asset_type="Stock",
                exchange="NSE",
                currency="INR",
                source_provider="indmoney",
                external_record_id="in_holding:2885",
                external_units=Decimal("2.000000"),
                external_avg_price=Decimal("2500.000000"),
                external_invested_amount=Decimal("5000.0000"),
                external_market_value=Decimal("5400.0000"),
                external_pnl=Decimal("400.0000"),
            )
            us_asset = InvestmentAsset(
                user_id=user.id,
                portfolio_id=us_port.id,
                symbol="AAPL",
                name="Apple Inc",
                asset_type="Stock",
                exchange="US",
                currency="USD",
                source_provider="indmoney",
                external_record_id="us_holding:AAPL",
                external_units=Decimal("2.000000"),
                external_avg_price=Decimal("150.000000"),
                external_invested_amount=Decimal("300.0000"),
                external_market_value=Decimal("360.0000"),
                external_pnl=Decimal("60.0000"),
            )
            manual_us_asset = InvestmentAsset(
                user_id=user.id,
                portfolio_id=manual_usd_port.id,
                symbol="MSFT",
                name="Microsoft Corp",
                asset_type="Stock",
                exchange="NASDAQ",
                currency="USD",
                manual_price=Decimal("410.000000"),
            )
            db.session.add_all([in_asset, us_asset, manual_us_asset])
            db.session.flush()

            db.session.add(
                InvestmentTransaction(
                    user_id=user.id,
                    portfolio_id=manual_usd_port.id,
                    asset_id=manual_us_asset.id,
                    txn_type="BUY",
                    units=Decimal("1.000000"),
                    price_per_unit=Decimal("400.000000"),
                    txn_date="2026-01-10",
                )
            )
            db.session.add(
                InvestmentLot(
                    user_id=user.id,
                    portfolio_id=manual_usd_port.id,
                    asset_id=manual_us_asset.id,
                    acquired_date="2026-01-10",
                    initial_units=Decimal("1.000000"),
                    remaining_units=Decimal("1.000000"),
                    unit_cost_basis=Decimal("400.000000"),
                    currency="USD",
                    status="OPEN",
                )
            )
            db.session.commit()

        resp = self.client.get("/wealth")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Native INR formatting on INR holding
        self.assertIn("₹2,500.00", html)
        self.assertIn("₹5,400.00", html)
        # Native USD formatting on USD holdings & open lot (never INR symbol for USD figures)
        self.assertIn("$150.00", html)
        self.assertIn("$300.00", html)
        self.assertIn("$360.00", html)
        self.assertIn("$60.00", html)
        self.assertIn("$400.00", html)
        self.assertIn("$410.00", html)
        self.assertNotIn("₹150.00", html)
        self.assertNotIn("₹360.00", html)

        # Portfolio KPI totals remain converted to user's selected INR currency:
        # 5,400 INR + (360 + 410) * 84 = 5,400 + 64,680 = ₹70,080.00
        self.assertIn("₹70,080.00", html)

        # Ledger page also formats USD transactions using asset currency
        txn_resp = self.client.get("/wealth/transactions")
        self.assertEqual(txn_resp.status_code, 200)
        txn_html = txn_resp.get_data(as_text=True)
        self.assertIn("$400.00", txn_html)

    def test_manual_asset_duplicate_check_and_default_portfolio_isolation(self):
        csrf = self._register_and_login("manual_dup_iso")
        with self.app.app_context():
            user = User.query.filter_by(username="manual_dup_iso").first()
            ind_port = Portfolio(
                user_id=user.id,
                name="INDmoney India (INR)",
                base_currency="INR",
                source_provider="indmoney",
            )
            db.session.add(ind_port)
            db.session.flush()
            ind_port_id = ind_port.id
            db.session.add(
                InvestmentAsset(
                    user_id=user.id,
                    portfolio_id=ind_port.id,
                    symbol="RELIANCE",
                    name="Reliance Imported",
                    asset_type="Stock",
                    exchange="NSE",
                    currency="INR",
                    source_provider="indmoney",
                    external_record_id="in_holding:2885",
                    external_units=Decimal("10.000000"),
                )
            )
            db.session.commit()

        # 1. With only an INDmoney portfolio present, omitting portfolio_id creates/picks a manual Core Portfolio
        r_tcs = self.client.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf,
                "symbol": "TCS",
                "name": "TCS Manual",
                "asset_type": "Stock",
                "exchange": "NSE",
                "currency": "INR",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_tcs.status_code, 200)
        with self.app.app_context():
            user = User.query.filter_by(username="manual_dup_iso").first()
            manual_port = Portfolio.query.filter_by(
                user_id=user.id, source_provider=None
            ).first()
            self.assertIsNotNone(manual_port)
            self.assertNotEqual(manual_port.id, ind_port_id)
            tcs = InvestmentAsset.query.filter_by(user_id=user.id, symbol="TCS").first()
            self.assertEqual(tcs.portfolio_id, manual_port.id)
            manual_port_id = manual_port.id

        # 2. Existing manual portfolio is reused by FD/Bond default selection even when INDmoney portfolio has lower ID
        self.client.post(
            "/wealth/fixed-deposits/add",
            data={
                "csrf_token": csrf,
                "bank_name": "HDFC Bank",
                "principal": "50000",
                "interest_rate": "7.0",
                "compounding_frequency": "quarterly",
                "payout_type": "cumulative",
                "start_date": "2026-01-01",
                "maturity_date": "2027-01-01",
            },
            follow_redirects=True,
        )
        self.client.post(
            "/wealth/bonds/add",
            data={
                "csrf_token": csrf,
                "symbol": "SGB2032",
                "name": "Sovereign Gold Bond 2032",
                "bond_category": "SGB",
                "issuer": "RBI",
                "face_value": "6000",
                "coupon_rate": "2.5",
                "coupon_frequency": "semi_annual",
                "maturity_date": "2032-01-01",
                "units": "2",
                "purchase_price": "6000",
                "purchase_date": "2026-01-15",
            },
            follow_redirects=True,
        )
        with self.app.app_context():
            user = User.query.filter_by(username="manual_dup_iso").first()
            self.assertEqual(
                Portfolio.query.filter_by(user_id=user.id, source_provider=None).count(),
                1,
            )
            sgb = InvestmentAsset.query.filter_by(user_id=user.id, symbol="SGB2032").first()
            self.assertEqual(sgb.portfolio_id, manual_port_id)
            fd_asset = InvestmentAsset.query.filter_by(
                user_id=user.id, asset_type="Fixed Deposit"
            ).first()
            self.assertEqual(fd_asset.portfolio_id, manual_port_id)

        # 3. Imported INDmoney asset does NOT block manual asset sharing same symbol in same portfolio
        r_coexist = self.client.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf,
                "portfolio_id": str(ind_port_id),
                "symbol": "RELIANCE",
                "name": "Reliance Manual Tracked",
                "asset_type": "Stock",
                "exchange": "NSE",
                "currency": "INR",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_coexist.status_code, 200)
        with self.app.app_context():
            rels = InvestmentAsset.query.filter_by(
                portfolio_id=ind_port_id, symbol="RELIANCE"
            ).all()
            self.assertEqual(len(rels), 2)
            imp_rel = next(a for a in rels if a.source_provider == "indmoney")
            man_rel = next(a for a in rels if a.source_provider is None)
            self.assertEqual(imp_rel.external_record_id, "in_holding:2885")
            self.assertEqual(man_rel.name, "Reliance Manual Tracked")

        # 4. Duplicate manual asset in same portfolio is still rejected
        r_dup_manual = self.client.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf,
                "portfolio_id": str(ind_port_id),
                "symbol": "RELIANCE",
                "name": "Duplicate Manual Reliance",
                "asset_type": "Stock",
                "exchange": "NSE",
                "currency": "INR",
            },
            follow_redirects=True,
        )
        self.assertIn("already exists", r_dup_manual.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(
                InvestmentAsset.query.filter_by(
                    portfolio_id=ind_port_id, symbol="RELIANCE", source_provider=None
                ).count(),
                1,
            )

        # Duplicate manual bond/SGB in same portfolio is rejected, while imported same symbol does not block manual
        r_dup_bond = self.client.post(
            "/wealth/bonds/add",
            data={
                "csrf_token": csrf,
                "symbol": "SGB2032",
                "name": "Duplicate SGB",
                "bond_category": "SGB",
                "issuer": "RBI",
                "face_value": "6000",
                "coupon_rate": "2.5",
                "coupon_frequency": "semi_annual",
                "maturity_date": "2032-01-01",
                "units": "1",
                "purchase_price": "6000",
                "purchase_date": "2026-01-20",
            },
            follow_redirects=True,
        )
        self.assertIn("already exists", r_dup_bond.get_data(as_text=True))

        # Imported asset sharing a bond symbol in target portfolio must not block manual bond creation
        with self.app.app_context():
            user = User.query.filter_by(username="manual_dup_iso").first()
            db.session.add(
                InvestmentAsset(
                    user_id=user.id,
                    portfolio_id=ind_port_id,
                    symbol="GOI2034",
                    name="GOI Imported Shadow",
                    asset_type="Government Bond",
                    exchange="RBI",
                    currency="INR",
                    source_provider="indmoney",
                    external_record_id="in_holding:GOI2034",
                )
            )
            db.session.commit()

        r_bond_coexist = self.client.post(
            "/wealth/bonds/add",
            data={
                "csrf_token": csrf,
                "portfolio_id": str(ind_port_id),
                "symbol": "GOI2034",
                "name": "7.18% GOI 2034 Manual",
                "bond_category": "Government Security",
                "issuer": "Government of India",
                "face_value": "1000",
                "coupon_rate": "7.18",
                "coupon_frequency": "semi_annual",
                "maturity_date": "2034-08-14",
                "units": "10",
                "purchase_price": "1000",
                "purchase_date": "2026-01-25",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_bond_coexist.status_code, 200)
        with self.app.app_context():
            self.assertEqual(
                InvestmentAsset.query.filter_by(
                    portfolio_id=ind_port_id, symbol="GOI2034"
                ).count(),
                2,
            )

    def test_sqlite_backup_atomic_creation_collision_and_cleanup(self):
        import models as models_mod

        fixed_ts = "20261227T120000Z"
        fixed_dt = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "sample.db")
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "CREATE TABLE investment_asset (id INTEGER PRIMARY KEY, symbol TEXT NOT NULL)"
                )
                conn.execute("INSERT INTO investment_asset (id, symbol) VALUES (1, 'INFY')")
                conn.execute("INSERT INTO investment_asset (id, symbol) VALUES (2, 'TCS')")
                conn.commit()

                colliding_path = f"{db_path}.pre_inv_asset_mig_{fixed_ts}.bak"
                sentinel_bytes = b"EXISTING-BACKUP-SENTINEL"
                with open(colliding_path, "wb") as handle:
                    handle.write(sentinel_bytes)

                with patch.object(models_mod, "datetime") as mock_dt:
                    mock_dt.now.return_value = fixed_dt
                    created_bak = models_mod._create_verified_sqlite_backup(conn, db_path, 2)

                expected_suffix_bak = f"{db_path}.pre_inv_asset_mig_{fixed_ts}_1.bak"
                self.assertEqual(created_bak, expected_suffix_bak)
                self.assertTrue(os.path.isfile(created_bak))
                with open(colliding_path, "rb") as handle:
                    self.assertEqual(handle.read(), sentinel_bytes)

                bak_check = sqlite3.connect(created_bak)
                try:
                    self.assertEqual(bak_check.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(
                        bak_check.execute("SELECT COUNT(*) FROM investment_asset").fetchone()[0],
                        2,
                    )
                finally:
                    bak_check.close()

                # Failed verification must clean up only the current failed candidate, leaving prior backups intact
                failed_candidate = f"{db_path}.pre_inv_asset_mig_{fixed_ts}_2.bak"
                with patch.object(models_mod, "datetime") as mock_dt:
                    mock_dt.now.return_value = fixed_dt
                    with self.assertRaises(RuntimeError):
                        models_mod._create_verified_sqlite_backup(conn, db_path, 999)

                self.assertFalse(os.path.exists(failed_candidate))
                self.assertTrue(os.path.exists(colliding_path))
                self.assertTrue(os.path.exists(created_bak))

                # Failure while opening destination backup must also remove reserved file cleanly
                with patch.object(models_mod, "datetime") as mock_dt, patch.object(
                    models_mod.sqlite3, "connect", side_effect=OSError("simulated backup open failure")
                ):
                    mock_dt.now.return_value = fixed_dt
                    with self.assertRaises(OSError):
                        models_mod._create_verified_sqlite_backup(conn, db_path, 2)

                self.assertFalse(os.path.exists(failed_candidate))
                self.assertTrue(os.path.exists(colliding_path))
                self.assertTrue(os.path.exists(created_bak))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
