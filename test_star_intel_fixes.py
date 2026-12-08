#!/usr/bin/env python3
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from email.message import Message
from http.server import ThreadingHTTPServer
from unittest import mock

import app
import auto_market
import star_intel_growth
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


class TestCallLLMHardening(unittest.TestCase):
    def test_trim_prompt_text_enforces_cap_and_strips_images(self):
        noisy = "Header\n![logo](https://cdn.example.com/huge.png)\n\n\n\n" + ("word " * 2500)
        trimmed = star_intel_growth._trim_prompt_text(noisy, max_chars=500)
        self.assertLessEqual(len(trimmed), 500)
        self.assertNotIn("![logo]", trimmed)
        self.assertIn("[truncated for LLM token budget]", trimmed)

    def test_parse_retry_after_and_backoff_schedule(self):
        hdrs = Message()
        hdrs["Retry-After"] = "14"
        self.assertEqual(star_intel_growth._parse_retry_after(hdrs, "", 0), 14.0)
        self.assertEqual(star_intel_growth._parse_retry_after(None, "Please try again in 7.5s.", 0), 8.5)
        self.assertEqual(star_intel_growth._parse_retry_after(None, "", 0), 10.0)
        self.assertEqual(star_intel_growth._parse_retry_after(None, "", 1), 20.0)

    def test_groq_429_retries_with_retry_after_and_logs(self):
        hdrs = Message()
        hdrs["Retry-After"] = "12"
        err_429 = urllib.error.HTTPError(
            "https://api.groq.com/openai/v1/chat/completions",
            429,
            "Too Many Requests",
            hdrs,
            io.BytesIO(b'{"error": {"message": "Rate limit reached for model"}}'),
        )
        ok_resp = mock.MagicMock()
        ok_resp.__enter__.return_value.read.return_value = json.dumps(
            {"choices": [{"message": {"content": '{"startup_name": "Aikido"}'}}]}
        ).encode("utf-8")

        with (
            mock.patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test", "GEMINI_API_KEY": "", "OPENROUTER_API_KEY": ""}, clear=False),
            mock.patch.object(star_intel_growth, "fetch_active_groq_models", return_value=["llama-3.3-70b-versatile"]),
            mock.patch.object(star_intel_growth.urllib.request, "urlopen", side_effect=[err_429, ok_resp]),
            mock.patch.object(star_intel_growth.time, "sleep") as mock_sleep,
        ):
            out = star_intel_growth.call_llm("sys", "user")

        self.assertEqual(out, {"startup_name": "Aikido"})
        mock_sleep.assert_called_once_with(12.0)

    def test_gemini_fallback_when_groq_exhausted(self):
        err_500 = urllib.error.HTTPError(
            "https://api.groq.com/openai/v1/chat/completions",
            500,
            "Internal Server Error",
            Message(),
            io.BytesIO(b'{"error": {"message": "upstream failure"}}'),
        )
        gemini_resp = mock.MagicMock()
        gemini_resp.__enter__.return_value.read.return_value = json.dumps(
            {"candidates": [{"content": {"parts": [{"text": '{"startup_name": "SigNoz"}'}]}}]}
        ).encode("utf-8")

        with (
            mock.patch.dict(
                os.environ,
                {
                    "GROQ_API_KEY": "gsk_test",
                    "GEMINI_API_KEY": "gem_test",
                    "GEMINI_MODEL": "gemini-2.5-flash",
                    "OPENROUTER_API_KEY": "",
                },
                clear=False,
            ),
            mock.patch.object(star_intel_growth, "fetch_active_groq_models", return_value=["llama-3.3-70b-versatile"]),
            mock.patch.object(star_intel_growth.urllib.request, "urlopen", side_effect=[err_500, err_500, gemini_resp]),
            mock.patch.object(star_intel_growth.time, "sleep") as mock_sleep,
        ):
            out = star_intel_growth.call_llm("sys", "user")

        self.assertEqual(out, {"startup_name": "SigNoz"})
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [10.0, 20.0])


class TestAutoMarketFixes(unittest.TestCase):
    def test_clean_one_sentence_preserves_abbreviations(self):
        s1 = "No granular hardware-fit guidance; users must guess model size vs. GPU RAM. Second sentence dropped."
        self.assertEqual(
            auto_market.clean_one_sentence(s1),
            "No granular hardware-fit guidance; users must guess model size vs. GPU RAM",
        )
        s2 = "Built for Acme Inc. and Dr. Jane, e.g. SOC2 audits, i.e. zero manual work. Extra text."
        self.assertEqual(
            auto_market.clean_one_sentence(s2),
            "Built for Acme Inc. and Dr. Jane, e.g. SOC2 audits, i.e. zero manual work",
        )

    def test_load_targets_file_csv_and_plain(self):
        funded_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "funded_targets.csv")
        rows = auto_market.load_targets_file(funded_path)
        self.assertEqual(
            [r["domain"] for r in rows],
            ["aikido.dev", "endorlabs.com", "infisical.com", "signoz.io", "betterstack.com"],
        )

        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as tf:
            tf.write("# curated list\nhttps://www.aikido.dev,willem@aikido.dev,Willem\nendorlabs.com\n")
            tmp_path = tf.name
        try:
            parsed = auto_market.load_targets_file(tmp_path)
            self.assertEqual(len(parsed), 2)
            self.assertEqual(parsed[0]["domain"], "aikido.dev")
            self.assertEqual(parsed[0]["email"], "willem@aikido.dev")
            self.assertEqual(parsed[0]["first_name"], "Willem")
            self.assertEqual(parsed[1]["domain"], "endorlabs.com")
            self.assertEqual(parsed[1]["email"], "")
        finally:
            os.unlink(tmp_path)

    def test_build_outreach_email_under_90_words_no_links_no_pricing(self):
        data = {
            "startup_name": "Aikido Security",
            "competitor_matrix": [
                {
                    "competitor_name": "Snyk",
                    "exploitable_product_gap": (
                        "Snyk bundles noisy alerts vs. developer-first triage, e.g. requiring manual deduplication across repos."
                    ),
                }
            ],
        }
        subj, body = auto_market.build_outreach_email("aikido.dev", data, first_name="Willem", source="targets_file")
        self.assertIn("Aikido Security vs Snyk", subj)
        self.assertTrue(body.startswith("Hi Willem,"))
        self.assertLess(len(body.split()), 90)
        self.assertNotIn("http://", body)
        self.assertNotIn("https://", body)
        self.assertNotIn("onrender.com", body)
        self.assertNotIn("$400", body)
        self.assertNotIn("$", body)
        self.assertIn("free 1-page sample battlecard", body.lower())
        self.assertIn("vs. developer-first triage", body)


class TestJinaFallbackAndDirectHtmlExtraction(unittest.TestCase):
    def test_fetch_web_signal_falls_back_to_www_direct_html_on_jina_429(self):
        err_429 = urllib.error.HTTPError(
            "https://r.jina.ai/https://infisical.com",
            429,
            "Too Many Requests",
            Message(),
            io.BytesIO(b"rate limited"),
        )
        fail_bare = mock.MagicMock(status_code=403, text="Forbidden")
        ok_www = mock.MagicMock(
            status_code=200,
            text=(
                "<html><head><title>Infisical | Secrets Management</title>"
                "<meta name='description' content='Open source secrets platform for engineering teams.'>"
                "<style>body{color:red}</style><script>console.log('noise')</script></head>"
                "<body><h1>Manage secrets securely across every environment</h1>"
                "<p>Deploy on-prem or cloud with zero vendor lock-in and native Kubernetes sync.</p></body></html>"
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_db = os.path.join(tmpdir, "cache.db")
            with (
                mock.patch.dict(os.environ, {"SCRAPE_CACHE_DB_PATH": cache_db}, clear=False),
                mock.patch.object(star_intel_growth.urllib.request, "urlopen", side_effect=err_429),
                mock.patch.object(star_intel_growth._requests, "get", side_effect=[fail_bare, ok_www]) as mock_get,
            ):
                star_intel_growth.init_db()
                text = star_intel_growth.fetch_web_signal("infisical.com")

        self.assertIn("Infisical | Secrets Management", text)
        self.assertIn("Manage secrets securely across every environment", text)
        self.assertNotIn("console.log", text)
        self.assertNotIn("body{color:red}", text)
        called_urls = [c.args[0] for c in mock_get.call_args_list]
        self.assertEqual(called_urls, ["https://infisical.com", "https://www.infisical.com"])

    def test_fetch_web_signal_falls_back_on_jina_timeout(self):
        ok_bare = mock.MagicMock(
            status_code=200,
            text=(
                "<html><head><title>SigNoz | Open Source Observability</title></head>"
                "<body><main><h1>OpenTelemetry-native logs, metrics, and traces in one tool</h1>"
                "<p>Built for engineering teams switching off high Datadog bills.</p></main></body></html>"
            ),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_db = os.path.join(tmpdir, "cache.db")
            with (
                mock.patch.dict(os.environ, {"SCRAPE_CACHE_DB_PATH": cache_db}, clear=False),
                mock.patch.object(star_intel_growth.urllib.request, "urlopen", side_effect=TimeoutError("timed out")),
                mock.patch.object(star_intel_growth._requests, "get", return_value=ok_bare) as mock_get,
            ):
                star_intel_growth.init_db()
                text = star_intel_growth.fetch_web_signal("signoz.io")

        self.assertIn("SigNoz | Open Source Observability", text)
        self.assertIn("OpenTelemetry-native logs, metrics, and traces", text)
        self.assertTrue(app._has_usable_homepage_content(text))
        self.assertEqual(mock_get.call_args.args[0], "https://signoz.io")

    def test_probe_direct_http_homepage_fails_cleanly_when_all_fetches_fail(self):
        fail_resp = mock.MagicMock(status_code=503, text="Service Unavailable")
        with mock.patch.object(star_intel_growth._requests, "get", return_value=fail_resp) as mock_get:
            txt, ok = app._probe_direct_http_homepage("broken-example.invalid")
        self.assertFalse(ok)
        self.assertEqual(txt, "")
        self.assertEqual(
            [c.args[0] for c in mock_get.call_args_list],
            ["https://broken-example.invalid", "https://www.broken-example.invalid"],
        )


if __name__ == "__main__":
    unittest.main()
