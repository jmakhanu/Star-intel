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
import switch_leads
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
        self.assertEqual(strip_unverified_dollar_claims("starting at $39/mo"), "with transparent pricing")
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


class TestCheckoutConfiguration(unittest.TestCase):
    def test_paypal_remains_primary_and_whop_is_optional_secondary(self):
        with mock.patch.dict(
            os.environ,
            {
                "PAYPAL_ONETIME_URL": "https://paypal.example/checkout",
                "CHECKOUT_ONETIME_URL": "https://legacy.example/checkout",
                "WHOP_CHECKOUT_URL": "https://whop.example/checkout",
            },
            clear=False,
        ):
            self.assertEqual(app.get_checkout_onetime_url(), "https://paypal.example/checkout")
            self.assertEqual(app.get_checkout_whop_url(), "https://whop.example/checkout")

        with mock.patch.dict(os.environ, {"WHOP_CHECKOUT_URL": "javascript:alert(1)"}, clear=False):
            self.assertEqual(app.get_checkout_whop_url(), "")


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
                "package": "Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time)",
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
        self.assertEqual(body["package"], "Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time)")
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
        self.assertEqual(row[2], "Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time)")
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
        with (
            mock.patch.object(app, "get_checkout_onetime_url", return_value="https://paypal.example/checkout"),
            mock.patch.object(app, "get_checkout_whop_url", return_value="https://whop.example/checkout"),
            urllib.request.urlopen(self._url("/"), timeout=5) as checkout_resp,
        ):
            checkout_page = checkout_resp.read().decode("utf-8")
        self.assertIn('"paypalOnetimeUrl": "https://paypal.example/checkout"', checkout_page)
        self.assertIn('"whopCheckoutUrl": "https://whop.example/checkout"', checkout_page)


class TestCallLLMHardening(unittest.TestCase):
    def setUp(self):
        star_intel_growth.clear_model_cooldowns()

    def tearDown(self):
        star_intel_growth.clear_model_cooldowns()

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

    def test_circuit_breaker_on_429_and_503_skips_cooled_model_immediately(self):
        hdrs = Message()
        hdrs["Retry-After"] = "45"
        err_429 = urllib.error.HTTPError(
            "https://api.groq.com/openai/v1/chat/completions",
            429,
            "Too Many Requests",
            hdrs,
            io.BytesIO(b'{"error": {"message": "Rate limit reached for model"}}'),
        )
        ok_resp_1 = mock.MagicMock()
        ok_resp_1.__enter__.return_value.read.return_value = json.dumps(
            {"choices": [{"message": {"content": '{"startup_name": "Aikido"}'}}]}
        ).encode("utf-8")
        ok_resp_2 = mock.MagicMock()
        ok_resp_2.__enter__.return_value.read.return_value = json.dumps(
            {"choices": [{"message": {"content": '{"startup_name": "Endor Labs"}'}}]}
        ).encode("utf-8")

        attempted_models = []

        def fake_urlopen(req, timeout=60):
            body = json.loads(req.data.decode("utf-8"))
            attempted_models.append(body["model"])
            if body["model"] == "openai/gpt-oss-120b":
                raise err_429
            return ok_resp_1 if len(attempted_models) == 2 else ok_resp_2

        with (
            mock.patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test", "GEMINI_API_KEY": "", "OPENROUTER_API_KEY": ""}, clear=False),
            mock.patch.object(
                star_intel_growth,
                "fetch_active_groq_models",
                return_value=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
            ),
            mock.patch.object(star_intel_growth.urllib.request, "urlopen", side_effect=fake_urlopen),
            mock.patch.object(star_intel_growth.time, "sleep") as mock_sleep,
        ):
            # First call: model 1 hits 429 -> cooled down for 45s (shorter Retry-After) & immediately routes to model 2
            out1 = star_intel_growth.call_llm("sys", "user1")
            # Second call: model 1 is still in cooldown -> skipped immediately without calling urlopen for model 1
            out2 = star_intel_growth.call_llm("sys", "user2")

        self.assertEqual(out1, {"startup_name": "Aikido"})
        self.assertEqual(out2, {"startup_name": "Endor Labs"})
        self.assertEqual(attempted_models, ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "qwen/qwen3.8-27b"])
        mock_sleep.assert_not_called()
        rem = star_intel_growth.get_model_cooldown_remaining("groq", "openai/gpt-oss-120b")
        self.assertGreater(rem, 0.0)
        self.assertLessEqual(rem, 45.0)

    def test_circuit_breaker_503_defaults_to_300s_and_routes_to_gemini_fallback(self):
        err_503 = urllib.error.HTTPError(
            "https://api.groq.com/openai/v1/chat/completions",
            503,
            "Service Unavailable",
            Message(),
            io.BytesIO(b'{"error": {"message": "Model overloaded"}}'),
        )
        gemini_resp = mock.MagicMock()
        gemini_resp.__enter__.return_value.read.return_value = json.dumps(
            {"candidates": [{"content": {"parts": [{"text": '{"startup_name": "Infisical"}'}]}}]}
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
            mock.patch.object(star_intel_growth, "fetch_active_groq_models", return_value=["openai/gpt-oss-120b"]),
            mock.patch.object(star_intel_growth.urllib.request, "urlopen", side_effect=[err_503, gemini_resp]),
            mock.patch.object(star_intel_growth.time, "sleep") as mock_sleep,
        ):
            out = star_intel_growth.call_llm("sys", "user")

        self.assertEqual(out, {"startup_name": "Infisical"})
        mock_sleep.assert_not_called()
        rem = star_intel_growth.get_model_cooldown_remaining("groq", "openai/gpt-oss-120b")
        self.assertGreater(rem, 250.0)
        self.assertLessEqual(rem, 300.0)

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

    def test_load_challenger_targets_csv_and_vertical_competitors(self):
        challenger_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "challenger_targets.csv")
        rows = auto_market.load_targets_file(challenger_path)
        self.assertEqual(len(rows), 15)
        self.assertEqual(rows[0]["domain"], "signoz.io")
        self.assertEqual(rows[0]["competitors"], ["Datadog", "New Relic", "Splunk", "Dynatrace"])
        self.assertEqual(rows[0]["vertical"], "Observability")
        self.assertEqual(rows[-1]["domain"], "documenso.com")

    def test_extract_verified_competitor_finding_gate(self):
        unverified_payload = {
            "startup_name": "SigNoz",
            "competitor_matrix": [
                {
                    "locked": False,
                    "competitor_name": "Datadog",
                    "competitor_domain": "datadoghq.com",
                    "verification_status": "unverified",
                    "pricing_model_and_cost": "[Unverified] Public pricing not observed",
                    "exploitable_product_gap": "Complex billing",
                }
            ],
        }
        self.assertIsNone(auto_market.extract_verified_competitor_finding(unverified_payload, ["Datadog"]))

        observed_payload = {
            "startup_name": "SigNoz",
            "competitor_matrix": [
                {
                    "locked": False,
                    "competitor_name": "Datadog",
                    "competitor_domain": "datadoghq.com",
                    "verification_status": "observed",
                    "pricing_model_and_cost": "Infrastructure Pro starts at $15/host/month",
                    "pricing_source": "https://www.datadoghq.com/pricing/",
                    "exploitable_product_gap": "Per-host $15/mo plus $999/mo hidden add-ons.",
                    "sales_displacement_wedge": "Avoid $15/host surcharges with OpenTelemetry-native pricing.",
                }
            ],
        }
        finding = auto_market.extract_verified_competitor_finding(observed_payload, ["Datadog", "New Relic"])
        self.assertIsNotNone(finding)
        self.assertEqual(finding["competitor_name"], "Datadog")
        self.assertIn("15", finding["allowed_amounts"])
        self.assertNotIn("$999/mo", finding["exploitable_product_gap"])

    def test_watchdog_outreach_email_and_groq_fallback(self):
        finding = {
            "competitor_name": "Datadog",
            "competitor_domain": "datadoghq.com",
            "verification_status": "observed",
            "is_observed_dollars": True,
            "pricing_model_and_cost": "Pro starts at $15/host/month",
            "pricing_source": "https://www.datadoghq.com/pricing/",
            "exploitable_product_gap": "Custom metrics and host surcharges escalate at renewal",
            "sales_displacement_wedge": "Replace unpredictable Datadog invoices with OpenTelemetry ingest",
            "allowed_amounts": {"15"},
        }
        leads = [
            {
                "id": "sl_1",
                "competitor_targeted": "Datadog",
                "source_platform": "Reddit (r/devops)",
                "published_date": "2026-11-20",
                "thread_title": "Migrating off Datadog after renewal spike",
                "pain_snippet": "Our Datadog custom metrics bill tripled this quarter so we are evaluating SigNoz.",
                "source_url": "https://www.reddit.com/r/devops/comments/abc123/",
                "provenance_status": "observed",
            }
        ]
        data = {"startup_name": "SigNoz", "competitor_matrix": [{"competitor_name": "Datadog"}]}

        # Deterministic template check
        subj, body = auto_market.build_watchdog_outreach_email(
            "signoz.io",
            data,
            finding,
            leads,
            listed_competitors=["Datadog", "New Relic", "Splunk"],
            use_llm=False,
        )
        self.assertIn("SigNoz", subj)
        self.assertIn("Datadog", body)
        self.assertIn("$15/host/month", body)
        self.assertIn("https://www.reddit.com/r/devops/comments/abc123/", body)
        self.assertIn("$49", body)
        self.assertIn("Verified Competitor Teardown + 15 Live Switching Leads", body)
        self.assertIn("$49 USD one-time", body)
        self.assertIn("no subscription", body)
        self.assertNotIn("Watchdog", body)
        self.assertIn('Reply "SEND"', body)
        self.assertNotIn("[", body)
        self.assertNotIn("]", body)

        # Hallucinated Groq output must be rejected and fall back cleanly
        bad_groq = mock.MagicMock()
        bad_groq.__enter__.return_value.read.return_value = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "subject": "SigNoz vs Datadog",
                                    "body": "Hi SigNoz, Datadog costs $999/mo. Thread: https://www.reddit.com/r/devops/comments/abc123/ Watchdog $49 Reply SEND",
                                }
                            )
                        }
                    }
                ]
            }
        ).encode("utf-8")
        with (
            mock.patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test"}, clear=False),
            mock.patch.object(auto_market, "fetch_active_groq_models", return_value=["llama-3.3-70b-versatile"]),
            mock.patch.object(auto_market.urllib.request, "urlopen", return_value=bad_groq),
        ):
            subj2, body2 = auto_market.build_watchdog_outreach_email(
                "signoz.io",
                data,
                finding,
                leads,
                listed_competitors=["Datadog", "New Relic", "Splunk"],
                use_llm=True,
            )
        self.assertNotIn("$999", body2)
        self.assertIn("$15/host/month", body2)

    def test_tracker_status_drafted_skipped_sent_dedup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "tracker.db")
            with mock.patch.object(auto_market, "DB_TRACKER", db_path):
                auto_market.init_tracker()
                auto_market.log_outreach_status("signoz.io", "hello@signoz.io", "subj", status="drafted", vertical="Observability")
                # Drafted does not block live sending
                self.assertFalse(auto_market.is_domain_contacted("signoz.io"))
                self.assertFalse(auto_market.is_email_contacted("hello@signoz.io"))

                auto_market.mark_sent("signoz.io", "hello@signoz.io", "subj", vertical="Observability")
                self.assertTrue(auto_market.is_domain_contacted("signoz.io"))
                self.assertTrue(auto_market.is_email_contacted("hello@signoz.io"))

                # Drafted/skipped must not overwrite a sent row
                auto_market.log_outreach_status("signoz.io", "", "", status="skipped")
                self.assertTrue(auto_market.is_domain_contacted("signoz.io"))

    def test_live_pricing_fallback_and_non_smtp_error_guard(self):
        # AnalyzeAPIError mentioning "Rate limit" must NEVER trigger is_fatal_smtp_error
        api_err = auto_market.AnalyzeAPIError("HTTP 500: Rate limit reached for model", status_code=500)
        self.assertFalse(auto_market.is_fatal_smtp_error(api_err))

        data = {
            "startup_name": "SigNoz",
            "pricing_and_packaging_strategy": {
                "current_or_inferred_model": "Teams tier: $39/month minimum",
                "pricing_verification_status": "observed",
                "recommended_pricing_wedge": "Transparent $49 entry tier",
            },
            "competitor_matrix": [
                {
                    "competitor_name": "Datadog",
                    "competitor_domain": "datadoghq.com",
                    "verification_status": "unverified",
                    "pricing_model_and_cost": "[Unverified] Pricing not publicly listed",
                    "exploitable_product_gap": "Complex per-host billing",
                    "sales_displacement_wedge": "Replace unpredictable bills with transparent $39/mo entry.",
                }
            ],
        }
        fake_dd_page = "Datadog Pro\nMonthly rates per active user are $20 with annual billing, $24 month-to-month, or $29 on-demand.\n"
        with mock.patch.object(auto_market, "fetch_live_pricing_text", return_value=(fake_dd_page, True)):
            finding = auto_market.verify_listed_competitor_pricing_live(["Datadog", "New Relic"], data)
        self.assertIsNotNone(finding)
        self.assertEqual(finding["competitor_name"], "Datadog")
        self.assertEqual(finding["verification_status"], "observed")
        self.assertIn("20", finding["allowed_amounts"])
        self.assertIn("$20", finding["pricing_model_and_cost"])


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


class TestAnalyzeDomainCacheAndSwitchFilter(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "cache_test.db")
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "SQLITE_DB_PATH": self.db_path,
                "ADMIN_PASSWORD": "test-admin-secret-1234",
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

    def _sample_llm_payload(self):
        return {
            "startup_name": "SigNoz",
            "core_product_summary": "OpenTelemetry-native observability platform for engineering teams.",
            "pricing_and_packaging_strategy": {
                "current_or_inferred_model": "Usage-based transparent pricing",
                "pricing_verification_status": "quote-only (verified on page)",
                "pricing_source": "https://signoz.io/pricing",
                "market_pricing_benchmark": "Seat + ingest tiers",
                "recommended_pricing_wedge": "Predictable ingest pricing without hidden host fees",
            },
            "competitor_matrix": [
                {
                    "competitor_name": "Datadog",
                    "competitor_domain": "datadoghq.com",
                    "pricing_model_and_cost": "Quote-only / Contact Sales",
                    "verification_status": "quote-only (verified on page)",
                    "pricing_source": "https://datadoghq.com/pricing",
                    "core_product_strength": "Broad APM ecosystem",
                    "exploitable_product_gap": "Complex host and custom-metric billing surprises at renewal.",
                    "sales_displacement_wedge": "Replace unpredictable Datadog invoices with transparent OpenTelemetry ingest.",
                }
            ],
            "customer_prospects": [],
            "growth_playbooks": [],
            "red_team_cso_verdict": "Compete on predictable migration cost.",
            "comparison_copy": {
                "hero_headline": "Predictable observability without Datadog bill shock",
                "hero_subheadline": "OpenTelemetry-native logs, metrics, and traces in one stack.",
                "advantages": [],
                "objection_handlers": [],
            },
        }

    def test_analyze_24h_cache_hit_refresh_bypass_and_no_error_caching(self):
        sample_leads = {
            "leads": [
                {
                    "id": "sl_1",
                    "competitor_targeted": "Datadog",
                    "source_platform": "Reddit (r/stocks)",
                    "thread_title": "Datadog ($DDOG) Q4 earnings call and Nasdaq stock price target",
                    "snippet": "Bullish on DDOG share price after earnings beat.",
                    "source_url": "https://www.reddit.com/r/stocks/comments/fake1/",
                },
                {
                    "id": "sl_2",
                    "competitor_targeted": "Datadog",
                    "source_platform": "Reddit (r/devops)",
                    "thread_title": "Migrating off Datadog due to brutal pricing renewal — SigNoz vs Grafana?",
                    "snippet": "Our Datadog bill tripled this quarter and we need a cheaper OpenTelemetry replacement.",
                    "source_url": "https://www.reddit.com/r/devops/comments/real1/",
                },
            ],
            "cached": False,
            "observed_count": 2,
            "queries_executed": 1,
            "scan_date": "2026-12-08",
            "max_leads": 15,
        }

        with (
            mock.patch.object(app, "init_db"),
            mock.patch.object(
                app,
                "fetch_web_signal",
                return_value="Title: SigNoz | Open Source Observability\nOpenTelemetry-native APM, logs, metrics, and traces.",
            ),
            mock.patch.object(app, "fetch_live_pricing_text", return_value=("Contact sales for enterprise plans.", True)),
            mock.patch.object(
                app,
                "verify_domain_and_emails",
                return_value={"domain": "signoz.io", "dns_live": True, "emails": ["hello@signoz.io"]},
            ),
            mock.patch.object(app, "find_switch_intent_leads", return_value=sample_leads),
            mock.patch.object(app, "call_llm", return_value=self._sample_llm_payload()) as mock_llm,
        ):
            # 1. First request populates cache and filters out r/stocks noise
            with urllib.request.urlopen(self._url("/api/analyze?url=https://www.SigNoz.io/pricing"), timeout=5) as r1:
                self.assertEqual(r1.status, 200)
                body1 = json.loads(r1.read().decode("utf-8"))
            self.assertFalse(body1["cached"])
            self.assertEqual(mock_llm.call_count, 1)
            titles1 = [l.get("thread_title", "") for l in body1.get("switch_leads", [])]
            self.assertEqual(len(titles1), 1)
            self.assertIn("Migrating off Datadog", titles1[0])

            # 2. Repeat request with normalized domain hits 24h cache with ZERO LLM calls
            with urllib.request.urlopen(self._url("/api/analyze?url=signoz.io"), timeout=5) as r2:
                self.assertEqual(r2.status, 200)
                body2 = json.loads(r2.read().decode("utf-8"))
            self.assertTrue(body2["cached"])
            self.assertEqual(mock_llm.call_count, 1)

            # 3. &refresh=1 bypasses cache and re-runs LLM
            with urllib.request.urlopen(self._url("/api/analyze?url=signoz.io&refresh=1"), timeout=5) as r3:
                self.assertEqual(r3.status, 200)
                body3 = json.loads(r3.read().decode("utf-8"))
            self.assertFalse(body3["cached"])
            self.assertEqual(mock_llm.call_count, 2)

        # 4. Failed / error responses must NOT be cached
        with (
            mock.patch.object(app, "init_db"),
            mock.patch.object(
                app,
                "fetch_web_signal",
                return_value="Title: Failing Co\nReal homepage text that passes the reachability check cleanly.",
            ),
            mock.patch.object(app, "fetch_live_pricing_text", return_value=("", False)),
            mock.patch.object(
                app,
                "verify_domain_and_emails",
                return_value={"domain": "errordemo.io", "dns_live": True, "emails": []},
            ),
            mock.patch.object(app, "call_llm", side_effect=RuntimeError("All active LLM models failed.")),
            mock.patch.object(app.time, "sleep"),
        ):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(self._url("/api/analyze?url=errordemo.io"), timeout=5)
            self.assertEqual(ctx.exception.code, 500)

        self.assertIsNone(app.get_cached_analysis("errordemo.io"))
        # Explicitly verify set_cached_analysis refuses error dicts
        app.set_cached_analysis("errordemo.io", {"error": "failed"})
        self.assertIsNone(app.get_cached_analysis("errordemo.io"))

    def test_switch_intent_filter_blocks_ipo_stock_earnings_and_hiring_noise(self):
        threads = [
            {
                "id": "sl_ipo",
                "source_platform": "Hacker News",
                "thread_title": "Datadog IPO valuation and S-1 filing breakdown (NASDAQ: DDOG)",
                "snippet": "Comparing market cap multiples ahead of going public.",
            },
            {
                "id": "sl_stock",
                "source_platform": "Reddit (r/wallstreetbets)",
                "thread_title": "$DDOG stock price plunges 12% after Q3 earnings call miss",
                "snippet": "Short-term put options and revenue guidance.",
            },
            {
                "id": "sl_hiring",
                "source_platform": "Hacker News",
                "thread_title": "Ask HN: Who is hiring? Snyk (remote) hiring senior engineers",
                "snippet": "Open roles across platform security and sales.",
            },
            {
                "id": "sl_real_1",
                "source_platform": "Reddit (r/devops)",
                "thread_title": "Anyone switching from Datadog to SigNoz because of pricing hikes?",
                "snippet": "Our custom metrics bill doubled at renewal and we want an OpenTelemetry alternative.",
            },
            {
                "id": "sl_real_2",
                "source_platform": "Hacker News",
                "thread_title": "Migrating off HashiCorp Vault to Infisical — lessons learned",
                "snippet": "Vault licensing changes pushed our team to evaluate modern secrets managers.",
            },
        ]
        filtered = star_intel_growth.filter_switch_intent_threads(threads)
        self.assertEqual([t["id"] for t in filtered], ["sl_real_1", "sl_real_2"])

        # Also verify switch_leads.is_relevant_software_thread rejects non-ambiguous brand IPO/stock/hiring noise
        self.assertFalse(
            switch_leads.is_relevant_software_thread(
                "Datadog ($DDOG) Q4 earnings call and stock price outlook",
                "Analyst price target raised on Nasdaq.",
                "Datadog",
                "datadoghq.com",
            )
        )
        self.assertFalse(
            switch_leads.is_relevant_software_thread(
                "Snyk is hiring Senior Backend Engineers (open roles)",
                "Interview process and total compensation details.",
                "Snyk",
                "snyk.io",
            )
        )
        self.assertTrue(
            switch_leads.is_relevant_software_thread(
                "Switching from Datadog to SigNoz — observability bill too high",
                "Looking for an OpenTelemetry alternative with simpler pricing.",
                "Datadog",
                "datadoghq.com",
            )
        )


if __name__ == "__main__":
    unittest.main()
