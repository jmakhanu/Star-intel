#!/usr/bin/env python3
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import app
from star_intel_growth import extract_dollar_tokens, strip_unverified_dollar_claims
from switch_leads import _VERTICAL_CATEGORY_PACKS


class TestDollarClaimRegexWordBoundaries(unittest.TestCase):
    def test_more_month_not_mangled(self):
        out = strip_unverified_dollar_claims("Rivals charge $500 more/month than expected.")
        self.assertNotIn("pricingore", out)
        self.assertIn("transparent pricing more/month", out)

    def test_monthly_and_members_not_mangled(self):
        out_monthly = strip_unverified_dollar_claims("Costs $500 monthly with hidden add-ons.")
        self.assertNotIn("pricingonthly", out_monthly)
        self.assertIn("transparent pricing monthly", out_monthly)

        out_members = strip_unverified_dollar_claims("Fees jump $250 members each quarter.")
        self.assertNotIn("pricingembers", out_members)
        self.assertIn("transparent pricing members", out_members)

        out_slash_monthly = strip_unverified_dollar_claims("Starts at $99/monthly billed upfront.")
        self.assertNotIn("pricingly", out_slash_monthly)

    def test_valid_suffixes_and_periods_still_stripped(self):
        self.assertEqual(strip_unverified_dollar_claims("$15k/yr"), "transparent pricing")
        self.assertEqual(strip_unverified_dollar_claims("$2M"), "transparent pricing")
        self.assertEqual(strip_unverified_dollar_claims("$1.5B"), "transparent pricing")
        self.assertEqual(strip_unverified_dollar_claims("starting at $49/mo"), "with transparent pricing")
        self.assertEqual(strip_unverified_dollar_claims("$19 per seat/month"), "transparent pricing")

    def test_allowed_amounts_preserved(self):
        toks = extract_dollar_tokens("Costs $500 more/month")
        self.assertEqual(len(toks), 1)
        self.assertEqual(toks[0]["norm_amount"], "500")
        self.assertEqual(toks[0]["suffix"], "")
        preserved = strip_unverified_dollar_claims("Costs $500 more/month", allowed_amounts={"500"})
        self.assertEqual(preserved, "Costs $500 more/month")


class TestFieldServiceQueries(unittest.TestCase):
    def test_broad_commission_query_removed(self):
        fs_packs = [
            queries
            for _, label, queries in _VERTICAL_CATEGORY_PACKS
            if "Field Service" in label
        ]
        self.assertEqual(len(fs_packs), 1)
        query_strings = [q for q, _ in fs_packs[0]]
        self.assertNotIn('"commission" software', query_strings)
        self.assertIn('"performance pay" HVAC', query_strings)
        self.assertIn('"technician commission" software', query_strings)
        self.assertIn('"ServiceTitan" pricing', query_strings)
        self.assertIn('"Housecall Pro" pricing', query_strings)


class TestAppEndpointsAndDomainGuard(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_star_intel.db")
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "SQLITE_DB_PATH": self.db_path,
                "ADMIN_PASSWORD": "test-admin-secret-1234",
                "CONTACT_EMAIL": "jmakhanuh@gmail.com",
            },
        )
        self._env_patch.start()
        app.ensure_telemetry_tables(self.db_path)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.StarIntelHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self._env_patch.stop()
        self._tmpdir.cleanup()

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def test_request_pack_endpoint_and_admin_table(self):
        payload = json.dumps(
            {
                "email": "founder@sharewillow.com",
                "domain": "https://sharewillow.com/pricing",
                "package": "$400 DFY Pack (48h)",
                "notes": "Focus on ServiceTitan and Housecall Pro",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self._url("/api/request-pack"),
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read().decode("utf-8"))

        self.assertTrue(body["ok"])
        self.assertEqual(body["package"], "$400 DFY Pack (48h)")
        self.assertEqual(body["domain"], "sharewillow.com")
        self.assertEqual(body["email"], "founder@sharewillow.com")
        self.assertEqual(body["status"], "new")
        self.assertEqual(body["contact_email"], "jmakhanuh@gmail.com")
        self.assertIn("Request received", body["message"])
        self.assertIn("12 hours", body["message"])

        # Verify persisted row in dfy_requests SQLite table
        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            "SELECT id, created_at, package, domain, email, notes, status FROM dfy_requests WHERE id = ?",
            (body["id"],),
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[2], "$400 DFY Pack (48h)")
        self.assertEqual(row[3], "sharewillow.com")
        self.assertEqual(row[4], "founder@sharewillow.com")
        self.assertEqual(row[5], "Focus on ServiceTitan and Housecall Pro")
        self.assertEqual(row[6], "new")

        # Verify /admin renders the DFY Pack Requests table at top
        admin_req = urllib.request.Request(
            self._url("/admin?password=test-admin-secret-1234"),
            method="GET",
        )
        with urllib.request.urlopen(admin_req, timeout=5) as aresp:
            self.assertEqual(aresp.status, 200)
            admin_html = aresp.read().decode("utf-8")
        self.assertIn("DFY Pack Requests", admin_html)
        self.assertIn("founder@sharewillow.com", admin_html)
        self.assertIn("sharewillow.com", admin_html)
        self.assertLess(
            admin_html.index("DFY Pack Requests"),
            admin_html.index("Saved Scans"),
        )

    def test_request_pack_validation_errors(self):
        bad_payload = json.dumps({"email": "not-an-email", "domain": ""}).encode("utf-8")
        req = urllib.request.Request(
            self._url("/api/request-pack"),
            data=bad_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

    def test_unreachable_typo_domain_returns_400_without_llm(self):
        with (
            mock.patch.object(app, "fetch_web_signal", return_value="Context for sharewillow.co: HTTP Error 422"),
            mock.patch.object(app, "fetch_live_pricing_text", return_value=("", False)),
            mock.patch.object(
                app,
                "verify_domain_and_emails",
                return_value={"domain": "sharewillow.co", "dns_live": False, "emails": []},
            ),
            mock.patch.object(app, "call_llm") as mock_llm,
        ):
            req = urllib.request.Request(
                self._url("/api/analyze?url=sharewillow.co&nocache=1"),
                method="GET",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            err_body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertEqual(
                err_body["error"],
                "Could not reach sharewillow.co — please verify the domain spelling and try again",
            )
            mock_llm.assert_not_called()

    def test_ui_template_has_no_dfy_mailto_links(self):
        with urllib.request.urlopen(self._url("/"), timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            page = resp.read().decode("utf-8")
        self.assertIn('id="requestPackModal"', page)
        self.assertIn("/api/request-pack", page)
        self.assertNotIn("{{DFY_MAILTO_HREF}}", page)
        self.assertNotIn("{{RETAINER_MAILTO_HREF}}", page)
        self.assertNotIn('href="mailto:', page)


if __name__ == "__main__":
    unittest.main()
