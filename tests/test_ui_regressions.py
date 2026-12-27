import os
import re
import sys
import tempfile
import unittest

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from app import create_app  # noqa: E402
from models import db  # noqa: E402


class UIRegressionTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "unit-test-ui-regression-secret-123456",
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

    def _read_static(self, filename: str) -> str:
        path = os.path.join(PROJECT_DIR, "static", filename)
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()

    def _get_csrf(self, path="/login"):
        resp = self.client.get(path)
        match = re.search(
            r'name="csrf_token"\s+value="([^"]+)"', resp.get_data(as_text=True)
        )
        if match:
            return match.group(1)
        with self.client.session_transaction() as sess:
            return sess.get("_csrf_token", "")

    def _register_and_login(self, username="uiregress"):
        csrf = self._get_csrf("/signup")
        self.client.post(
            "/signup",
            data={
                "csrf_token": csrf,
                "username": username,
                "email": f"{username}@example.com",
                "password": "StrongPassword!123",
            },
            follow_redirects=True,
        )
        csrf = self._get_csrf("/login")
        self.client.post(
            "/login",
            data={"csrf_token": csrf, "username": username, "password": "StrongPassword!123"},
            follow_redirects=True,
        )
        return self._get_csrf("/")

    def test_script_js_prevents_category_suggestion_race_condition(self):
        js = self._read_static("script.js")

        # Must use request sequencing + AbortController for stale async responses
        self.assertIn("requestSeq", js)
        self.assertIn("AbortController", js)
        self.assertIn("activeController.abort()", js)
        self.assertIn("if (seq !== requestSeq) return;", js)
        self.assertIn("clearPendingRequest()", js)

        # Loading indicator must only clear on matching latest request (or cancellation)
        self.assertIn("if (seq === requestSeq)", js)
        self.assertIn('triggerBtn.classList.remove("is-loading")', js)

        # Preserves API endpoint, response field handling, and selection behavior
        self.assertIn("/api/suggest-category?description=", js)
        self.assertIn("data.category", js)
        self.assertIn('catSelect.value = match ? match.value : "Auto";', js)

    def test_css_report_styling_scoped_and_does_not_override_app_body(self):
        css = self._read_static("style.css")

        # Dark and light theme tokens remain intact
        self.assertIn('[data-theme="dark"]', css)
        self.assertIn('[data-theme="light"]', css)
        self.assertIn("background-color: var(--bg);", css)

        # Global bare body must NEVER have white report background/text/padding
        bare_body_blocks = re.findall(r"(?m)^body\s*\{([^}]*)\}", css)
        self.assertTrue(bare_body_blocks)
        for blk in bare_body_blocks:
            self.assertNotIn("background: #fff", blk)
            self.assertNotIn("color: #0f172a", blk)
            self.assertNotIn("padding: 28px", blk)
        self.assertNotIn(".report-html", css)

        # Report-specific white background, dark text, and padding are strictly scoped
        report_match = re.search(r"body\.report-body\s*\{([^}]*)\}", css)
        self.assertIsNotNone(report_match)
        report_block = report_match.group(1)
        self.assertIn("background: #ffffff;", report_block)
        self.assertIn("color: #0f172a;", report_block)
        self.assertIn("padding: 28px;", report_block)
        self.assertIn("overflow-x: hidden;", report_block)

        # @media print scopes body.report-body cleanly without leaking to bare body
        print_match = re.search(r"@media print\s*\{(.*)\}\s*/\*\s*=+\s*Financial Calendar", css, re.S)
        self.assertIsNotNone(print_match)
        print_block = print_match.group(1)
        self.assertIn(".no-print", print_block)
        self.assertIn("body.report-body", print_block)
        self.assertIn("padding: 0;", print_block)
        self.assertNotRegex(print_block, r"(?m)^\s*body\s*\{")

    def test_css_responsive_transaction_forms_prevent_overflow(self):
        css = self._read_static("style.css")

        # Desktop 12-column transaction form + laptop/tablet/mobile breakdowns
        self.assertIn(".txn-form-grid", css)
        self.assertIn("grid-template-columns: repeat(12, minmax(0, 1fr));", css)
        self.assertIn("@media (max-width: 1220px)", css)
        self.assertIn("@media (max-width: 1120px)", css)
        self.assertIn("@media (max-width: 680px)", css)
        self.assertIn("min-width: 0;", css)
        self.assertIn("max-width: 100%;", css)
        self.assertIn("overflow-wrap: anywhere;", css)
        self.assertIn(".btn[data-smart-trigger].is-loading", css)

    def test_transactions_suggest_api_and_report_render_cleanly(self):
        self._register_and_login("ui_flow_user")

        suggest_resp = self.client.get(
            "/api/suggest-category?description=Uber%20ride&type=Expense"
        )
        self.assertEqual(suggest_resp.status_code, 200)
        payload = suggest_resp.get_json()
        self.assertIn("category", payload)
        self.assertIn("reason", payload)

        txn_html = self.client.get("/transactions").get_data(as_text=True)
        self.assertIn('data-smart-form', txn_html)
        self.assertIn('data-smart-trigger', txn_html)
        self.assertIn('id="addTransactionBtn"', txn_html)

        report_html = self.client.get("/report/monthly").get_data(as_text=True)
        self.assertIn('<body class="report-body">', report_html)

        dash_html = self.client.get("/").get_data(as_text=True)
        self.assertNotIn('<body class="report-body">', dash_html)


if __name__ == "__main__":
    unittest.main()
