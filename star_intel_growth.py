#!/usr/bin/env python3
"""
Star Intel Growth Engine (v3.5)
Paste ONE Startup URL -> Automatically discovers top competitors, scrapes market pricing
& product features, identifies growth wedges, checks live DNS/emails, and outputs:
  1. Eye-catching Dark-Mode HTML Growth & Pricing Dashboard (.html)
  2. Actionable Pricing & Competitor Matrix (.csv)
  3. Executive Markdown Brief + 100-word Outbound Pitch (.md)
"""

import os
import sys
import json
import csv
import re
import socket
import sqlite3
import threading
import time
import argparse
import email.utils
from datetime import datetime, timezone
import urllib.request
import urllib.parse
import urllib.error

try:
    import requests as _requests
except ImportError:
    _requests = None

try:
    from bs4 import BeautifulSoup as _BeautifulSoup
except ImportError:
    _BeautifulSoup = None

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,*/*;q=0.7",
    "Accept-Language": "en-US,en;q=0.9",
}

# Load .env
for env_file in [".env", "../.env"]:
    if os.path.exists(env_file):
        with open(env_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

def _resolve_scrape_db_path() -> str:
    explicit = os.getenv("SCRAPE_CACHE_DB_PATH", "").strip()
    if explicit:
        return explicit
    main_db = os.getenv("SQLITE_DB_PATH", "").strip()
    if main_db:
        parent = os.path.dirname(main_db)
        if parent:
            return os.path.join(parent, "star_intel_v2.db")
    return "star_intel_v2.db"


DB_PATH = _resolve_scrape_db_path()
OUTPUT_DIR = "briefings"
os.makedirs(OUTPUT_DIR, exist_ok=True)


def init_db():
    db_path = _resolve_scrape_db_path()
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS scrape_cache (
            query TEXT PRIMARY KEY,
            content TEXT,
            timestamp TEXT
        )
    """)
    conn.commit()
    conn.close()


def extract_readable_html_text(raw_html: str, max_chars: int = 8500) -> str:
    """Extract clean readable text from HTML using BeautifulSoup (with regex fallback)."""
    html_str = str(raw_html or "")
    if not html_str.strip():
        return ""
    if _BeautifulSoup is not None:
        soup = _BeautifulSoup(html_str, "html.parser")
        title_text = ""
        if soup.title and soup.title.string:
            title_text = " ".join(soup.title.string.split()).strip()
        meta_desc = ""
        meta_tag = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
        if meta_tag and meta_tag.get("content"):
            meta_desc = " ".join(str(meta_tag["content"]).split()).strip()
        for tag in soup(["script", "style", "noscript", "svg", "iframe", "template"]):
            tag.decompose()
        body_text = " ".join(soup.get_text(" ", strip=True).split()).strip()
        parts = []
        if title_text and title_text.lower() not in body_text[:200].lower():
            parts.append(f"Title: {title_text}")
        if meta_desc and meta_desc.lower() not in body_text[:400].lower():
            parts.append(f"Description: {meta_desc}")
        if body_text:
            parts.append(body_text)
        return "\n".join(parts).strip()[:max_chars]

    cleaned = re.sub(r"<(script|style|noscript|svg|iframe|template)[^>]*>.*?</\1>", " ", html_str, flags=re.I | re.S)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()[:max_chars]


def _build_direct_candidate_urls(url_or_domain: str) -> list:
    """Return both https://<domain><path> and https://www.<domain><path> candidates."""
    raw = str(url_or_domain or "").strip()
    if not raw:
        return []
    if not raw.startswith(("http://", "https://")):
        raw = f"https://{raw.lstrip('/')}"
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.netloc or "").strip().lower()
    if not host or "." not in host:
        return []
    path_q = (parsed.path or "") + (f"?{parsed.query}" if parsed.query else "")
    scheme = parsed.scheme if parsed.scheme in ("http", "https") else "https"

    candidates = []
    if host.startswith("www."):
        bare = host[4:]
        candidates.append(f"{scheme}://{host}{path_q}")
        if bare:
            candidates.append(f"{scheme}://{bare}{path_q}")
    else:
        candidates.append(f"{scheme}://{host}{path_q}")
        candidates.append(f"{scheme}://www.{host}{path_q}")

    deduped = []
    for u in candidates:
        if u not in deduped:
            deduped.append(u)
    return deduped


def fetch_direct_html_text(url_or_domain: str, timeout: float = 12.0, max_chars: int = 8500) -> tuple[str, bool]:
    """
    Direct browser-UA GET fallback trying both https://<domain> and https://www.<domain>,
    extracting readable text via BeautifulSoup. Returns (text, ok).
    """
    candidates = _build_direct_candidate_urls(url_or_domain)
    for url in candidates:
        try:
            if _requests is not None:
                resp = _requests.get(url, headers=BROWSER_HEADERS, timeout=timeout, allow_redirects=True)
                if resp.status_code >= 400:
                    continue
                raw_html = resp.text or ""
            else:
                req = urllib.request.Request(url, headers=BROWSER_HEADERS)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if getattr(resp, "status", 200) >= 400:
                        continue
                    raw_html = resp.read().decode("utf-8", errors="ignore")
            extracted = extract_readable_html_text(raw_html, max_chars=max_chars)
            if len(extracted) >= 40:
                return extracted, True
        except Exception:
            continue
    return "", False


def _is_jina_error_body(text: str) -> bool:
    raw = str(text or "").strip()
    if len(raw) < 60:
        return True
    low = raw.lower()
    if "warning: target url returned error" in low and len(raw) < 400:
        return True
    if any(
        tok in low
        for tok in (
            "rate limit exceeded",
            "too many requests",
            "403 forbidden",
            "502 bad gateway",
            "503 service unavailable",
            "504 gateway timeout",
        )
    ) and len(raw) < 600:
        return True
    return False


def _cache_scraped_text(db_path: str, target: str, text: str):
    if len(text) <= 100:
        return
    try:
        conn = sqlite3.connect(db_path, timeout=15)
        conn.execute(
            "INSERT OR REPLACE INTO scrape_cache (query, content, timestamp) VALUES (?, ?, ?)",
            (target, text, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def fetch_web_signal(url_or_query: str) -> str:
    target = url_or_query.strip()
    db_path = _resolve_scrape_db_path()
    try:
        conn = sqlite3.connect(db_path, timeout=15)
        c = conn.cursor()
        c.execute("SELECT content FROM scrape_cache WHERE query = ?", (target,))
        row = c.fetchone()
        conn.close()
        if row:
            print(f"    [Cache Hit] {target[:55]}")
            return row[0]
    except Exception:
        pass

    is_url_target = target.startswith("http") or ("." in target and " " not in target)
    if not target.startswith("http"):
        if "." in target and " " not in target:
            reader_url = f"https://r.jina.ai/https://{target}"
        else:
            reader_url = f"https://s.jina.ai/{urllib.parse.quote(target)}"
    else:
        reader_url = f"https://r.jina.ai/{target}"

    req = urllib.request.Request(
        reader_url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) StarIntel/3.5",
            "Accept": "text/plain"
        }
    )
    jina_err = None
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            text = resp.read().decode("utf-8", errors="ignore")[:8500]
            if not is_url_target or not _is_jina_error_body(text):
                _cache_scraped_text(db_path, target, text)
                return text
            jina_err = "unusable or error response body"
    except urllib.error.HTTPError as e:
        jina_err = f"HTTP {e.code} {e.reason}"
    except Exception as e:
        jina_err = f"{type(e).__name__}: {e}"

    if is_url_target:
        print(
            f"    [Fetch Fallback] r.jina.ai failed for {target} ({jina_err}); "
            "trying direct browser GET (bare + www)...",
            flush=True,
        )
        direct_text, direct_ok = fetch_direct_html_text(target, timeout=12.0, max_chars=8500)
        if direct_ok and direct_text:
            _cache_scraped_text(db_path, target, direct_text)
            return direct_text

    return f"Context for {url_or_query}: {jina_err}"


def verify_domain_and_emails(domain_or_url: str) -> dict:
    clean_domain = re.sub(r"^https?://", "", domain_or_url.strip()).split("/")[0].replace("www.", "")
    dns_live = False
    for host_candidate in (clean_domain, f"www.{clean_domain}"):
        try:
            socket.gethostbyname(host_candidate)
            dns_live = True
            break
        except Exception:
            continue

    emails = set()
    if dns_live:
        for path in [clean_domain, f"{clean_domain}/contact", f"{clean_domain}/about"]:
            raw = fetch_web_signal(path)
            found = re.findall(r"[a-zA-Z0-9._%+-]+@" + re.escape(clean_domain), raw, re.IGNORECASE)
            for addr in found:
                emails.add(addr.lower())
            if emails:
                break
    return {"domain": clean_domain, "dns_live": dns_live, "emails": list(emails)[:5]}


MAX_USER_PROMPT_CHARS = int(os.getenv("LLM_MAX_USER_PROMPT_CHARS", "6500"))
LLM_REQUEST_TIMEOUT_SEC = int(os.getenv("LLM_REQUEST_TIMEOUT_SEC", "60"))
LLM_BACKOFF_SCHEDULE_SEC = (10.0, 20.0)
_TRANSIENT_HTTP_CODES = {408, 429, 500, 502, 503, 504}
_CIRCUIT_BREAKER_HTTP_CODES = {429, 503}
MODEL_COOLDOWN_DEFAULT_SEC = float(os.getenv("LLM_MODEL_COOLDOWN_SEC", "300"))
_MODEL_COOLDOWN_UNTIL: dict[str, float] = {}
_MODEL_COOLDOWN_LOCK = threading.Lock()


def _model_cooldown_key(provider: str, model: str) -> str:
    return f"{provider}:{model}"


def clear_model_cooldowns() -> None:
    """Clear the in-memory per-model circuit breaker map."""
    with _MODEL_COOLDOWN_LOCK:
        _MODEL_COOLDOWN_UNTIL.clear()


def get_model_cooldown_remaining(provider: str, model: str, now_ts: float | None = None) -> float:
    """Return remaining cooldown seconds for provider:model, or 0.0 if healthy."""
    now = time.time() if now_ts is None else float(now_ts)
    key = _model_cooldown_key(provider, model)
    with _MODEL_COOLDOWN_LOCK:
        until = _MODEL_COOLDOWN_UNTIL.get(key)
        if until is None:
            return 0.0
        remaining = until - now
        if remaining <= 0:
            _MODEL_COOLDOWN_UNTIL.pop(key, None)
            return 0.0
        return remaining


def _mark_model_cooldown(
    provider: str,
    model: str,
    duration_sec: float = MODEL_COOLDOWN_DEFAULT_SEC,
    now_ts: float | None = None,
) -> float:
    """Mark provider:model in cooldown for duration_sec (capped at MODEL_COOLDOWN_DEFAULT_SEC)."""
    now = time.time() if now_ts is None else float(now_ts)
    dur = min(max(float(duration_sec), 1.0), MODEL_COOLDOWN_DEFAULT_SEC)
    key = _model_cooldown_key(provider, model)
    with _MODEL_COOLDOWN_LOCK:
        _MODEL_COOLDOWN_UNTIL[key] = now + dur
    return dur


def _parse_cooldown_duration(
    headers,
    error_text: str,
    default_sec: float = MODEL_COOLDOWN_DEFAULT_SEC,
) -> float:
    """
    Compute circuit-breaker cooldown for HTTP 429/503:
    300s default, or parsed Retry-After duration if explicitly shorter.
    Hard per-request OTPM/TPM size caps always take the full default cooldown.
    """
    low_msg = str(error_text or "").lower()
    if "request too large" in low_msg or "exceed the enforced limit" in low_msg:
        return default_sec
    if headers:
        raw_ra = headers.get("Retry-After")
        if raw_ra:
            ra_str = str(raw_ra).strip()
            try:
                val = float(ra_str)
                if val > 0:
                    return min(max(val, 1.0), default_sec)
            except ValueError:
                try:
                    dt = email.utils.parsedate_to_datetime(ra_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    delta = (dt - datetime.now(timezone.utc)).total_seconds()
                    if delta > 0:
                        return min(max(delta, 1.0), default_sec)
                except Exception:
                    pass
    if error_text:
        m_sec = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*s", error_text, re.IGNORECASE)
        if m_sec:
            try:
                val = float(m_sec.group(1))
                if val > 0:
                    return min(max(val, 1.0), default_sec)
            except ValueError:
                pass
    return default_sec


# ---------------------------------------------------------------------------
# Switch-Intent Thread Non-Buyer Noise Filter (Stocks / IPO / Earnings / Jobs)
# ---------------------------------------------------------------------------

NON_BUYER_SUBREDDITS = {
    "wallstreetbets", "stocks", "investing", "stockmarket", "options",
    "securityanalysis", "pennystocks", "daytrading", "dividends",
    "valueinvesting", "finance", "personalfinance", "financialindependence",
    "algotrading", "cryptocurrency", "jobs", "forhire", "hiring",
    "recruiting", "cscareerquestions", "careerguidance", "layoffs",
    "techsalesjobs", "salescareers",
}

_STOCK_TICKER_RE = re.compile(r"(?:^|[\s(\[])\$[A-Z]{2,5}(?=$|[\s),.;:!?\]])")

_NON_BUYER_NOISE_PATTERNS = [
    # Stock price / IPO / exchange / investor chatter
    re.compile(
        r"\b(?:ipo|s-1\s+filing|s-1|going\s+public|went\s+public|public\s+offering|"
        r"direct\s+listing|spac|nasdaq|nyse|s&p\s*500|stock\s+price|share\s+price|"
        r"stock\s+symbol|stock\s+split|stock\s+ticker|ticker\s+symbol|market\s+cap|"
        r"price\s+target|short\s+squeeze|put\s+options|call\s+options|"
        r"bullish\s+on|bearish\s+on|buy\s+the\s+dip|dividend\s+yield|share\s+buyback)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\(\s*(?:nasdaq|nyse)\s*:\s*[a-z]{1,6}\s*\)", re.IGNORECASE),
    # Earnings / SEC filings / quarterly financial results
    re.compile(
        r"\b(?:earnings\s+call|earnings\s+report|quarterly\s+earnings|"
        r"q[1-4]\s+(?:20\d\d\s+)?(?:earnings|results|revenue|beat|miss|guidance)|"
        r"fy\d{2,4}\s+(?:earnings|results|guidance)|fiscal\s+q[1-4]|"
        r"eps\s+(?:beat|miss)|revenue\s+guidance|10-k\b|10-q\b|sec\s+filing|"
        r"investor\s+day|shareholder\s+letter|wall\s+street\s+estimates?)\b",
        re.IGNORECASE,
    ),
    # Hiring / recruiting / job postings / interviews / layoffs
    re.compile(
        r"\b(?:who\s+is\s+hiring|who\s+wants\s+to\s+be\s+hired|we\s+are\s+hiring|"
        r"we're\s+hiring|now\s+hiring|is\s+hiring\s+(?:a|an|for|senior|staff|lead|software|remote)|"
        r"job\s+openings?|job\s+postings?|open\s+roles?|apply\s+now|"
        r"interview\s+(?:process|loop|prep|experience|questions)|technical\s+interview|"
        r"onsite\s+interview|offer\s+negotiation|total\s+comp(?:ensation)?|tc\s+offer|"
        r"resume\s+review|internship\s+at|layoffs?\s+at)\b",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*\[?\s*hiring\s*\]?\s*[:\-]|^\s*ask\s+hn:\s+who\s+is\s+hiring", re.IGNORECASE),
    re.compile(r"\(yc\s+[sw]\d{2}\)\s+is\s+hiring\b", re.IGNORECASE),
]


def is_non_buyer_switch_thread(
    title: str,
    body: str = "",
    subreddit: str = "",
    source_platform: str = "",
) -> bool:
    """
    Returns True if a Reddit/HN thread is non-buyer noise (stock prices, IPO/Nasdaq chatter,
    earnings calls, or hiring/job posts) rather than product/pricing/migration/switching pain.
    """
    sub = str(subreddit or "").strip().lower()
    if not sub and source_platform:
        m_sub = re.search(r"r/([a-zA-Z0-9_]+)", str(source_platform))
        if m_sub:
            sub = m_sub.group(1).lower()
    if sub and sub in NON_BUYER_SUBREDDITS:
        return True

    title_s = str(title or "").strip()
    body_s = str(body or "").strip()
    combined = f"{title_s} {body_s}".strip()
    if not combined:
        return False

    if _STOCK_TICKER_RE.search(combined):
        return True
    for pat in _NON_BUYER_NOISE_PATTERNS:
        if pat.search(combined):
            return True
    return False


def filter_switch_intent_threads(threads: list) -> list:
    """Filter out stock/IPO/earnings/hiring noise from a list of switch-intent lead dicts."""
    if not isinstance(threads, list):
        return []
    kept = []
    for item in threads:
        if not isinstance(item, dict):
            continue
        title = item.get("thread_title") or item.get("title") or ""
        body = item.get("snippet") or item.get("body") or ""
        subreddit = item.get("subreddit") or ""
        source_platform = item.get("source_platform") or ""
        if is_non_buyer_switch_thread(title, body, subreddit=subreddit, source_platform=source_platform):
            continue
        kept.append(item)
    return kept


def _trim_prompt_text(text: str, max_chars: int = MAX_USER_PROMPT_CHARS) -> str:
    """Compact scraped webpage noise and enforce a safe char ceiling for Groq TPM limits."""
    raw = str(text or "")
    # Strip markdown image embeds and collapse noisy whitespace
    cleaned = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", raw)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if max_chars <= 0 or len(cleaned) <= max_chars:
        return cleaned
    marker = "\n...[truncated for LLM token budget]"
    budget = max(0, max_chars - len(marker))
    trimmed = cleaned[:budget]
    # Prefer cutting at a newline or space boundary to keep JSON/context clean
    cut = trimmed.rfind("\n")
    if cut < int(budget * 0.75):
        cut = trimmed.rfind(" ")
    if cut > int(budget * 0.5):
        trimmed = trimmed[:cut]
    return trimmed.rstrip() + marker


def _parse_retry_after(headers, error_text: str, backoff_idx: int) -> float:
    """Parse HTTP Retry-After header (seconds or HTTP-date), Groq hint, or fallback 10s -> 20s."""
    default_wait = LLM_BACKOFF_SCHEDULE_SEC[min(backoff_idx, len(LLM_BACKOFF_SCHEDULE_SEC) - 1)]
    if headers:
        raw_ra = headers.get("Retry-After")
        if raw_ra:
            ra_str = str(raw_ra).strip()
            try:
                val = float(ra_str)
                if val > 0:
                    return min(max(val, 1.0), 60.0)
            except ValueError:
                try:
                    dt = email.utils.parsedate_to_datetime(ra_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    delta = (dt - datetime.now(timezone.utc)).total_seconds()
                    if delta > 0:
                        return min(max(delta, 1.0), 60.0)
                except Exception:
                    pass
    if error_text:
        m_sec = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*s", error_text, re.IGNORECASE)
        if m_sec:
            try:
                return min(max(float(m_sec.group(1)) + 1.0, 1.0), 60.0)
            except ValueError:
                pass
        m_ms = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*ms", error_text, re.IGNORECASE)
        if m_ms:
            try:
                return min(max(float(m_ms.group(1)) / 1000.0 + 1.0, 1.0), 60.0)
            except ValueError:
                pass
    return default_wait


def _extract_json_object(content: str) -> dict:
    cleaned = re.sub(r"<think>.*?</think>", "", str(content or ""), flags=re.DOTALL).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned)
    s, e = cleaned.find("{"), cleaned.rfind("}")
    if s == -1 or e == -1 or e < s:
        raise ValueError(f"No JSON object found in LLM output: {cleaned[:200]!r}")
    parsed = json.loads(cleaned[s:e + 1])
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object from LLM, got {type(parsed).__name__}")
    return parsed


def _extract_http_error_message(err_body: str) -> str:
    body = (err_body or "").strip()
    if not body:
        return ""
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            err_obj = parsed.get("error")
            if isinstance(err_obj, dict):
                return str(err_obj.get("message") or body)[:400]
            if err_obj:
                return str(err_obj)[:400]
    except Exception:
        pass
    return body[:400]


def fetch_active_groq_models(api_key: str) -> list:
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/models",
        headers={"Authorization": f"Bearer {api_key}", "User-Agent": "StarIntel/3.5"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            all_ids = [m["id"] for m in data.get("data", []) if m.get("active", True)]
            skip = ("whisper", "tts", "guard", "vision", "embed", "orpheus", "allam", "playai", "compound")
            chat = [m for m in all_ids if not any(s in m.lower() for s in skip)]
            chat.sort(key=lambda m: 0 if any(k in m.lower() for k in ("llama-3.3", "70b", "qwen", "120b")) else 1)
            return chat[:5] if chat else ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]
    except Exception as e:
        print(f"    [LLM Warning] Failed to list active Groq models ({type(e).__name__}: {e}); using fallback list.", flush=True)
        return ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]


def _invoke_openai_compatible(
    provider: str,
    endpoint: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    extra_headers: dict | None = None,
    timeout: int = LLM_REQUEST_TIMEOUT_SEC,
) -> dict:
    payload = json.dumps({
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system_prompt + "\nIMPORTANT: Output ONLY valid raw JSON."},
            {"role": "user", "content": user_prompt},
        ],
    }).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "StarIntel/3.5",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(endpoint, data=payload, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
        content = raw["choices"][0]["message"]["content"]
        return _extract_json_object(content)


def _invoke_gemini(
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout: int = LLM_REQUEST_TIMEOUT_SEC,
) -> dict:
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib.parse.quote(model, safe='')}:generateContent?key={urllib.parse.quote(api_key, safe='')}"
    )
    payload = json.dumps({
        "systemInstruction": {
            "parts": [{"text": system_prompt + "\nIMPORTANT: Output ONLY valid raw JSON."}]
        },
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "StarIntel/3.5"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
        candidates = raw.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        text = "".join(str(p.get("text") or "") for p in parts)
        return _extract_json_object(text)


def _call_provider_with_retries(
    provider: str,
    models: list,
    invoke_fn,
    failures: list,
) -> dict | None:
    """
    Run provider models with:
    - 5-minute per-model circuit breaker on HTTP 429/503 (or shorter parsed Retry-After),
      skipping cooled-down models immediately with zero sleep.
    - Structured error logging and 10s -> 20s backoff on other transient 5xx/timeouts.
    """
    for model in models:
        cooldown_rem = get_model_cooldown_remaining(provider, model)
        if cooldown_rem > 0:
            summary = f"{provider}/{model} skipped (circuit breaker cooldown {cooldown_rem:.0f}s remaining)"
            failures.append(summary)
            print(f"    [LLM Circuit Breaker] {summary}", flush=True)
            continue

        for attempt in range(2):
            try:
                parsed = invoke_fn(model)
                print(f"    [LLM Success] Synthesized using {provider} model: {model}", flush=True)
                return parsed
            except urllib.error.HTTPError as e:
                try:
                    raw_body = e.read().decode("utf-8", errors="replace")
                except Exception:
                    raw_body = ""
                err_msg = _extract_http_error_message(raw_body) or str(e.reason)
                summary = f"{provider}/{model} HTTP {e.code}: {err_msg}"
                failures.append(summary)
                print(
                    f"    [LLM Error] provider={provider} model={model} attempt={attempt + 1}/2 "
                    f"status={e.code} message={err_msg}",
                    flush=True,
                )
                if e.code in (401, 403):
                    # Auth/permission failure applies to all models on this provider
                    return None
                if e.code in _CIRCUIT_BREAKER_HTTP_CODES:
                    cooldown_s = _parse_cooldown_duration(e.headers, err_msg, default_sec=MODEL_COOLDOWN_DEFAULT_SEC)
                    applied_s = _mark_model_cooldown(provider, model, cooldown_s)
                    print(
                        f"    [LLM Circuit Breaker] provider={provider} model={model} status={e.code} "
                        f"cooled down for {applied_s:.1f}s; routing immediately to next healthy model.",
                        flush=True,
                    )
                    break
                if e.code in _TRANSIENT_HTTP_CODES:
                    wait_s = _parse_retry_after(e.headers, err_msg, attempt)
                    next_action = "retrying same model" if attempt == 0 else "moving to next model"
                    print(
                        f"    [LLM Backoff] provider={provider} model={model} status={e.code} "
                        f"sleeping {wait_s:.1f}s before {next_action}...",
                        flush=True,
                    )
                    time.sleep(wait_s)
                    continue
                # Non-transient 4xx (e.g. 400, 404, 413): skip immediately to next model
                break
            except (urllib.error.URLError, TimeoutError, socket.timeout) as e:
                summary = f"{provider}/{model} {type(e).__name__}: {e}"
                failures.append(summary)
                print(
                    f"    [LLM Error] provider={provider} model={model} attempt={attempt + 1}/2 "
                    f"status=TIMEOUT/NETWORK message={type(e).__name__}: {e}",
                    flush=True,
                )
                wait_s = _parse_retry_after(None, str(e), attempt)
                next_action = "retrying same model" if attempt == 0 else "moving to next model"
                print(
                    f"    [LLM Backoff] provider={provider} model={model} "
                    f"sleeping {wait_s:.1f}s before {next_action}...",
                    flush=True,
                )
                time.sleep(wait_s)
                continue
            except Exception as e:
                summary = f"{provider}/{model} {type(e).__name__}: {e}"
                failures.append(summary)
                print(
                    f"    [LLM Error] provider={provider} model={model} attempt={attempt + 1}/2 "
                    f"status=PARSE/ERR message={type(e).__name__}: {e}",
                    flush=True,
                )
                break
    return None


def call_llm(system_prompt: str, user_prompt: str) -> dict:
    groq_key = (os.getenv("GROQ_API_KEY") or os.getenv("OPENAI_API_KEY") or "").strip()
    nvidia_key = (os.getenv("NVIDIA_API_KEY") or "").strip()
    gemini_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    openrouter_key = (os.getenv("OPENROUTER_API_KEY") or "").strip()

    if not any((groq_key, nvidia_key, gemini_key, openrouter_key)):
        raise RuntimeError(
            "Missing LLM API key: set GROQ_API_KEY (or fallback NVIDIA_API_KEY / GEMINI_API_KEY / OPENROUTER_API_KEY)."
        )

    capped_user_prompt = _trim_prompt_text(user_prompt, MAX_USER_PROMPT_CHARS)
    if len(capped_user_prompt) < len(str(user_prompt or "")):
        print(
            f"    [LLM Prompt Cap] Trimmed user_prompt from {len(str(user_prompt))} to {len(capped_user_prompt)} chars.",
            flush=True,
        )

    failures = []

    # 1. Primary provider: Groq
    if groq_key:
        groq_models = fetch_active_groq_models(groq_key)
        res = _call_provider_with_retries(
            provider="groq",
            models=groq_models,
            invoke_fn=lambda m: _invoke_openai_compatible(
                provider="groq",
                endpoint="https://api.groq.com/openai/v1/chat/completions",
                api_key=groq_key,
                model=m,
                system_prompt=system_prompt,
                user_prompt=capped_user_prompt,
            ),
            failures=failures,
        )
        if res is not None:
            return res

    # 2. Optional fallback: NVIDIA NIM / Build (OpenAI-compatible)
    if nvidia_key:
        raw_nvidia_models = (
            os.getenv("NVIDIA_MODELS")
            or os.getenv("NVIDIA_MODEL")
            or "meta/llama-3.3-70b-instruct,nvidia/llama-3.1-nemotron-70b-instruct"
        )
        nvidia_models = [m.strip() for m in raw_nvidia_models.split(",") if m.strip()]
        res = _call_provider_with_retries(
            provider="nvidia",
            models=nvidia_models,
            invoke_fn=lambda m: _invoke_openai_compatible(
                provider="nvidia",
                endpoint="https://integrate.api.nvidia.com/v1/chat/completions",
                api_key=nvidia_key,
                model=m,
                system_prompt=system_prompt,
                user_prompt=capped_user_prompt,
            ),
            failures=failures,
        )
        if res is not None:
            return res

    # 3. Optional fallback: Google Gemini
    if gemini_key:
        raw_gemini_models = os.getenv("GEMINI_MODELS") or os.getenv("GEMINI_MODEL") or "gemini-2.5-flash,gemini-2.0-flash"
        gemini_models = [m.strip() for m in raw_gemini_models.split(",") if m.strip()]
        res = _call_provider_with_retries(
            provider="gemini",
            models=gemini_models,
            invoke_fn=lambda m: _invoke_gemini(
                api_key=gemini_key,
                model=m,
                system_prompt=system_prompt,
                user_prompt=capped_user_prompt,
            ),
            failures=failures,
        )
        if res is not None:
            return res

    # 3. Optional fallback: OpenRouter
    if openrouter_key:
        raw_or_models = (
            os.getenv("OPENROUTER_MODELS")
            or os.getenv("OPENROUTER_MODEL")
            or "google/gemini-2.0-flash-001,meta-llama/llama-3.3-70b-instruct"
        )
        or_models = [m.strip() for m in raw_or_models.split(",") if m.strip()]
        res = _call_provider_with_retries(
            provider="openrouter",
            models=or_models,
            invoke_fn=lambda m: _invoke_openai_compatible(
                provider="openrouter",
                endpoint="https://openrouter.ai/api/v1/chat/completions",
                api_key=openrouter_key,
                model=m,
                system_prompt=system_prompt,
                user_prompt=capped_user_prompt,
                extra_headers={
                    "HTTP-Referer": "https://star-intel.onrender.com",
                    "X-Title": "Star Intel",
                },
            ),
            failures=failures,
        )
        if res is not None:
            return res

    tail = "; ".join(failures[-4:]) if failures else "no models available"
    raise RuntimeError(f"All active LLM models failed ({tail}).")


def _clean_sentence(text: str) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return ""
    return t


# ---------------------------------------------------------------------------
# Strict Anti-Hallucination Pricing Provenance Gate
# ---------------------------------------------------------------------------

_PRICE_TOKEN_RE = re.compile(
    r"(?:"
    r"([$€£])\s*(\d[\d,]*(?:\.\d{1,2})?)(?:\s*([kKmMbB])\b)?(?![\d%])"
    r"|"
    r"\b(\d[\d,]*(?:\.\d{1,2})?)\s*(USD|EUR|GBP)\b"
    r")",
    re.IGNORECASE,
)

_PRICE_PHRASE_RE = re.compile(
    r"(?:\b(?:starting\s+at|starts?\s+at|from|at|for|only|just|around|about|up\s+to|under|below)\s+)?"
    r"(?:[$€£]\s*\d[\d,]*(?:\.\d{1,2})?(?:\s*[kKmMbB]\b)?|\b\d[\d,]*(?:\.\d{1,2})?\s*(?:USD|EUR|GBP)\b)"
    r"(?:\s*(?:-|–|—|to)\s*(?:[$€£]\s*\d[\d,]*(?:\.\d{1,2})?(?:\s*[kKmMbB]\b)?|\d[\d,]*(?:\.\d{1,2})?\s*(?:USD|EUR|GBP)\b))?"
    r"(?:\s*(?:/|\bper\s+)(?:mo(?:nth)?|yr|year|annum|seat|user|member|agent|workspace|credit|audit|org)s?\b(?:\s*/\s*(?:mo(?:nth)?|yr|year)\b)?)*",
    re.IGNORECASE,
)

_QUOTE_ONLY_PATTERNS = [
    r"\bcontact\s+(?:us\s+for\s+)?sales\b",
    r"\bcontact\s+us\s+for\s+(?:a\s+)?(?:quote|pricing|custom)\b",
    r"\bcustom\s+pricing\b",
    r"\bcustom\s+quote\b",
    r"\brequest\s+(?:a\s+)?(?:quote|pricing|demo)\b",
    r"\bbook\s+(?:a\s+)?demo\b",
    r"\bschedule\s+(?:a\s+)?demo\b",
    r"\btalk\s+to\s+sales\b",
    r"\bspeak\s+(?:with|to)\s+sales\b",
    r"\bget\s+(?:a\s+)?(?:custom\s+)?quote\b",
    r"\bpricing\s+(?:available\s+)?upon\s+request\b",
    r"\bget\s+pricing\b",
]

_BLOCKED_PAGE_PATTERNS = [
    r"\b403\s+forbidden\b",
    r"\b404\s+not\s+found\b",
    r"\bpage\s+not\s+found\b",
    r"\baccess\s+denied\b",
    r"\benable\s+javascript\b",
    r"\bjavascript\s+is\s+(?:required|disabled)\b",
    r"\bjust\s+a\s+moment\b",
    r"\bchecking\s+your\s+browser\b",
    r"\battention\s+required!\s*\|\s*cloudflare\b",
    r"\bverify\s+you\s+are\s+human\b",
]

_BILLING_UNIT_PHRASES = [
    "free tier",
    "free plan",
    "open source",
    "open-source",
    "freemium",
    "usage-based",
    "pay-as-you-go",
    "pay as you go",
    "per seat",
    "per user",
    "per credit",
    "per agent",
]

_PUBLIC_PRICE_CONTEXT_RE = re.compile(
    r"(?:[$€£]\s*\d[\d,]*(?:\.\d{1,2})?(?:\s*[kKmMbB]\b)?(?:\s*(?:/|\bper\s+)(?:mo|month|yr|year|seat|user|member|agent|credit|workspace)s?\b)|"
    r"(?:month|monthly|year|yearly|annual|annually|billed|plan|tier|starter|pro|team|business|growth|scale).{0,60}[$€£]\s*\d[\d,]*|"
    r"[$€£]\s*\d[\d,]*.{0,60}(?:month|monthly|year|yearly|annual|annually|billed|per\s+seat|per\s+user|/mo\b|/yr\b))",
    re.IGNORECASE | re.DOTALL,
)


def _normalize_numeric_amount(num_str: str, suffix: str = "") -> str:
    cleaned = str(num_str or "").replace(",", "").strip()
    try:
        val = float(cleaned)
    except ValueError:
        return cleaned.lower()
    suf = (suffix or "").strip().lower()
    if suf == "k":
        val *= 1000.0
    elif suf == "m":
        val *= 1_000_000.0
    elif suf == "b":
        val *= 1_000_000_000.0
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.2f}".rstrip("0").rstrip(".")


def extract_dollar_tokens(text: str) -> list[dict]:
    """Extracts explicit currency/price amounts from a string."""
    tokens = []
    if not text:
        return tokens
    for m in _PRICE_TOKEN_RE.finditer(str(text)):
        if m.group(1):
            sym = m.group(1)
            raw_num = m.group(2)
            suf = m.group(3) or ""
        else:
            raw_num = m.group(4)
            sym = (m.group(5) or "USD").upper()
            suf = ""
        tokens.append(
            {
                "raw": m.group(0).strip(),
                "symbol": sym,
                "raw_num": raw_num,
                "suffix": suf,
                "norm_amount": _normalize_numeric_amount(raw_num, suf),
            }
        )
    return tokens


def _token_present_verbatim(tok: dict, page_text: str) -> bool:
    """
    Returns True ONLY if the exact currency + numeric figure appears verbatim
    in `page_text` (no substring collision like $99 matching $990).
    """
    if not page_text or not tok:
        return False
    sym = tok["symbol"]
    raw_num = tok["raw_num"]
    suf = tok.get("suffix") or ""
    norm_amt = tok["norm_amount"]

    # Build exact numeric variants for the same value (e.g., 1500 <-> 1,500; 15k <-> 15,000)
    num_variants = {raw_num, raw_num.replace(",", "")}
    if norm_amt.isdigit():
        iv = int(norm_amt)
        num_variants.add(str(iv))
        if iv >= 1000:
            num_variants.add(f"{iv:,}")
            if iv % 1000 == 0:
                num_variants.add(f"{iv // 1000}k")
    if suf:
        num_variants.add(f"{raw_num}{suf}")
        num_variants.add(f"{raw_num} {suf}")

    if sym in ("$", "€", "£"):
        sym_re = re.escape(sym)
        for nv in num_variants:
            pat = rf"{sym_re}\s*{re.escape(nv)}(?![\d])"
            if re.search(pat, page_text, flags=re.IGNORECASE):
                return True
        # Also allow "<num> USD" if symbol was "$"
        if sym == "$":
            for nv in num_variants:
                pat = rf"(?<!\d){re.escape(nv)}\s*USD\b"
                if re.search(pat, page_text, flags=re.IGNORECASE):
                    return True
    else:
        for nv in num_variants:
            pat = rf"(?<!\d){re.escape(nv)}\s*{re.escape(sym)}\b"
            if re.search(pat, page_text, flags=re.IGNORECASE):
                return True
            if sym == "USD":
                pat_d = rf"\$\s*{re.escape(nv)}(?![\d])"
                if re.search(pat_d, page_text, flags=re.IGNORECASE):
                    return True
    return False


def is_usable_pricing_page(page_text: str) -> bool:
    """Detects whether scraped page text contains real rendered content vs. error/block/JS-shell."""
    raw = str(page_text or "").strip()
    if len(raw) < 60:
        return False
    if raw.startswith("Context for "):
        return False
    low = raw.lower()
    # If page clearly contains public dollar pricing or quote-only sales copy with substantial content,
    # treat as usable even if footer mentions Cloudflare etc.
    has_price_or_quote = bool(_PUBLIC_PRICE_CONTEXT_RE.search(raw)) or any(
        re.search(p, low) for p in _QUOTE_ONLY_PATTERNS
    )
    if has_price_or_quote and len(raw) >= 120:
        return True
    # Otherwise reject obvious error / bot-block / JS-only shells
    for pat in _BLOCKED_PAGE_PATTERNS:
        if re.search(pat, low):
            return False
    return True


def has_quote_only_signal(page_text: str) -> bool:
    low = str(page_text or "").lower()
    return any(re.search(p, low) for p in _QUOTE_ONLY_PATTERNS)


def fetch_live_pricing_text(url: str, timeout: float = 9.0) -> tuple[str, bool]:
    """
    Fetches live HTML/text for a pricing_source URL (Jina reader first, direct HTTP fallback).
    Returns (cleaned_text, fetched_and_usable).
    """
    target = str(url or "").strip()
    if not target:
        return "", False
    if not target.startswith("http"):
        target = "https://" + target.lstrip("/")

    text = fetch_web_signal(target)
    if is_usable_pricing_page(text):
        return text, True

    # Direct HTTP fallback using browser User-Agent + BeautifulSoup (tries bare and www.)
    cleaned, direct_ok = fetch_direct_html_text(target, timeout=timeout, max_chars=12_000)
    if direct_ok and is_usable_pricing_page(cleaned):
        return cleaned, True
    if direct_ok:
        return cleaned, False
    return text if not str(text).startswith("Context for ") else "", False


def verify_pricing_against_scraped_text(
    pricing_claim: str,
    scraped_text: str,
    page_fetched: bool = True,
) -> dict:
    """
    Strict Anti-Hallucination Provenance Gate:
    - NEVER marks pricing as 'observed' unless every claimed dollar figure (or verbatim
      billing unit when no dollar figure is claimed) appears verbatim in `scraped_text`.
    - Labels quote-only pages ('Contact Sales' / 'Custom pricing' with no public dollar tiers)
      as 'quote-only (verified on page)' and strips any hallucinated dollar figures.
    - Labels JS-rendered, blocked, unreachable, or mismatched claims as 'unverified' and
      strips hallucinated dollar figures.
    """
    raw_claim = re.sub(
        r"^\s*\[?\s*(?:unverified|inferred)[^\]]*\]?\s*[:\-–]?\s*",
        "",
        str(pricing_claim or "").strip(),
        flags=re.IGNORECASE,
    ).strip()

    claimed_tokens = extract_dollar_tokens(raw_claim)
    usable = bool(page_fetched) and is_usable_pricing_page(scraped_text)

    if not usable:
        return {
            "status": "unverified",
            "pricing_text": (
                "[Unverified] Public pricing not observed (page JS-rendered, blocked, or undisclosed)"
            ),
            "verified_tokens": [],
            "missing_tokens": [t["raw"] for t in claimed_tokens],
            "reason": "scraped_page_unavailable_or_blocked",
        }

    page_has_public_prices = bool(_PUBLIC_PRICE_CONTEXT_RE.search(scraped_text))
    page_quote_only = has_quote_only_signal(scraped_text) and not page_has_public_prices

    if claimed_tokens:
        verified = [t for t in claimed_tokens if _token_present_verbatim(t, scraped_text)]
        missing = [t for t in claimed_tokens if not _token_present_verbatim(t, scraped_text)]

        if not missing:
            # Also verify billing unit presence when claim mentions a recurring/seat unit
            claim_low = raw_claim.lower()
            page_low = scraped_text.lower()
            unit_ok = True
            if any(u in claim_low for u in ("/mo", "per month", "monthly")):
                unit_ok = bool(re.search(r"(?:/mo\b|month|monthly|billed)", page_low))
            elif any(u in claim_low for u in ("/yr", "per year", "annual")):
                unit_ok = bool(re.search(r"(?:/yr\b|year|yearly|annual)", page_low))

            if unit_ok:
                return {
                    "status": "observed",
                    "pricing_text": raw_claim,
                    "verified_tokens": [t["raw"] for t in verified],
                    "missing_tokens": [],
                    "reason": "verbatim_price_verified_on_page",
                }
            return {
                "status": "unverified",
                "pricing_text": (
                    "[Unverified] Billing unit could not be verified verbatim on fetched pricing page"
                ),
                "verified_tokens": [t["raw"] for t in verified],
                "missing_tokens": ["billing_unit"],
                "reason": "billing_unit_mismatch",
            }

        # At least one claimed dollar figure was NOT found verbatim on the scraped page!
        if page_quote_only:
            return {
                "status": "quote-only (verified on page)",
                "pricing_text": "Quote-only / Contact Sales (verified on page)",
                "verified_tokens": [],
                "missing_tokens": [t["raw"] for t in missing],
                "reason": "invented_price_replaced_with_verified_quote_only",
            }
        return {
            "status": "unverified",
            "pricing_text": (
                "[Unverified] Claimed pricing not found verbatim on fetched pricing page"
            ),
            "verified_tokens": [t["raw"] for t in verified],
            "missing_tokens": [t["raw"] for t in missing],
            "reason": "claimed_dollar_figure_not_in_scraped_text",
        }

    # No dollar figures in claim
    if page_quote_only:
        return {
            "status": "quote-only (verified on page)",
            "pricing_text": "Quote-only / Contact Sales (verified on page)",
            "verified_tokens": [],
            "missing_tokens": [],
            "reason": "quote_only_verified_on_page",
        }

    claim_low = raw_claim.lower()
    page_low = scraped_text.lower()
    matched_units = [
        phrase for phrase in _BILLING_UNIT_PHRASES
        if phrase in claim_low and phrase in page_low
    ]
    if matched_units:
        return {
            "status": "observed",
            "pricing_text": raw_claim,
            "verified_tokens": matched_units,
            "missing_tokens": [],
            "reason": "verbatim_billing_unit_verified_on_page",
        }

    if has_quote_only_signal(scraped_text) and any(
        k in claim_low for k in ("contact", "custom", "quote", "sales", "demo", "enterprise")
    ):
        return {
            "status": "quote-only (verified on page)",
            "pricing_text": "Quote-only / Contact Sales (verified on page)",
            "verified_tokens": [],
            "missing_tokens": [],
            "reason": "quote_only_verified_on_page",
        }

    return {
        "status": "unverified",
        "pricing_text": (
            f"[Unverified] {raw_claim}"
            if raw_claim
            else "[Unverified] Public pricing undisclosed on fetched page"
        ),
        "verified_tokens": [],
        "missing_tokens": [],
        "reason": "no_verbatim_price_or_unit_found",
    }


def strip_unverified_dollar_claims(
    text: str,
    allowed_amounts: set[str] | None = None,
) -> str:
    """
    Removes or neutralizes fabricated / unverified dollar price claims from sales wedges,
    comparison copy, and outreach drafts so unverified target prices never contradict across rows.
    Preserves any dollar amount explicitly present in `allowed_amounts` (normalized digits).
    """
    s = str(text or "")
    if not s or not _PRICE_TOKEN_RE.search(s):
        return s

    allowed = set(allowed_amounts or ())

    def _replace_phrase(match: re.Match) -> str:
        phrase = match.group(0)
        toks = extract_dollar_tokens(phrase)
        if toks and all(t["norm_amount"] in allowed for t in toks):
            return phrase
        # Preserve grammatical flow based on leading preposition
        low = phrase.strip().lower()
        if low.startswith(("starting at", "starts at", "from ", "at ", "for ", "under ", "below ")):
            return "with transparent pricing"
        return "transparent pricing"

    cleaned = _PRICE_PHRASE_RE.sub(_replace_phrase, s)
    # Clean minor doubled connectors created by replacement
    cleaned = re.sub(r"\b(?:with\s+)+with\b", "with", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(?:for|at)\s+with\s+transparent\s+pricing\b", "with transparent pricing", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\btransparent\s+pricing\s+(?:and|or|-)\s+transparent\s+pricing\b", "transparent pricing", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned


def build_comparison_copy_block(scan_data: dict) -> dict:
    """
    Normalizes or deterministically builds a ready-to-copy "Why We Beat Them"
    web/pitch block grounded strictly in the scan's observed competitor gaps
    and pricing positioning — never inventing unverified metrics.
    """
    if not isinstance(scan_data, dict):
        scan_data = {}

    startup = _clean_sentence(
        scan_data.get("startup_name") or scan_data.get("domain") or "Our Platform"
    )
    summary = _clean_sentence(scan_data.get("core_product_summary") or "")
    p_strat = scan_data.get("pricing_and_packaging_strategy") or {}
    pricing_wedge = _clean_sentence(p_strat.get("recommended_pricing_wedge") or "")

    raw_comps = [
        c for c in (scan_data.get("competitor_matrix") or [])
        if isinstance(c, dict) and not c.get("locked")
    ]
    comp_names = [
        _clean_sentence(c.get("competitor_name") or c.get("competitor_domain"))
        for c in raw_comps
        if _clean_sentence(c.get("competitor_name") or c.get("competitor_domain"))
    ]
    top_rival = comp_names[0] if comp_names else "legacy incumbents"
    rival_list_str = (
        ", ".join(comp_names[:3])
        if len(comp_names) > 1
        else top_rival
    )

    existing = scan_data.get("comparison_copy")
    if not isinstance(existing, dict) or existing.get("locked"):
        existing = {}

    hero_headline = _clean_sentence(existing.get("hero_headline")) or (
        f"Why teams switch from {top_rival} to {startup}"
    )
    hero_subheadline = _clean_sentence(existing.get("hero_subheadline"))
    if not hero_subheadline:
        if summary:
            hero_subheadline = (
                f"{summary.rstrip('.')}. Purpose-built to eliminate the recurring workflow and "
                f"packaging friction teams run into with {rival_list_str}."
            )
        else:
            hero_subheadline = (
                f"Built to solve the exact product and pricing gaps observed across {rival_list_str} "
                f"without enterprise bloat or surprise lock-in."
            )

    # Normalize existing advantages or synthesize 3 grounded points from competitor gaps
    advantages = []
    raw_advs = existing.get("advantages")
    if isinstance(raw_advs, list):
        for item in raw_advs:
            if isinstance(item, dict):
                t = _clean_sentence(item.get("title"))
                d = _clean_sentence(item.get("detail"))
                gc = _clean_sentence(item.get("grounded_competitor"))
                if t and d:
                    advantages.append(
                        {"title": t, "detail": d, "grounded_competitor": gc}
                    )
            elif isinstance(item, str) and item.strip():
                advantages.append(
                    {"title": "Competitive Edge", "detail": _clean_sentence(item), "grounded_competitor": ""}
                )

    if len(advantages) < 3:
        for c in raw_comps:
            if len(advantages) >= 3:
                break
            cname = _clean_sentence(c.get("competitor_name") or c.get("competitor_domain") or "Competitor")
            gap = _clean_sentence(c.get("exploitable_product_gap"))
            wedge = _clean_sentence(c.get("sales_displacement_wedge"))
            if not gap and not wedge:
                continue
            detail_parts = []
            if gap:
                detail_parts.append(f"Observed gap in {cname}: {gap.rstrip('.')}.")
            if wedge:
                detail_parts.append(f"How {startup} wins: {wedge.rstrip('.')}.")
            advantages.append(
                {
                    "title": f"Solve {cname}'s core friction",
                    "detail": " ".join(detail_parts),
                    "grounded_competitor": cname,
                }
            )

    if len(advantages) < 3 and pricing_wedge:
        advantages.append(
            {
                "title": "Cleaner pricing & packaging alignment",
                "detail": f"Pricing positioning wedge: {pricing_wedge.rstrip('.')}.",
                "grounded_competitor": top_rival,
            }
        )

    fallback_adv_pool = [
        (
            "Purpose-built around buyer workflow gaps",
            f"Directly addresses the product friction observed across {rival_list_str} without requiring heavy workarounds.",
        ),
        (
            "Transparent packaging without surprise gates",
            f"Aligns pricing directly with team adoption instead of forcing early upgrades seen in {top_rival}.",
        ),
        (
            "Faster time-to-value for switching teams",
            f"Focused core scope lets teams move off {top_rival} cleanly without carrying legacy configuration overhead.",
        ),
    ]
    for fb_title, fb_detail in fallback_adv_pool:
        if len(advantages) >= 3:
            break
        advantages.append(
            {"title": fb_title, "detail": fb_detail, "grounded_competitor": top_rival}
        )
    advantages = advantages[:3]

    # Normalize existing objection handlers or synthesize top 3 grounded handlers
    objections = []
    raw_objs = existing.get("objection_handlers")
    if isinstance(raw_objs, list):
        for item in raw_objs:
            if isinstance(item, dict):
                ob = _clean_sentence(item.get("objection"))
                rs = _clean_sentence(item.get("response"))
                if ob and rs:
                    objections.append({"objection": ob, "response": rs})

    if len(objections) < 3:
        c0 = raw_comps[0] if len(raw_comps) > 0 else {}
        c1 = raw_comps[1] if len(raw_comps) > 1 else c0
        c0_name = _clean_sentence(c0.get("competitor_name") or top_rival)
        c0_strength = _clean_sentence(c0.get("core_product_strength"))
        c0_gap = _clean_sentence(c0.get("exploitable_product_gap"))
        c0_wedge = _clean_sentence(c0.get("sales_displacement_wedge"))
        c1_name = _clean_sentence(c1.get("competitor_name") or top_rival)
        c1_gap = _clean_sentence(c1.get("exploitable_product_gap"))

        synth_objections = [
            {
                "objection": f"\"We already run on {c0_name} — why deal with switching now?\"",
                "response": (
                    f"{c0_name} is strong on {c0_strength.rstrip('.').lower() if c0_strength else 'its legacy footprint'}, "
                    f"but teams consistently hit friction around {c0_gap.rstrip('.').lower() if c0_gap else 'workflow overhead'}. "
                    f"{c0_wedge.rstrip('.') if c0_wedge else f'{startup} removes that exact bottleneck so your team can run a low-risk parallel pilot first'}."
                ),
            },
            {
                "objection": f"\"How does {startup}'s pricing compare to {rival_list_str}?\"",
                "response": (
                    f"{pricing_wedge.rstrip('.') if pricing_wedge else f'{startup} keeps packaging transparent and aligned with real usage'}. "
                    f"Instead of paying for unused enterprise bundles, your team only pays for the capabilities that directly solve {c1_name}'s observed gaps."
                ),
            },
            {
                "objection": "\"Is your feature set mature enough for our core workflow?\"",
                "response": (
                    f"{startup} focuses deliberately on the high-leverage workflows where incumbents stall — "
                    f"especially {c1_gap.rstrip('.').lower() if c1_gap else 'day-to-day execution speed and clarity'}. "
                    f"Start with one high-friction workflow side-by-side before migrating the rest of the team."
                ),
            },
        ]
        for obj in synth_objections:
            if len(objections) >= 3:
                break
            objections.append(obj)
    objections = objections[:3]

    provenance_note = _clean_sentence(existing.get("provenance_note")) or (
        "Grounded strictly in observed competitor gaps and pricing positioning from this scan (no invented metrics)."
    )

    block = {
        "locked": False,
        "hero_headline": hero_headline,
        "hero_subheadline": hero_subheadline,
        "advantages": advantages,
        "objection_handlers": objections,
        "provenance_note": provenance_note,
    }
    return block


def format_comparison_copy_text(copy_block: dict, startup_name: str = "") -> str:
    """Formats a 'Why We Beat Them' comparison_copy block into clean copy-ready Markdown/text."""
    if not isinstance(copy_block, dict):
        return ""
    lines = []
    if startup_name:
        lines.append(f"## {startup_name} — Why We Beat Them (Us vs. Them Copy)")
        lines.append("")
    if copy_block.get("hero_headline"):
        lines.append(f"# {copy_block['hero_headline']}")
    if copy_block.get("hero_subheadline"):
        lines.append(copy_block["hero_subheadline"])
    lines.append("")
    lines.append("### 3-Point Advantage Summary (Grounded in Observed Gaps)")
    for idx, adv in enumerate(copy_block.get("advantages") or [], 1):
        if isinstance(adv, dict):
            lines.append(f"{idx}. **{adv.get('title', 'Advantage')}** — {adv.get('detail', '')}")
    lines.append("")
    lines.append("### Top 3 Buyer Objection Handlers")
    for idx, obj in enumerate(copy_block.get("objection_handlers") or [], 1):
        if isinstance(obj, dict):
            lines.append(f"{idx}. **Objection:** {obj.get('objection', '')}")
            lines.append(f"   **Response:** {obj.get('response', '')}")
    if copy_block.get("provenance_note"):
        lines.append("")
        lines.append(f"_{copy_block['provenance_note']}_")
    return "\n".join(lines).strip()


def run_startup_growth_engine(startup_url: str):
    init_db()
    clean_url = re.sub(r"^https?://", "", startup_url.strip()).split("/")[0]
    print(f"[*] [1/4] Scraping Startup Product, Positioning & Pricing: {clean_url} ...")
    startup_home = fetch_web_signal(clean_url)
    startup_pricing = fetch_web_signal(f"{clean_url} pricing products features competitors")
    contact_info = verify_domain_and_emails(clean_url)

    print(f"[*] [2/4] Researching Market Competitors, Pricing Benchmarks & Product Gaps...")
    market_search = fetch_web_signal(f"top competitors alternatives and pricing for {clean_url}")

    sys_prompt = """You are Star Intel's Autonomous Startup Growth, Pricing & Competitive Intelligence Engine.
Analyze the target startup ({startup}) and its market signals.
Return ONLY a valid JSON object with this exact structure:
{{
  "startup_name": "Clean Company Name",
  "core_product_summary": "1-sentence summary of what they build and who they sell to.",
  "annual_consulting_cost_saved": "$15,000/yr (Replaces Klue/Crayon enterprise CI & manual pricing consultants)",
  "pricing_and_packaging_strategy": {{
    "current_or_inferred_model": "How the startup currently prices or sells",
    "market_pricing_benchmark": "What competitors charge (exact $ tiers or enterprise contract averages)",
    "recommended_pricing_wedge": "Specific pricing/packaging move to undercut rivals and expand ACV"
  }},
  "competitor_matrix": [
    {{
      "competitor_name": "Real Competitor Name",
      "competitor_domain": "competitor.com",
      "pricing_model_and_cost": "Exact or estimated pricing tiers (e.g. $49/mo or $25k/yr)",
      "core_product_strength": "What they do well",
      "exploitable_product_gap": "Specific feature, latency, or pricing weakness where {startup} wins",
      "sales_displacement_wedge": "1-sentence pitch for {startup} to steal their customers"
    }}
  ],
  "growth_playbooks": [
    {{
      "growth_channel": "Product-Led / Outbound Wedge / Pricing Arbitrage / Ecosystem Integration",
      "tactical_action": "Concrete step {startup} can execute this week to win market share",
      "expected_roi": "High-impact revenue or conversion outcome"
    }}
  ],
  "red_team_cso_verdict": "Brutally honest Chief Strategy Officer critique on the biggest threat to {startup}'s growth and how to neutralize it.",
  "ready_to_send_customer_email": {{
    "subject": "Short 5-word subject line",
    "body": "Under 110 words following the First-Customer Outreach template: introduce Idriss (Founder of Star Intel), show a specific competitor/pricing insight we just uncovered for {startup}, explain how Star Intel saves $15k/yr on Klue/market consulting, and offer to send the full HTML/CSV teardown."
  }}
}}"""

    user_prompt = (
        f"STARTUP ({clean_url}) SIGNALS:\n{startup_home[:3000]}\n\n"
        f"PRICING & PRODUCT SIGNALS:\n{startup_pricing[:2500]}\n\n"
        f"COMPETITOR & MARKET SIGNALS:\n{market_search[:3000]}\n\n"
        f"Include 4 real competitors in 'competitor_matrix' and 3 concrete items in 'growth_playbooks'."
    )

    print(f"[*] [3/4] Synthesizing Competitor Pricing Matrix, Product Gaps & Growth Playbook...")
    data = call_llm(sys_prompt.format(startup=clean_url), user_prompt)
    export_all(clean_url, contact_info, data)


def export_all(clean_url: str, contact_info: dict, data: dict):
    slug = re.sub(r"[^a-zA-Z0-9_-]", "_", clean_url)[:35]
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    md_path = os.path.join(OUTPUT_DIR, f"StarIntel_Growth_{slug}_{ts}.md")
    csv_path = os.path.join(OUTPUT_DIR, f"StarIntel_Growth_{slug}_{ts}.csv")
    html_path = os.path.join(OUTPUT_DIR, f"StarIntel_Dashboard_{slug}_{ts}.html")

    comps = data.get("competitor_matrix", [])
    pricing = data.get("pricing_and_packaging_strategy", {})
    playbooks = data.get("growth_playbooks", [])
    email_pitch = data.get("ready_to_send_customer_email", {})

    # 1. CSV Export
    if comps and isinstance(comps, list):
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(comps[0].keys()))
            writer.writeheader()
            writer.writerows(comps)

    # 2. Markdown Export
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# STAR INTEL GROWTH, PRICING & COMPETITOR DOSSIER: {data.get('startup_name', clean_url)}\n")
        f.write(f"**Domain:** `{clean_url}` | **DNS Live:** `{contact_info['dns_live']}` | **Verified Site Emails:** `{', '.join(contact_info['emails']) or 'None published on home/contact'}`\n")
        f.write(f"**Estimated Savings:** **{data.get('annual_consulting_cost_saved', '$15,000/yr')}**\n\n")
        f.write(f"## 1. Product & Market Positioning\n{data.get('core_product_summary', '')}\n\n")
        f.write(f"## 2. Pricing & Packaging Intelligence\n")
        f.write(f"- **Current/Inferred Model:** {pricing.get('current_or_inferred_model', '')}\n")
        f.write(f"- **Market Pricing Benchmark:** {pricing.get('market_pricing_benchmark', '')}\n")
        f.write(f"- **Recommended Pricing Wedge:** {pricing.get('recommended_pricing_wedge', '')}\n\n")
        f.write(f"## 3. Competitor Product & Pricing Matrix\n")
        for c in comps:
            f.write(f"### {c.get('competitor_name')} (`{c.get('competitor_domain')}`)\n")
            f.write(f"- **Pricing & Tiers:** {c.get('pricing_model_and_cost')}\n")
            f.write(f"- **Core Strength:** {c.get('core_product_strength')}\n")
            f.write(f"- **Exploitable Product Gap:** {c.get('exploitable_product_gap')}\n")
            f.write(f"- **Sales Displacement Wedge:** {c.get('sales_displacement_wedge')}\n\n")
        f.write(f"## 4. Startup Growth Playbooks\n")
        for p in playbooks:
            f.write(f"- **{p.get('growth_channel')}**: {p.get('tactical_action')} *(ROI: {p.get('expected_roi')})*\n")
        f.write(f"\n## 5. Red-Team CSO Verdict\n> {data.get('red_team_cso_verdict', '')}\n\n")
        f.write(f"## 6. Ready-to-Send First Customer Outreach Email\n")
        f.write(f"**Subject:** `{email_pitch.get('subject', '')}`\n\n")
        f.write(f"```text\n{email_pitch.get('body', '')}\n```\n")

    # 3. Eye-Catching Dark-Mode HTML Dashboard Export
    rows_html = ""
    for c in comps:
        rows_html += f"""
        <tr>
            <td><strong>{c.get('competitor_name', '')}</strong><br><span class="muted">{c.get('competitor_domain', '')}</span></td>
            <td><span class="badge">{c.get('pricing_model_and_cost', '')}</span></td>
            <td>{c.get('core_product_strength', '')}</td>
            <td class="gap">{c.get('exploitable_product_gap', '')}</td>
            <td class="wedge">{c.get('sales_displacement_wedge', '')}</td>
        </tr>"""

    plays_html = ""
    for p in playbooks:
        plays_html += f"""
        <div class="card">
            <div class="card-title">{p.get('growth_channel', '')}</div>
            <p>{p.get('tactical_action', '')}</p>
            <div class="roi">Expected ROI: {p.get('expected_roi', '')}</div>
        </div>"""

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Star Intel Growth & Pricing Dossier — {data.get('startup_name', clean_url)}</title>
<style>
  body {{ background:#0b0f19; color:#e2e8f0; font-family:'Inter',system-ui,sans-serif; margin:0; padding:32px; }}
  .container {{ max-width:1150px; margin:0 auto; }}
  .header {{ display:flex; justify-content:space-between; align-items:center; border-bottom:1px solid #1e293b; padding-bottom:20px; margin-bottom:24px; }}
  .brand {{ font-size:12px; letter-spacing:2px; text-transform:uppercase; color:#38bdf8; font-weight:700; }}
  h1 {{ margin:6px 0 0 0; font-size:28px; color:#f8fafc; }}
  .savings {{ background:#064e3b; color:#34d399; padding:8px 14px; border-radius:6px; font-weight:600; font-size:13px; border:1px solid #059669; }}
  .summary-box {{ background:#111827; border:1px solid #1f2937; border-left:4px solid #38bdf8; padding:18px; border-radius:8px; margin-bottom:24px; }}
  .grid-3 {{ display:grid; grid-template-columns:repeat(3, 1fr); gap:16px; margin-bottom:28px; }}
  .card {{ background:#111827; border:1px solid #1e293b; padding:18px; border-radius:8px; }}
  .card-title {{ color:#38bdf8; font-weight:700; font-size:13px; text-transform:uppercase; margin-bottom:8px; }}
  .roi {{ color:#34d399; font-size:12px; font-weight:600; margin-top:10px; }}
  table {{ width:100%; border-collapse:collapse; background:#111827; border-radius:8px; overflow:hidden; border:1px solid #1e293b; margin-bottom:28px; }}
  th {{ background:#1e293b; color:#94a3b8; text-align:left; padding:12px 14px; font-size:12px; text-transform:uppercase; }}
  td {{ padding:14px; border-bottom:1px solid #1e293b; font-size:13.5px; vertical-align:top; }}
  .muted {{ color:#64748b; font-size:12px; }}
  .badge {{ background:#1e293b; color:#f8fafc; padding:4px 8px; border-radius:4px; font-size:12px; font-weight:600; }}
  .gap {{ color:#fca5a5; }}
  .wedge {{ color:#6ee7b7; }}
  .redteam {{ background:#1f1215; border:1px solid #7f1d1d; padding:18px; border-radius:8px; color:#fecaca; }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div>
      <div class="brand">STAR INTEL // AUTONOMOUS MARKET, PRICING & COMPETITOR ENGINE</div>
      <h1>{data.get('startup_name', clean_url)} — Growth & Competitive Dossier</h1>
    </div>
    <div class="savings">Replaces {data.get('annual_consulting_cost_saved', '$15,000/yr')} CI & Pricing Spend</div>
  </div>

  <div class="summary-box">
    <strong>Core Product & ICP:</strong> {data.get('core_product_summary', '')}
  </div>

  <h2>1. Pricing & Packaging Arbitrage</h2>
  <div class="grid-3">
    <div class="card"><div class="card-title">Current / Inferred Model</div><p>{pricing.get('current_or_inferred_model', '')}</p></div>
    <div class="card"><div class="card-title">Competitor Pricing Benchmark</div><p>{pricing.get('market_pricing_benchmark', '')}</p></div>
    <div class="card"><div class="card-title">Recommended Pricing Wedge</div><p>{pricing.get('recommended_pricing_wedge', '')}</p></div>
  </div>

  <h2>2. Live Competitor Product, Pricing & Displacement Matrix</h2>
  <table>
    <thead>
      <tr>
        <th>Competitor</th>
        <th>Pricing & Tiers</th>
        <th>Core Strength</th>
        <th>Exploitable Product Gap</th>
        <th>Sales Displacement Wedge</th>
      </tr>
    </thead>
    <tbody>{rows_html}</tbody>
  </table>

  <h2>3. Tactical Startup Growth Playbooks</h2>
  <div class="grid-3">{plays_html}</div>

  <h2>4. Red-Team Chief Strategy Officer (CSO) Verdict</h2>
  <div class="redteam">{data.get('red_team_cso_verdict', '')}</div>
</div>
</body>
</html>"""

    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_content)

    print(f"[+] [4/4] Startup Growth & Pricing Pack Generated:")
    print(f"    -> Visual HTML Dashboard : {html_path}  (Open in browser or screenshot for founder!)")
    print(f"    -> Competitor & Price CSV: {csv_path}")
    print(f"    -> Executive MD + Email  : {md_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Star Intel v3.5 — Startup Growth, Competitor & Pricing Engine")
    parser.add_argument("--url", required=True, help="Paste ANY startup domain (e.g., mintlify.com, forgepoint.ai)")
    args = parser.parse_args()
    run_startup_growth_engine(args.url)
