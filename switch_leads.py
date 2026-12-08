#!/usr/bin/env python3
"""
Star Intel — Live Switch-Intent Lead Finder (switch_leads.py)
Runs parallel public web/thread searches across Hacker News (Algolia),
Reddit (PullPush public archive), and StackExchange (SoftwareRecs) to find
recent public posts where buyers complain about or seek alternatives to
the target startup's top 4 discovered competitors.

Production Hardening:
- Disambiguates common English dictionary words used as SaaS brand names
  (e.g., "linear", "monday", "notion", "craft", "front", "close") by requiring
  software/SaaS context signals and rejecting unrelated-topic threads
  (mathematics/linear algebra, days of the week, audio gear, hobbies).
- Respects SQLITE_DB_PATH / STAR_INTEL_DB and uses thread-safe SQLite timeouts.
- Preserves strict provenance separation: observed public threads carry
  provenance_status="observed" + source_url; drafted replies carry
  reply_provenance="ai_draft" or "template_draft".
"""

import os
import re
import html
import json
import time
import gzip
import sqlite3
import argparse
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

from star_intel_growth import is_non_buyer_switch_thread, filter_switch_intent_threads

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) StarIntelSwitchRadar/4.2"
REDDIT_USER_AGENT = "python:star-intel-switch-radar:v4.2 (by /u/starintel_research)"

FRESH_WINDOW_DAYS = 365
RECENT_BOOST_DAYS = 180

INTENT_PATTERNS = [
    ("alternative", "Alternative Search"),
    ("leaving", "Switch Intent"),
    ("pricing", "Pricing Pain"),
    ("vs", "Head-to-Head Eval"),
    ("migration", "Migration Intent"),
]

_CORP_SUFFIX_RE = re.compile(
    r"\s+(?:inc\.?|llc|ltd\.?|corp\.?|co\.?|ai|io|hq|app|cloud|platform|software|compliance|security|technologies|tech|labs?)$",
    re.IGNORECASE,
)

_CATEGORY_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "your", "their", "our",
    "into", "over", "more", "most", "best", "tool", "tools", "software", "platform",
    "solution", "solutions", "system", "systems", "service", "services", "company",
    "companies", "startup", "startups", "business", "businesses", "teams", "team",
    "users", "customers", "helps", "help", "built", "build", "using", "based",
    "modern", "simple", "fast", "automated", "automate", "automates", "powered",
    "b2b", "saas", "enterprise", "ideal", "customer", "target", "product", "products",
    "workflow", "workflows", "management", "manage", "end", "data", "real", "time",
}

_VERTICAL_CATEGORY_PACKS = [
    (
        {"compliance automation", "soc 2", "soc2", "iso 27001", "iso27001", "hipaa", "gdpr", "grc", "trust center", "vanta", "drata", "sprinto", "secureframe", "auditboard", "hyperproof", "thoropass"},
        "Compliance & Audit",
        [
            ("\"SOC 2\" alternative", "Alternative Search"),
            ("\"SOC 2\" pricing", "Pricing Pain"),
            ("\"ISO 27001\" compliance", "Alternative Search"),
            ("\"compliance automation\"", "Alternative Search"),
            ("\"SOC 2\" tool", "Alternative Search"),
        ],
    ),
    (
        {"mobile qa", "mobile testing", "appium", "browserstack", "applitools", "kobiton", "katalon", "mobile app verification", "end-to-end testing", "visual testing", "qa agent"},
        "Mobile QA & App Testing",
        [
            ("\"BrowserStack\" alternative", "Alternative Search"),
            ("\"Appium\" alternative", "Alternative Search"),
            ("\"mobile testing\" flaky", "Buyer Pain"),
            ("\"QA automation\" tool", "Alternative Search"),
            ("\"Applitools\" pricing", "Pricing Pain"),
        ],
    ),
    (
        {"ci/cd", "github actions", "supply chain security", "software supply chain", "harden-runner", "npm security", "build pipeline", "devsecops", "appsec", "snyk", "semgrep", "socket"},
        "CI/CD & Supply Chain Security",
        [
            ("\"GitHub Actions\" security", "Alternative Search"),
            ("\"supply chain\" security tool", "Alternative Search"),
            ("\"Snyk\" alternative", "Alternative Search"),
            ("\"Snyk\" pricing", "Pricing Pain"),
            ("\"CI/CD\" security", "Alternative Search"),
        ],
    ),
    (
        {"performance pay", "servicetitan", "housecall pro", "jobber", "field service", "technician pay", "commission tracking", "home services", "hvac"},
        "Field Service & Performance Pay",
        [
            ("\"ServiceTitan\" alternative", "Alternative Search"),
            ("\"ServiceTitan\" pricing", "Pricing Pain"),
            ("\"Housecall Pro\" pricing", "Pricing Pain"),
            ("\"Housecall Pro\" alternative", "Alternative Search"),
            ("\"performance pay\" HVAC", "Alternative Search"),
            ("\"technician commission\" software", "Alternative Search"),
        ],
    ),
    (
        {"ai governance", "ai compliance", "eu ai act", "model governance", "ai audit", "ai risk", "llm evaluation", "ai safety", "guardrails"},
        "AI Governance & Audit",
        [
            ("\"EU AI Act\" compliance", "Alternative Search"),
            ("\"AI governance\" tool", "Alternative Search"),
            ("\"AI compliance\" platform", "Alternative Search"),
        ],
    ),
    (
        {"crm", "sales pipeline", "outreach", "lead gen", "prospecting", "cold email", "hubspot", "salesforce", "pipedrive", "apollo"},
        "CRM & Sales",
        [
            ("\"B2B CRM\" alternative", "Alternative Search"),
            ("\"CRM\" pricing expensive", "Pricing Pain"),
            ("\"sales outreach\" alternative", "Alternative Search"),
        ],
    ),
    (
        {"helpdesk", "ticketing", "customer support", "shared inbox", "zendesk", "intercom", "freshdesk"},
        "Customer Support",
        [
            ("\"helpdesk\" alternative", "Alternative Search"),
            ("\"customer support\" tool pricing", "Pricing Pain"),
        ],
    ),
    (
        {"issue tracker", "project management", "sprint", "kanban", "jira", "asana", "clickup", "linear", "monday"},
        "Project & Issue Tracking",
        [
            ("\"project management\" alternative", "Alternative Search"),
            ("\"issue tracker\" alternative", "Alternative Search"),
        ],
    ),
    (
        {"observability", "monitoring", "logging", "apm", "datadog", "new relic", "sentry", "splunk"},
        "Observability & Monitoring",
        [
            ("\"observability\" alternative", "Alternative Search"),
            ("\"monitoring\" pricing expensive", "Pricing Pain"),
        ],
    ),
    (
        {"analytics", "product analytics", "bi", "dashboard", "mixpanel", "amplitude", "posthog", "looker"},
        "Product Analytics",
        [
            ("\"product analytics\" alternative", "Alternative Search"),
            ("\"analytics\" pricing expensive", "Pricing Pain"),
        ],
    ),
    (
        {"ci/cd", "deployment", "hosting", "paas", "kubernetes", "terraform", "vercel", "heroku", "render"},
        "Cloud & DevOps",
        [
            ("\"cloud hosting\" alternative", "Alternative Search"),
            ("\"deployment\" platform pricing", "Pricing Pain"),
        ],
    ),
]

# Common English dictionary words frequently used as B2B SaaS / software brand names
AMBIGUOUS_SAAS_NAMES = {
    "linear", "monday", "notion", "craft", "front", "close", "plane", "loom",
    "pitch", "grain", "height", "shortcut", "spark", "drift", "ghost", "render",
    "fly", "surge", "pilot", "compass", "copper", "sage", "ramp", "mercury",
    "circle", "orbit", "pulse", "prism", "buffer", "clover", "square", "stripe",
    "bench", "scale", "segment", "amplitude", "warp", "arc", "super", "coda",
    "slab", "twist", "flock", "slack", "teams", "zoom", "meet", "box", "gong",
    "chorus", "apollo", "clay", "folk", "streak", "capsule", "drip", "crisp",
    "harvest", "clock", "tempo", "float", "forecast", "make", "tray", "base",
    "plain", "keen", "beam", "wave", "hive", "tally", "dash", "target", "fresh",
    "clear", "active", "convert", "send", "post", "mail", "hero", "desk", "click",
    "time", "work", "flow", "hub", "canopy", "catalyst", "beacon", "atlas",
}

# Software / SaaS context signals required when competitor name is a generic word
SAAS_CONTEXT_SIGNALS = {
    "software", "saas", "app", "webapp", "web app", "platform", "tool", "tools",
    "pricing", "price tier", "pricing tier", "plan", "plans", "per seat", "per-seat",
    "per user", "per-user", "seat", "seats", "license", "subscription", "billing",
    "workflow", "workflows", "crm", "project management", "issue tracker",
    "issue tracking", "bug tracker", "ticketing", "kanban", "sprint", "sprints",
    "roadmap", "workspace", "shared inbox", "helpdesk", "help desk",
    "knowledge base", "wiki", "docs", "documentation", "note-taking", "notes app",
    "onboarding", "migration", "migrate", "migrating", "api", "integration",
    "integrations", "webhook", "sso", "enterprise plan", "free tier", "self-hosted",
    "open source", "open-source", "dashboard", "b2b", "startup", "dev team",
    "engineering team", "sales team", "support team", "product team", "backlog",
    "jira", "asana", "trello", "clickup", "hubspot", "salesforce", "zendesk",
    "intercom", "confluence", "obsidian", "coda", "airtable", "pipedrive",
}

# Unrelated-topic phrases that strongly indicate non-software threads
UNRELATED_TOPIC_PATTERNS = [
    # Mathematics / Linear Algebra / CS Theory / Physics
    r"\blinear\s+algebra\b",
    r"\blinear\s+regression\b",
    r"\blinear\s+equation[s]?\b",
    r"\blinear\s+programming\b",
    r"\blinear\s+transformation[s]?\b",
    r"\blinear\s+interpolation\b",
    r"\blinear\s+combination[s]?\b",
    r"\blinear\s+classifier[s]?\b",
    r"\blinear\s+model[s]?\b",
    r"\blinear\s+operator[s]?\b",
    r"\blinear\s+space[s]?\b",
    r"\blinear\s+time\b",
    r"\blinear\s+complexity\b",
    r"\blinear\s+growth\b",
    r"\blinear\s+scale\b",
    r"\blinearly\s+separable\b",
    r"\b(non-?linear|nonlinear|piecewise\s+linear|collinear)\b",
    r"\b(eigenvalue|eigenvector|matrix\s+multiplication|vector\s+space|gradient\s+descent|calculus)\b",
    # Audio gear / Electronics / Mechanical keyboards / Hardware
    r"\blinear\s+(power\s+supply|amplifier|regulator|actuator|rail|bearing|motor|switch|switches)\b",
    r"\b(audiophile|turntable|subwoofer|headphone[s]?|preamp|xlr\s+mic|condenser\s+mic|dac/amp|vinyl\s+record|soundbar|guitar\s+amp|modular\s+synth|cherry\s+mx|keycap[s]?|mechanical\s+keyboard)\b",
    # Days of the week / Calendar noise
    r"\b(cyber\s+monday|black\s+monday|monday\s+night\s+football|monday\s+morning|monday\s+afternoon|monday\s+evening|monday\s+night)\b",
    r"\b(on|this|next|last|every|by|until|since|before|after|starting)\s+monday\b",
    r"\bmonday\s+(through|thru|to|-)\s*(tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    # Hobbies / Craft / Gaming / Physical objects
    r"\b(craft\s+beer|craft\s+brewery|microbrewery|arts\s+and\s+crafts|minecraft|warcraft|starcraft|woodworking|leathercraft|bushcraft|witchcraft|crochet|knitting|aircraft|spacecraft)\b",
    r"\b(front\s+door|front\s+yard|front\s+porch|cold\s+front|storm\s+front|warm\s+front|front\s+wheel|front\s+bumper)\b",
]

# Non-software subreddits to drop when matching ambiguous SaaS names
NON_SOFTWARE_SUBREDDITS = {
    "math", "learnmath", "mathematics", "askmath", "statistics", "physics",
    "audiophile", "headphones", "budgetaudiophile", "hometheater", "audio",
    "synthesizers", "guitar", "mechanicalkeyboards", "keyboards",
    "craftbeer", "beer", "homebrewing", "minecraft", "wow", "starcraft",
    "woodworking", "crafts", "crochet", "knitting", "diy", "gardening",
    "cooking", "recipes", "fitness", "sports", "nfl", "nba", "soccer",
    "movies", "television", "gaming", "politics", "worldnews", "news",
    "wallstreetbets", "stocks", "personalfinance", "cars", "motorcycles",
}

# Incidental non-brand phrasing patterns per common dictionary word
INCIDENTAL_WORD_PATTERNS = {
    "monday": [
        r"\b(on|this|next|last|every|by|until|since|before|after|starting|coming)\s+monday\b",
        r"\bmonday\s+(morning|afternoon|evening|night|at\s+\d|through|thru|to\s+friday|-\s*friday|is\s+the)\b",
    ],
    "linear": [
        r"\b(non-?|piecewise\s+|log-?|semi-?|multi-?|sub-?)linear\b",
        r"\blinear\s+(algebra|regression|equation|time|space|growth|scale|scaling|model|programming|combination|map|operator|transformation|interpolation|search|scan|probe|complexity|actuator|rail|switch|switches|power|amplifier|regulator|motor|progression|narrative|gameplay|story|timeline|fashion|way|manner|relationship|correlation)\b",
    ],
    "notion": [
        r"\b(the|this|that|any|no|some|a|general|vague|abstract|basic|simple|core|central|whole|entire|same|romantic|false|mistaken|common|popular|traditional)\s+notion\b",
        r"\bnotion\s+(of|that)\b",
    ],
    "close": [
        r"\b(very|so|too|pretty|quite|getting|get|stay|keep|come|came|bring|cut|draw|how|are|is|was|were|be|been|to|will|would|can|could|should|must|don't|didn't|won't|nearly|almost)\s+close\b",
        r"\bclose\s+(to|the|a|an|my|your|our|their|it|them|out|down|up|in|off|on|by|at|enough|second|call|look|friend|friends|eye|gap|loop|range|deal|deals|account|accounts)\b",
    ],
    "front": [
        r"\b(in|at|on|to|from|the|up|out|battle|cold|warm|storm|water|store|home|web)\s+front\b",
        r"\bfront\s+(door|yard|page|row|line|seat|end|desk|runner|porch|window|wheel|panel|facing|of|and|to)\b",
    ],
    "craft": [
        r"\b(to|the|a|my|your|their|arts\s+and|witch|air|space|water|hover|hand|wood|leather|bush|mine|war|star)\s*craft\b",
        r"\bcraft\s+(beer|brewery|cocktail|coffee|store|fair|work|skill|skills|your|a|an|the|better|emails|messages|copy|pitches)\b",
    ],
}

POSITIVE_PAIN_KEYWORDS = [
    "alternative", "alternatives", "looking for", "switching from", "switch from",
    "migrate", "migrating", "migration", "too expensive", "overpriced", "price hike",
    "pricing", "replacement", "replace ", "hate ", "frustrated", "fed up",
    "anyone recommend", "recommendations", "recommend", "moving away", "ditching",
    "cancel", "worth it", "better than", "cheaper", "complaint", "slow", "bloated",
    "leaving", "dropped", "moved off", "instead of", "vs ", "versus", "renewal",
    "expensive", "cost ", "costs ", "switched to", "moving to", "evaluating",
    "compare", "comparing", "audit", "compliance tool",
]

SELF_PROMO_PATTERNS = [
    "show hn:", "launch hn:", "who is hiring", "who wants to be hired",
    "what are you working on?", "freelancer? seeking",
    "i built ", "i made ", "we built ", "we launched ", "launching my ",
    "open-source alternative i", "check out my ", "just launched ",
]


def get_default_db_file() -> str:
    return (
        os.getenv("SQLITE_DB_PATH")
        or os.getenv("STAR_INTEL_DB")
        or "star_intel_telemetry.db"
    )


DEFAULT_DB_FILE = get_default_db_file()


def _ensure_parent_dir(db_file: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_file))
    if parent:
        os.makedirs(parent, exist_ok=True)


def _clean_domain(domain: str) -> str:
    d = (domain or "").strip().lower()
    d = re.sub(r"^https?://", "", d).split("/")[0].split("?")[0]
    if d.startswith("www."):
        d = d[4:]
    return d or "unknown-domain"


def _strip_html(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"<p>", "\n", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"<br\s*/?>", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def is_ambiguous_competitor_name(name: str) -> bool:
    """Returns True if the competitor name is a generic English word or very short token."""
    raw = (name or "").strip().lower()
    if not raw:
        return True
    # Strip trailing .com/.app/.io/.so/.do if present to inspect base word
    base = re.sub(r"\.(com|app|io|so|do|ai|co|dev|net|org)$", "", raw)
    # Multi-word names like "Monday.com" with explicit TLD are less ambiguous in raw form,
    # but if only "Monday" is given (no dot), treat as ambiguous.
    if "." in raw:
        return False
    if " " in base:
        return False
    return base in AMBIGUOUS_SAAS_NAMES or len(base) <= 3


def _extract_category_keywords(product_summary: str, competitors: list) -> set:
    """Extracts domain/product category keywords from the startup brief and rival metadata."""
    text_parts = [product_summary or ""]
    for c in (competitors or []):
        if isinstance(c, dict):
            text_parts.append(str(c.get("name") or c.get("competitor_name") or ""))
            text_parts.append(str(c.get("domain") or c.get("competitor_domain") or ""))
            text_parts.append(str(c.get("gap") or c.get("exploitable_product_gap") or ""))
    joined = " ".join(text_parts).lower()

    extra = set()
    # Add peer competitor brand names / domains as strong disambiguating context
    for c in (competitors or []):
        if isinstance(c, dict):
            cname = str(c.get("name") or c.get("competitor_name") or "").strip().lower()
            cdom = str(c.get("domain") or c.get("competitor_domain") or "").strip().lower()
            if cname and len(cname) >= 4 and cname not in AMBIGUOUS_SAAS_NAMES:
                extra.add(cname)
            if cdom and "." in cdom:
                extra.add(cdom)
    # Extract known category terms appearing in product summary
    for sig in SAAS_CONTEXT_SIGNALS:
        if sig in joined:
            extra.add(sig)
    return extra


def _normalize_competitor(comp) -> dict:
    if isinstance(comp, dict):
        name = str(comp.get("competitor_name") or comp.get("name") or "").strip()
        dom = _clean_domain(str(comp.get("competitor_domain") or comp.get("domain") or ""))
        gap = str(comp.get("exploitable_product_gap") or "").strip()
        wedge = str(comp.get("sales_displacement_wedge") or "").strip()
        pricing_text = str(comp.get("pricing_model_and_cost") or "").strip()
        v_status = str(comp.get("verification_status") or "").strip()
    else:
        name = str(comp or "").strip()
        dom = ""
        gap = ""
        wedge = ""
        pricing_text = ""
        v_status = ""
    short_name = re.sub(r"\s*\([^)]*\)\s*", "", name).strip()
    if not short_name and dom and dom != "unknown-domain":
        short_name = dom.split(".")[0].capitalize()

    aliases = []
    if short_name:
        aliases.append(short_name)
        stripped = _CORP_SUFFIX_RE.sub("", short_name).strip()
        if stripped and stripped.lower() != short_name.lower() and len(stripped) >= 4 and not is_ambiguous_competitor_name(stripped):
            aliases.append(stripped)
        first_tok = short_name.split()[0].strip() if " " in short_name else ""
        if first_tok and len(first_tok) >= 5 and not is_ambiguous_competitor_name(first_tok) and first_tok.lower() not in {a.lower() for a in aliases}:
            aliases.append(first_tok)

    return {
        "name": short_name,
        "aliases": aliases,
        "domain": dom if dom != "unknown-domain" else "",
        "gap": gap,
        "wedge": wedge,
        "pricing_text": pricing_text,
        "verification_status": v_status,
        "ambiguous": is_ambiguous_competitor_name(short_name),
    }


def _extract_category_pain_queries(product_summary: str, competitors: list) -> tuple[list[tuple[str, str, str]], set[str]]:
    """
    Derives high-signal category pain queries and domain keywords from product_summary
    and competitor metadata so niche B2B startups get fresh 2026 buyer threads even
    when individual competitors have low discussion volume.
    """
    parts = [product_summary or ""]
    for c in (competitors or []):
        if isinstance(c, dict):
            parts.append(str(c.get("name") or c.get("competitor_name") or ""))
            parts.append(str(c.get("gap") or c.get("exploitable_product_gap") or ""))
    joined = " ".join(parts).lower()

    queries: list[tuple[str, str, str]] = []
    cat_terms: set[str] = set()
    seen_q: set[str] = set()

    for triggers, cat_label, pack_queries in _VERTICAL_CATEGORY_PACKS:
        hits = [t for t in triggers if t in joined]
        if hits:
            cat_terms.update(hits)
            cat_terms.update(w for t in triggers if len(t) >= 4 for w in [t])
            for q_text, intent_lbl in pack_queries:
                ql = q_text.lower()
                if ql not in seen_q:
                    seen_q.add(ql)
                    queries.append((q_text, intent_lbl, cat_label))

    # Dynamic domain phrase extraction from product_summary for any vertical
    words = re.findall(r"[a-z][a-z0-9\-]{2,}", (product_summary or "").lower())
    salient = [w for w in words if w not in _CATEGORY_STOPWORDS and len(w) >= 4]
    # Deduplicate preserving order
    uniq_salient = []
    for w in salient:
        if w not in uniq_salient:
            uniq_salient.append(w)
    cat_terms.update(uniq_salient[:12])

    if len(uniq_salient) >= 2 and len(queries) < 4:
        phrase = " ".join(uniq_salient[:2])
        cat_label = " ".join(w.capitalize() for w in uniq_salient[:2])
        for suffix, intent_lbl in [
            ("software alternative", "Alternative Search"),
            ("tool pricing", "Pricing Pain"),
            ("platform recommendation", "Alternative Search"),
        ]:
            q_text = f"{phrase} {suffix}"
            if q_text.lower() not in seen_q:
                seen_q.add(q_text.lower())
                queries.append((q_text, intent_lbl, cat_label))

    return queries[:6], cat_terms


def _format_age_meta(published_ts: int, now_ts: int | None = None) -> tuple[int, bool, str]:
    """Returns (age_days, is_stale, recency_label) for a thread timestamp."""
    ref = int(now_ts if now_ts is not None else time.time())
    if not published_ts or published_ts <= 0:
        return 999, True, "⚠ Unknown date"
    age_days = max(0, (ref - int(published_ts)) // 86400)
    if age_days <= 30:
        return age_days, False, f"Fresh ({age_days}d ago)"
    if age_days <= 90:
        return age_days, False, f"Fresh ({max(1, age_days // 30)}mo ago)"
    if age_days <= 180:
        return age_days, False, f"Recent ({max(3, age_days // 30)}mo ago)"
    if age_days <= FRESH_WINDOW_DAYS:
        return age_days, False, f"{max(6, age_days // 30)}mo ago"
    return age_days, True, f"⚠ Stale ({max(12, age_days // 30)}mo old)"


def _has_explicit_brand_usage(text_lower: str, comp_name: str, comp_domain: str) -> bool:
    """Checks for unmistakable SaaS-brand usage of a potentially ambiguous word."""
    if comp_domain and comp_domain.lower() in text_lower:
        return True
    n = re.escape(comp_name.lower().strip())
    if not n:
        return False
    brand_patterns = [
        rf"\b{n}\.(com|app|io|so|do|ai|dev|co)\b",
        rf"\b(switching|switch|switched|migrating|migrate|migrated|moving|moved|ditching|replacing|leaving)\s+(from|off|away\s+from)\s+{n}\b",
        rf"\b(alternative[s]?\s+to|replacement\s+for)\s+{n}\b",
        rf"\b{n}\s+(alternative[s]?|pricing|plans?|seats?|per[- ]seat|crm|workspace|app|software|tool|boards?|docs?|wiki|inbox|issues?|tickets?|migration|subscription|review[s]?|vs\.?|versus)\b",
        rf"\b(vs\.?|versus)\s+{n}\b",
        rf"\b(using|use|tried|hate|love|paying\s+for|cancel(?:ing|led)?)\s+{n}\b",
    ]
    return any(re.search(pat, text_lower) for pat in brand_patterns)


def _has_only_incidental_usage(text_lower: str, comp_name: str, comp_domain: str) -> bool:
    """
    Detects when an ambiguous word only appears in generic English phrases
    (e.g., 'on Monday our SaaS team...' or 'linear regression in our app')
    rather than referring to the SaaS product.
    """
    if comp_domain and comp_domain.lower() in text_lower:
        return False
    base = comp_name.lower().strip()
    patterns = INCIDENTAL_WORD_PATTERNS.get(base, [])
    if not patterns:
        return False

    # Mask out all incidental matches; if the competitor name no longer appears as a standalone token,
    # every occurrence was incidental generic English!
    masked = text_lower
    for pat in patterns:
        masked = re.sub(pat, " ", masked)
    return not bool(re.search(r"\b" + re.escape(base) + r"\b", masked))


def is_relevant_software_thread(
    title: str,
    body: str,
    comp_name: str,
    comp_domain: str = "",
    category_keywords: set | None = None,
    subreddit: str = "",
) -> bool:
    """
    Strict disambiguation filter preventing false-positive matches on common
    English words used as SaaS brand names (Linear, Monday, Notion, Craft, Front, Close).
    """
    combined = f"{title or ''} {body or ''}".strip()
    if not combined:
        return False
    if is_non_buyer_switch_thread(title, body, subreddit=subreddit):
        return False
    tl = combined.lower()

    if not _mentions_competitor(combined, comp_name, comp_domain):
        return False

    ambiguous = is_ambiguous_competitor_name(comp_name)
    explicit_domain = bool(comp_domain and comp_domain.lower() in tl)

    # Always reject explicitly off-topic subreddits for ambiguous words unless exact domain is present
    if ambiguous and subreddit and subreddit.lower() in NON_SOFTWARE_SUBREDDITS and not explicit_domain:
        return False

    # Reject unrelated topics (linear algebra, days of the week, audio gear, craft beer, etc.)
    if not explicit_domain:
        for bad_pat in UNRELATED_TOPIC_PATTERNS:
            if re.search(bad_pat, tl):
                return False

    if not ambiguous:
        # Even for non-ambiguous names, reject purely audio/math/craft hobby noise if no SaaS signal
        return True

    # For ambiguous words, reject if every occurrence of the word is an incidental English phrase
    if _has_only_incidental_usage(tl, comp_name, comp_domain):
        return False

    # Require software/SaaS context signals
    all_signals = SAAS_CONTEXT_SIGNALS | (category_keywords or set())
    signal_hits = 0
    for sig in all_signals:
        if len(sig) <= 3:
            if re.search(r"\b" + re.escape(sig) + r"\b", tl):
                signal_hits += 1
        elif sig in tl:
            signal_hits += 1
        if signal_hits >= 3:
            break

    explicit_brand = _has_explicit_brand_usage(tl, comp_name, comp_domain)

    # Explicit domain (e.g. "monday.com", "linear.app") + at least 1 software/SaaS signal
    if explicit_domain and signal_hits >= 1:
        return True
    # Explicit brand usage phrasing (e.g. "switching from Linear", "Monday pricing") + >= 1 SaaS signal
    if explicit_brand and signal_hits >= 1:
        return True
    # Otherwise require strong multi-signal software/SaaS context (>= 2 distinct signals)
    # AND competitor name appearing in title OR with non-incidental brand proximity
    if signal_hits >= 2 and _mentions_competitor(title or "", comp_name, comp_domain):
        return True
    return False


def init_switch_leads_db(db_file: str | None = None) -> None:
    target_db = db_file or get_default_db_file()
    _ensure_parent_dir(target_db)
    conn = sqlite3.connect(target_db, timeout=15)
    c = conn.cursor()
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS switch_leads_cache (
            cache_key TEXT PRIMARY KEY,
            domain TEXT NOT NULL,
            scan_date TEXT NOT NULL,
            competitors_json TEXT,
            leads_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


def get_cached_switch_leads(
    domain: str, scan_date: str, db_file: str | None = None
) -> list | None:
    target_db = db_file or get_default_db_file()
    try:
        init_switch_leads_db(target_db)
        clean_dom = _clean_domain(domain)
        cache_key = f"{clean_dom}:{scan_date}"
        conn = sqlite3.connect(target_db, timeout=15)
        row = conn.execute(
            "SELECT leads_json FROM switch_leads_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        conn.close()
        if row and row[0]:
            parsed = json.loads(row[0])
            if isinstance(parsed, list):
                return parsed
    except Exception:
        pass
    return None


def set_cached_switch_leads(
    domain: str,
    scan_date: str,
    competitors: list,
    leads: list,
    db_file: str | None = None,
) -> None:
    target_db = db_file or get_default_db_file()
    try:
        init_switch_leads_db(target_db)
        clean_dom = _clean_domain(domain)
        cache_key = f"{clean_dom}:{scan_date}"
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        conn = sqlite3.connect(target_db, timeout=15)
        conn.execute(
            """
            INSERT OR REPLACE INTO switch_leads_cache
                (cache_key, domain, scan_date, competitors_json, leads_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                cache_key,
                clean_dom,
                scan_date,
                json.dumps(competitors),
                json.dumps(leads),
                now_iso,
            ),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[switch_leads] Cache write warning: {e}")


def _http_get_json(url: str, timeout: float = 6.5, user_agent: str | None = None) -> dict | list | None:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent or USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8", errors="ignore"))
    except Exception:
        return None


def _extract_pain_snippet(title: str, body: str, comp_name: str, max_len: int = 240) -> str:
    body_clean = _strip_html(body)
    title_clean = _strip_html(title)
    if not body_clean or body_clean.lower() in ("[removed]", "[deleted]"):
        return title_clean[:max_len]

    lower_body = body_clean.lower()
    comp_l = comp_name.lower()

    anchor_idx = lower_body.find(comp_l)
    if anchor_idx == -1:
        for kw in POSITIVE_PAIN_KEYWORDS:
            idx = lower_body.find(kw)
            if idx != -1:
                anchor_idx = idx
                break
    if anchor_idx == -1:
        anchor_idx = 0

    start = max(0, anchor_idx - 70)
    if start > 0:
        space_idx = body_clean.find(" ", start)
        if space_idx != -1 and space_idx < anchor_idx:
            start = space_idx + 1
    end = min(len(body_clean), start + max_len)
    snippet = body_clean[start:end].strip()
    if start > 0:
        snippet = "..." + snippet
    if end < len(body_clean):
        snippet = snippet.rstrip(" ,.;:") + "..."
    return snippet


def _mentions_competitor(text: str, comp_name: str, comp_domain: str, aliases: list | None = None) -> bool:
    tl = (text or "").lower()
    candidates = [comp_name] + list(aliases or [])
    for cand in candidates:
        name_l = (cand or "").lower().strip()
        if name_l and len(name_l) >= 3:
            if len(name_l) <= 6 or is_ambiguous_competitor_name(name_l):
                if re.search(r"\b" + re.escape(name_l) + r"\b", tl):
                    return True
            elif name_l in tl:
                return True
    if comp_domain:
        dom_l = comp_domain.lower().strip()
        if dom_l and dom_l in tl:
            return True
        stem = dom_l.split(".")[0]
        if len(stem) >= 4 and not is_ambiguous_competitor_name(stem):
            if re.search(r"\b" + re.escape(stem) + r"\b", tl):
                return True
    return False


def _is_relevant_category_thread(
    title: str,
    body: str,
    category_terms: set[str],
    subreddit: str = "",
) -> bool:
    """Validates category-level switch-intent threads (must show real buyer/pain intent + category relevance)."""
    combined = f"{title or ''} {body or ''}".strip()
    if not combined or len(combined) < 25:
        return False
    if is_non_buyer_switch_thread(title, body, subreddit=subreddit):
        return False
    tl = combined.lower()
    title_l = (title or "").lower()

    if subreddit and subreddit.lower() in NON_SOFTWARE_SUBREDDITS:
        return False
    if any(sp in title_l or sp in tl[:140] for sp in SELF_PROMO_PATTERNS):
        return False
    for bad_pat in UNRELATED_TOPIC_PATTERNS:
        if re.search(bad_pat, tl):
            return False

    pain_hit = any(kw in tl for kw in POSITIVE_PAIN_KEYWORDS) or ("?" in title_l)
    if not pain_hit:
        return False

    term_hits = 0
    for term in (category_terms or set()):
        if len(term) <= 3:
            if re.search(r"\b" + re.escape(term) + r"\b", tl):
                term_hits += 1
        elif term in tl:
            term_hits += 2 if " " in term else 1
        if term_hits >= 2:
            return True
    return False


def _score_candidate(title: str, body: str, published_ts: int, intent_keyword: str) -> int:
    combined = f"{title} {body}".lower()
    title_l = (title or "").lower()
    score = 0

    if any(sp in title_l or sp in combined[:140] for sp in SELF_PROMO_PATTERNS):
        score -= 5

    if "?" in title_l:
        score += 3
    if intent_keyword in combined:
        score += 2

    hits = 0
    for kw in POSITIVE_PAIN_KEYWORDS:
        if kw in combined:
            hits += 1
    score += min(hits * 2, 10)

    if len(body) >= 60:
        score += 2
    if len(body) >= 160:
        score += 1

    now_ts = int(time.time())
    age_days = max(0, (now_ts - published_ts) // 86400) if published_ts > 0 else 999
    if age_days <= 90:
        score += 3
    elif age_days <= 365:
        score += 2
    elif age_days <= 730:
        score += 1

    return score


def _build_disambiguated_query(
    comp: dict,
    intent_kw: str,
    peer_name: str = "",
    exact_quote_brand: bool = False,
) -> str:
    """
    Builds a high-precision search query, adding software/domain context for ambiguous names.
    When `exact_quote_brand=True` (used for HN Algolia), wraps the brand name in double quotes
    to prevent Algolia typo-tolerance from matching unrelated words (e.g. 'Drata' -> 'data',
    'Vanta' -> 'want a').
    """
    name = comp["name"]
    domain = comp.get("domain") or ""
    q_name = f'"{name}"' if exact_quote_brand and name else name
    q_dom = f'"{domain}"' if exact_quote_brand and domain else domain
    q_peer = f'"{peer_name}"' if exact_quote_brand and peer_name else peer_name

    if not comp.get("ambiguous"):
        if intent_kw == "leaving":
            return f"leaving {q_name}"
        if intent_kw == "broad":
            return q_name
        return f"{q_name} {intent_kw}"

    # For generic English words (Monday, Linear, Notion, Craft, Front, Close), anchor the query!
    if intent_kw == "vs" and peer_name and peer_name.lower() != name.lower():
        return f"{q_name} vs {q_peer}"
    if intent_kw == "leaving":
        return f"leaving {q_dom or q_name} software"
    if intent_kw == "broad":
        return f"{q_dom or q_name} software pricing"
    if domain:
        if intent_kw in ("alternative", "pricing"):
            return f"{q_dom} {intent_kw}"
        return f"{q_name} {intent_kw} software"
    return f"{q_name} software {intent_kw}"


def _search_hn_algolia(
    comp: dict,
    intent_kw: str,
    intent_label: str,
    category_keywords: set,
    peer_name: str = "",
    hits_per_page: int = 12,
    by_date: bool = True,
    window_days: int = FRESH_WINDOW_DAYS,
) -> list:
    query = _build_disambiguated_query(comp, intent_kw, peer_name=peer_name, exact_quote_brand=True)
    since_ts = int(time.time()) - int(window_days) * 86400
    endpoint = "search_by_date" if by_date else "search"
    url = (
        f"https://hn.algolia.com/api/v1/{endpoint}?query="
        + urllib.parse.quote(query)
        + f"&tags=(comment,story)&numericFilters=created_at_i>{since_ts}&hitsPerPage={int(hits_per_page)}"
    )
    data = _http_get_json(url, timeout=6.5)
    if not isinstance(data, dict):
        return []

    results = []
    aliases = comp.get("aliases") or []
    for hit in data.get("hits", []):
        oid = str(hit.get("objectID") or "").strip()
        if not oid:
            continue
        title = _strip_html(hit.get("story_title") or hit.get("title") or "")
        body = _strip_html(hit.get("comment_text") or hit.get("story_text") or "")
        if not title and not body:
            continue
        if title.strip().lower() in ("[dead]", "[deleted]", "[removed]"):
            continue
        combined = f"{title} {body}"
        if not _mentions_competitor(combined, comp["name"], comp["domain"], aliases=aliases):
            continue
        if comp.get("ambiguous") and not is_relevant_software_thread(
            title, body, comp["name"], comp["domain"], category_keywords=category_keywords
        ):
            continue
        tl = combined.lower()
        if any(sp in (title or "").lower() or sp in tl[:140] for sp in SELF_PROMO_PATTERNS):
            continue
        if intent_kw == "broad":
            if not any(kw in tl for kw in POSITIVE_PAIN_KEYWORDS):
                continue

        created_i = int(hit.get("created_at_i") or 0)
        pub_date = (
            datetime.fromtimestamp(created_i, tz=timezone.utc).strftime("%Y-%m-%d")
            if created_i > 0
            else str(hit.get("created_at") or "")[:10]
        )
        score = _score_candidate(title, body, created_i, intent_kw if intent_kw != "broad" else "alternative")
        if score < 0:
            continue

        snippet = _extract_pain_snippet(title, body, comp["name"])
        results.append(
            {
                "competitor_targeted": comp["name"],
                "competitor_domain": comp["domain"],
                "query_matched": query,
                "intent_type": intent_label,
                "source_platform": "Hacker News",
                "thread_title": title or f"HN discussion mentioning {comp['name']}",
                "source_url": f"https://news.ycombinator.com/item?id={oid}",
                "pain_snippet": snippet,
                "published_date": pub_date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "author": str(hit.get("author") or "hn_user"),
                "provenance_status": "observed",
                "_score": score,
                "_ts": created_i,
                "_direct_comp": 1,
            }
        )
    return results


def _search_hn_category_pain(
    query: str,
    intent_label: str,
    category_tag: str,
    category_terms: set[str],
    norm_comps: list,
    hits_per_page: int = 12,
    window_days: int = FRESH_WINDOW_DAYS,
) -> list:
    since_ts = int(time.time()) - int(window_days) * 86400
    url = (
        "https://hn.algolia.com/api/v1/search_by_date?query="
        + urllib.parse.quote(query)
        + f"&tags=(comment,story)&numericFilters=created_at_i>{since_ts}&hitsPerPage={int(hits_per_page)}"
    )
    data = _http_get_json(url, timeout=6.5)
    if not isinstance(data, dict):
        return []

    results = []
    for hit in data.get("hits", []):
        oid = str(hit.get("objectID") or "").strip()
        if not oid:
            continue
        title = _strip_html(hit.get("story_title") or hit.get("title") or "")
        body = _strip_html(hit.get("comment_text") or hit.get("story_text") or "")
        if title.strip().lower() in ("[dead]", "[deleted]", "[removed]"):
            continue
        if not _is_relevant_category_thread(title, body, category_terms):
            continue

        combined = f"{title} {body}"
        matched_comp = None
        for c in norm_comps:
            if _mentions_competitor(combined, c["name"], c["domain"], aliases=c.get("aliases")):
                matched_comp = c
                break

        created_i = int(hit.get("created_at_i") or 0)
        pub_date = (
            datetime.fromtimestamp(created_i, tz=timezone.utc).strftime("%Y-%m-%d")
            if created_i > 0
            else str(hit.get("created_at") or "")[:10]
        )
        score = _score_candidate(title, body, created_i, "alternative")
        if score < 1:
            continue

        target_lbl = matched_comp["name"] if matched_comp else f"Category ({category_tag})"
        target_dom = matched_comp["domain"] if matched_comp else ""
        results.append(
            {
                "competitor_targeted": target_lbl,
                "competitor_domain": target_dom,
                "query_matched": query,
                "intent_type": intent_label,
                "source_platform": "Hacker News",
                "thread_title": title or f"HN {category_tag} discussion",
                "source_url": f"https://news.ycombinator.com/item?id={oid}",
                "pain_snippet": _extract_pain_snippet(title, body, matched_comp["name"] if matched_comp else category_tag),
                "published_date": pub_date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "author": str(hit.get("author") or "hn_user"),
                "provenance_status": "observed",
                "_score": score,
                "_ts": created_i,
                "_direct_comp": 1 if matched_comp else 0,
            }
        )
    return results


def _search_reddit_live(
    query: str,
    intent_kw: str,
    intent_label: str,
    comp: dict | None,
    category_keywords: set,
    category_tag: str = "",
    norm_comps: list | None = None,
    limit: int = 15,
) -> list:
    """
    Searches live Reddit JSON search (t=year, sort=new) using a descriptive Reddit User-Agent,
    with fallback from www.reddit.com to old.reddit.com.
    """
    qs = urllib.parse.urlencode(
        {
            "q": query,
            "sort": "new",
            "t": "year",
            "limit": int(limit),
            "raw_json": "1",
        }
    )
    data = None
    for host in ("https://www.reddit.com", "https://old.reddit.com"):
        data = _http_get_json(f"{host}/search.json?{qs}", timeout=6.5, user_agent=REDDIT_USER_AGENT)
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            break

    if not isinstance(data, dict):
        return []

    children = (data.get("data") or {}).get("children") or []
    results = []
    for ch in children:
        item = (ch or {}).get("data") if isinstance(ch, dict) else None
        if not isinstance(item, dict):
            continue
        title = _strip_html(item.get("title") or "")
        selftext = _strip_html(item.get("selftext") or "")
        permalink = str(item.get("permalink") or "").strip()
        subreddit = str(item.get("subreddit") or "").strip()
        if not title or not permalink:
            continue
        if selftext.lower() in ("[removed]", "[deleted]"):
            selftext = ""

        combined = f"{title} {selftext}"
        if comp is not None:
            if not _mentions_competitor(combined, comp["name"], comp["domain"], aliases=comp.get("aliases")):
                continue
            if comp.get("ambiguous") and not is_relevant_software_thread(
                title, selftext, comp["name"], comp["domain"], category_keywords=category_keywords, subreddit=subreddit
            ):
                continue
            target_lbl = comp["name"]
            target_dom = comp["domain"]
            direct_flag = 1
        else:
            if not _is_relevant_category_thread(title, selftext, category_keywords, subreddit=subreddit):
                continue
            matched_comp = None
            for c in (norm_comps or []):
                if _mentions_competitor(combined, c["name"], c["domain"], aliases=c.get("aliases")):
                    matched_comp = c
                    break
            target_lbl = matched_comp["name"] if matched_comp else f"Category ({category_tag})"
            target_dom = matched_comp["domain"] if matched_comp else ""
            direct_flag = 1 if matched_comp else 0

        created_utc = int(float(item.get("created_utc") or 0))
        pub_date = (
            datetime.fromtimestamp(created_utc, tz=timezone.utc).strftime("%Y-%m-%d")
            if created_utc > 0
            else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        )
        score = _score_candidate(title, selftext, created_utc, intent_kw)
        if score < 0:
            continue

        sub_label = subreddit or "saas"
        full_url = permalink if permalink.startswith("http") else f"https://www.reddit.com{permalink}"
        results.append(
            {
                "competitor_targeted": target_lbl,
                "competitor_domain": target_dom,
                "query_matched": query,
                "intent_type": intent_label,
                "source_platform": f"Reddit (r/{sub_label})",
                "thread_title": title,
                "source_url": full_url,
                "pain_snippet": _extract_pain_snippet(title, selftext, comp["name"] if comp else category_tag),
                "published_date": pub_date,
                "author": f"u/{item.get('author') or 'redditor'}",
                "provenance_status": "observed",
                "_score": score + 1,
                "_ts": created_utc,
                "_direct_comp": direct_flag,
            }
        )
    return results


def _search_reddit_pullpush(
    comp: dict,
    intent_kw: str,
    intent_label: str,
    category_keywords: set,
    peer_name: str = "",
    size: int = 12,
    window_days: int = FRESH_WINDOW_DAYS,
) -> list:
    query = _build_disambiguated_query(comp, intent_kw, peer_name=peer_name)
    after_ts = int(time.time()) - int(window_days) * 86400
    url = (
        "https://api.pullpush.io/reddit/search/submission/?q="
        + urllib.parse.quote(query)
        + f"&after={after_ts}&size={int(size)}&sort=desc&sort_type=created_utc"
    )
    data = _http_get_json(url, timeout=4.5)
    if not isinstance(data, dict):
        return []

    results = []
    aliases = comp.get("aliases") or []
    for item in data.get("data", []):
        title = _strip_html(item.get("title") or "")
        selftext = _strip_html(item.get("selftext") or "")
        permalink = str(item.get("permalink") or "").strip()
        subreddit = str(item.get("subreddit") or "").strip()
        if not title or not permalink:
            continue
        if selftext.lower() in ("[removed]", "[deleted]"):
            selftext = ""
        combined = f"{title} {selftext}"
        if not _mentions_competitor(combined, comp["name"], comp["domain"], aliases=aliases):
            continue
        if comp.get("ambiguous") and not is_relevant_software_thread(
            title,
            selftext,
            comp["name"],
            comp["domain"],
            category_keywords=category_keywords,
            subreddit=subreddit,
        ):
            continue

        created_utc = int(float(item.get("created_utc") or 0))
        pub_date = (
            datetime.fromtimestamp(created_utc, tz=timezone.utc).strftime("%Y-%m-%d")
            if created_utc > 0
            else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        )
        score = _score_candidate(title, selftext, created_utc, intent_kw)
        if score < 0:
            continue

        sub_label = subreddit or "saas"
        snippet = _extract_pain_snippet(title, selftext, comp["name"])
        full_url = (
            permalink if permalink.startswith("http") else f"https://www.reddit.com{permalink}"
        )
        results.append(
            {
                "competitor_targeted": comp["name"],
                "competitor_domain": comp["domain"],
                "query_matched": query,
                "intent_type": intent_label,
                "source_platform": f"Reddit (r/{sub_label})",
                "thread_title": title,
                "source_url": full_url,
                "pain_snippet": snippet,
                "published_date": pub_date,
                "author": f"u/{item.get('author') or 'redditor'}",
                "provenance_status": "observed",
                "_score": score + 1,
                "_ts": created_utc,
                "_direct_comp": 1,
            }
        )
    return results


def _search_stackexchange(
    comp: dict,
    category_keywords: set,
    page_size: int = 6,
    window_days: int = FRESH_WINDOW_DAYS,
) -> list:
    query = _build_disambiguated_query(comp, "alternative")
    from_ts = int(time.time()) - int(window_days) * 86400
    url = (
        "https://api.stackexchange.com/2.3/search/advanced?"
        f"order=desc&sort=creation&fromdate={from_ts}&site=softwarerecs&pagesize={int(page_size)}&filter=withbody&q="
        + urllib.parse.quote(query)
    )
    data = _http_get_json(url, timeout=6.0)
    if not isinstance(data, dict):
        return []

    results = []
    aliases = comp.get("aliases") or []
    for item in data.get("items", []):
        title = _strip_html(item.get("title") or "")
        body = _strip_html(item.get("body") or "")
        link = str(item.get("link") or "").strip()
        if not title or not link:
            continue
        if not _mentions_competitor(f"{title} {body}", comp["name"], comp["domain"], aliases=aliases):
            continue
        if comp.get("ambiguous") and not is_relevant_software_thread(
            title,
            body,
            comp["name"],
            comp["domain"],
            category_keywords=category_keywords | {"software"},
        ):
            continue

        created_ts = int(item.get("creation_date") or 0)
        pub_date = (
            datetime.fromtimestamp(created_ts, tz=timezone.utc).strftime("%Y-%m-%d")
            if created_ts > 0
            else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        )
        score = _score_candidate(title, body, created_ts, "alternative") + 2
        results.append(
            {
                "competitor_targeted": comp["name"],
                "competitor_domain": comp["domain"],
                "query_matched": query,
                "intent_type": "Alternative Search",
                "source_platform": "StackExchange",
                "thread_title": title,
                "source_url": link,
                "pain_snippet": _extract_pain_snippet(title, body, comp["name"]),
                "published_date": pub_date,
                "author": str((item.get("owner") or {}).get("display_name") or "se_user"),
                "provenance_status": "observed",
                "_score": score,
                "_ts": created_ts,
                "_direct_comp": 1,
            }
        )
    return results


def _collect_allowed_comp_prices(
    comp_map: dict | None,
    allowed_price_amounts: set | None = None,
) -> set[str]:
    allowed: set[str] = set(allowed_price_amounts or ())
    try:
        from star_intel_growth import extract_dollar_tokens
    except Exception:
        return allowed
    for cm in (comp_map or {}).values():
        if not isinstance(cm, dict):
            continue
        vs = str(cm.get("verification_status") or "").lower()
        if "observed" in vs and "unverified" not in vs and "inferred" not in vs and "quote-only" not in vs:
            for tok in extract_dollar_tokens(str(cm.get("pricing_text") or "")):
                allowed.add(tok["norm_amount"])
    return allowed


def _sanitize_outreach_text(text: str, allowed_amounts: set[str]) -> str:
    try:
        from star_intel_growth import strip_unverified_dollar_claims
        return strip_unverified_dollar_claims(text, allowed_amounts)
    except Exception:
        return str(text or "")


def _format_target_phrase(comp_name: str) -> tuple[str, bool]:
    """Converts internal 'Category (X)' label into natural outreach phrasing."""
    raw = str(comp_name or "").strip()
    m = re.match(r"^Category\s*\(([^)]+)\)$", raw, flags=re.IGNORECASE)
    if m:
        return f"{m.group(1).strip().lower()} tools", True
    return raw or "that tool", False


def _generate_template_reply(
    lead: dict,
    startup_name: str,
    target_domain: str,
    product_summary: str,
    comp_map: dict,
    allowed_price_amounts: set | None = None,
) -> str:
    allowed = _collect_allowed_comp_prices(comp_map, allowed_price_amounts)
    comp_name = lead.get("competitor_targeted") or "that tool"
    display_target, is_cat = _format_target_phrase(comp_name)
    intent = lead.get("intent_type") or "Alternative Search"
    comp_meta = comp_map.get(comp_name.lower(), {})
    wedge = _sanitize_outreach_text(comp_meta.get("wedge") or comp_meta.get("gap") or "", allowed)
    product_ref = (
        f"{startup_name} ({target_domain})"
        if startup_name and startup_name.lower() != target_domain.lower()
        else target_domain
    )

    if intent == "Pricing Pain":
        opener = (
            f"Ran into the same pricing frustration teams mention with {display_target}."
        )
    elif intent == "Migration Intent":
        opener = (
            f"Switching {display_target} is usually painful when you just want a clean drop-in workflow."
            if is_cat
            else f"Migrating off {display_target} is usually painful when you just want a clean drop-in workflow."
        )
    elif intent == "Head-to-Head Eval":
        opener = f"If you're still comparing options across {display_target}, one angle worth checking:" if is_cat else f"If you're still comparing options against {display_target}, one angle worth checking:"
    else:
        opener = (
            f"Saw you're evaluating {display_target}."
            if is_cat
            else f"Saw you're weighing alternatives to {display_target}."
        )

    if wedge:
        middle = (
            f"We built {product_ref} specifically to solve this — "
            f"{wedge[0].lower() + wedge[1:] if len(wedge) > 1 else wedge}."
        )
    elif product_summary:
        short_sum = _sanitize_outreach_text(product_summary.split(".")[0].strip(), allowed)
        middle = f"Full disclosure I work on {product_ref} ({short_sum})."
    else:
        middle = f"Full disclosure I'm building {product_ref} as a leaner option here."

    closer = "Happy to share a side-by-side comparison or answer technical questions—no pitch."
    return _sanitize_outreach_text(f"{opener} {middle} {closer}", allowed)


def _generate_template_outreach_pack(
    lead: dict,
    startup_name: str,
    target_domain: str,
    product_summary: str,
    comp_map: dict,
    allowed_price_amounts: set | None = None,
) -> dict:
    """
    Deterministically builds a 3-angle outreach pack for a switch-intent lead:
      1. Public thread reply (`outreach_reply`) — peer-helpful, non-spammy
      2. Direct message (`dm_draft`) — short X / LinkedIn DM opener
      3. Cold email (`cold_email_subject` + `cold_email_body`) — subject + 3-sentence pitch
         anchored strictly to the observed competitor pain point (no invented metrics or prices)
    """
    allowed = _collect_allowed_comp_prices(comp_map, allowed_price_amounts)
    comp_name = lead.get("competitor_targeted") or "that tool"
    display_target, is_cat = _format_target_phrase(comp_name)
    intent = lead.get("intent_type") or "Alternative Search"
    platform = lead.get("source_platform") or "a public thread"
    thread_title = (lead.get("thread_title") or "").strip()
    pain_snippet = (lead.get("pain_snippet") or "").strip()
    comp_meta = comp_map.get(comp_name.lower(), {})
    wedge = _sanitize_outreach_text((comp_meta.get("wedge") or "").strip(), allowed)
    gap = _sanitize_outreach_text((comp_meta.get("gap") or "").strip(), allowed)
    edge = wedge or gap
    brand_label = (startup_name or target_domain or "our team").strip()
    product_ref = (
        f"{brand_label} ({target_domain})"
        if brand_label and target_domain and brand_label.lower() != target_domain.lower()
        else (target_domain or brand_label)
    )

    public_reply = _generate_template_reply(
        lead,
        startup_name,
        target_domain,
        product_summary,
        comp_map,
        allowed_price_amounts=allowed,
    )

    # 2. Short X / LinkedIn DM opener
    short_edge = (
        edge[0].lower() + edge[1:] if len(edge) > 1 else edge
    ).rstrip(".")
    if short_edge:
        dm_draft = (
            f"Hey — saw your {platform} post about {display_target}. "
            f"We're building {product_ref} around {short_edge}; happy to send a quick side-by-side breakdown if you're still evaluating."
        )
    else:
        dm_draft = (
            f"Hey — caught your {platform} note on {display_target}. "
            f"We built {product_ref} as a leaner alternative; happy to share a quick comparison doc if it's still on your radar."
        )

    # 3. Cold Email (subject + 3-sentence pitch anchored to the competitor pain point)
    if intent == "Pricing Pain":
        cold_subject = f"Saw your {display_target} pricing note"
        s1 = f"Saw your post on {platform} flagging pricing friction with {display_target}."
    elif intent == "Migration Intent":
        cold_subject = f"Switching {display_target} cleanly" if is_cat else f"Moving off {display_target} cleanly"
        s1 = f"Saw your {platform} thread about migrating away from {display_target}."
    elif intent == "Head-to-Head Eval":
        cold_subject = f"Quick {display_target} comparison note"
        s1 = f"Noticed you're comparing options around {display_target} on {platform}."
    else:
        cold_subject = f"Leaner option for {display_target} ({brand_label})" if is_cat else f"Alternative to {display_target} ({brand_label})"
        s1 = f"Saw your {platform} post evaluating {display_target}." if is_cat else f"Saw your {platform} post looking for an alternative to {display_target}."

    pain_cue = thread_title[:95] if thread_title else pain_snippet[:95]
    if short_edge:
        s2 = f"We built {product_ref} specifically to address that exact bottleneck ({short_edge}) without the overhead teams run into with {display_target}."
    elif product_summary:
        s2 = f"We built {product_ref} ({_sanitize_outreach_text(product_summary.split('.')[0].strip(), allowed)}) to give teams dealing with \"{pain_cue}\" a cleaner path forward."
    else:
        s2 = f"We built {product_ref} to give teams dealing with \"{pain_cue}\" a simpler, drop-in option."

    s3 = (
        f"Would it be useful if I sent a concise 1-page {brand_label} breakdown tailored to your workflow?"
        if is_cat
        else f"Would it be useful if I sent a concise 1-page {brand_label} vs. {display_target} breakdown tailored to your workflow?"
    )
    cold_body = f"{s1} {s2} {s3}"

    return {
        "outreach_reply": _sanitize_outreach_text(public_reply, allowed),
        "dm_draft": _sanitize_outreach_text(dm_draft, allowed),
        "cold_email_subject": _sanitize_outreach_text(cold_subject, allowed),
        "cold_email_body": _sanitize_outreach_text(cold_body, allowed),
    }


def ensure_switch_leads_outreach_pack(
    leads: list,
    startup_name: str = "",
    target_domain: str = "",
    product_summary: str = "",
    competitors: list | None = None,
    allowed_price_amounts: set | None = None,
) -> list:
    """
    Ensures every switch-intent lead dict carries all 3 outreach channels
    (`outreach_reply`, `dm_draft`, `cold_email_subject`, `cold_email_body`),
    sanitizing any fabricated/conflicting dollar prices.
    """
    if not isinstance(leads, list):
        return []
    comp_map = {}
    for c in (competitors or []):
        nc = _normalize_competitor(c)
        if nc["name"]:
            comp_map[nc["name"].lower()] = nc
    allowed = _collect_allowed_comp_prices(comp_map, allowed_price_amounts)

    for lead in leads:
        if not isinstance(lead, dict) or lead.get("locked"):
            continue
        pack = _generate_template_outreach_pack(
            lead,
            startup_name=startup_name or target_domain,
            target_domain=target_domain,
            product_summary=product_summary,
            comp_map=comp_map,
            allowed_price_amounts=allowed,
        )
        if not str(lead.get("outreach_reply") or "").strip():
            lead["outreach_reply"] = pack["outreach_reply"]
        else:
            lead["outreach_reply"] = _sanitize_outreach_text(lead["outreach_reply"], allowed)
        if not str(lead.get("dm_draft") or "").strip():
            lead["dm_draft"] = pack["dm_draft"]
        else:
            lead["dm_draft"] = _sanitize_outreach_text(lead["dm_draft"], allowed)
        if not str(lead.get("cold_email_subject") or "").strip():
            lead["cold_email_subject"] = pack["cold_email_subject"]
        else:
            lead["cold_email_subject"] = _sanitize_outreach_text(lead["cold_email_subject"], allowed)
        if not str(lead.get("cold_email_body") or "").strip():
            lead["cold_email_body"] = pack["cold_email_body"]
        else:
            lead["cold_email_body"] = _sanitize_outreach_text(lead["cold_email_body"], allowed)
        if not lead.get("reply_provenance"):
            lead["reply_provenance"] = "template_draft"
    return leads


def _enrich_outreach_replies_llm(
    leads: list,
    startup_name: str,
    target_domain: str,
    product_summary: str,
    comp_map: dict,
    allowed_price_amounts: set | None = None,
) -> None:
    """Batch-generate 3-angle outreach packs in 1 single LLM call with clean template fallback."""
    allowed = _collect_allowed_comp_prices(comp_map, allowed_price_amounts)
    for lead in leads:
        pack = _generate_template_outreach_pack(
            lead,
            startup_name,
            target_domain,
            product_summary,
            comp_map,
            allowed_price_amounts=allowed,
        )
        lead["outreach_reply"] = pack["outreach_reply"]
        lead["dm_draft"] = pack["dm_draft"]
        lead["cold_email_subject"] = pack["cold_email_subject"]
        lead["cold_email_body"] = pack["cold_email_body"]
        lead["reply_provenance"] = "template_draft"

    api_key = os.getenv("GROQ_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not api_key or not leads:
        return

    try:
        from star_intel_growth import call_llm
    except Exception:
        return

    sys_prompt = (
        f"You write ultra-concise, non-spammy 3-channel outreach packs "
        f"on behalf of {startup_name or target_domain} ({target_domain}).\n"
        f"Product summary: {product_summary or target_domain}.\n"
        f"For each input thread id, generate:\n"
        f"- \"public_reply\": 2-3 sentences (<55 words), peer-helpful public comment (transparent founder tone, zero hype).\n"
        f"- \"dm_draft\": Short 1-2 sentence X/LinkedIn DM opener referencing their thread & offering a comparison.\n"
        f"- \"cold_email_subject\": Specific 4-6 word subject anchored to the competitor pain point.\n"
        f"- \"cold_email_body\": Exactly 3 sentences anchored to the observed competitor pain point & our wedge.\n"
        f"Strict rules: NEVER invent unverified metrics, dollar prices (e.g. $79/mo, $149/mo, $499/mo), or discounts. "
        f"Frame positioning strictly around product/workflow gaps and transparent pricing.\n"
        f"Return ONLY valid JSON: {{\"packs\": {{\"sl_1\": {{\"public_reply\": \"...\", \"dm_draft\": \"...\", \"cold_email_subject\": \"...\", \"cold_email_body\": \"...\"}}, ...}}}}."
    )

    chunk_size = 15
    for start in range(0, len(leads), chunk_size):
        chunk_leads = leads[start : start + chunk_size]
        compact_items = []
        for lead in chunk_leads:
            cm = comp_map.get((lead.get("competitor_targeted") or "").lower(), {})
            compact_items.append(
                {
                    "id": lead["id"],
                    "platform": lead["source_platform"],
                    "competitor": lead["competitor_targeted"],
                    "intent": lead["intent_type"],
                    "title": lead["thread_title"][:120],
                    "pain": lead["pain_snippet"][:200],
                    "our_wedge": _sanitize_outreach_text(cm.get("wedge", ""), allowed)[:140],
                }
            )
        user_prompt = json.dumps({"threads": compact_items}, ensure_ascii=False)
        try:
            resp = call_llm(sys_prompt, user_prompt)
            packs_map = (
                (resp.get("packs") or resp.get("replies"))
                if isinstance(resp, dict)
                else None
            )
            if isinstance(packs_map, dict):
                for lead in chunk_leads:
                    item = packs_map.get(lead["id"])
                    if isinstance(item, dict):
                        pub = _sanitize_outreach_text(
                            str(item.get("public_reply") or item.get("outreach_reply") or "").strip(),
                            allowed,
                        )
                        dm = _sanitize_outreach_text(str(item.get("dm_draft") or "").strip(), allowed)
                        esub = _sanitize_outreach_text(str(item.get("cold_email_subject") or "").strip(), allowed)
                        ebody = _sanitize_outreach_text(str(item.get("cold_email_body") or "").strip(), allowed)
                        used_ai = False
                        if len(pub) >= 25:
                            lead["outreach_reply"] = pub
                            used_ai = True
                        if len(dm) >= 20:
                            lead["dm_draft"] = dm
                            used_ai = True
                        if len(esub) >= 5:
                            lead["cold_email_subject"] = esub
                        if len(ebody) >= 35:
                            lead["cold_email_body"] = ebody
                            used_ai = True
                        if used_ai:
                            lead["reply_provenance"] = "ai_draft"
                    elif isinstance(item, str) and len(item.strip()) >= 25:
                        lead["outreach_reply"] = _sanitize_outreach_text(item.strip(), allowed)
                        lead["reply_provenance"] = "ai_draft"
        except Exception as e:
            print(f"[switch_leads] Batched outreach LLM fallback used: {e}")


def find_switch_intent_leads(
    target_domain: str,
    competitors: list,
    startup_name: str = "",
    product_summary: str = "",
    scan_date: str | None = None,
    db_file: str | None = None,
    max_leads: int = 15,
    use_cache: bool = True,
    use_llm_replies: bool = True,
    allowed_price_amounts: set | None = None,
) -> dict:
    """
    Discover up to `max_leads` (default 15; up to 30 in concierge/admin mode) live
    switch-intent buyer threads across the top 4 competitors AND category pain terms
    in parallel, prioritizing recency (last 180-365 days; 2026 threads above 2025;
    dropping threads older than 12 months unless zero recent threads exist).
    """
    target_db = db_file or get_default_db_file()
    clean_dom = _clean_domain(target_domain)
    effective_date = scan_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        effective_max = max(1, min(int(max_leads or 15), 30))
    except (TypeError, ValueError):
        effective_max = 15
    concierge_depth = effective_max > 15

    norm_comps = []
    seen_comp = set()
    for c in (competitors or []):
        nc = _normalize_competitor(c)
        if nc["name"] and nc["name"].lower() not in seen_comp:
            seen_comp.add(nc["name"].lower())
            norm_comps.append(nc)
        if len(norm_comps) >= 4:
            break

    existing_cached = get_cached_switch_leads(clean_dom, effective_date, db_file=target_db)
    if use_cache and existing_cached is not None:
        if (not concierge_depth) or (len(existing_cached) >= effective_max):
            sliced = existing_cached[:effective_max]
            ensure_switch_leads_outreach_pack(
                sliced,
                startup_name=startup_name or clean_dom,
                target_domain=clean_dom,
                product_summary=product_summary,
                competitors=competitors,
                allowed_price_amounts=allowed_price_amounts,
            )
            observed_count = sum(
                1 for item in sliced if item.get("provenance_status") == "observed"
            )
            return {
                "domain": clean_dom,
                "scan_date": effective_date,
                "cached": True,
                "queries_executed": 0,
                "observed_count": observed_count,
                "max_leads": effective_max,
                "leads": sliced,
            }

    if not norm_comps and not product_summary:
        return {
            "domain": clean_dom,
            "scan_date": effective_date,
            "cached": False,
            "queries_executed": 0,
            "observed_count": 0,
            "max_leads": effective_max,
            "leads": [],
        }

    category_keywords = _extract_category_keywords(product_summary, norm_comps)
    cat_pain_queries, cat_pain_terms = _extract_category_pain_queries(product_summary, norm_comps)
    all_cat_terms = category_keywords | cat_pain_terms

    # Pick a non-ambiguous peer competitor name to anchor "<ambiguous> vs <peer>" queries
    non_ambiguous_peers = [c["name"] for c in norm_comps if not c["ambiguous"]]
    fallback_peer = non_ambiguous_peers[0] if non_ambiguous_peers else (startup_name or "")

    hn_date_patterns = [("broad", "Buyer Pain"), ("alternative", "Alternative Search"), ("pricing", "Pricing Pain"), ("leaving", "Switch Intent")]
    hn_rel_patterns = [("alternative", "Alternative Search"), ("pricing", "Pricing Pain"), ("vs", "Head-to-Head Eval")]
    reddit_live_patterns = [
        ("alternative", "Alternative Search"),
        ("pricing", "Pricing Pain"),
    ]
    pullpush_patterns = [("alternative", "Alternative Search")]
    if concierge_depth:
        hn_date_patterns.append(("migration", "Migration Intent"))
        reddit_live_patterns.append(("leaving", "Switch Intent"))
        pullpush_patterns.append(("pricing", "Pricing Pain"))

    hn_broad_hits = 40 if concierge_depth else 25
    hn_hits = 20 if concierge_depth else 12
    reddit_limit = 15 if concierge_depth else 10
    se_pagesize = 8 if concierge_depth else 5

    tasks = []
    for comp in norm_comps:
        peer = fallback_peer if fallback_peer.lower() != comp["name"].lower() else ""
        for kw, label in hn_date_patterns:
            tasks.append(("hn_date", comp, kw, label, peer))
        for kw, label in hn_rel_patterns:
            tasks.append(("hn_rel", comp, kw, label, peer))
        for kw, label in reddit_live_patterns:
            tasks.append(("reddit_live", comp, kw, label, peer))
        for kw, label in pullpush_patterns:
            tasks.append(("pullpush", comp, kw, label, peer))
        tasks.append(("se", comp, "alternative", "Alternative Search", peer))

    # Add category pain queries across both HN (by date) and live Reddit search
    for q_text, intent_lbl, cat_tag in cat_pain_queries:
        tasks.append(("hn_cat", q_text, intent_lbl, cat_tag, ""))
        tasks.append(("reddit_cat", q_text, intent_lbl, cat_tag, ""))

    raw_candidates = []
    with ThreadPoolExecutor(max_workers=12 if concierge_depth else 10) as ex:
        futures = []
        for task in tasks:
            source = task[0]
            if source == "hn_date":
                _, comp, kw, label, peer = task
                futures.append(
                    ex.submit(
                        _search_hn_algolia,
                        comp,
                        kw,
                        label,
                        all_cat_terms,
                        peer,
                        hn_broad_hits if kw == "broad" else hn_hits,
                        True,
                        FRESH_WINDOW_DAYS,
                    )
                )
            elif source == "hn_rel":
                _, comp, kw, label, peer = task
                futures.append(
                    ex.submit(
                        _search_hn_algolia,
                        comp,
                        kw,
                        label,
                        all_cat_terms,
                        peer,
                        hn_hits,
                        False,
                        FRESH_WINDOW_DAYS,
                    )
                )
            elif source == "reddit_live":
                _, comp, kw, label, peer = task
                q = _build_disambiguated_query(comp, kw, peer_name=peer)
                futures.append(
                    ex.submit(
                        _search_reddit_live,
                        q,
                        kw,
                        label,
                        comp,
                        all_cat_terms,
                        "",
                        norm_comps,
                        reddit_limit,
                    )
                )
            elif source == "pullpush":
                _, comp, kw, label, peer = task
                futures.append(
                    ex.submit(
                        _search_reddit_pullpush,
                        comp,
                        kw,
                        label,
                        all_cat_terms,
                        peer,
                        reddit_limit,
                        FRESH_WINDOW_DAYS,
                    )
                )
            elif source == "se":
                _, comp, _, _, _ = task
                futures.append(
                    ex.submit(_search_stackexchange, comp, all_cat_terms, se_pagesize, FRESH_WINDOW_DAYS)
                )
            elif source == "hn_cat":
                _, q_text, intent_lbl, cat_tag, _ = task
                futures.append(
                    ex.submit(
                        _search_hn_category_pain,
                        q_text,
                        intent_lbl,
                        cat_tag,
                        cat_pain_terms,
                        norm_comps,
                        hn_hits,
                        FRESH_WINDOW_DAYS,
                    )
                )
            elif source == "reddit_cat":
                _, q_text, intent_lbl, cat_tag, _ = task
                futures.append(
                    ex.submit(
                        _search_reddit_live,
                        q_text,
                        "alternative",
                        intent_lbl,
                        None,
                        cat_pain_terms,
                        cat_tag,
                        norm_comps,
                        reddit_limit,
                    )
                )

        for fut in as_completed(futures):
            try:
                items = fut.result()
                if items:
                    raw_candidates.extend(items)
            except Exception:
                continue

    # Only if ZERO recent candidates were found across the 12-month window, do a 24-month HN fallback
    if not raw_candidates and norm_comps:
        with ThreadPoolExecutor(max_workers=4) as fb_ex:
            fb_futs = [
                fb_ex.submit(
                    _search_hn_algolia,
                    comp,
                    "alternative",
                    "Alternative Search",
                    all_cat_terms,
                    "",
                    8,
                    True,
                    730,
                )
                for comp in norm_comps
            ]
            for fut in as_completed(fb_futs):
                try:
                    items = fut.result()
                    if items:
                        raw_candidates.extend(items)
                except Exception:
                    continue

    now_ts = int(time.time())

    def _recency_sort_key(item: dict) -> tuple:
        ts = int(item.get("_ts") or 0)
        pub_year = 0
        try:
            pub_year = int(str(item.get("published_date") or "")[:4])
        except ValueError:
            pub_year = 0
        age_days = max(0, (now_ts - ts) // 86400) if ts > 0 else 999
        fresh_flag = 1 if age_days <= FRESH_WINDOW_DAYS else 0
        return (
            fresh_flag,
            pub_year,
            ts,
            int(item.get("_direct_comp", 0)),
            int(item.get("_score", 0)),
        )

    deduped = []
    seen_urls = set()
    seen_titles = set()
    raw_candidates.sort(key=_recency_sort_key, reverse=True)
    for item in raw_candidates:
        u_key = item["source_url"].rstrip("/").lower()
        t_key = re.sub(r"[^a-z0-9]+", "", item["thread_title"].lower())[:70]
        if u_key in seen_urls or (t_key and t_key in seen_titles):
            continue
        seen_urls.add(u_key)
        if t_key:
            seen_titles.add(t_key)
        age_days, is_stale, recency_label = _format_age_meta(int(item.get("_ts") or 0), now_ts)
        item["age_days"] = age_days
        item["is_stale"] = is_stale
        item["recency_label"] = recency_label
        deduped.append(item)

    # Filter out any non-buyer noise (stock/IPO/earnings/hiring) before selecting top leads
    deduped = filter_switch_intent_threads(deduped)

    # Drop threads older than 12 months unless ZERO recent threads exist
    fresh_pool = [it for it in deduped if not it.get("is_stale")]
    stale_pool = [it for it in deduped if it.get("is_stale")]
    working_pool = fresh_pool if fresh_pool else stale_pool

    # Balanced selection across direct competitor buckets + category pain buckets
    buckets: dict[str, list] = {}
    comp_order = [c["name"] for c in norm_comps]
    for name in comp_order:
        buckets[name] = []
    for item in working_pool:
        buckets.setdefault(item["competitor_targeted"], []).append(item)

    # Direct competitor buckets first, then category pain buckets
    all_bucket_keys = comp_order + [k for k in buckets.keys() if k not in comp_order]
    for bk in all_bucket_keys:
        buckets[bk].sort(key=_recency_sort_key, reverse=True)

    selected = []
    while len(selected) < effective_max:
        added_in_round = False
        for bk in all_bucket_keys:
            b = buckets.get(bk, [])
            if b:
                selected.append(b.pop(0))
                added_in_round = True
                if len(selected) >= effective_max:
                    break
        if not added_in_round:
            break

    # Final recency-first sort so 2026 threads always appear above 2025 threads
    selected.sort(key=_recency_sort_key, reverse=True)

    final_leads = []
    for idx, item in enumerate(selected, 1):
        clean_item = {k: v for k, v in item.items() if not k.startswith("_")}
        clean_item["id"] = f"sl_{idx}"
        clean_item["check_date"] = effective_date
        final_leads.append(clean_item)

    comp_map = {c["name"].lower(): c for c in norm_comps}

    if use_llm_replies and final_leads:
        _enrich_outreach_replies_llm(
            final_leads,
            startup_name=startup_name or clean_dom,
            target_domain=clean_dom,
            product_summary=product_summary,
            comp_map=comp_map,
            allowed_price_amounts=allowed_price_amounts,
        )
    else:
        for lead in final_leads:
            pack = _generate_template_outreach_pack(
                lead,
                startup_name or clean_dom,
                clean_dom,
                product_summary,
                comp_map,
                allowed_price_amounts=allowed_price_amounts,
            )
            lead["outreach_reply"] = pack["outreach_reply"]
            lead["dm_draft"] = pack["dm_draft"]
            lead["cold_email_subject"] = pack["cold_email_subject"]
            lead["cold_email_body"] = pack["cold_email_body"]
            lead["reply_provenance"] = "template_draft"

    if final_leads and (
        (not use_cache)
        or (existing_cached is None)
        or (len(final_leads) >= len(existing_cached))
    ):
        set_cached_switch_leads(
            clean_dom,
            effective_date,
            [c["name"] for c in norm_comps],
            final_leads,
            db_file=target_db,
        )

    observed_count = sum(
        1 for item in final_leads if item.get("provenance_status") == "observed"
    )
    stale_count = sum(1 for item in final_leads if item.get("is_stale"))
    return {
        "domain": clean_dom,
        "scan_date": effective_date,
        "cached": False,
        "queries_executed": len(tasks),
        "observed_count": observed_count,
        "stale_count": stale_count,
        "max_leads": effective_max,
        "leads": final_leads,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Star Intel Live Switch-Intent Lead Finder"
    )
    parser.add_argument("--domain", required=True, help="Target startup domain")
    parser.add_argument(
        "--competitors",
        required=True,
        help="Comma-separated list of up to 4 competitors (e.g. Jira,Asana,ClickUp,Monday)",
    )
    parser.add_argument("--summary", default="", help="1-sentence product summary")
    parser.add_argument("--max-leads", type=int, default=15, help="Max leads to return (1-30)")
    parser.add_argument("--nocache", action="store_true", help="Bypass SQLite date cache")
    parser.add_argument("--no-llm", action="store_true", help="Use template outreach replies")
    args = parser.parse_args()

    comps = [c.strip() for c in args.competitors.split(",") if c.strip()]
    res = find_switch_intent_leads(
        target_domain=args.domain,
        competitors=comps,
        product_summary=args.summary,
        max_leads=args.max_leads,
        use_cache=not args.nocache,
        use_llm_replies=not args.no_llm,
    )
    print(
        f"[+] Domain={res['domain']} | Date={res['scan_date']} | Cached={res['cached']} "
        f"| Queries={res['queries_executed']} | Observed Leads={res['observed_count']}"
    )
    for l in res["leads"][:5]:
        print(
            f"  [{l['id']}] ({l['source_platform']} • {l['intent_type']} • {l['published_date']}) "
            f"{l['thread_title'][:75]}\n      URL: {l['source_url']}\n      Pain: {l['pain_snippet'][:140]}\n"
            f"      Reply ({l['reply_provenance']}): {l['outreach_reply'][:140]}"
        )
