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

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) StarIntelSwitchRadar/4.1"

INTENT_PATTERNS = [
    ("alternative", "Alternative Search"),
    ("pricing", "Pricing Pain"),
    ("vs", "Head-to-Head Eval"),
    ("migration", "Migration Intent"),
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
    "anyone recommend", "recommendations", "moving away", "ditching", "cancel",
    "worth it", "better than", "cheaper", "complaint", "slow", "bloated",
    "leaving", "dropped", "moved off", "instead of", "vs ", "versus",
]

SELF_PROMO_PATTERNS = [
    "show hn:", "who is hiring", "who wants to be hired", "freelancer? seeking",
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
    else:
        name = str(comp or "").strip()
        dom = ""
        gap = ""
        wedge = ""
    short_name = re.sub(r"\s*\([^)]*\)\s*", "", name).strip()
    if not short_name and dom and dom != "unknown-domain":
        short_name = dom.split(".")[0].capitalize()
    return {
        "name": short_name,
        "domain": dom if dom != "unknown-domain" else "",
        "gap": gap,
        "wedge": wedge,
        "ambiguous": is_ambiguous_competitor_name(short_name),
    }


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


def _http_get_json(url: str, timeout: float = 6.5) -> dict | list | None:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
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


def _mentions_competitor(text: str, comp_name: str, comp_domain: str) -> bool:
    tl = (text or "").lower()
    name_l = (comp_name or "").lower().strip()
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


def _build_disambiguated_query(comp: dict, intent_kw: str, peer_name: str = "") -> str:
    """Builds a high-precision search query, adding software/domain context for ambiguous names."""
    name = comp["name"]
    domain = comp.get("domain") or ""
    if not comp.get("ambiguous"):
        return f"{name} {intent_kw}"

    # For generic English words (Monday, Linear, Notion, Craft, Front, Close), anchor the query!
    if intent_kw == "vs" and peer_name and peer_name.lower() != name.lower():
        return f"{name} vs {peer_name}"
    if domain:
        if intent_kw in ("alternative", "pricing"):
            return f"{domain} {intent_kw}"
        return f"{name} {intent_kw} software"
    return f"{name} software {intent_kw}"


def _search_hn_algolia(
    comp: dict, intent_kw: str, intent_label: str, category_keywords: set, peer_name: str = ""
) -> list:
    query = _build_disambiguated_query(comp, intent_kw, peer_name=peer_name)
    since_ts = int(time.time()) - 730 * 86400
    url = (
        "https://hn.algolia.com/api/v1/search?query="
        + urllib.parse.quote(query)
        + f"&tags=(comment,story)&numericFilters=created_at_i>{since_ts}&hitsPerPage=8"
    )
    data = _http_get_json(url, timeout=6.0)
    if not isinstance(data, dict):
        return []

    results = []
    for hit in data.get("hits", []):
        oid = str(hit.get("objectID") or "").strip()
        if not oid:
            continue
        title = _strip_html(hit.get("story_title") or hit.get("title") or "")
        body = _strip_html(hit.get("comment_text") or hit.get("story_text") or "")
        if not title and not body:
            continue
        if not is_relevant_software_thread(
            title, body, comp["name"], comp["domain"], category_keywords=category_keywords
        ):
            continue

        created_i = int(hit.get("created_at_i") or 0)
        pub_date = (
            datetime.fromtimestamp(created_i, tz=timezone.utc).strftime("%Y-%m-%d")
            if created_i > 0
            else str(hit.get("created_at") or "")[:10]
        )
        score = _score_candidate(title, body, created_i, intent_kw)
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
            }
        )
    return results


def _search_reddit_pullpush(
    comp: dict, intent_kw: str, intent_label: str, category_keywords: set, peer_name: str = ""
) -> list:
    query = _build_disambiguated_query(comp, intent_kw, peer_name=peer_name)
    url = (
        "https://api.pullpush.io/reddit/search/submission/?q="
        + urllib.parse.quote(query)
        + "&size=8&sort=desc&sort_type=created_utc"
    )
    data = _http_get_json(url, timeout=6.5)
    if not isinstance(data, dict):
        return []

    results = []
    for item in data.get("data", []):
        title = _strip_html(item.get("title") or "")
        selftext = _strip_html(item.get("selftext") or "")
        permalink = str(item.get("permalink") or "").strip()
        subreddit = str(item.get("subreddit") or "").strip()
        if not title or not permalink:
            continue
        if selftext.lower() in ("[removed]", "[deleted]"):
            selftext = ""
        if not is_relevant_software_thread(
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
            }
        )
    return results


def _search_stackexchange(comp: dict, category_keywords: set) -> list:
    query = _build_disambiguated_query(comp, "alternative")
    url = (
        "https://api.stackexchange.com/2.3/search/advanced?"
        "order=desc&sort=relevance&site=softwarerecs&pagesize=4&filter=withbody&q="
        + urllib.parse.quote(query)
    )
    data = _http_get_json(url, timeout=6.0)
    if not isinstance(data, dict):
        return []

    results = []
    for item in data.get("items", []):
        title = _strip_html(item.get("title") or "")
        body = _strip_html(item.get("body") or "")
        link = str(item.get("link") or "").strip()
        if not title or not link:
            continue
        if not is_relevant_software_thread(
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
            }
        )
    return results


def _generate_template_reply(
    lead: dict,
    startup_name: str,
    target_domain: str,
    product_summary: str,
    comp_map: dict,
) -> str:
    comp_name = lead.get("competitor_targeted") or "that tool"
    intent = lead.get("intent_type") or "Alternative Search"
    comp_meta = comp_map.get(comp_name.lower(), {})
    wedge = comp_meta.get("wedge") or comp_meta.get("gap") or ""
    product_ref = (
        f"{startup_name} ({target_domain})"
        if startup_name and startup_name.lower() != target_domain.lower()
        else target_domain
    )

    if intent == "Pricing Pain":
        opener = f"Ran into the same pricing frustration teams mention with {comp_name}."
    elif intent == "Migration Intent":
        opener = f"Migrating off {comp_name} is usually painful when you just want a clean drop-in workflow."
    elif intent == "Head-to-Head Eval":
        opener = f"If you're still comparing options against {comp_name}, one angle worth checking:"
    else:
        opener = f"Saw you're weighing alternatives to {comp_name}."

    if wedge:
        middle = (
            f"We built {product_ref} specifically to solve this — "
            f"{wedge[0].lower() + wedge[1:] if len(wedge) > 1 else wedge}."
        )
    elif product_summary:
        short_sum = product_summary.split(".")[0].strip()
        middle = f"Full disclosure I work on {product_ref} ({short_sum})."
    else:
        middle = f"Full disclosure I'm building {product_ref} as a leaner option here."

    closer = "Happy to share a side-by-side comparison or answer technical questions—no pitch."
    return f"{opener} {middle} {closer}"


def _enrich_outreach_replies_llm(
    leads: list,
    startup_name: str,
    target_domain: str,
    product_summary: str,
    comp_map: dict,
) -> None:
    """Batch-generate concise, non-spammy replies in 1 single LLM call with clean fallback."""
    for lead in leads:
        lead["outreach_reply"] = _generate_template_reply(
            lead, startup_name, target_domain, product_summary, comp_map
        )
        lead["reply_provenance"] = "template_draft"

    api_key = os.getenv("GROQ_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not api_key or not leads:
        return

    try:
        from star_intel_growth import call_llm
    except Exception:
        return

    compact_items = []
    for lead in leads:
        cm = comp_map.get((lead.get("competitor_targeted") or "").lower(), {})
        compact_items.append(
            {
                "id": lead["id"],
                "platform": lead["source_platform"],
                "competitor": lead["competitor_targeted"],
                "intent": lead["intent_type"],
                "title": lead["thread_title"][:120],
                "pain": lead["pain_snippet"][:200],
                "our_wedge": cm.get("wedge", "")[:140],
            }
        )

    sys_prompt = (
        f"You write ultra-concise, non-spammy community replies (Reddit / HN / StackExchange) "
        f"on behalf of {startup_name or target_domain} ({target_domain}).\n"
        f"Product summary: {product_summary or target_domain}.\n"
        f"Rules:\n"
        f"1. Each reply MUST be 2-3 sentences, under 55 words, candid and helpful (transparent founder tone, zero marketing buzzwords).\n"
        f"2. Address the buyer's exact pain point from their snippet first.\n"
        f"3. NEVER fabricate unverified prices, discounts, or specs not in the context.\n"
        f"4. Return ONLY valid JSON object: {{\"replies\": {{\"sl_1\": \"...\", ...}}}} matching every input id."
    )
    user_prompt = json.dumps({"threads": compact_items}, ensure_ascii=False)

    try:
        resp = call_llm(sys_prompt, user_prompt)
        replies_map = resp.get("replies") if isinstance(resp, dict) else None
        if isinstance(replies_map, dict):
            for lead in leads:
                gen = str(replies_map.get(lead["id"]) or "").strip()
                if len(gen) >= 25:
                    lead["outreach_reply"] = gen
                    lead["reply_provenance"] = "ai_draft"
    except Exception as e:
        print(f"[switch_leads] Batched reply LLM fallback used: {e}")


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
) -> dict:
    """
    Discover up to `max_leads` (default 15) live switch-intent buyer threads across
    the top 4 competitors in parallel, with strict disambiguation for generic SaaS
    names and SQLite caching keyed by domain + UTC date.
    """
    target_db = db_file or get_default_db_file()
    clean_dom = _clean_domain(target_domain)
    effective_date = scan_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    norm_comps = []
    seen_comp = set()
    for c in (competitors or []):
        nc = _normalize_competitor(c)
        if nc["name"] and nc["name"].lower() not in seen_comp:
            seen_comp.add(nc["name"].lower())
            norm_comps.append(nc)
        if len(norm_comps) >= 4:
            break

    if use_cache:
        cached_leads = get_cached_switch_leads(clean_dom, effective_date, db_file=target_db)
        if cached_leads is not None:
            observed_count = sum(
                1 for item in cached_leads if item.get("provenance_status") == "observed"
            )
            return {
                "domain": clean_dom,
                "scan_date": effective_date,
                "cached": True,
                "queries_executed": 0,
                "observed_count": observed_count,
                "leads": cached_leads[:max_leads],
            }

    if not norm_comps:
        return {
            "domain": clean_dom,
            "scan_date": effective_date,
            "cached": False,
            "queries_executed": 0,
            "observed_count": 0,
            "leads": [],
        }

    category_keywords = _extract_category_keywords(product_summary, norm_comps)
    # Pick a non-ambiguous peer competitor name to anchor "<ambiguous> vs <peer>" queries
    non_ambiguous_peers = [c["name"] for c in norm_comps if not c["ambiguous"]]
    fallback_peer = non_ambiguous_peers[0] if non_ambiguous_peers else (startup_name or "")

    tasks = []
    for comp in norm_comps:
        peer = fallback_peer if fallback_peer.lower() != comp["name"].lower() else ""
        for kw, label in INTENT_PATTERNS:
            tasks.append(("hn", comp, kw, label, peer))
        for kw, label in INTENT_PATTERNS[:3]:
            tasks.append(("reddit", comp, kw, label, peer))
        tasks.append(("se", comp, "alternative", "Alternative Search", peer))

    raw_candidates = []
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = []
        for source, comp, kw, label, peer in tasks:
            if source == "hn":
                futures.append(
                    ex.submit(_search_hn_algolia, comp, kw, label, category_keywords, peer)
                )
            elif source == "reddit":
                futures.append(
                    ex.submit(_search_reddit_pullpush, comp, kw, label, category_keywords, peer)
                )
            elif source == "se":
                futures.append(ex.submit(_search_stackexchange, comp, category_keywords))

        for fut in as_completed(futures):
            try:
                items = fut.result()
                if items:
                    raw_candidates.extend(items)
            except Exception:
                continue

    deduped = []
    seen_urls = set()
    seen_titles = set()
    raw_candidates.sort(key=lambda x: (x.get("_score", 0), x.get("_ts", 0)), reverse=True)
    for item in raw_candidates:
        u_key = item["source_url"].rstrip("/").lower()
        t_key = re.sub(r"[^a-z0-9]+", "", item["thread_title"].lower())[:70]
        if u_key in seen_urls or (t_key and t_key in seen_titles):
            continue
        seen_urls.add(u_key)
        if t_key:
            seen_titles.add(t_key)
        deduped.append(item)

    buckets = {c["name"]: [] for c in norm_comps}
    for item in deduped:
        buckets.setdefault(item["competitor_targeted"], []).append(item)

    selected = []
    while len(selected) < max_leads:
        added_in_round = False
        for c in norm_comps:
            b = buckets.get(c["name"], [])
            if b:
                selected.append(b.pop(0))
                added_in_round = True
                if len(selected) >= max_leads:
                    break
        if not added_in_round:
            break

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
        )
    else:
        for lead in final_leads:
            lead["outreach_reply"] = _generate_template_reply(
                lead, startup_name or clean_dom, clean_dom, product_summary, comp_map
            )
            lead["reply_provenance"] = "template_draft"

    if final_leads:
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
    return {
        "domain": clean_dom,
        "scan_date": effective_date,
        "cached": False,
        "queries_executed": len(tasks),
        "observed_count": observed_count,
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
    parser.add_argument("--nocache", action="store_true", help="Bypass SQLite date cache")
    parser.add_argument("--no-llm", action="store_true", help="Use template outreach replies")
    args = parser.parse_args()

    comps = [c.strip() for c in args.competitors.split(",") if c.strip()]
    res = find_switch_intent_leads(
        target_domain=args.domain,
        competitors=comps,
        product_summary=args.summary,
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
