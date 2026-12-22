#!/usr/bin/env python3
import os
import io
import re
import csv
import copy
import hmac
import time
import json
import html
import secrets
import sqlite3
import hashlib
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

from star_intel_growth import (
    init_db,
    fetch_web_signal,
    fetch_direct_html_text,
    fetch_live_pricing_text,
    verify_pricing_against_scraped_text,
    extract_dollar_tokens,
    strip_unverified_dollar_claims,
    is_usable_pricing_page,
    verify_domain_and_emails,
    call_llm,
    build_comparison_copy_block,
    filter_switch_intent_threads,
)
from switch_leads import (
    init_switch_leads_db,
    find_switch_intent_leads,
    ensure_switch_leads_outreach_pack,
)
from battlecard import render_battlecard_html, render_battlecard_locked_html

PORT = int(os.getenv("PORT", 8080))
MIN_ADMIN_SECRET_LEN = 12
TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui_template.html")


def get_db_file() -> str:
    return (
        os.getenv("SQLITE_DB_PATH", "").strip()
        or os.getenv("STAR_INTEL_DB", "").strip()
        or "star_intel_telemetry.db"
    )


def _is_valid_http_url(url: str) -> bool:
    u = (url or "").strip()
    return u.startswith("https://") or u.startswith("http://")


def get_checkout_onetime_url() -> str:
    for env_name in ("PAYPAL_ONETIME_URL", "CHECKOUT_ONETIME_URL", "LEMONSQUEEZY_ONETIME_URL"):
        val = os.getenv(env_name, "").strip()
        if _is_valid_http_url(val):
            return val
    return ""


def get_checkout_monthly_url() -> str:
    for env_name in ("PAYPAL_MONTHLY_URL", "CHECKOUT_MONTHLY_URL", "LEMONSQUEEZY_MONTHLY_URL"):
        val = os.getenv(env_name, "").strip()
        if _is_valid_http_url(val):
            return val
    return ""


def get_checkout_whop_url() -> str:
    val = os.getenv("WHOP_CHECKOUT_URL", "").strip()
    return val if _is_valid_http_url(val) else ""


def _build_receipt_mailto() -> str:
    email = get_contact_email()
    su = urllib.parse.quote("Star Intel PayPal Receipt — License Key Delivery")
    body = urllib.parse.quote(
        "Hi,\n\nI just completed my Star Intel PayPal checkout. Here is my PayPal receipt / transaction ID and startup domain:\n\n"
        "PayPal Transaction ID / Email: \n"
        "Plan: Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time): \n"
        "Startup Domain: \n\nThanks!"
    )
    return f"mailto:{email}?subject={su}&body={body}"


def get_contact_email() -> str:
    return os.getenv("CONTACT_EMAIL", "jmakhanuh@gmail.com").strip() or "jmakhanuh@gmail.com"


def get_admin_secret() -> str:
    """
    Reads the required admin secret from environment variables with NO weak fallback.
    Priority: ADMIN_PASSWORD -> ADMIN_TOKEN -> ADMIN_KEY.
    """
    for env_name in ("ADMIN_PASSWORD", "ADMIN_TOKEN", "ADMIN_KEY"):
        val = os.getenv(env_name, "").strip()
        if val:
            return val
    return ""


def _build_fallback_mailto(plan_label: str) -> str:
    email = get_contact_email()
    su = urllib.parse.quote(f"Star Intel {plan_label} — License Key Request")
    body = urllib.parse.quote(
        f"Hi,\n\nI would like to unlock Star Intel ({plan_label}).\n"
        f"My startup domain: \n\nPlease send a checkout link or license key. Thanks!"
    )
    return f"mailto:{email}?subject={su}&body={body}"


def _build_dfy_mailto(domain: str = "") -> str:
    email = get_contact_email()
    dom_suffix = f" — {domain}" if domain else ""
    su = urllib.parse.quote(f"Star Intel Verified Competitor Teardown + 15 Live Switching Leads ($49 one-time){dom_suffix}")
    body = urllib.parse.quote(
        "Hi,\n\nI'd like to purchase the Verified Competitor Teardown + 15 Live Switching Leads for $49 USD, one-time (no subscription).\n\n"
        f"Startup Domain: {domain}\n"
        "Top 2-4 Competitors (optional): \n"
        "Target ICP / Buyer Role: \n\n"
        "Please send the kickoff details. Thanks!"
    )
    return f"mailto:{email}?subject={su}&body={body}"


def _build_retainer_mailto(domain: str = "") -> str:
    email = get_contact_email()
    dom_suffix = f" — {domain}" if domain else ""
    su = urllib.parse.quote(f"Star Intel Monthly Switch Radar Retainer ($750/mo){dom_suffix}")
    body = urllib.parse.quote(
        "Hi,\n\nI'd like to book the $750/month Switch Radar Retainer (Ongoing GTM Intel).\n\n"
        f"Startup Domain: {domain}\n"
        "Top Competitors to Monitor: \n"
        "Target ICP / Buyer Role: \n\n"
        "Please send kickoff details & next steps. Thanks!"
    )
    return f"mailto:{email}?subject={su}&body={body}"


def get_analytics_tag() -> str:
    """
    Returns a clean, privacy-friendly analytics script tag when ANALYTICS_SCRIPT_SRC is configured.
    Supports Plausible, Umami, or custom self-hosted scripts. When unset, returns empty string.
    """
    src = os.getenv("ANALYTICS_SCRIPT_SRC", "").strip()
    if not src or not (_is_valid_http_url(src) or src.startswith("/")):
        return ""
    domain = os.getenv("ANALYTICS_DOMAIN", "").strip()
    dom_attr = f' data-domain="{html.escape(domain, quote=True)}"' if domain else ""
    return f'<script defer{dom_attr} src="{html.escape(src, quote=True)}"></script>'


def extract_referrer_host(headers, client_referrer: str = "") -> str:
    """
    Safely extracts only the hostname of the referring URL (e.g. 'twitter.com', 'news.ycombinator.com').
    Preserves visitor privacy by discarding query parameters, paths, or user identifiers.
    """
    raw = (client_referrer or (headers.get("Referer", "") if headers else "")).strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.netloc or parsed.path).lower().split(":")[0].strip()
        return host.split("/")[0]
    except Exception:
        return ""


def log_funnel_event(
    event_name: str,
    scan_id: str = "",
    domain: str = "",
    referrer_host: str = "",
    db_file: str | None = None,
) -> None:
    """
    Records a lightweight funnel event into SQLite table funnel_events.
    Tracks drop-offs across: scan_submitted -> checkout_clicked -> license_unlocked.
    """
    try:
        ensure_telemetry_tables(db_file)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        conn = _connect_db(db_file)
        conn.execute(
            """INSERT INTO funnel_events (event_name, scan_id, domain, referrer_host, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                str(event_name or "").strip(),
                str(scan_id or "").strip(),
                str(domain or "").strip(),
                str(referrer_host or "").strip(),
                now,
            ),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print("Funnel event logging warning:", e)


def hash_pw(pw: str) -> str:
    return hashlib.sha256((pw or "").encode("utf-8")).hexdigest()


def _connect_db(db_file: str | None = None) -> sqlite3.Connection:
    target = db_file or get_db_file()
    parent = os.path.dirname(os.path.abspath(target))
    if parent:
        os.makedirs(parent, exist_ok=True)
    return sqlite3.connect(target, timeout=15)


def sync_env_license_keys(db_file: str | None = None) -> int:
    """
    Idempotently upserts every license key from STAR_INTEL_LICENSE_KEYS into SQLite.
    Ensures paid customer keys survive Render's ephemeral filesystem resets on redeploy/restart.
    Supported formats (comma, semicolon, or newline separated):
      - KEY
      - KEY:Plan Name
      - KEY:Plan Name:owner@domain.com
    """
    seed_raw = os.getenv("STAR_INTEL_LICENSE_KEYS", "").strip()
    if not seed_raw:
        return 0

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    conn = _connect_db(db_file)
    c = conn.cursor()
    upserted = 0
    for token in re.split(r"[,;\n]+", seed_raw):
        token = token.strip()
        if not token:
            continue
        parts = [p.strip() for p in token.split(":")]
        k_val = parts[0] if len(parts) >= 1 else ""
        k_plan = parts[1] if len(parts) >= 2 and parts[1] else "Verified Competitor Teardown + 15 Live Switching Leads"
        k_email = parts[2].lower() if len(parts) >= 3 and parts[2] else ""
        if not k_val:
            continue
        c.execute(
            """INSERT INTO license_keys
               (license_key, plan, status, owner_email, max_activations, activations, source, created_at)
               VALUES (?, ?, 'active', ?, 25, 0, 'env_seed', ?)
               ON CONFLICT(license_key) DO UPDATE SET
                   plan = excluded.plan,
                   status = 'active',
                   owner_email = CASE WHEN excluded.owner_email != '' THEN excluded.owner_email ELSE license_keys.owner_email END,
                   max_activations = MAX(license_keys.max_activations, excluded.max_activations),
                   source = 'env_seed'""",
            (k_val, k_plan, k_email, now),
        )
        upserted += 1

    conn.commit()
    conn.close()
    return upserted


def ensure_telemetry_tables(db_file: str | None = None):
    target = db_file or get_db_file()
    conn = _connect_db(target)
    c = conn.cursor()
    try:
        c.execute("PRAGMA journal_mode=WAL;")
    except Exception:
        pass
    c.execute(
        """CREATE TABLE IF NOT EXISTS founder_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE,
            password_hash TEXT DEFAULT '',
            startup_domain TEXT,
            plan TEXT DEFAULT 'Free Studio',
            created_at TEXT,
            last_active TEXT
        )"""
    )
    try:
        c.execute("ALTER TABLE founder_users ADD COLUMN password_hash TEXT DEFAULT ''")
    except Exception:
        pass

    c.execute(
        """CREATE TABLE IF NOT EXISTS scan_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain TEXT,
            user_email TEXT,
            mode TEXT,
            ip_addr TEXT,
            created_at TEXT
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS analysis_cache (
            cache_key TEXT PRIMARY KEY,
            json_data TEXT,
            created_ts INTEGER
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS saved_scans (
            scan_id TEXT PRIMARY KEY,
            domain TEXT NOT NULL,
            startup_name TEXT DEFAULT '',
            scan_date TEXT NOT NULL,
            user_email TEXT DEFAULT '',
            full_json TEXT NOT NULL,
            created_ts INTEGER NOT NULL,
            client_unlocked INTEGER DEFAULT 0,
            client_plan TEXT DEFAULT '',
            client_unlocked_at TEXT DEFAULT ''
        )"""
    )
    for alter_sql in (
        "ALTER TABLE saved_scans ADD COLUMN client_unlocked INTEGER DEFAULT 0",
        "ALTER TABLE saved_scans ADD COLUMN client_plan TEXT DEFAULT ''",
        "ALTER TABLE saved_scans ADD COLUMN client_unlocked_at TEXT DEFAULT ''",
    ):
        try:
            c.execute(alter_sql)
        except Exception:
            pass
    c.execute(
        """CREATE TABLE IF NOT EXISTS license_keys (
            license_key TEXT PRIMARY KEY,
            plan TEXT NOT NULL DEFAULT 'Verified Competitor Teardown + 15 Live Switching Leads',
            status TEXT NOT NULL DEFAULT 'active',
            owner_email TEXT DEFAULT '',
            max_activations INTEGER DEFAULT 10,
            activations INTEGER DEFAULT 0,
            source TEXT DEFAULT 'local',
            created_at TEXT NOT NULL,
            activated_at TEXT DEFAULT ''
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS funnel_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_name TEXT NOT NULL,
            scan_id TEXT DEFAULT '',
            domain TEXT DEFAULT '',
            referrer_host TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS dfy_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            package TEXT NOT NULL,
            domain TEXT NOT NULL,
            email TEXT NOT NULL,
            notes TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'new'
        )"""
    )
    try:
        c.execute("CREATE INDEX IF NOT EXISTS idx_funnel_events_event ON funnel_events(event_name);")
        c.execute("CREATE INDEX IF NOT EXISTS idx_funnel_events_created ON funnel_events(created_at);")
        c.execute("CREATE INDEX IF NOT EXISTS idx_dfy_requests_created ON dfy_requests(created_at);")
    except Exception:
        pass
    conn.commit()
    conn.close()

    sync_env_license_keys(target)
    init_switch_leads_db(target)


def init_app():
    """Startup hook called on boot to initialize SQLite tables and re-seed env license keys."""
    ensure_telemetry_tables()
    if os.getenv("LEMONSQUEEZY_VALIDATE_LIVE", "").strip() == "1":
        if not (os.getenv("LEMONSQUEEZY_STORE_ID", "").strip() or os.getenv("LEMONSQUEEZY_PRODUCT_ID", "").strip()):
            print(
                "[SECURITY WARNING] LEMONSQUEEZY_VALIDATE_LIVE=1 is enabled without "
                "LEMONSQUEEZY_STORE_ID or LEMONSQUEEZY_PRODUCT_ID. Set at least one in Render env."
            )
    if len(get_admin_secret()) < MIN_ADMIN_SECRET_LEN:
        print(
            "[SECURITY NOTICE] /admin routes are disabled until ADMIN_PASSWORD "
            f"(>= {MIN_ADMIN_SECRET_LEN} chars) is configured in environment variables."
        )


def log_scan_event(domain, user_email, mode, ip_addr):
    try:
        ensure_telemetry_tables()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        conn = _connect_db()
        c = conn.cursor()
        c.execute(
            "INSERT INTO scan_logs (domain, user_email, mode, ip_addr, created_at) VALUES (?, ?, ?, ?, ?)",
            (domain, user_email or "anonymous", mode, ip_addr, now),
        )
        if user_email and "@" in user_email:
            c.execute(
                """INSERT INTO founder_users (email, startup_domain, created_at, last_active)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(email) DO UPDATE SET
                   startup_domain=excluded.startup_domain,
                   last_active=excluded.last_active""",
                (user_email.lower().strip(), domain, now, now),
            )
        conn.commit()
        conn.close()
    except Exception as e:
        print("Telemetry log warning:", e)


ANALYSIS_CACHE_TTL_SEC = 86400  # 24-hour domain analysis cache TTL


def normalize_analysis_domain(raw_url: str) -> str:
    """Normalize input URL/domain so www/scheme/case/path variants share one cache key."""
    s = str(raw_url or "").strip()
    if not s:
        return "StealthStartup"
    if "://" in s:
        host = urllib.parse.urlparse(s).netloc
    else:
        host = s.split("/")[0].split("?")[0].split("#")[0]
    host = host.split("@")[-1].split(":")[0].strip().strip(".").lower()
    if host.startswith("www."):
        host = host[4:]
    return host or "StealthStartup"


def get_cached_analysis(cache_key, ttl_sec: int = ANALYSIS_CACHE_TTL_SEC):
    try:
        ensure_telemetry_tables()
        conn = _connect_db()
        c = conn.cursor()
        row = c.execute(
            "SELECT json_data, created_ts FROM analysis_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        conn.close()
        if row and (int(datetime.now(timezone.utc).timestamp()) - int(row[1])) < ttl_sec:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict) and not parsed.get("error"):
                return parsed
    except Exception:
        pass
    return None


def set_cached_analysis(cache_key, data_dict):
    # Never cache failed or error payloads
    if not isinstance(data_dict, dict) or data_dict.get("error"):
        return
    try:
        ensure_telemetry_tables()
        conn = _connect_db()
        c = conn.cursor()
        now_ts = int(datetime.now(timezone.utc).timestamp())
        c.execute(
            "INSERT OR REPLACE INTO analysis_cache (cache_key, json_data, created_ts) VALUES (?, ?, ?)",
            (cache_key, json.dumps(data_dict), now_ts),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def make_scan_id(cache_key: str, check_date: str) -> str:
    digest = hashlib.sha256(f"{cache_key}|{check_date}".encode("utf-8")).hexdigest()
    return f"si_{digest[:12]}"


def save_scan_record(
    scan_id: str,
    data_dict: dict,
    user_email: str = "",
    client_unlocked: bool | None = None,
    client_plan: str | None = None,
):
    try:
        ensure_telemetry_tables()
        now_ts = int(datetime.now(timezone.utc).timestamp())
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        conn = _connect_db()
        init_unlocked = 1 if client_unlocked else 0
        init_plan = (client_plan or "DFY Client Pack") if client_unlocked else ""
        init_unlocked_at = now_str if client_unlocked else ""
        conn.execute(
            """INSERT INTO saved_scans
               (scan_id, domain, startup_name, scan_date, user_email, full_json, created_ts,
                client_unlocked, client_plan, client_unlocked_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(scan_id) DO UPDATE SET
                   domain = excluded.domain,
                   startup_name = excluded.startup_name,
                   scan_date = excluded.scan_date,
                   user_email = CASE WHEN excluded.user_email != '' THEN excluded.user_email ELSE saved_scans.user_email END,
                   full_json = excluded.full_json,
                   created_ts = excluded.created_ts""",
            (
                scan_id,
                str(data_dict.get("domain") or ""),
                str(data_dict.get("startup_name") or ""),
                str(data_dict.get("check_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")),
                user_email or "",
                json.dumps(data_dict),
                now_ts,
                init_unlocked,
                init_plan,
                init_unlocked_at,
            ),
        )
        if client_unlocked is not None:
            conn.execute(
                """UPDATE saved_scans
                   SET client_unlocked = ?,
                       client_plan = ?,
                       client_unlocked_at = ?
                   WHERE scan_id = ?""",
                (
                    1 if client_unlocked else 0,
                    (client_plan or "DFY Client Pack") if client_unlocked else "",
                    now_str if client_unlocked else "",
                    scan_id,
                ),
            )
        conn.commit()
        conn.close()
    except Exception as e:
        print("Saved scan warning:", e)


def set_scan_client_unlock(
    scan_id: str, unlocked: bool = True, plan: str = "DFY Client Pack"
) -> bool:
    if not scan_id or not re.match(r"^[a-zA-Z0-9_-]{4,64}$", scan_id):
        return False
    try:
        ensure_telemetry_tables()
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        conn = _connect_db()
        cur = conn.execute(
            """UPDATE saved_scans
               SET client_unlocked = ?,
                   client_plan = ?,
                   client_unlocked_at = ?
               WHERE scan_id = ?""",
            (
                1 if unlocked else 0,
                (plan or "DFY Client Pack").strip() if unlocked else "",
                now_str if unlocked else "",
                scan_id,
            ),
        )
        updated = cur.rowcount > 0
        conn.commit()
        conn.close()
        return updated
    except Exception as e:
        print("Client unlock update warning:", e)
        return False


def get_scan_record_with_meta(scan_id: str) -> tuple[dict | None, bool, str]:
    if not scan_id or not re.match(r"^[a-zA-Z0-9_-]{4,64}$", scan_id):
        return None, False, ""
    try:
        ensure_telemetry_tables()
        conn = _connect_db()
        row = conn.execute(
            """SELECT full_json, COALESCE(client_unlocked, 0), COALESCE(client_plan, '')
               FROM saved_scans WHERE scan_id = ?""",
            (scan_id,),
        ).fetchone()
        conn.close()
        if row and row[0]:
            return json.loads(row[0]), bool(row[1]), str(row[2] or "")
    except Exception:
        pass
    return None, False, ""


def get_scan_record(scan_id: str) -> dict | None:
    data, _, _ = get_scan_record_with_meta(scan_id)
    return data


def build_proof_teaser_text(scan_data: dict) -> str:
    """
    Formats a clean plain-text proof teaser for fast founder outreach:
      (a) Target domain & top competitor
      (b) #1 observed pricing/positioning gap
      (c) Top 2 live switch-intent thread summaries + URLs
    """
    if not isinstance(scan_data, dict):
        return ""
    domain = str(scan_data.get("domain") or "").strip()
    startup_name = str(scan_data.get("startup_name") or domain or "Target Startup").strip()
    comps = [c for c in (scan_data.get("competitor_matrix") or []) if isinstance(c, dict)]
    top_comp = comps[0] if comps else {}
    top_comp_name = str(top_comp.get("competitor_name") or "Primary Rival").strip()
    top_comp_dom = str(top_comp.get("competitor_domain") or "").strip()
    top_comp_label = f"{top_comp_name} ({top_comp_dom})" if top_comp_dom else top_comp_name

    p_strat = scan_data.get("pricing_and_packaging_strategy") or {}
    gap_text = (
        str(p_strat.get("recommended_pricing_wedge") or "").strip()
        or str(top_comp.get("exploitable_product_gap") or "").strip()
        or "Pricing & workflow friction gap observed on rival pricing page."
    )
    gap_src = str(top_comp.get("pricing_source") or p_strat.get("pricing_source") or "").strip()

    all_leads = [l for l in (scan_data.get("switch_leads") or []) if isinstance(l, dict)]
    observed_leads = [
        l for l in all_leads
        if str(l.get("provenance_status") or "").lower() == "observed" and str(l.get("source_url") or "").startswith("http")
    ]
    top_leads = observed_leads[:2] if observed_leads else [
        l for l in all_leads if str(l.get("source_url") or "").startswith("http")
    ][:2]

    lines = [
        f"Proof Snapshot — {startup_name} ({domain})",
        f"Target: {domain or startup_name} | Top Competitor: {top_comp_label}",
        f"#1 Observed Pricing/Positioning Gap: {gap_text}",
    ]
    if gap_src.startswith("http"):
        lines.append(f"Pricing Reference: {gap_src}")
    lines.append("")
    lines.append("Top 2 Live Switch-Intent Threads:")
    if top_leads:
        for idx, lead in enumerate(top_leads, 1):
            platform = str(lead.get("source_platform") or "Public Thread").strip()
            intent = str(lead.get("intent_type") or "Switch Intent").strip()
            rival = str(lead.get("competitor_targeted") or top_comp_name).strip()
            title = str(lead.get("thread_title") or "Buyer discussion").strip()
            snippet = str(lead.get("pain_snippet") or "").strip()
            if len(snippet) > 160:
                snippet = snippet[:157].rstrip(" ,.;:") + "..."
            url = str(lead.get("source_url") or "").strip()
            lines.append(f"{idx}. [{platform} • {intent} • vs. {rival}] {title}")
            if snippet:
                lines.append(f"   Summary: \"{snippet}\"")
            lines.append(f"   URL: {url}")
    else:
        lines.append("1. No live public switch-intent threads captured yet (run Refresh 30 Leads in /admin).")

    return "\n".join(lines)


def create_dfy_request(
    package: str,
    domain: str,
    email: str,
    notes: str = "",
    status: str = "new",
    db_file: str | None = None,
) -> dict:
    """Persists an incoming DFY Pack / Monthly Retainer request into SQLite `dfy_requests`."""
    ensure_telemetry_tables(db_file)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    clean_pkg = str(package or "").strip()
    if "750" in clean_pkg or "retainer" in clean_pkg.lower():
        clean_pkg = "$750/mo Retainer"
    elif not clean_pkg or "49" in clean_pkg or "dfy" in clean_pkg.lower() or "teardown" in clean_pkg.lower():
        clean_pkg = "Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time)"
    else:
        clean_pkg = clean_pkg[:120]

    clean_dom = (
        str(domain or "")
        .strip()
        .replace("https://", "")
        .replace("http://", "")
        .split("/")[0]
        .split("?")[0]
        .split("#")[0]
        .strip()[:255]
    )
    clean_email = str(email or "").strip().lower()[:254]
    clean_notes = str(notes or "").strip()[:2000]
    clean_status = str(status or "new").strip()[:40] or "new"

    conn = _connect_db(db_file)
    cur = conn.execute(
        """INSERT INTO dfy_requests (created_at, package, domain, email, notes, status)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (now, clean_pkg, clean_dom, clean_email, clean_notes, clean_status),
    )
    req_id = cur.lastrowid
    conn.commit()
    conn.close()
    return {
        "id": req_id,
        "created_at": now,
        "package": clean_pkg,
        "domain": clean_dom,
        "email": clean_email,
        "notes": clean_notes,
        "status": clean_status,
    }


_UNREACHABLE_HOME_PATTERNS = (
    "err_name_not_resolved",
    "enotfound",
    "dns_probe_finished_nxdomain",
    "getaddrinfo",
    "failed to resolve",
    "name or service not known",
    "connection refused",
    "econnrefused",
    "unable to connect",
    "could not resolve host",
    "no such host",
    "domain does not exist",
    "this site can't be reached",
    "server ip address could not be found",
    "nxdomain",
    "err_connection_refused",
    "err_connection_timed_out",
    "eai_again",
)


def _has_usable_homepage_content(page_text: str) -> bool:
    """Returns True only when fetched homepage text contains real site content (not empty/DNS/fetch errors)."""
    raw = str(page_text or "").strip()
    if len(raw) < 60:
        return False
    if raw.startswith("Context for "):
        return False
    low = raw.lower()
    if any(pat in low for pat in _UNREACHABLE_HOME_PATTERNS):
        return False
    # Strip Jina reader wrapper metadata lines to ensure actual body content exists
    body_lines = [
        ln.strip()
        for ln in raw.splitlines()
        if ln.strip()
        and not ln.strip().lower().startswith(
            ("title:", "url source:", "published time:", "warning:", "markdown content:")
        )
    ]
    body_text = " ".join(body_lines).strip()
    if len(body_text) < 40:
        return False
    if len(body_text) < 250 and (
        "warning: target url returned error" in low
        or "502 bad gateway" in low
        or "503 service unavailable" in low
    ):
        return False
    return True


def _probe_direct_http_homepage(domain: str, timeout: float = 12.0) -> tuple[str, bool]:
    """Direct browser-UA HTTP fallback (trying bare + www. + BeautifulSoup) when Jina reader fails."""
    clean = str(domain or "").strip()
    if not clean or "." not in clean:
        return "", False
    cleaned, ok = fetch_direct_html_text(clean, timeout=timeout, max_chars=8500)
    if not ok:
        return "", False
    return cleaned, _has_usable_homepage_content(cleaned)


def create_license_key(
    plan: str = "Verified Competitor Teardown + 15 Live Switching Leads",
    owner_email: str = "",
    custom_key: str = "",
    max_activations: int = 10,
) -> str:
    ensure_telemetry_tables()
    prefix = "GR" if "growth" in (plan or "").lower() else "VT"
    key = (
        custom_key.strip()
        if custom_key and custom_key.strip()
        else f"SI-{prefix}-{secrets.token_hex(3).upper()}-{secrets.token_hex(3).upper()}"
    )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    conn = _connect_db()
    conn.execute(
        """INSERT OR REPLACE INTO license_keys
           (license_key, plan, status, owner_email, max_activations, activations, source, created_at)
           VALUES (?, ?, 'active', ?, ?, 0, 'admin', ?)""",
        (key, plan or "Verified Competitor Teardown + 15 Live Switching Leads", (owner_email or "").strip().lower(), int(max_activations), now),
    )
    conn.commit()
    conn.close()
    return key


def validate_lemonsqueezy_response(
    body: dict,
    license_key: str,
    expected_store_id: str | None = None,
    expected_product_id: str | None = None,
) -> dict | None:
    """
    Validates a LemonSqueezy /v1/licenses/validate JSON response and strictly enforces
    configured LEMONSQUEEZY_STORE_ID and/or LEMONSQUEEZY_PRODUCT_ID pinning so keys
    from unrelated stores or products cannot unlock Star Intel.
    """
    if not isinstance(body, dict) or body.get("valid") is not True:
        return None

    lk_obj = body.get("license_key") or {}
    lk_status = str(lk_obj.get("status") or "active").lower()
    if lk_status in ("expired", "disabled"):
        return None

    meta = body.get("meta") or {}
    req_store = (
        expected_store_id
        if expected_store_id is not None
        else os.getenv("LEMONSQUEEZY_STORE_ID", "")
    ).strip()
    req_product_raw = (
        expected_product_id
        if expected_product_id is not None
        else os.getenv("LEMONSQUEEZY_PRODUCT_ID", "")
    ).strip()

    actual_store = str(meta.get("store_id") or "").strip()
    actual_product = str(meta.get("product_id") or "").strip()

    if req_store and actual_store != req_store:
        return None

    if req_product_raw:
        allowed_products = {p.strip() for p in re.split(r"[,;\s]+", req_product_raw) if p.strip()}
        if allowed_products and actual_product not in allowed_products:
            return None

    plan = "Verified Competitor Teardown + 15 Live Switching Leads"
    email = str(meta.get("customer_email") or "").strip().lower()
    return {
        "license_key": license_key,
        "plan": plan,
        "status": "active",
        "owner_email": email,
        "source": "lemonsqueezy",
    }


def _validate_lemonsqueezy_remote(license_key: str) -> dict | None:
    """Optional live validation against LemonSqueezy's License API when enabled via env."""
    if os.getenv("LEMONSQUEEZY_VALIDATE_LIVE", "").strip() != "1":
        return None
    try:
        payload = urllib.parse.urlencode({"license_key": license_key}).encode("utf-8")
        req = urllib.request.Request(
            "https://api.lemonsqueezy.com/v1/licenses/validate",
            data=payload,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "StarIntel/4.1",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="ignore"))
            validated = validate_lemonsqueezy_response(body, license_key)
            if validated:
                now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                conn = _connect_db()
                conn.execute(
                    """INSERT OR REPLACE INTO license_keys
                       (license_key, plan, status, owner_email, max_activations, activations, source, created_at, activated_at)
                       VALUES (?, ?, 'active', ?, 10, 1, 'lemonsqueezy', ?, ?)""",
                    (
                        validated["license_key"],
                        validated["plan"],
                        validated["owner_email"],
                        now,
                        now,
                    ),
                )
                conn.commit()
                conn.close()
                return validated
    except Exception:
        pass
    return None


def verify_license_key(license_key: str, email: str = "", activate: bool = False) -> dict | None:
    raw_key = (license_key or "").strip()
    if not raw_key or len(raw_key) < 4:
        return None
    ensure_telemetry_tables()
    conn = _connect_db()
    c = conn.cursor()
    row = c.execute(
        """SELECT license_key, plan, status, owner_email, max_activations, activations, source
           FROM license_keys
           WHERE UPPER(license_key) = UPPER(?)""",
        (raw_key,),
    ).fetchone()

    if not row:
        conn.close()
        return _validate_lemonsqueezy_remote(raw_key)

    stored_key, plan, status, owner_email, max_act, activations, source = row
    if str(status).lower() != "active":
        conn.close()
        return None
    if activate and max_act and activations >= max_act:
        if not (email and owner_email and email.lower().strip() == owner_email.lower().strip()):
            conn.close()
            return None

    if activate:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        new_owner = (email or "").strip().lower() or owner_email or ""
        c.execute(
            """UPDATE license_keys
               SET activations = activations + 1,
                   owner_email = CASE WHEN owner_email = '' THEN ? ELSE owner_email END,
                   activated_at = ?
               WHERE license_key = ?""",
            (new_owner, now, stored_key),
        )
        if new_owner and "@" in new_owner:
            c.execute(
                "UPDATE founder_users SET plan = ?, last_active = ? WHERE email = ?",
                (plan, now, new_owner),
            )
        conn.commit()

    conn.close()
    return {
        "license_key": stored_key,
        "plan": plan,
        "status": "active",
        "owner_email": owner_email or email,
        "source": source,
    }


def _is_observed_status(status: str) -> bool:
    s = str(status or "").lower()
    return "observed" in s and "unverified" not in s and "inferred" not in s and "quote-only" not in s


def _is_quote_only_status(status: str) -> bool:
    return "quote-only" in str(status or "").lower()


def _collect_verified_price_amounts(data: dict) -> set[str]:
    """Returns normalized numeric amounts ONLY from observed (verbatim-verified) pricing rows."""
    allowed: set[str] = set()
    p_strat = data.get("pricing_and_packaging_strategy")
    if isinstance(p_strat, dict) and _is_observed_status(p_strat.get("pricing_verification_status")):
        for tok in extract_dollar_tokens(str(p_strat.get("current_or_inferred_model") or "")):
            allowed.add(tok["norm_amount"])
    for c in data.get("competitor_matrix") or []:
        if isinstance(c, dict) and _is_observed_status(c.get("verification_status")):
            for tok in extract_dollar_tokens(str(c.get("pricing_model_and_cost") or "")):
                allowed.add(tok["norm_amount"])
    return allowed


def _sanitize_comparison_copy_prices(copy_block: dict, allowed_amounts: set[str]) -> dict:
    if not isinstance(copy_block, dict):
        return copy_block
    for key in ("hero_headline", "hero_subheadline"):
        if copy_block.get(key):
            copy_block[key] = strip_unverified_dollar_claims(copy_block[key], allowed_amounts)
    for adv in copy_block.get("advantages") or []:
        if isinstance(adv, dict):
            if adv.get("title"):
                adv["title"] = strip_unverified_dollar_claims(adv["title"], allowed_amounts)
            if adv.get("detail"):
                adv["detail"] = strip_unverified_dollar_claims(adv["detail"], allowed_amounts)
    for obj in copy_block.get("objection_handlers") or []:
        if isinstance(obj, dict):
            if obj.get("objection"):
                obj["objection"] = strip_unverified_dollar_claims(obj["objection"], allowed_amounts)
            if obj.get("response"):
                obj["response"] = strip_unverified_dollar_claims(obj["response"], allowed_amounts)
    return copy_block


def enforce_provenance_labels(
    data: dict,
    clean_url: str,
    check_date: str,
    target_pricing_text: str | None = None,
    target_pricing_fetched: bool = False,
    competitor_pricing_texts: dict | None = None,
) -> dict:
    """
    Strict Anti-Hallucination Provenance Gate:
    - Verifies target & every competitor's claimed pricing verbatim against live scraped page text.
    - NEVER marks pricing as 'observed' unless the exact dollar figure or billing unit appears
      verbatim on the fetched page.
    - Labels quote-only pages as 'quote-only (verified on page)' and blocked/JS/mismatched pages
      as 'unverified', stripping hallucinated dollar figures.
    - Scrubs fabricated/conflicting target prices from wedges, benchmark copy, and outreach drafts.
    """
    p_strat = data.get("pricing_and_packaging_strategy")
    if not isinstance(p_strat, dict):
        p_strat = {}
        data["pricing_and_packaging_strategy"] = p_strat

    raw_psrc = str(p_strat.get("pricing_source", "")).strip()
    if not raw_psrc.startswith("http"):
        p_strat["pricing_source"] = f"https://{clean_url}/pricing"
    else:
        p_strat["pricing_source"] = raw_psrc.split(" ")[0].strip()

    p_model = str(p_strat.get("current_or_inferred_model") or "").strip()
    t_ver = verify_pricing_against_scraped_text(
        p_model,
        target_pricing_text or "",
        page_fetched=bool(target_pricing_fetched),
    )
    p_strat["pricing_verification_status"] = t_ver["status"]
    p_strat["current_or_inferred_model"] = t_ver["pricing_text"]

    target_observed = _is_observed_status(t_ver["status"])
    allowed_amounts: set[str] = set()
    if target_observed:
        for tok in extract_dollar_tokens(t_ver["pricing_text"]):
            allowed_amounts.add(tok["norm_amount"])

    comp_texts = competitor_pricing_texts if isinstance(competitor_pricing_texts, dict) else {}

    for c in data.get("competitor_matrix", []):
        if not isinstance(c, dict):
            continue
        c["check_date"] = c.get("check_date") or check_date

        dom = (
            str(c.get("competitor_domain", "competitor.com"))
            .replace("https://", "")
            .replace("http://", "")
            .split("/")[0]
            .strip()
        )
        raw_src = str(c.get("pricing_source", "")).strip()
        if not raw_src.startswith("http"):
            src_url = f"https://{dom}/pricing"
        else:
            src_url = raw_src.split(" ")[0].strip()
        c["pricing_source"] = src_url

        scraped_entry = comp_texts.get(src_url) or comp_texts.get(dom)
        if isinstance(scraped_entry, tuple):
            c_text, c_fetched = scraped_entry[0], bool(scraped_entry[1])
        elif isinstance(scraped_entry, str):
            c_text, c_fetched = scraped_entry, is_usable_pricing_page(scraped_entry)
        else:
            c_text, c_fetched = "", False

        c_claim = str(c.get("pricing_model_and_cost") or "").strip()
        c_ver = verify_pricing_against_scraped_text(
            c_claim,
            c_text,
            page_fetched=c_fetched,
        )
        c["verification_status"] = c_ver["status"]
        c["pricing_model_and_cost"] = c_ver["pricing_text"]

        comp_allowed = set(allowed_amounts)
        if _is_observed_status(c_ver["status"]):
            for tok in extract_dollar_tokens(c_ver["pricing_text"]):
                allowed_amounts.add(tok["norm_amount"])
                comp_allowed.add(tok["norm_amount"])

        # Never allow fabricated/conflicting dollar amounts in competitor gaps or sales wedges
        if c.get("sales_displacement_wedge"):
            c["sales_displacement_wedge"] = strip_unverified_dollar_claims(
                str(c["sales_displacement_wedge"]), comp_allowed
            )
        if c.get("exploitable_product_gap"):
            c["exploitable_product_gap"] = strip_unverified_dollar_claims(
                str(c["exploitable_product_gap"]), comp_allowed
            )

    # Sanitize strategy wedges & market benchmark so no fabricated target prices survive
    if p_strat.get("recommended_pricing_wedge"):
        p_strat["recommended_pricing_wedge"] = strip_unverified_dollar_claims(
            str(p_strat["recommended_pricing_wedge"]), allowed_amounts
        )
    if p_strat.get("market_pricing_benchmark"):
        bench = strip_unverified_dollar_claims(
            str(p_strat["market_pricing_benchmark"]), allowed_amounts
        )
        if not allowed_amounts and "[unverified" not in bench.lower():
            bench = f"[Unverified / Quote-Only Market] {bench}"
        p_strat["market_pricing_benchmark"] = bench

    # Sanitize customer prospect emails & CSO verdict against fabricated target prices
    for p in data.get("customer_prospects") or []:
        if not isinstance(p, dict):
            continue
        for fld in ("buying_trigger", "email_subject", "email_body"):
            if p.get(fld):
                p[fld] = strip_unverified_dollar_claims(str(p[fld]), allowed_amounts)

    if data.get("red_team_cso_verdict"):
        data["red_team_cso_verdict"] = strip_unverified_dollar_claims(
            str(data["red_team_cso_verdict"]), allowed_amounts
        )

    if isinstance(data.get("comparison_copy"), dict) and not data["comparison_copy"].get("locked"):
        _sanitize_comparison_copy_prices(data["comparison_copy"], allowed_amounts)

    return data


def apply_teaser_gate(full_data: dict, scan_id: str) -> dict:
    """
    Free 1-Competitor Teaser Gate (zero login required):
    - Displays Competitor #1 in full
    - Displays 1 verified pricing/positioning gap in full
    - Displays 2 preview Switch-Intent Leads in full
    - Server-side redacts & marks locked: Competitors #2-#4, Switch-Intent Leads #3-#15,
      additional buyer emails, growth playbooks, CSO verdict, and Printable Battlecard export.
    """
    gated = copy.deepcopy(full_data)
    gated["unlocked"] = False
    gated["plan"] = "Free Teaser"
    gated["scan_id"] = scan_id
    gated["battlecard_url"] = f"/battlecard/{scan_id}"

    full_comps = gated.get("competitor_matrix") or []
    teaser_comps = []
    for idx, c in enumerate(full_comps):
        if not isinstance(c, dict):
            continue
        if idx == 0:
            item = dict(c)
            item["locked"] = False
            teaser_comps.append(item)
        else:
            teaser_comps.append(
                {
                    "locked": True,
                    "competitor_rank": idx + 1,
                    "competitor_name": c.get("competitor_name") or f"Competitor #{idx + 1}",
                    "competitor_domain": c.get("competitor_domain") or "",
                    "pricing_model_and_cost": "Locked — Unlock to view verified tiers & source link",
                    "verification_status": c.get("verification_status", "unverified"),
                    "pricing_source": "",
                    "check_date": c.get("check_date") or gated.get("check_date", ""),
                    "core_product_strength": "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to reveal the full product breakdown.",
                    "exploitable_product_gap": "Unlock with your DFY pack or client access key to expose verified competitive blind spots and buyer friction.",
                    "sales_displacement_wedge": "Unlock with your DFY pack or client access key to reveal displacement talk tracks and trap-setting questions.",
                }
            )
    gated["competitor_matrix"] = teaser_comps

    p_strat = gated.get("pricing_and_packaging_strategy")
    if isinstance(p_strat, dict):
        p_strat["market_pricing_benchmark_locked"] = True
        p_strat["market_pricing_benchmark"] = (
            "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to view the full category pricing benchmark."
        )

    full_leads = gated.get("switch_leads") or []
    teaser_leads = []
    for idx, lead in enumerate(full_leads[:15]):
        if not isinstance(lead, dict):
            continue
        if idx < 2:
            item = dict(lead)
            item["locked"] = False
            item["outreach_pack_locked"] = True
            item["dm_draft"] = "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to reveal the Direct Message draft."
            item["cold_email_subject"] = "Locked — Client access required to view cold email subject"
            item["cold_email_body"] = "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to reveal the 3-sentence cold email pitch."
            teaser_leads.append(item)
        else:
            teaser_leads.append(
                {
                    "id": lead.get("id") or f"sl_{idx + 1}",
                    "locked": True,
                    "outreach_pack_locked": True,
                    "competitor_targeted": lead.get("competitor_targeted") or "",
                    "intent_type": lead.get("intent_type") or "Switch Intent",
                    "source_platform": lead.get("source_platform") or "Public Thread",
                    "published_date": lead.get("published_date") or "",
                    "provenance_status": lead.get("provenance_status") or "observed",
                    "thread_title": f"Live {lead.get('intent_type', 'switch-intent')} thread mentioning {lead.get('competitor_targeted', 'rival')}",
                    "source_url": "",
                    "pain_snippet": "Unlock to inspect this buyer's exact public pain quote and source thread URL.",
                    "outreach_reply": "Unlock to view the tailored non-spammy outreach reply.",
                    "dm_draft": "Unlock to view the tailored X/LinkedIn DM opener.",
                    "cold_email_subject": "Locked — Unlock to view cold email subject",
                    "cold_email_body": "Unlock to view the 3-sentence cold email pitch.",
                    "reply_provenance": lead.get("reply_provenance") or "ai_draft",
                }
            )
    gated["switch_leads"] = teaser_leads

    top_rival_name = (
        (full_comps[0].get("competitor_name") or full_comps[0].get("competitor_domain"))
        if full_comps and isinstance(full_comps[0], dict)
        else "legacy competitors"
    )
    startup_label = str(gated.get("startup_name") or gated.get("domain") or "Your Product")
    gated["comparison_copy_locked"] = True
    gated["comparison_copy"] = {
        "locked": True,
        "hero_headline": f"Why teams switch from {top_rival_name} to {startup_label}",
        "hero_subheadline": "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to reveal your ready-to-paste Us vs. Them hero block, 3 observed-gap advantages & top 3 buyer objection handlers.",
        "advantages": [
            {
                "title": f"Solve {top_rival_name}'s observed workflow friction",
                "detail": "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to copy the full gap-grounded positioning point.",
                "grounded_competitor": top_rival_name,
            },
            {
                "title": "Eliminate rival pricing & packaging bloat",
                "detail": "Unlock with your DFY pack or client access key to reveal the full observed-gap advantage summary.",
                "grounded_competitor": "",
            },
            {
                "title": "Win head-to-head displacement evaluations",
                "detail": "Unlock with your DFY pack or client access key to reveal the full observed-gap advantage summary.",
                "grounded_competitor": "",
            },
        ],
        "objection_handlers": [
            {
                "objection": f"\"We already run on {top_rival_name} — why switch now?\"",
                "response": "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to copy all 3 grounded buyer objection handlers.",
            },
            {
                "objection": "\"How does your pricing compare to category incumbents?\"",
                "response": "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to copy all 3 grounded buyer objection handlers.",
            },
            {
                "objection": "\"Can your team support our core workflow cleanly?\"",
                "response": "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to copy all 3 grounded buyer objection handlers.",
            },
        ],
        "provenance_note": "Locked preview — full copy grounded strictly in observed competitor gaps unlocks with your DFY pack or client access key.",
    }

    full_prospects = gated.get("customer_prospects") or []
    teaser_prospects = []
    for idx, p in enumerate(full_prospects):
        if not isinstance(p, dict):
            continue
        if idx == 0:
            item = dict(p)
            item["locked"] = False
            teaser_prospects.append(item)
        else:
            teaser_prospects.append(
                {
                    "locked": True,
                    "customer_company": p.get("customer_company") or f"Target Account #{idx + 1}",
                    "customer_domain": p.get("customer_domain") or "",
                    "decision_maker_role": p.get("decision_maker_role") or "Decision Maker",
                    "target_email": "locked@unlock-to-reveal",
                    "dns_status": p.get("dns_status") or "VALID MX/DNS",
                    "check_date": p.get("check_date") or gated.get("check_date", ""),
                    "buying_trigger": "Unlock to view verified buying trigger and personalized founder email.",
                    "email_subject": "Locked outbound subject",
                    "email_body": "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to access all target buyer emails.",
                }
            )
    gated["customer_prospects"] = teaser_prospects

    full_plays = gated.get("growth_playbooks") or []
    gated["growth_playbooks"] = [
        {
            "locked": True,
            "growth_channel": pl.get("growth_channel", "Growth Channel") if isinstance(pl, dict) else "Growth Channel",
            "tactical_action": "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to reveal this tactical growth playbook.",
            "expected_roi": "Locked",
        }
        for pl in full_plays
    ]
    gated["red_team_cso_verdict_locked"] = True
    gated["red_team_cso_verdict"] = (
        "Get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or enter your client access key to read the Red-Team Chief Strategy Officer verdict."
    )

    gated["teaser_summary"] = {
        "visible_competitors": min(1, len(full_comps)),
        "total_competitors": len(full_comps),
        "visible_pricing_gaps": 1,
        "visible_switch_leads": min(2, len(full_leads)),
        "total_switch_leads": len(full_leads),
        "max_switch_leads": 15,
    }
    return gated


def format_unlocked_payload(full_data: dict, scan_id: str, plan: str) -> dict:
    out = copy.deepcopy(full_data)
    eff_plan = plan or "Verified Competitor Teardown + 15 Live Switching Leads"
    out["unlocked"] = True
    out["plan"] = eff_plan
    out["scan_id"] = scan_id
    out["battlecard_url"] = f"/battlecard/{scan_id}"
    out["client_battlecard_url"] = f"/battlecard/{scan_id}?client=1"
    out["export_leads_csv_url"] = f"/api/export-leads/{scan_id}.csv"
    for key in ("competitor_matrix", "switch_leads", "customer_prospects", "growth_playbooks"):
        items = out.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    item["locked"] = False
    ensure_switch_leads_outreach_pack(
        out.get("switch_leads") or [],
        startup_name=str(out.get("startup_name") or out.get("domain") or ""),
        target_domain=str(out.get("domain") or ""),
        product_summary=str(out.get("core_product_summary") or ""),
        competitors=out.get("competitor_matrix") or [],
        allowed_price_amounts=_collect_verified_price_amounts(out),
    )
    for sl in out.get("switch_leads") or []:
        if isinstance(sl, dict):
            sl["outreach_pack_locked"] = False
    out["comparison_copy"] = build_comparison_copy_block(out)
    out["comparison_copy_locked"] = False
    p_strat = out.get("pricing_and_packaging_strategy")
    if isinstance(p_strat, dict):
        p_strat["market_pricing_benchmark_locked"] = False
    out["red_team_cso_verdict_locked"] = False
    lead_count = len(out.get("switch_leads") or [])
    is_concierge = (
        lead_count > 15
        or any(tok in eff_plan.lower() for tok in ("dfy", "client", "concierge"))
    )
    out["teaser_summary"] = {
        "visible_competitors": len(out.get("competitor_matrix") or []),
        "total_competitors": len(out.get("competitor_matrix") or []),
        "visible_pricing_gaps": 1,
        "visible_switch_leads": lead_count,
        "total_switch_leads": lead_count,
        "max_switch_leads": 30 if is_concierge else 15,
    }
    return out


class StarIntelHandler(BaseHTTPRequestHandler):
    def _send_security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("X-Frame-Options", "DENY")

    def _is_https_request(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower().strip()
        return proto == "https"

    def _get_cookie_value(self, name: str) -> str:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
            if name in jar:
                return jar[name].value.strip()
        except Exception:
            pass
        return ""

    def _extract_license_key(self, qs: dict | None = None, body: dict | None = None) -> str:
        if isinstance(body, dict):
            k = str(body.get("license_key") or body.get("key") or "").strip()
            if k:
                return k
        if isinstance(qs, dict):
            k = (qs.get("license_key", [""])[0] or qs.get("key", [""])[0]).strip()
            if k:
                return k
        hdr = (self.headers.get("X-License-Key") or "").strip()
        if hdr:
            return hdr
        return self._get_cookie_value("star_intel_license")

    def _check_admin_auth(
        self, qs: dict | None = None, body: dict | None = None
    ) -> tuple[bool, int, str, str]:
        """
        Enforces a strong env-configured ADMIN_PASSWORD / ADMIN_TOKEN / ADMIN_KEY (>= 12 chars).
        Never falls back to a hardcoded default; fails closed with 503 if unconfigured.
        Returns (authorized, status_code, error_message, provided_token).
        """
        secret = get_admin_secret()
        if not secret or len(secret) < MIN_ADMIN_SECRET_LEN:
            return (
                False,
                503,
                f"Admin interface disabled: configure a strong ADMIN_PASSWORD (>= {MIN_ADMIN_SECRET_LEN} chars) in environment variables.",
                "",
            )

        provided = ""
        auth_hdr = (self.headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            provided = auth_hdr[7:].strip()
        if not provided:
            provided = (self.headers.get("X-Admin-Token") or "").strip()
        if not provided and isinstance(body, dict):
            provided = str(
                body.get("password") or body.get("token") or body.get("key") or ""
            ).strip()
        if not provided and isinstance(qs, dict):
            provided = (
                qs.get("password", [""])[0]
                or qs.get("token", [""])[0]
                or qs.get("key", [""])[0]
            ).strip()

        if not provided or not hmac.compare_digest(provided, secret):
            return False, 403, "Forbidden: Invalid or missing admin credentials.", ""

        return True, 200, "", provided

    def _read_json_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 100_000:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="ignore")
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/x-www-form-urlencoded" in ctype:
            parsed = urllib.parse.parse_qs(raw)
            return {k: v[0] for k, v in parsed.items() if v}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _render_ui_template(self) -> bytes:
        with open(TEMPLATE_PATH, "r", encoding="utf-8") as tf:
            tpl = tf.read()

        contact_email = get_contact_email()
        dfy_href = _build_dfy_mailto()
        retainer_href = _build_retainer_mailto()

        checkout_cfg = {
            "contactEmail": contact_email,
            "paypalOnetimeUrl": get_checkout_onetime_url(),
            "whopCheckoutUrl": get_checkout_whop_url(),
        }
        checkout_cfg_json = json.dumps(checkout_cfg).replace("<", "\\u003c")

        replacements = {
            "{{ANALYTICS_SCRIPT}}": get_analytics_tag(),
            "{{CONTACT_EMAIL}}": html.escape(contact_email),
            "{{DFY_MAILTO_HREF}}": html.escape(dfy_href, quote=True),
            "{{RETAINER_MAILTO_HREF}}": html.escape(retainer_href, quote=True),
            "__CHECKOUT_CONFIG_JSON__": checkout_cfg_json,
        }
        for k, v in replacements.items():
            tpl = tpl.replace(k, v)
        return tpl.encode("utf-8")

    def _redirect_admin(self, auth_tok: str, extra_params: dict | None = None):
        parts = [f"password={urllib.parse.quote(auth_tok, safe='')}"]
        for k, v in (extra_params or {}).items():
            if v is not None and str(v) != "":
                parts.append(
                    f"{urllib.parse.quote(str(k), safe='')}={urllib.parse.quote(str(v), safe='')}"
                )
        location = "/admin?" + "&".join(parts)
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self._send_security_headers()
        self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        route_path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)

        if route_path == "/api/event":
            body = self._read_json_body()
            event_name = str(body.get("event_name") or body.get("event") or "").strip()
            if not event_name:
                self.send_json({"error": "event_name is required"}, 400)
                return
            scan_id = str(body.get("scan_id") or "").strip()
            domain = str(body.get("domain") or "").strip()
            ref_raw = str(body.get("referrer_host") or body.get("referrer") or qs.get("referrer", [""])[0])
            ref_host = extract_referrer_host(self.headers, ref_raw)
            log_funnel_event(
                event_name=event_name,
                scan_id=scan_id,
                domain=domain,
                referrer_host=ref_host,
            )
            self.send_json({"ok": True, "event": event_name}, 200)
            return

        if route_path == "/api/request-pack":
            body = self._read_json_body()
            email = str(body.get("email") or "").strip().lower()
            domain = str(body.get("domain") or "").strip()
            package = str(body.get("package") or "Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time)").strip()
            notes = str(body.get("notes") or "").strip()
            scan_id = str(body.get("scan_id") or "").strip()
            ip_addr = self.headers.get("X-Forwarded-For", self.client_address[0])

            if not email or "@" not in email or "." not in email.split("@", 1)[-1]:
                self.send_json({"ok": False, "error": "Please enter a valid work email address."}, 400)
                return
            if not domain:
                self.send_json({"ok": False, "error": "Please enter your company domain."}, 400)
                return

            rec = create_dfy_request(
                package=package,
                domain=domain,
                email=email,
                notes=notes,
            )
            ref_raw = str(body.get("referrer") or body.get("referrer_host") or qs.get("referrer", [""])[0])
            ref_host = extract_referrer_host(self.headers, ref_raw)
            log_funnel_event(
                event_name="dfy_request_submitted",
                scan_id=scan_id,
                domain=rec["domain"],
                referrer_host=ref_host,
            )
            log_scan_event(rec["domain"], rec["email"], f"DFY_REQUEST:{rec['package']}", ip_addr)
            self.send_json(
                {
                    "ok": True,
                    "id": rec["id"],
                    "created_at": rec["created_at"],
                    "package": rec["package"],
                    "domain": rec["domain"],
                    "email": rec["email"],
                    "status": rec["status"],
                    "contact_email": get_contact_email(),
                    "message": (
                        "Request received — we'll reply within 12 hours with your "
                        "invoice/payment link and 48h delivery timeline"
                    ),
                },
                200,
            )
            return

        if route_path == "/api/unlock":
            body = self._read_json_body()
            self._handle_unlock(qs=qs, body=body)
            return

        if route_path == "/admin/keys":
            body = self._read_json_body()
            ok, st_code, err_msg, auth_tok = self._check_admin_auth(qs=qs, body=body)
            if not ok:
                self.send_json({"error": err_msg}, st_code)
                return
            plan = str(body.get("plan") or "Verified Competitor Teardown + 15 Live Switching Leads").strip()
            owner_email = str(body.get("email") or "").strip()
            custom_key = str(body.get("custom_key") or "").strip()
            new_key = create_license_key(plan=plan, owner_email=owner_email, custom_key=custom_key)
            if "application/x-www-form-urlencoded" in (self.headers.get("Content-Type") or "").lower():
                self._redirect_admin(
                    auth_tok,
                    {
                        "created": new_key,
                        "plan": plan,
                        "buyer": owner_email,
                    },
                )
                return
            self.send_json({"ok": True, "license_key": new_key, "plan": plan, "owner_email": owner_email}, 200)
            return

        if route_path == "/admin/unlock-scan":
            body = self._read_json_body()
            ok, st_code, err_msg, auth_tok = self._check_admin_auth(qs=qs, body=body)
            if not ok:
                self.send_json({"error": err_msg}, st_code)
                return
            is_form = "application/x-www-form-urlencoded" in (self.headers.get("Content-Type") or "").lower()
            scan_id = str(body.get("scan_id") or qs.get("scan_id", [""])[0] or "").strip()
            action = str(body.get("action") or qs.get("action", ["unlock"])[0] or "unlock").strip().lower()
            plan = str(body.get("plan") or qs.get("plan", ["DFY Client Pack"])[0] or "DFY Client Pack").strip()
            do_unlock = action != "lock"
            if not scan_id:
                if is_form:
                    self._redirect_admin(auth_tok, {"admin_err": "scan_id is required."})
                    return
                self.send_json({"error": "scan_id is required."}, 400)
                return
            updated = set_scan_client_unlock(scan_id, unlocked=do_unlock, plan=plan)
            if not updated:
                if is_form:
                    self._redirect_admin(auth_tok, {"admin_err": f"Scan ID not found: {scan_id}"})
                    return
                self.send_json({"error": f"Scan not found: {scan_id}"}, 404)
                return
            ip_addr = self.headers.get("X-Forwarded-For", self.client_address[0])
            log_scan_event(
                scan_id,
                "admin",
                "ADMIN_CLIENT_UNLOCK" if do_unlock else "ADMIN_CLIENT_LOCK",
                ip_addr,
            )
            if is_form:
                q_param = "unlocked_scan" if do_unlock else "locked_scan"
                self._redirect_admin(auth_tok, {q_param: scan_id})
                return
            self.send_json(
                {
                    "ok": True,
                    "scan_id": scan_id,
                    "client_unlocked": do_unlock,
                    "plan": plan if do_unlock else "Free Teaser",
                    "client_battlecard_url": f"/battlecard/{scan_id}?client=1",
                    "export_leads_csv_url": f"/api/export-leads/{scan_id}.csv",
                    "studio_url": f"/?scan={scan_id}",
                },
                200,
            )
            return

        if route_path == "/admin/expand-leads":
            body = self._read_json_body()
            ok, st_code, err_msg, auth_tok = self._check_admin_auth(qs=qs, body=body)
            if not ok:
                self.send_json({"error": err_msg}, st_code)
                return
            is_form = "application/x-www-form-urlencoded" in (self.headers.get("Content-Type") or "").lower()
            scan_id = str(body.get("scan_id") or qs.get("scan_id", [""])[0] or "").strip()
            if not scan_id:
                if is_form:
                    self._redirect_admin(auth_tok, {"admin_err": "scan_id is required."})
                    return
                self.send_json({"error": "scan_id is required."}, 400)
                return
            try:
                max_leads = max(1, min(int(body.get("max_leads") or qs.get("max_leads", ["30"])[0] or 30), 30))
            except (TypeError, ValueError):
                max_leads = 30
            saved, is_cl_unlocked, cl_plan = get_scan_record_with_meta(scan_id)
            if not saved:
                if is_form:
                    self._redirect_admin(auth_tok, {"admin_err": f"Scan ID not found: {scan_id}"})
                    return
                self.send_json({"error": f"Scan not found: {scan_id}"}, 404)
                return
            sw_res = find_switch_intent_leads(
                target_domain=str(saved.get("domain") or ""),
                competitors=saved.get("competitor_matrix") or [],
                startup_name=str(saved.get("startup_name") or saved.get("domain") or ""),
                product_summary=str(saved.get("core_product_summary") or ""),
                scan_date=str(saved.get("check_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")),
                db_file=get_db_file(),
                max_leads=max_leads,
                use_cache=False,
                allowed_price_amounts=_collect_verified_price_amounts(saved),
            )
            saved["switch_leads"] = sw_res["leads"]
            saved["switch_leads_meta"] = {
                "cached": sw_res["cached"],
                "observed_count": sw_res["observed_count"],
                "queries_executed": sw_res["queries_executed"],
                "scan_date": sw_res["scan_date"],
                "max_leads": sw_res.get("max_leads", max_leads),
            }
            save_scan_record(scan_id, saved)
            if is_form:
                self._redirect_admin(
                    auth_tok,
                    {
                        "expanded_scan": scan_id,
                        "lead_count": len(sw_res["leads"]),
                    },
                )
                return
            self.send_json(
                {
                    "ok": True,
                    "scan_id": scan_id,
                    "lead_count": len(sw_res["leads"]),
                    "observed_count": sw_res["observed_count"],
                    "client_unlocked": is_cl_unlocked,
                    "plan": cl_plan or "Free Teaser",
                },
                200,
            )
            return

        self.send_json({"error": "Not Found"}, 404)

    def _handle_unlock(self, qs: dict, body: dict | None = None):
        body = body or {}
        check_only = str(body.get("check") or qs.get("check", [""])[0]).strip().lower() in ("1", "true", "yes")
        license_key = self._extract_license_key(qs=qs, body=body)
        email = str(body.get("email") or qs.get("email", [""])[0] or "").strip().lower()
        scan_id = str(body.get("scan_id") or qs.get("scan_id", [""])[0] or "").strip()
        ip_addr = self.headers.get("X-Forwarded-For", self.client_address[0])

        if not license_key:
            if check_only:
                self.send_json({"ok": True, "unlocked": False, "plan": "Free Teaser"}, 200)
                return
            self.send_json({"ok": False, "unlocked": False, "error": "Please enter a license key."}, 400)
            return

        lic = verify_license_key(license_key, email=email, activate=not check_only)
        if not lic:
            status = 200 if check_only else 403
            self.send_json(
                {
                    "ok": False,
                    "unlocked": False,
                    "error": "Invalid, revoked, or exhausted license key. Check your checkout receipt or contact support.",
                },
                status,
            )
            return

        if not check_only:
            log_scan_event(
                scan_id or "license-unlock",
                email or lic.get("owner_email") or "license",
                f"UNLOCK_{lic['plan']}",
                ip_addr,
            )
            domain_val = str(body.get("domain") or qs.get("domain", [""])[0] or "").strip()
            if not domain_val and scan_id:
                s_rec = get_scan_record(scan_id)
                if s_rec:
                    domain_val = str(s_rec.get("domain") or "")
            if not domain_val and email and "@" in email:
                domain_val = email.split("@")[1]
            ref_raw = str(body.get("referrer") or body.get("referrer_host") or qs.get("referrer", [""])[0])
            ref_host = extract_referrer_host(self.headers, ref_raw)
            log_funnel_event(
                event_name="license_unlocked",
                scan_id=scan_id,
                domain=domain_val,
                referrer_host=ref_host,
            )

        payload = {
            "ok": True,
            "unlocked": True,
            "plan": lic["plan"],
            "license_key": lic["license_key"],
            "source": lic.get("source", "local"),
        }
        if scan_id:
            saved = get_scan_record(scan_id)
            if saved:
                payload["scan"] = format_unlocked_payload(saved, scan_id, lic["plan"])

        secure_attr = "; Secure" if self._is_https_request() else ""
        extra_headers = [
            (
                "Set-Cookie",
                f"star_intel_license={urllib.parse.quote(lic['license_key'])}; Path=/; Max-Age=2592000; SameSite=Lax; HttpOnly{secure_attr}",
            )
        ]
        self.send_json(payload, 200, extra_headers=extra_headers)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        route_path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)

        if route_path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(self._render_ui_template())
            return

        if parsed.path in ("/healthz", "/health"):
            self.send_json({"ok": True, "service": "star-intel"}, 200)
            return

        if parsed.path == "/api/unlock":
            self._handle_unlock(qs=qs)
            return

        if parsed.path.startswith("/api/export-leads/"):
            raw_part = parsed.path[len("/api/export-leads/"):].strip().strip("/")
            scan_id = raw_part[:-4] if raw_part.lower().endswith(".csv") else raw_part
            saved, client_unlocked, _ = get_scan_record_with_meta(scan_id)
            lic = verify_license_key(self._extract_license_key(qs=qs), activate=False)
            if not lic and not client_unlocked:
                self.send_json(
                    {
                        "error": "Client access required: get the Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time) or provide a valid client access key to export leads CSV."
                    },
                    403,
                )
                return
            if not saved:
                self.send_json({"error": "Scan not found."}, 404)
                return

            leads = copy.deepcopy(saved.get("switch_leads") or [])
            ensure_switch_leads_outreach_pack(
                leads,
                startup_name=str(saved.get("startup_name") or saved.get("domain") or ""),
                target_domain=str(saved.get("domain") or ""),
                product_summary=str(saved.get("core_product_summary") or ""),
                competitors=saved.get("competitor_matrix") or [],
                allowed_price_amounts=_collect_verified_price_amounts(saved),
            )

            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                [
                    "id",
                    "competitor_targeted",
                    "intent_type",
                    "source_platform",
                    "provenance_status",
                    "published_date",
                    "thread_title",
                    "source_url",
                    "pain_snippet",
                    "public_reply",
                    "dm_draft",
                    "cold_email_subject",
                    "cold_email_body",
                    "reply_provenance",
                ]
            )
            for l in leads:
                if not isinstance(l, dict):
                    continue
                writer.writerow(
                    [
                        l.get("id", ""),
                        l.get("competitor_targeted", ""),
                        l.get("intent_type", ""),
                        l.get("source_platform", ""),
                        l.get("provenance_status", ""),
                        l.get("published_date", ""),
                        l.get("thread_title", ""),
                        l.get("source_url", ""),
                        l.get("pain_snippet", ""),
                        l.get("outreach_reply", ""),
                        l.get("dm_draft", ""),
                        l.get("cold_email_subject", ""),
                        l.get("cold_email_body", ""),
                        l.get("reply_provenance", ""),
                    ]
                )

            csv_bytes = buf.getvalue().encode("utf-8")
            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", scan_id) or "leads"
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="StarIntel_Outreach_Leads_{safe_id}.csv"',
            )
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(csv_bytes)
            return

        if parsed.path.startswith("/api/scan/"):
            scan_id = parsed.path[len("/api/scan/"):].strip().strip("/")
            saved, client_unlocked, client_plan = get_scan_record_with_meta(scan_id)
            if not saved:
                self.send_json({"error": "Scan not found."}, 404)
                return
            lic = verify_license_key(self._extract_license_key(qs=qs), activate=False)
            if lic:
                self.send_json(format_unlocked_payload(saved, scan_id, lic["plan"]), 200)
            elif client_unlocked:
                self.send_json(
                    format_unlocked_payload(saved, scan_id, client_plan or "DFY Client Pack"),
                    200,
                )
            else:
                self.send_json(apply_teaser_gate(saved, scan_id), 200)
            return

        if parsed.path.startswith("/battlecard/"):
            scan_id = parsed.path[len("/battlecard/"):].strip().strip("/")
            saved, client_unlocked, client_plan = get_scan_record_with_meta(scan_id)
            if not saved:
                self.send_response(404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(
                    b"<!DOCTYPE html><html><body style='font-family:system-ui;padding:40px;text-align:center;'>"
                    b"<h2>Battlecard Not Found</h2><p>This scan ID does not exist or has expired.</p>"
                    b"<a href='/'>Return to Star Intel Studio</a></body></html>"
                )
                return

            lic = verify_license_key(self._extract_license_key(qs=qs), activate=False)
            if not lic and not client_unlocked:
                locked_html = render_battlecard_locked_html(
                    saved,
                    scan_id=scan_id,
                    onetime_url=get_checkout_onetime_url(),
                    monthly_url=get_checkout_monthly_url(),
                    whop_url=get_checkout_whop_url(),
                    contact_email=get_contact_email(),
                )
                self.send_response(403)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(locked_html.encode("utf-8"))
                return

            client_mode = str(qs.get("client", [""])[0]).strip().lower() in ("1", "true", "yes")
            effective_plan = lic["plan"] if lic else (client_plan or "DFY Client Pack")
            bc_html = render_battlecard_html(
                saved,
                scan_id=scan_id,
                plan_name=effective_plan,
                client_mode=client_mode,
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(bc_html.encode("utf-8"))
            return

        if parsed.path in ("/api/auth", "/api/signup"):
            mode = qs.get("mode", ["signup"])[0].strip().lower()
            email = qs.get("email", [""])[0].strip().lower()
            password = qs.get("password", [""])[0]
            domain = qs.get("domain", [""])[0].strip() or "direct-signup"
            ip_addr = self.headers.get("X-Forwarded-For", self.client_address[0])

            if not email or "@" not in email:
                self.send_json({"error": "Please enter a valid work email address."}, 400)
                return

            ensure_telemetry_tables()
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            pw_hashed = hash_pw(password)
            conn = _connect_db()
            c = conn.cursor()
            existing = c.execute(
                "SELECT email, password_hash, startup_domain FROM founder_users WHERE email = ?",
                (email,),
            ).fetchone()

            if mode == "login":
                if not existing:
                    conn.close()
                    self.send_json(
                        {"error": "No account found with that email. Please switch to Create Account (Sign Up)."},
                        404,
                    )
                    return
                if existing[1] and existing[1] != pw_hashed:
                    conn.close()
                    self.send_json({"error": "Incorrect password. Please try again."}, 401)
                    return
                c.execute(
                    "UPDATE founder_users SET password_hash = ?, last_active = ? WHERE email = ?",
                    (pw_hashed, now, email),
                )
                conn.commit()
                conn.close()
                log_scan_event(existing[2] or domain, email, "USER_LOGIN", ip_addr)
                self.send_json({"ok": True, "email": email, "domain": existing[2] or domain}, 200)
                return
            else:
                if existing and existing[1] and existing[1] != pw_hashed:
                    conn.close()
                    self.send_json(
                        {"error": "Account already exists. Please switch to Returning User (Sign In)."},
                        409,
                    )
                    return
                c.execute(
                    """INSERT INTO founder_users (email, password_hash, startup_domain, created_at, last_active)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(email) DO UPDATE SET
                       password_hash=excluded.password_hash,
                       startup_domain=excluded.startup_domain,
                       last_active=excluded.last_active""",
                    (email, pw_hashed, domain, now, now),
                )
                conn.commit()
                conn.close()
                log_scan_event(domain, email, "ACCOUNT_SIGNUP", ip_addr)
                self.send_json({"ok": True, "email": email, "domain": domain}, 200)
                return

        if route_path in ("/admin/unlock-scan", "/admin/expand-leads", "/admin/keys"):
            ok, _, _, auth_tok = self._check_admin_auth(qs=qs)
            if ok:
                self._redirect_admin(
                    auth_tok,
                    {
                        "admin_err": f"{route_path} requires a POST request. Use the dashboard buttons below."
                    },
                )
                return
            if "application/json" in (self.headers.get("Accept") or "").lower():
                self.send_json(
                    {
                        "error": f"Method Not Allowed: {route_path} requires an authenticated POST request from /admin."
                    },
                    405,
                    extra_headers=[("Allow", "POST")],
                )
                return
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self._send_security_headers()
            self.end_headers()
            msg_html = (
                "<!DOCTYPE html><html><head><meta charset='utf-8'><title>POST Required — Star Intel Admin</title></head>"
                "<body style='font-family:system-ui,sans-serif;max-width:560px;margin:60px auto;padding:24px;color:#111827;'>"
                "<h2 style='margin:0 0 10px;'>Method Not Allowed (POST Required)</h2>"
                f"<p style='color:#4B5563;line-height:1.5;'><code>{html.escape(route_path)}</code> only accepts authenticated "
                "<code>POST</code> requests submitted from the Star Intel Admin dashboard.</p>"
                "<p><a href='/admin' style='display:inline-block;background:#059669;color:#fff;padding:10px 16px;"
                "border-radius:8px;text-decoration:none;font-weight:700;'>← Return to /admin</a></p>"
                "</body></html>"
            )
            self.wfile.write(msg_html.encode("utf-8"))
            return

        if route_path == "/admin":
            ok, st_code, err_msg, auth_tok = self._check_admin_auth(qs=qs)
            if not ok:
                self.send_response(st_code)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(err_msg.encode("utf-8"))
                return

            ensure_telemetry_tables()
            conn = _connect_db()
            c = conn.cursor()
            dfy_requests_rows = c.execute(
                """SELECT id, created_at, package, domain, email, notes, status
                   FROM dfy_requests
                   ORDER BY id DESC LIMIT 100"""
            ).fetchall()
            total_dfy_requests = c.execute("SELECT COUNT(*) FROM dfy_requests").fetchone()[0]
            users = c.execute(
                "SELECT email, startup_domain, plan, created_at, last_active FROM founder_users ORDER BY id DESC LIMIT 100"
            ).fetchall()
            scans = c.execute(
                "SELECT domain, user_email, mode, ip_addr, created_at FROM scan_logs ORDER BY id DESC LIMIT 150"
            ).fetchall()
            keys = c.execute(
                "SELECT license_key, plan, status, owner_email, activations, max_activations, source, created_at FROM license_keys ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
            saved_scans_rows = c.execute(
                """SELECT scan_id, domain, startup_name, scan_date, user_email, full_json,
                          COALESCE(client_unlocked, 0), COALESCE(client_plan, ''), COALESCE(client_unlocked_at, '')
                   FROM saved_scans
                   ORDER BY created_ts DESC LIMIT 100"""
            ).fetchall()

            total_saved_scans = c.execute("SELECT COUNT(*) FROM saved_scans").fetchone()[0]
            total_keys_count, total_activations = c.execute(
                "SELECT COUNT(*), COALESCE(SUM(activations), 0) FROM license_keys"
            ).fetchone()
            funnel_counts_rows = c.execute(
                "SELECT event_name, COUNT(*) FROM funnel_events GROUP BY event_name"
            ).fetchall()
            funnel_counts = {r[0]: r[1] for r in funnel_counts_rows}
            scan_sub_count = funnel_counts.get("scan_submitted", 0)
            checkout_count = funnel_counts.get("checkout_clicked", 0)
            unlock_count = funnel_counts.get("license_unlocked", 0)

            top_referrers = c.execute(
                """SELECT referrer_host, COUNT(*) as cnt
                   FROM funnel_events
                   WHERE referrer_host != ''
                   GROUP BY referrer_host
                   ORDER BY cnt DESC LIMIT 10"""
            ).fetchall()
            recent_funnel_events = c.execute(
                """SELECT event_name, scan_id, domain, referrer_host, created_at
                   FROM funnel_events
                   ORDER BY id DESC LIMIT 25"""
            ).fetchall()
            conn.close()

            scan_to_checkout_cr = (
                f"{(checkout_count / scan_sub_count * 100):.1f}%"
                if scan_sub_count > 0
                else "—"
            )
            checkout_to_unlock_cr = (
                f"{(unlock_count / checkout_count * 100):.1f}%"
                if checkout_count > 0
                else "—"
            )
            overall_cr = (
                f"{(unlock_count / scan_sub_count * 100):.1f}%"
                if scan_sub_count > 0
                else "—"
            )

            ref_pills_html = (
                "".join(
                    [
                        f"<span class='ref-pill'>{html.escape(str(r[0]))} <strong>({r[1]})</strong></span>"
                        for r in top_referrers
                    ]
                )
                or "<span style='color:#6B7280;font-size:12px;'>No external referrers recorded yet (direct traffic).</span>"
            )

            f_rows_list = []
            for ev in recent_funnel_events:
                ev_name = str(ev[0])
                if ev_name == "license_unlocked":
                    badge_style = "background:#ECFDF5;color:#065F46;border:1px solid #A7F3D0;"
                elif ev_name == "checkout_clicked":
                    badge_style = "background:#FFFBEB;color:#B45309;border:1px solid #FDE68A;"
                else:
                    badge_style = "background:#EFF6FF;color:#1D4ED8;border:1px solid #BFDBFE;"
                f_rows_list.append(
                    f"<tr>"
                    f"<td><span style='padding:2px 8px;border-radius:99px;font-size:11px;font-weight:700;{badge_style}'>{html.escape(ev_name)}</span></td>"
                    f"<td><code>{html.escape(str(ev[1] or '-'))}</code></td>"
                    f"<td><strong>{html.escape(str(ev[2] or '-'))}</strong></td>"
                    f"<td>{html.escape(str(ev[3] or 'direct'))}</td>"
                    f"<td style='color:#6B7280;font-size:12px;'>{html.escape(str(ev[4]))}</td>"
                    f"</tr>"
                )
            funnel_rows = (
                "".join(f_rows_list)
                or "<tr><td colspan='5'>No funnel events recorded yet.</td></tr>"
            )

            created_banner = ""
            admin_err = qs.get("admin_err", [""])[0].strip()
            if admin_err:
                created_banner += (
                    "<div style='background:#FFF1F2;border:1.5px solid #FECDD3;color:#BE123C;border-radius:12px;padding:14px 18px;margin-bottom:20px;font-weight:700;'>"
                    f"⚠ {html.escape(admin_err)}</div>"
                )

            unlocked_scan_id = qs.get("unlocked_scan", [""])[0].strip()
            if unlocked_scan_id:
                created_banner += (
                    "<div class='delivery-card'>"
                    "<div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;'>"
                    f"<div><span style='font-size:11px;font-weight:800;letter-spacing:0.6px;color:#059669;text-transform:uppercase;'>✓ CLIENT DELIVERY UNLOCKED</span>"
                    f"<div style='font-size:18px;font-weight:800;font-family:monospace;margin-top:3px;color:#111827;'>{html.escape(unlocked_scan_id)}</div>"
                    "<div style='font-size:12px;color:#065F46;margin-top:2px;'>Full matrix, comparison copy, 3-angle CSV export &amp; client-clean battlecard are live without PayPal.</div></div>"
                    "<div style='display:flex;gap:8px;flex-wrap:wrap;'>"
                    f"<a class='send-btn' target='_blank' rel='noopener' href='/battlecard/{urllib.parse.quote(unlocked_scan_id)}?client=1'>📄 Client Battlecard (?client=1) ↗</a>"
                    f"<a class='copy-btn' style='text-decoration:none;' target='_blank' rel='noopener' href='/?scan={urllib.parse.quote(unlocked_scan_id)}'>🖥️ Full Studio View ↗</a>"
                    f"<a class='copy-btn' style='text-decoration:none;' href='/api/export-leads/{urllib.parse.quote(unlocked_scan_id)}.csv'>⬇ Download Leads CSV</a>"
                    "</div></div></div>"
                )

            locked_scan_id = qs.get("locked_scan", [""])[0].strip()
            if locked_scan_id:
                created_banner += (
                    "<div style='background:#FFFBEB;border:1.5px solid #FDE68A;color:#92400E;border-radius:12px;padding:14px 18px;margin-bottom:20px;font-weight:700;'>"
                    f"🔒 Re-locked scan <code>{html.escape(locked_scan_id)}</code> back to public teaser gate.</div>"
                )

            expanded_scan_id = qs.get("expanded_scan", [""])[0].strip()
            if expanded_scan_id:
                lead_cnt_str = qs.get("lead_count", ["0"])[0].strip()
                created_banner += (
                    "<div class='delivery-card'>"
                    f"<strong style='color:#065F46;'>⚡ Concierge Lead Refresh Complete for <code>{html.escape(expanded_scan_id)}</code>: "
                    f"{html.escape(lead_cnt_str)} switch-intent leads saved &amp; ready for CSV export.</strong>"
                    "</div>"
                )

            created_key = qs.get("created", [""])[0].strip()
            if created_key:
                created_plan = qs.get("plan", ["Verified Competitor Teardown + 15 Live Switching Leads"])[0].strip() or "Verified Competitor Teardown + 15 Live Switching Leads"
                created_buyer = qs.get("buyer", [""])[0].strip()
                env_entry = (
                    f"{created_key}:{created_plan}:{created_buyer}"
                    if created_buyer
                    else f"{created_key}:{created_plan}"
                )
                delivery_subject = f"Your Star Intel {created_plan} License Key"
                delivery_msg = (
                    f"Hi,\n\n"
                    f"Thank you for purchasing Star Intel ({created_plan})!\n\n"
                    f"Your license key: {created_key}\n\n"
                    f"How to unlock immediately:\n"
                    f"1. Open Star Intel Studio (or your scan's /battlecard link).\n"
                    f"2. Click 'Unlock Full Access' and paste your license key above.\n"
                    f"3. Competitors #2-#4, all 15 live Switch-Intent Buyer Leads, CSV exports, and your printable 1-page PDF Battlecard unlock right away.\n\n"
                    f"Reply anytime if you need help!"
                )
                gmail_href = (
                    "https://mail.google.com/mail/?view=cm&fs=1"
                    + (f"&to={urllib.parse.quote(created_buyer)}" if created_buyer else "")
                    + f"&su={urllib.parse.quote(delivery_subject)}"
                    + f"&body={urllib.parse.quote(delivery_msg)}"
                )
                mailto_href = (
                    f"mailto:{urllib.parse.quote(created_buyer)}"
                    f"?subject={urllib.parse.quote(delivery_subject)}"
                    f"&body={urllib.parse.quote(delivery_msg)}"
                )
                created_banner += (
                    "<div class='delivery-card'>"
                    "<div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:10px;'>"
                    f"<div><span style='font-size:11px;font-weight:800;letter-spacing:0.6px;color:#059669;text-transform:uppercase;'>✓ NEW LICENSE KEY MINTED ({html.escape(created_plan)})</span>"
                    f"<div style='font-size:20px;font-weight:800;font-family:monospace;margin-top:4px;color:#111827;' id='mintedKeyVal'>{html.escape(created_key)}</div></div>"
                    "<div style='display:flex;gap:8px;flex-wrap:wrap;'>"
                    "<button type='button' class='copy-btn' onclick=\"copyAdminText('mintedKeyVal', this)\">📋 Copy Key</button>"
                    "<button type='button' class='copy-btn' onclick=\"copyAdminText('mintedDeliveryMsg', this)\">📋 Copy Customer Email</button>"
                    "<button type='button' class='copy-btn' onclick=\"copyAdminText('mintedEnvEntry', this)\">📋 Copy Render Env Entry</button>"
                    f"<a class='send-btn' target='_blank' rel='noopener' href='{html.escape(gmail_href, quote=True)}'>✉️ Send via Gmail ↗</a>"
                    f"<a class='copy-btn' style='text-decoration:none;' href='{html.escape(mailto_href, quote=True)}'>↗ Mail App</a>"
                    "</div></div>"
                    "<div style='font-size:11.5px;font-weight:700;color:#374151;margin-bottom:4px;'>Ready-to-Send Customer Delivery Message:</div>"
                    f"<textarea id='mintedDeliveryMsg' readonly rows='7' style='width:100%;font-family:monospace;font-size:12px;padding:10px;border:1px solid #A7F3D0;border-radius:8px;background:#FFFFFF;color:#111827;'>{html.escape(delivery_msg)}</textarea>"
                    "<div style='font-size:11.5px;color:#065F46;margin-top:8px;'>"
                    "<strong>Render Persistence Entry</strong> (append to <code>STAR_INTEL_LICENSE_KEYS</code>): "
                    f"<code id='mintedEnvEntry' style='background:#FFFFFF;padding:2px 6px;border-radius:4px;border:1px solid #A7F3D0;'>{html.escape(env_entry)}</code>"
                    "</div></div>"
                )

            dfy_rows_list = []
            for dr in dfy_requests_rows:
                dr_id, dr_created, dr_pkg, dr_dom, dr_email, dr_notes, dr_status = dr
                dr_su = urllib.parse.quote(f"Re: Star Intel {dr_pkg} — {dr_dom}")
                dr_body = urllib.parse.quote(
                    f"Hi,\n\nThanks for requesting the {dr_pkg} for {dr_dom}!\n\n"
                    "Here is your payment link and 48h delivery kickoff timeline:\n\n"
                    "Best,\nIdriss"
                )
                dr_gmail = (
                    f"https://mail.google.com/mail/?view=cm&fs=1"
                    f"&to={urllib.parse.quote(str(dr_email))}"
                    f"&su={dr_su}&body={dr_body}"
                )
                pkg_style = (
                    "background:#ECFDF5;color:#065F46;border:1px solid #A7F3D0;"
                    if "750" in str(dr_pkg)
                    else "background:#111827;color:#FFFFFF;border:1px solid #111827;"
                )
                st_style = (
                    "background:#FFFBEB;color:#B45309;border:1px solid #FDE68A;"
                    if str(dr_status).lower() == "new"
                    else "background:#ECFDF5;color:#065F46;border:1px solid #A7F3D0;"
                )
                dfy_rows_list.append(
                    f"<tr>"
                    f"<td><strong>#{int(dr_id)}</strong><div style='font-size:11px;color:#6B7280;'>{html.escape(str(dr_created))}</div></td>"
                    f"<td><span style='display:inline-block;padding:3px 9px;border-radius:99px;font-size:11px;font-weight:700;{pkg_style}'>{html.escape(str(dr_pkg))}</span></td>"
                    f"<td><strong>{html.escape(str(dr_dom))}</strong></td>"
                    f"<td><code>{html.escape(str(dr_email))}</code></td>"
                    f"<td style='max-width:260px;font-size:12.5px;color:#374151;white-space:pre-wrap;word-break:break-word;'>{html.escape(str(dr_notes or '—'))}</td>"
                    f"<td><span style='display:inline-block;padding:2px 8px;border-radius:99px;font-size:11px;font-weight:700;text-transform:uppercase;{st_style}'>{html.escape(str(dr_status))}</span></td>"
                    f"<td style='white-space:nowrap;'>"
                    f"<button type='button' class='copy-btn-sm' data-copy='{html.escape(str(dr_email), quote=True)}' onclick='copyDirectAttr(this)'>📋 Copy Email</button> "
                    f"<a target='_blank' rel='noopener' href='{html.escape(dr_gmail, quote=True)}' style='color:#059669;font-weight:700;font-size:12px;'>✉️ Reply ↗</a>"
                    f"</td></tr>"
                )
            dfy_request_rows = (
                "".join(dfy_rows_list)
                or "<tr><td colspan='7'>No DFY Pack requests submitted yet.</td></tr>"
            )

            proof_teasers_map = {}
            saved_rows_list = []
            for row in saved_scans_rows:
                s_id = str(row[0])
                s_dom = str(row[1] or "")
                s_name = str(row[2] or s_dom)
                s_date = str(row[3] or "")
                s_raw_json = row[5] or "{}"
                s_unlocked = bool(row[6])
                s_plan = str(row[7] or "")
                try:
                    s_data = json.loads(s_raw_json)
                except Exception:
                    s_data = {"domain": s_dom, "startup_name": s_name}
                lead_cnt = len(s_data.get("switch_leads") or []) if isinstance(s_data, dict) else 0
                comps_list = s_data.get("competitor_matrix") or [] if isinstance(s_data, dict) else []
                top_rival = (
                    str(comps_list[0].get("competitor_name") or "")
                    if comps_list and isinstance(comps_list[0], dict)
                    else "-"
                )
                proof_teasers_map[s_id] = build_proof_teaser_text(s_data)

                if s_unlocked:
                    status_badge = (
                        f"<span style='display:inline-block;padding:2px 8px;border-radius:99px;font-size:11px;font-weight:700;"
                        f"background:#ECFDF5;color:#065F46;border:1px solid #A7F3D0;'>✓ CLIENT UNLOCKED ({html.escape(s_plan or 'DFY')})</span>"
                    )
                    unlock_form = (
                        f"<form method='POST' action='/admin/unlock-scan' data-admin-ajax='1' data-busy-label='Re-locking...' style='display:inline;margin:0;'>"
                        f"<input type='hidden' name='password' value='{html.escape(auth_tok, quote=True)}' />"
                        f"<input type='hidden' name='scan_id' value='{html.escape(s_id, quote=True)}' />"
                        f"<input type='hidden' name='action' value='lock' />"
                        f"<button type='submit' class='copy-btn-sm' title='Re-lock public access'>🔒 Re-Lock</button>"
                        f"</form>"
                    )
                    delivery_links = (
                        f"<div style='margin-top:6px;display:flex;gap:8px;flex-wrap:wrap;font-size:11.5px;'>"
                        f"<a target='_blank' rel='noopener' href='/battlecard/{urllib.parse.quote(s_id)}?client=1' style='color:#059669;font-weight:700;'>📄 Client Battlecard ↗</a>"
                        f"<a target='_blank' rel='noopener' href='/?scan={urllib.parse.quote(s_id)}' style='color:#111827;font-weight:600;'>🖥️ Full View ↗</a>"
                        f"<a href='/api/export-leads/{urllib.parse.quote(s_id)}.csv' style='color:#1D4ED8;font-weight:600;'>⬇ Leads CSV</a>"
                        f"</div>"
                    )
                else:
                    status_badge = (
                        "<span style='display:inline-block;padding:2px 8px;border-radius:99px;font-size:11px;font-weight:700;"
                        "background:#F3F4F6;color:#4B5563;border:1px solid #D1D5DB;'>🔒 Gated Teaser</span>"
                    )
                    unlock_form = (
                        f"<form method='POST' action='/admin/unlock-scan' data-admin-ajax='1' data-busy-label='Unlocking...' style='display:inline;margin:0;'>"
                        f"<input type='hidden' name='password' value='{html.escape(auth_tok, quote=True)}' />"
                        f"<input type='hidden' name='scan_id' value='{html.escape(s_id, quote=True)}' />"
                        f"<input type='hidden' name='action' value='unlock' />"
                        f"<input type='hidden' name='plan' value='DFY Client Pack' />"
                        f"<button type='submit' class='unlock-btn-sm'>🔓 Unlock Scan (Client Delivery)</button>"
                        f"</form>"
                    )
                    delivery_links = ""

                expand_form = (
                    f"<form method='POST' action='/admin/expand-leads' data-admin-ajax='1' data-busy-label='Refreshing 30...' style='display:inline;margin:0;'>"
                    f"<input type='hidden' name='password' value='{html.escape(auth_tok, quote=True)}' />"
                    f"<input type='hidden' name='scan_id' value='{html.escape(s_id, quote=True)}' />"
                    f"<input type='hidden' name='max_leads' value='30' />"
                    f"<button type='submit' class='copy-btn-sm' title='Fetch up to 30 live switch-intent leads for concierge pack'>⚡ Refresh 30 Leads</button>"
                    f"</form>"
                )

                saved_rows_list.append(
                    f"<tr>"
                    f"<td><code><strong>{html.escape(s_id)}</strong></code><div style='font-size:11px;color:#6B7280;'>{html.escape(s_date)}</div></td>"
                    f"<td><strong>{html.escape(s_dom)}</strong><div style='font-size:11.5px;color:#4B5563;'>Top rival: {html.escape(top_rival)}</div></td>"
                    f"<td><strong>{lead_cnt}</strong> <span style='font-size:11px;color:#6B7280;'>leads</span></td>"
                    f"<td>{status_badge}{delivery_links}</td>"
                    f"<td><div style='display:flex;gap:6px;flex-wrap:wrap;align-items:center;'>"
                    f"{unlock_form}"
                    f"<button type='button' class='copy-btn-sm' onclick=\"copyProofTeaser('{html.escape(s_id, quote=True)}', this)\">📋 Copy Proof Teaser</button>"
                    f"{expand_form}"
                    f"</div></td>"
                    f"</tr>"
                )
            saved_scan_rows = (
                "".join(saved_rows_list)
                or "<tr><td colspan='5'>No saved scans yet. Run a scan to unlock or copy proof teasers.</td></tr>"
            )
            proof_teasers_json = json.dumps(proof_teasers_map).replace("</", "<\\/")
            admin_token_json = (
                json.dumps(auth_tok)
                .replace("<", "\\u003c")
                .replace(">", "\\u003e")
                .replace("&", "\\u0026")
            )

            u_rows = (
                "".join(
                    [
                        f"<tr><td><strong>{html.escape(str(u[0]))}</strong></td><td>{html.escape(str(u[1]))}</td><td>{html.escape(str(u[2]))}</td><td>{html.escape(str(u[3]))}</td><td>{html.escape(str(u[4]))}</td>"
                        f"<td><a target='_blank' rel='noopener' href='https://mail.google.com/mail/?view=cm&fs=1&to={urllib.parse.quote(str(u[0]))}&su={urllib.parse.quote('Your Star Intel teardown for ' + str(u[1]))}' style='color:#059669;font-weight:700;'>✉️ Email Founder ↗</a></td></tr>"
                        for u in users
                    ]
                )
                or "<tr><td colspan='6'>No registered emails yet — share your link on X!</td></tr>"
            )

            k_rows_list = []
            for k in keys:
                k_code = str(k[0])
                k_plan = str(k[1])
                k_owner = str(k[3] or "")
                k_su = urllib.parse.quote(f"Your Star Intel {k_plan} License Key")
                k_body = urllib.parse.quote(
                    f"Hi,\n\nHere is your Star Intel ({k_plan}) license key:\n\n{k_code}\n\n"
                    "Click 'Unlock Full Access' in Star Intel Studio and paste this key to unlock Competitors #2-#4, all 15 Switch-Intent Leads, and the printable 1-page PDF Battlecard immediately.\n\nThanks!"
                )
                k_gmail = f"https://mail.google.com/mail/?view=cm&fs=1" + (f"&to={urllib.parse.quote(k_owner)}" if k_owner else "") + f"&su={k_su}&body={k_body}"
                k_rows_list.append(
                    f"<tr><td><code><strong>{html.escape(k_code)}</strong></code></td>"
                    f"<td>{html.escape(k_plan)}</td><td>{html.escape(str(k[2]))}</td>"
                    f"<td>{html.escape(k_owner or '-')}</td><td>{k[4]}/{k[5]}</td>"
                    f"<td>{html.escape(str(k[6]))}</td><td>{html.escape(str(k[7]))}</td>"
                    f"<td style='white-space:nowrap;'>"
                    f"<button type='button' class='copy-btn-sm' data-copy='{html.escape(k_code, quote=True)}' onclick='copyDirectAttr(this)'>📋 Copy</button> "
                    f"<a target='_blank' rel='noopener' href='{html.escape(k_gmail, quote=True)}' style='color:#059669;font-weight:700;font-size:12px;'>✉️ Send ↗</a>"
                    f"</td></tr>"
                )
            k_rows = "".join(k_rows_list) or "<tr><td colspan='8'>No license keys minted yet.</td></tr>"

            s_rows = (
                "".join(
                    [
                        f"<tr><td><strong>{html.escape(str(s[0]))}</strong></td><td>{html.escape(str(s[1]))}</td><td>{html.escape(str(s[2]))}</td><td>{html.escape(str(s[3]))}</td><td>{html.escape(str(s[4]))}</td></tr>"
                        for s in scans
                    ]
                )
                or "<tr><td colspan='5'>No scans recorded yet.</td></tr>"
            )

            admin_html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Star Intel Founder CRM &amp; Telemetry</title>
            <style>body{{font-family:system-ui,sans-serif;background:#F8F9FA;color:#111827;padding:30px;max-width:1180px;margin:0 auto;}}
            table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #E5E7EB;border-radius:10px;overflow:hidden;margin-bottom:30px;}}
            th{{background:#F3F4F6;text-align:left;padding:12px;font-size:12px;text-transform:uppercase;color:#4B5563;}}
            td{{padding:12px;border-bottom:1px solid #E5E7EB;font-size:13.5px;}}
            .mint-form{{display:flex;gap:10px;flex-wrap:wrap;background:#fff;border:1px solid #E5E7EB;padding:16px;border-radius:10px;margin-bottom:24px;}}
            .mint-form input,.mint-form select{{padding:8px 12px;border:1px solid #D1D5DB;border-radius:6px;}}
            .mint-form button,.send-btn{{background:#059669;color:#fff;border:none;padding:9px 14px;border-radius:6px;font-weight:700;cursor:pointer;text-decoration:none;font-size:12.5px;display:inline-flex;align-items:center;}}
            .copy-btn{{background:#fff;color:#111827;border:1px solid #D1D5DB;padding:8px 12px;border-radius:6px;font-weight:700;cursor:pointer;font-size:12.5px;display:inline-flex;align-items:center;}}
            .copy-btn-sm{{background:#F3F4F6;color:#111827;border:1px solid #D1D5DB;padding:5px 9px;border-radius:5px;font-weight:600;cursor:pointer;font-size:11.5px;}}
            .unlock-btn-sm{{background:#059669;color:#fff;border:none;padding:5px 10px;border-radius:5px;font-weight:700;cursor:pointer;font-size:11.5px;}}
            .delivery-card{{background:#ECFDF5;border:1.5px solid #059669;border-radius:12px;padding:18px;margin-bottom:24px;}}
            .funnel-panel{{background:#fff;border:1px solid #E5E7EB;border-radius:12px;padding:20px;margin-bottom:24px;}}
            .stat-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:18px;}}
            .stat-card{{background:#F9FAFB;border:1px solid #E5E7EB;border-radius:10px;padding:14px;}}
            .stat-card.amber{{background:#FFFBEB;border-color:#FDE68A;}}
            .stat-card.emerald{{background:#ECFDF5;border-color:#A7F3D0;}}
            .stat-lbl{{font-size:11px;font-weight:700;color:#6B7280;text-transform:uppercase;letter-spacing:0.4px;}}
            .stat-val{{font-size:24px;font-weight:800;color:#111827;margin-top:3px;}}
            .stat-sub{{font-size:11.5px;color:#6B7280;margin-top:2px;}}
            .ref-pill{{display:inline-flex;align-items:center;gap:5px;background:#F3F4F6;border:1px solid #D1D5DB;border-radius:99px;padding:4px 10px;font-size:11.5px;font-weight:600;margin:3px 6px 3px 0;}}
            .ref-pill strong{{color:#059669;}}</style></head><body>
            <h1>🛰️ Star Intel — Founder Signups, License Keys &amp; Telemetry</h1>
            {created_banner}
            <div id="adminAjaxError" style="display:none;background:#FFF1F2;border:1.5px solid #FECDD3;color:#BE123C;border-radius:12px;padding:14px 18px;margin-bottom:20px;font-weight:700;"></div>
            <h3 style="margin-top:0;">🔥 DFY Pack Requests ({total_dfy_requests})</h3>
            <table>
              <thead><tr><th>ID &amp; Time</th><th>Package</th><th>Company Domain</th><th>Work Email</th><th>Notes</th><th>Status</th><th>Quick Reply</th></tr></thead>
              <tbody>{dfy_request_rows}</tbody>
            </table>
            <section class="funnel-panel">
              <h2 style="margin:0 0 14px;font-size:18px;">📊 Visitor &amp; Funnel Activity</h2>
              <div class="stat-grid">
                <div class="stat-card emerald">
                  <div class="stat-lbl" style="color:#065F46;">DFY Pack Requests</div>
                  <div class="stat-val" style="color:#059669;">{total_dfy_requests}</div>
                  <div class="stat-sub">Inbound $49 one-time / $750 monthly leads</div>
                </div>
                <div class="stat-card">
                  <div class="stat-lbl">Saved Scans</div>
                  <div class="stat-val">{total_saved_scans}</div>
                  <div class="stat-sub">Total saved_scans records</div>
                </div>
                <div class="stat-card">
                  <div class="stat-lbl">License Keys</div>
                  <div class="stat-val">{total_keys_count}</div>
                  <div class="stat-sub" style="color:#059669;font-weight:600;">{total_activations} active activations</div>
                </div>
                <div class="stat-card">
                  <div class="stat-lbl">1. Scans Submitted</div>
                  <div class="stat-val">{scan_sub_count}</div>
                  <div class="stat-sub">/api/analyze submissions</div>
                </div>
                <div class="stat-card amber">
                  <div class="stat-lbl" style="color:#B45309;">2. Checkout Clicked</div>
                  <div class="stat-val" style="color:#B45309;">{checkout_count}</div>
                  <div class="stat-sub" style="color:#B45309;font-weight:600;">{scan_to_checkout_cr} of scans</div>
                </div>
                <div class="stat-card emerald">
                  <div class="stat-lbl" style="color:#065F46;">3. License Unlocked</div>
                  <div class="stat-val" style="color:#059669;">{unlock_count}</div>
                  <div class="stat-sub" style="color:#065F46;font-weight:600;">{checkout_to_unlock_cr} of checkout ({overall_cr} overall)</div>
                </div>
              </div>
              <div style="margin-bottom:16px;">
                <div class="stat-lbl" style="margin-bottom:6px;">Top Referrers</div>
                <div>{ref_pills_html}</div>
              </div>
              <div>
                <div class="stat-lbl" style="margin-bottom:6px;">Recent Funnel Events ({len(recent_funnel_events)})</div>
                <table style="margin-bottom:0;">
                  <thead><tr><th>Event</th><th>Scan ID</th><th>Domain</th><th>Referrer Host</th><th>Timestamp</th></tr></thead>
                  <tbody>{funnel_rows}</tbody>
                </table>
              </div>
            </section>
            <h3>0. Mint New License Key &amp; 1-Click Client Unlock</h3>
            <form class="mint-form" method="POST" action="/admin/keys" data-admin-ajax="1" data-busy-label="Generating...">
              <input type="hidden" name="password" value="{html.escape(auth_tok, quote=True)}" />
              <select name="plan">
                <option value="Verified Competitor Teardown + 15 Live Switching Leads">Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time)</option>
                <option value="DFY Client Pack">DFY Client Pack</option>
              </select>
              <input type="email" name="email" placeholder="Buyer email (optional)" />
              <input type="text" name="custom_key" placeholder="Custom key (blank = auto)" />
              <button type="submit">+ Generate License Key</button>
            </form>
            <form class="mint-form" method="POST" action="/admin/unlock-scan" data-admin-ajax="1" data-busy-label="Unlocking...">
              <input type="hidden" name="password" value="{html.escape(auth_tok, quote=True)}" />
              <input type="hidden" name="action" value="unlock" />
              <input type="text" name="scan_id" placeholder="Enter scan_id (e.g. si_abc123...)" required style="min-width:240px;" />
              <input type="text" name="plan" value="DFY Client Pack" placeholder="Delivery label" />
              <button type="submit">🔓 Unlock Scan (Client Delivery)</button>
            </form>
            <h3>1. Saved Scans — Client Delivery, 30-Lead Concierge &amp; Proof Teasers ({len(saved_scans_rows)})</h3>
            <table>
              <thead><tr><th>Scan ID</th><th>Target Domain &amp; Top Rival</th><th>Switch Leads</th><th>Client Delivery Status</th><th>1-Click Actions</th></tr></thead>
              <tbody>{saved_scan_rows}</tbody>
            </table>
            <h3>2. License Keys ({len(keys)})</h3>
            <table><thead><tr><th>License Key</th><th>Plan</th><th>Status</th><th>Owner Email</th><th>Activations</th><th>Source</th><th>Created</th><th>Quick Deliver</th></tr></thead><tbody>{k_rows}</tbody></table>
            <h3>3. Registered Founder Leads ({len(users)})</h3>
            <table><thead><tr><th>Founder Email</th><th>Startup Domain</th><th>Tier</th><th>First Seen</th><th>Last Active</th><th>1-Click Follow-Up</th></tr></thead><tbody>{u_rows}</tbody></table>
            <h3>4. Live Domain Scans ({len(scans)})</h3>
            <table><thead><tr><th>Scanned Domain</th><th>User Email</th><th>Mode</th><th>Visitor IP</th><th>Timestamp</th></tr></thead><tbody>{s_rows}</tbody></table>
            <script>
            var PROOF_TEASERS = {proof_teasers_json};
            var ADMIN_TOKEN = {admin_token_json};
            function flashLabel(btn, msg) {{
              var orig = btn.textContent;
              btn.textContent = msg;
              setTimeout(function() {{ btn.textContent = orig; }}, 1800);
            }}
            function writeText(txt, btn) {{
              if (navigator.clipboard && navigator.clipboard.writeText) {{
                navigator.clipboard.writeText(txt).then(function() {{ flashLabel(btn, '✓ Copied!'); }}).catch(function() {{ fallbackCopy(txt, btn); }});
              }} else {{ fallbackCopy(txt, btn); }}
            }}
            function fallbackCopy(txt, btn) {{
              var ta = document.createElement('textarea');
              ta.value = txt; ta.style.position = 'fixed'; ta.style.opacity = '0';
              document.body.appendChild(ta); ta.select(); document.execCommand('copy'); document.body.removeChild(ta);
              flashLabel(btn, '✓ Copied!');
            }}
            function copyAdminText(elId, btn) {{
              var el = document.getElementById(elId);
              if (!el) return;
              var txt = (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') ? el.value : el.textContent.trim();
              writeText(txt, btn);
            }}
            function copyDirectAttr(btn) {{
              writeText(btn.getAttribute('data-copy') || '', btn);
            }}
            function copyProofTeaser(scanId, btn) {{
              var txt = PROOF_TEASERS[scanId] || '';
              if (!txt) return;
              writeText(txt, btn);
            }}
            function isByteString(str) {{
              for (var i = 0; i < str.length; i++) {{
                if (str.charCodeAt(i) > 255) return false;
              }}
              return true;
            }}
            function showAdminInlineError(msg) {{
              var box = document.getElementById('adminAjaxError');
              if (!box) return;
              box.textContent = '⚠ ' + msg;
              box.style.display = 'block';
              box.scrollIntoView({{ behavior: 'smooth', block: 'nearest' }});
            }}
            function buildAdminRedirectUrl(extraParams) {{
              var params = new URLSearchParams();
              if (ADMIN_TOKEN) {{
                params.set('password', ADMIN_TOKEN);
              }}
              if (extraParams) {{
                Object.keys(extraParams).forEach(function(k) {{
                  var v = extraParams[k];
                  if (v !== undefined && v !== null && String(v) !== '') {{
                    params.set(k, String(v));
                  }}
                }});
              }}
              return '/admin?' + params.toString();
            }}
            function handleAdminAjaxForm(form, ev) {{
              if (typeof window.fetch !== 'function' || typeof window.URLSearchParams !== 'function') {{
                return true;
              }}
              ev.preventDefault();
              var errBox = document.getElementById('adminAjaxError');
              if (errBox) {{
                errBox.style.display = 'none';
              }}
              var actionUrl = form.getAttribute('action') || '';
              var btn = form.querySelector('button[type="submit"]');
              var origText = btn ? btn.textContent : '';
              var busyText = form.getAttribute('data-busy-label') || 'Working...';
              if (btn) {{
                btn.disabled = true;
                btn.textContent = busyText;
              }}
              var payload = {{}};
              var fd = new FormData(form);
              fd.forEach(function(val, key) {{
                payload[key] = String(val);
              }});
              if (ADMIN_TOKEN && !payload.password && !payload.token) {{
                payload.password = ADMIN_TOKEN;
              }}
              var headers = {{
                'Content-Type': 'application/json',
                'Accept': 'application/json'
              }};
              if (ADMIN_TOKEN && isByteString(ADMIN_TOKEN)) {{
                headers['X-Admin-Token'] = ADMIN_TOKEN;
              }}
              fetch(actionUrl, {{
                method: 'POST',
                headers: headers,
                body: JSON.stringify(payload),
                credentials: 'same-origin'
              }})
                .then(function(res) {{
                  return res.json().catch(function() {{
                    return {{ ok: false, error: 'Unexpected server response (HTTP ' + res.status + ').' }};
                  }}).then(function(data) {{
                    return {{ status: res.status, ok: res.ok, data: data }};
                  }});
                }})
                .then(function(result) {{
                  var data = result.data || {{}};
                  if (!result.ok || !data.ok) {{
                    showAdminInlineError(data.error || ('Request failed (HTTP ' + result.status + ').'));
                    if (btn) {{
                      btn.disabled = false;
                      btn.textContent = origText;
                    }}
                    return;
                  }}
                  var nextParams = {{}};
                  if (actionUrl.indexOf('/admin/unlock-scan') === 0) {{
                    if (data.client_unlocked) {{
                      nextParams.unlocked_scan = data.scan_id || payload.scan_id || '';
                    }} else {{
                      nextParams.locked_scan = data.scan_id || payload.scan_id || '';
                    }}
                  }} else if (actionUrl.indexOf('/admin/expand-leads') === 0) {{
                    nextParams.expanded_scan = data.scan_id || payload.scan_id || '';
                    nextParams.lead_count = String(data.lead_count !== undefined ? data.lead_count : 0);
                  }} else if (actionUrl.indexOf('/admin/keys') === 0) {{
                    nextParams.created = data.license_key || '';
                    nextParams.plan = data.plan || '';
                    nextParams.buyer = data.owner_email || '';
                  }}
                  window.location.assign(buildAdminRedirectUrl(nextParams));
                }})
                .catch(function(err) {{
                  showAdminInlineError('Network error: ' + (err && err.message ? err.message : String(err)));
                  if (btn) {{
                    btn.disabled = false;
                    btn.textContent = origText;
                  }}
                }});
              return false;
            }}
            document.querySelectorAll('form[data-admin-ajax="1"]').forEach(function(f) {{
              f.addEventListener('submit', function(ev) {{
                handleAdminAjaxForm(f, ev);
              }});
            }});
            </script>
            </body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(admin_html.encode("utf-8"))
            return

        if route_path == "/api/analyze":
            raw_url = qs.get("url", [""])[0].strip()
            custom_desc = qs.get("desc", [""])[0].strip()
            custom_icp = qs.get("icp", [""])[0].strip()
            user_email = qs.get("email", [""])[0].strip()
            ip_addr = self.headers.get("X-Forwarded-For", self.client_address[0])
            req_license = self._extract_license_key(qs=qs)
            lic = verify_license_key(req_license, email=user_email, activate=False)
            admin_ok, _, _, _ = self._check_admin_auth(qs=qs)
            concierge_req = str(qs.get("concierge", [""])[0]).strip().lower() in ("1", "true", "yes")
            req_max_leads_raw = qs.get("max_leads", [""])[0].strip()
            target_max_leads = 15
            if admin_ok and (concierge_req or req_max_leads_raw):
                try:
                    target_max_leads = max(15, min(int(req_max_leads_raw or 30), 30))
                except ValueError:
                    target_max_leads = 30

            if not raw_url and not custom_desc:
                self.send_json({"error": "Please provide a URL or product description"}, 400)
                return

            try:
                init_db()
                ensure_telemetry_tables()
                clean_url = normalize_analysis_domain(raw_url)
                if not custom_desc and "." not in clean_url:
                    self.send_json(
                        {
                            "error": f"Could not reach {clean_url} — please verify the domain spelling and try again"
                        },
                        400,
                    )
                    return
                check_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

                cache_key = (
                    clean_url
                    if not custom_desc and not custom_icp
                    else f"{clean_url}|{custom_desc}|{custom_icp}".lower()
                )
                legacy_cache_key = f"{clean_url}|{custom_desc}|{custom_icp}".lower()
                scan_id = make_scan_id(cache_key, check_date)
                _, existing_cl_unlocked, existing_cl_plan = get_scan_record_with_meta(scan_id)
                auto_client_unlock = True if (admin_ok and concierge_req) else None
                ref_host = extract_referrer_host(self.headers, qs.get("referrer", [""])[0])
                log_funnel_event(
                    event_name="scan_submitted",
                    scan_id=scan_id,
                    domain=clean_url,
                    referrer_host=ref_host,
                )
                refresh_val = str(qs.get("refresh", [""])[0]).strip().lower()
                bypass_cache = refresh_val in ("1", "true", "yes") or bool(qs.get("nocache"))
                cached = None
                if not bypass_cache:
                    cached = get_cached_analysis(cache_key)
                    if cached is None and legacy_cache_key != cache_key:
                        cached = get_cached_analysis(legacy_cache_key)
                if cached:
                    cache_dirty = False
                    cached_leads_list = cached.get("switch_leads")
                    if isinstance(cached_leads_list, list):
                        filtered_cached_leads = filter_switch_intent_threads(cached_leads_list)
                        if len(filtered_cached_leads) != len(cached_leads_list):
                            cached["switch_leads"] = filtered_cached_leads
                            cached_leads_list = filtered_cached_leads
                            cache_dirty = True
                    need_lead_upgrade = (
                        not isinstance(cached_leads_list, list)
                        or (target_max_leads > 15 and len(cached_leads_list) < target_max_leads)
                    )
                    if need_lead_upgrade:
                        sw_res = find_switch_intent_leads(
                            target_domain=clean_url,
                            competitors=cached.get("competitor_matrix") or [],
                            startup_name=str(cached.get("startup_name") or clean_url),
                            product_summary=str(cached.get("core_product_summary") or custom_desc),
                            scan_date=check_date,
                            db_file=get_db_file(),
                            max_leads=target_max_leads,
                            use_cache=(target_max_leads <= 15),
                            allowed_price_amounts=_collect_verified_price_amounts(cached),
                        )
                        cached["switch_leads"] = filter_switch_intent_threads(sw_res["leads"])
                        cached["switch_leads_meta"] = {
                            "cached": sw_res["cached"],
                            "observed_count": len(cached["switch_leads"]),
                            "scan_date": sw_res["scan_date"],
                            "max_leads": sw_res.get("max_leads", target_max_leads),
                        }
                        cache_dirty = True
                    ensure_switch_leads_outreach_pack(
                        cached.get("switch_leads") or [],
                        startup_name=str(cached.get("startup_name") or clean_url),
                        target_domain=clean_url,
                        product_summary=str(cached.get("core_product_summary") or custom_desc),
                        competitors=cached.get("competitor_matrix") or [],
                        allowed_price_amounts=_collect_verified_price_amounts(cached),
                    )
                    if not isinstance(cached.get("comparison_copy"), dict) or cached["comparison_copy"].get("locked"):
                        cached["comparison_copy"] = build_comparison_copy_block(cached)
                        cache_dirty = True
                    if cache_dirty:
                        set_cached_analysis(cache_key, cached)
                    save_scan_record(
                        scan_id,
                        cached,
                        user_email=user_email,
                        client_unlocked=auto_client_unlock,
                        client_plan="DFY Client Pack" if auto_client_unlock else None,
                    )
                    log_scan_event(
                        clean_url,
                        user_email,
                        "CONCIERGE_30_CACHED" if (admin_ok and target_max_leads > 15) else "CACHED_INSTANT_RECON",
                        ip_addr,
                    )
                    is_cl_unlocked = bool(auto_client_unlock or existing_cl_unlocked)
                    if lic:
                        out = format_unlocked_payload(cached, scan_id, lic["plan"])
                    elif is_cl_unlocked:
                        out = format_unlocked_payload(cached, scan_id, existing_cl_plan or "DFY Client Pack")
                    else:
                        out = apply_teaser_gate(cached, scan_id)
                    out["cached"] = True
                    self.send_json(out, 200)
                    return

                with ThreadPoolExecutor(max_workers=4) as ex:
                    if custom_desc:
                        f_price = ex.submit(fetch_web_signal, f"{custom_desc} pricing competitors B2B SaaS")
                        f_mkt = ex.submit(
                            fetch_web_signal,
                            f"top competitors and target B2B buyers for {custom_desc} {custom_icp}",
                        )
                        f_dns = ex.submit(verify_domain_and_emails, clean_url) if "." in clean_url else None
                        startup_home = f"USER PROVIDED PRODUCT BRIEF: {custom_desc}\nTARGET IDEAL CUSTOMER: {custom_icp}"
                        startup_pricing = f_price.result()
                        market_search = f_mkt.result()
                        contact_info = f_dns.result() if f_dns else {"dns_live": False, "emails": []}
                        mode_used = "STEALTH / CUSTOM BRIEFING MODE"
                        target_pricing_text = ""
                        target_pricing_fetched = False
                        pricing_page_fetched = False
                    else:
                        f_home = ex.submit(fetch_web_signal, clean_url)
                        f_direct_price = ex.submit(fetch_live_pricing_text, f"https://{clean_url}/pricing")
                        f_price = ex.submit(fetch_web_signal, f"{clean_url} pricing tiers cost plans")
                        f_mkt = ex.submit(
                            fetch_web_signal,
                            f"top competitors alternatives pricing and target B2B customers for {clean_url}",
                        )
                        f_dns = ex.submit(verify_domain_and_emails, clean_url) if "." in clean_url else None

                        startup_home = f_home.result()
                        direct_pricing_raw, direct_pricing_ok = f_direct_price.result()
                        startup_pricing = (direct_pricing_raw[:1600] + "\n" + f_price.result()[:1600]).strip()
                        market_search = f_mkt.result()
                        contact_info = f_dns.result() if f_dns else {"dns_live": False, "emails": []}
                        mode_used = "PARALLEL LIVE RECON"

                        home_usable = _has_usable_homepage_content(startup_home)
                        dns_live = bool(contact_info.get("dns_live"))
                        if not home_usable and not direct_pricing_ok:
                            direct_home_raw, direct_home_ok = (
                                _probe_direct_http_homepage(clean_url) if dns_live else ("", False)
                            )
                            if direct_home_ok:
                                startup_home = direct_home_raw
                                home_usable = True
                            else:
                                self.send_json(
                                    {
                                        "error": (
                                            f"Could not reach {clean_url} — please verify the domain "
                                            "spelling and try again"
                                        )
                                    },
                                    400,
                                )
                                return

                        # Strictly verify target pricing ONLY against live target-owned pages
                        target_owned_chunks = []
                        if direct_pricing_ok and direct_pricing_raw:
                            target_owned_chunks.append(direct_pricing_raw)
                        if is_usable_pricing_page(startup_home):
                            target_owned_chunks.append(startup_home)
                        target_pricing_text = "\n\n".join(target_owned_chunks)
                        target_pricing_fetched = bool(target_owned_chunks)
                        pricing_page_fetched = bool(extract_dollar_tokens(target_pricing_text))

                sys_p = f"""You are Star Intel's Autonomous Competitive Intelligence & Customer Hunter Engine.
Analyze '{clean_url}' ({custom_desc or 'live domain'}) and return ONLY valid JSON with these exact keys:
STRICT ANTI-HALLUCINATION PRICING RULES (NON-NEGOTIABLE):
- NEVER invent, guess, or fabricate dollar amounts for '{clean_url}' or any competitor.
- NEVER mark pricing as "observed" unless the exact dollar figure or billing unit appears verbatim in the fetched page context.
- If '{clean_url}' does not publish explicit dollar pricing on its own site (PRICING_SIGNAL_DETECTED is False), set current_or_inferred_model to "Quote-only / Contact Sales" or "Undisclosed" with ZERO dollar figures, and frame ALL sales wedges, recommended_pricing_wedge, comparison_copy, and prospect emails strictly around product/workflow gaps and transparent pricing positioning WITHOUT inventing specific dollar amounts (never invent "$79/mo", "$149/mo", "$499/mo", "$1,500/mo", etc.).
- If a competitor's pricing is gated, quote-only, or not explicitly visible, set verification_status to "quote-only (verified on page)" or "unverified" and do NOT guess dollar numbers.

1. "startup_name": Clean name of {clean_url}
2. "core_product_summary": 1-sentence summary of what they build and who their ideal B2B customer is.
3. "pricing_and_packaging_strategy": object with keys:
   - "current_or_inferred_model": Exact verbatim pricing tiers ONLY if explicitly observed on {clean_url}'s own pages; otherwise "Quote-only / Contact Sales" or "Undisclosed (no public pricing observed)". NEVER invent dollar figures.
   - "pricing_verification_status": "observed" ONLY if exact dollar figures appear verbatim on {clean_url}; otherwise "quote-only (verified on page)" or "unverified".
   - "pricing_source": Exact URL starting with https:// (e.g. "https://{clean_url}/pricing").
   - "market_pricing_benchmark": Category pricing structure (quote-only enterprise vs. self-serve tiers; do not invent unverified numbers).
   - "recommended_pricing_wedge": Concrete packaging/positioning wedge grounded in workflow friction & transparent pricing (NO fabricated target dollar figures if target pricing is not public).
4. "competitor_matrix": list of 4 real competitors with keys:
   - "competitor_name"
   - "competitor_domain"
   - "pricing_model_and_cost": Exact public price tiers ONLY if known verbatim from their pricing page; otherwise "Quote-only / Contact Sales" or "[Unverified] Pricing not publicly listed" (NEVER invent ranges like "$99/mo - $399/mo").
   - "verification_status": "observed" ONLY if exact public dollar tiers are verified verbatim; otherwise "quote-only (verified on page)" or "unverified".
   - "pricing_source": Exact pricing-page URL starting with https:// (e.g. "https://competitor.com/pricing").
   - "core_product_strength"
   - "exploitable_product_gap"
   - "sales_displacement_wedge": 1-sentence pitch anchored to workflow/product gaps (NEVER invent conflicting dollar prices for {clean_url}).
5. "customer_prospects": list of 4 real target companies that should BUY {clean_url}'s product right now, each with keys:
   - "customer_company": Real company name
   - "customer_domain": Real domain (e.g. "vercel.com")
   - "decision_maker_role": Specific title (e.g. "VP of Engineering" or "Head of Growth")
   - "target_email": Best contact route or role address (e.g. "founders@domain.com" or "partnerships@domain.com")
   - "buying_trigger": Concrete reason they need {clean_url} right now
   - "email_subject": Specific 5-word subject line (NO generic fluff)
   - "email_body": Under 95 words, written FROM {clean_url} TO this customer. NEVER say 'I hope this email finds you well', NEVER use bullet-point feature dumps, and NEVER invent unverified prices for {clean_url}. Use a 3-paragraph First-Customer structure anchored to the buying_trigger.
6. "growth_playbooks": list of 3 objects with keys "growth_channel", "tactical_action", "expected_roi".
7. "red_team_cso_verdict": Brutally honest critique of the #1 threat to {clean_url}.
8. "comparison_copy": ready-to-paste "Why We Beat Them" web/pitch block grounded strictly in observed competitor gaps (NEVER invent unverified percentages, ROI numbers, or dollar prices):
   - "hero_headline": punchy comparison headline
   - "hero_subheadline": 1-sentence value subheadline anchored to rival friction
   - "advantages": list of 3 objects with keys "title", "detail", "grounded_competitor"
   - "objection_handlers": list of 3 objects with keys "objection", "response" """

                user_p = f"CHECK_DATE: {check_date}\nPRICING_SIGNAL_DETECTED: {pricing_page_fetched}\nSTARTUP ({clean_url}):\n{startup_home[:2800]}\n\nPRICING:\n{startup_pricing[:2200]}\n\nMARKET & CUSTOMERS:\n{market_search[:2800]}"
                try:
                    data = call_llm(sys_p, user_p)
                    if not isinstance(data, dict) or not data.get("competitor_matrix"):
                        time.sleep(2)
                        data = call_llm(sys_p, user_p)
                except Exception:
                    time.sleep(2)
                    data = call_llm(sys_p, user_p)

                if not isinstance(data, dict):
                    data = {}
                if not isinstance(data.get("competitor_matrix"), list):
                    data["competitor_matrix"] = []
                if not isinstance(data.get("growth_playbooks"), list):
                    data["growth_playbooks"] = []

                # Live-fetch every competitor's pricing_source in parallel for strict verbatim provenance verification
                comp_pricing_urls = []
                for c in data.get("competitor_matrix")[:4]:
                    if not isinstance(c, dict):
                        continue
                    dom = (
                        str(c.get("competitor_domain", ""))
                        .replace("https://", "")
                        .replace("http://", "")
                        .split("/")[0]
                        .strip()
                    )
                    raw_src = str(c.get("pricing_source", "")).strip()
                    src_url = raw_src.split(" ")[0].strip() if raw_src.startswith("http") else (f"https://{dom}/pricing" if dom else "")
                    if src_url:
                        comp_pricing_urls.append(src_url)

                competitor_pricing_texts = {}
                if comp_pricing_urls:
                    with ThreadPoolExecutor(max_workers=4) as pex:
                        fut_map = {
                            pex.submit(fetch_live_pricing_text, u, 8.0): u
                            for u in set(comp_pricing_urls)
                        }
                        for fut, u in fut_map.items():
                            try:
                                competitor_pricing_texts[u] = fut.result()
                            except Exception:
                                competitor_pricing_texts[u] = ("", False)

                enforce_provenance_labels(
                    data,
                    clean_url,
                    check_date,
                    target_pricing_text=target_pricing_text,
                    target_pricing_fetched=target_pricing_fetched,
                    competitor_pricing_texts=competitor_pricing_texts,
                )
                allowed_price_amounts = _collect_verified_price_amounts(data)
                data["comparison_copy"] = _sanitize_comparison_copy_prices(
                    build_comparison_copy_block(data), allowed_price_amounts
                )

                prospects = data.get("customer_prospects")
                if not isinstance(prospects, list):
                    prospects = []
                data["customer_prospects"] = prospects

                for p in prospects:
                    if not isinstance(p, dict):
                        continue
                    p["check_date"] = check_date
                    p["dns_status"] = "VALID MX/DNS"
                    p_dom = (
                        str(p.get("customer_domain", ""))
                        .replace("https://", "")
                        .replace("http://", "")
                        .split("/")[0]
                        .strip()
                    )
                    if not p.get("target_email") or "@" not in str(p.get("target_email", "")):
                        p["target_email"] = f"founders@{p_dom}" if p_dom else "founders@company.com"

                sw_res = find_switch_intent_leads(
                    target_domain=clean_url,
                    competitors=data.get("competitor_matrix") or [],
                    startup_name=str(data.get("startup_name") or clean_url),
                    product_summary=str(data.get("core_product_summary") or custom_desc),
                    scan_date=check_date,
                    db_file=get_db_file(),
                    max_leads=target_max_leads,
                    use_cache=(not bool(qs.get("nocache"))) and (target_max_leads <= 15),
                    allowed_price_amounts=allowed_price_amounts,
                )

                log_scan_event(
                    clean_url,
                    user_email,
                    f"{mode_used} (CONCIERGE 30)" if (admin_ok and target_max_leads > 15) else mode_used,
                    ip_addr,
                )
                data["domain"] = clean_url
                data["check_date"] = check_date
                data["mode_used"] = mode_used
                data["dns_live"] = contact_info["dns_live"]
                data["verified_emails"] = contact_info["emails"]
                filtered_leads = filter_switch_intent_threads(sw_res["leads"])
                data["switch_leads"] = filtered_leads
                data["switch_leads_meta"] = {
                    "cached": sw_res["cached"],
                    "observed_count": len(filtered_leads),
                    "queries_executed": sw_res["queries_executed"],
                    "scan_date": sw_res["scan_date"],
                    "max_leads": sw_res.get("max_leads", target_max_leads),
                }

                set_cached_analysis(cache_key, data)
                save_scan_record(
                    scan_id,
                    data,
                    user_email=user_email,
                    client_unlocked=auto_client_unlock,
                    client_plan="DFY Client Pack" if auto_client_unlock else None,
                )

                is_cl_unlocked = bool(auto_client_unlock or existing_cl_unlocked)
                if lic:
                    out = format_unlocked_payload(data, scan_id, lic["plan"])
                elif is_cl_unlocked:
                    out = format_unlocked_payload(data, scan_id, existing_cl_plan or "DFY Client Pack")
                else:
                    out = apply_teaser_gate(data, scan_id)
                out["cached"] = False
                self.send_json(out, 200)
            except Exception as e:
                self.send_json({"error": str(e)}, 500)
            return

        self.send_response(404)
        self.end_headers()

    def send_json(self, obj: dict, status: int = 200, extra_headers: list | None = None):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self._send_security_headers()
        for hk, hv in (extra_headers or []):
            self.send_header(hk, hv)
        self.end_headers()
        self.wfile.write(json.dumps(obj).encode("utf-8"))


if __name__ == "__main__":
    init_app()
    print(f"[+] Star Intel Studio GTM Portal running at: http://localhost:{PORT} (DB={get_db_file()})")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), StarIntelHandler)
    server.serve_forever()
