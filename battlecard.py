#!/usr/bin/env python3
"""
Star Intel — Printable & Exportable Sales Battlecard Renderer (battlecard.py)
Generates:
  1. Clean 1-page `@media print` Sales Battlecard HTML for `/battlecard/<scan_id>`
  2. Self-contained inline-styled HTML "Us vs. Them" comparison table for 1-click copy
  3. Locked paywall gate HTML when an unauthenticated visitor hits `/battlecard/<scan_id>`

Preserves strict provenance separation between `✓ OBSERVED` and `⚠ [Unverified / Inferred]`.
"""

import os
import html
import json

from star_intel_growth import build_comparison_copy_block, format_comparison_copy_text


def get_analytics_tag() -> str:
    src = os.getenv("ANALYTICS_SCRIPT_SRC", "").strip()
    if not src or not (src.startswith("https://") or src.startswith("http://") or src.startswith("/")):
        return ""
    domain = os.getenv("ANALYTICS_DOMAIN", "").strip()
    dom_attr = f' data-domain="{html.escape(domain, quote=True)}"' if domain else ""
    return f'<script defer{dom_attr} src="{html.escape(src, quote=True)}"></script>'


def _esc(val) -> str:
    return html.escape(str(val or ""), quote=True)


def _is_observed(status: str) -> bool:
    s = str(status or "").lower()
    return "observed" in s and "unverified" not in s and "inferred" not in s and "quote-only" not in s


def _is_quote_only(status: str) -> bool:
    return "quote-only" in str(status or "").lower()


def _status_meta(status: str) -> tuple[str, str, str, str]:
    """Returns (css_class, full_badge_label, short_label, hex_color)."""
    if _is_observed(status):
        return "badge-obs", "✓ OBSERVED", "Observed", "#059669"
    if _is_quote_only(status):
        return "badge-quote", "✓ QUOTE-ONLY (VERIFIED ON PAGE)", "Quote-Only (Verified on Page)", "#0369A1"
    return "badge-inf", "⚠ UNVERIFIED", "Unverified", "#B45309"


def _ensure_inferred_label(text: str, status_or_observed) -> str:
    if isinstance(status_or_observed, bool):
        is_obs = status_or_observed
        is_qo = False
    else:
        is_obs = _is_observed(status_or_observed)
        is_qo = _is_quote_only(status_or_observed)
    t = str(text or "").strip()
    if is_qo:
        return t or "Quote-only / Contact Sales (verified on page)"
    if not t:
        return "[Unverified] Public pricing undisclosed" if not is_obs else "Not listed"
    if not is_obs and "[unverified" not in t.lower() and "inferred" not in t.lower():
        return f"[Unverified] {t}"
    return t


def build_exportable_comparison_table_html(scan_data: dict) -> str:
    """
    Returns a clean, self-contained HTML "Us vs. Them" comparison table with inline CSS
    ready to copy/paste into Notion, HubSpot, Confluence, or email clients.
    """
    startup = _esc(scan_data.get("startup_name") or scan_data.get("domain") or "Our Product")
    domain = _esc(scan_data.get("domain") or "")
    check_date = _esc(scan_data.get("check_date") or "")
    p_strat = scan_data.get("pricing_and_packaging_strategy") or {}
    us_status = str(p_strat.get("pricing_verification_status") or "unverified")
    _, _, us_short, us_color = _status_meta(us_status)
    us_price = _esc(_ensure_inferred_label(p_strat.get("current_or_inferred_model"), us_status))
    us_badge = us_short.upper()
    us_summary = _esc(scan_data.get("core_product_summary") or "")
    us_wedge = _esc(p_strat.get("recommended_pricing_wedge") or "")

    comps = scan_data.get("competitor_matrix") or []

    rows = [
        (
            f'<tr style="background:#ECFDF5;">'
            f'<td style="padding:10px 12px;border:1px solid #D1D5DB;font-weight:700;color:#065F46;">{startup} (Us)<br>'
            f'<span style="font-size:11px;font-weight:500;color:#047857;">{domain}</span></td>'
            f'<td style="padding:10px 12px;border:1px solid #D1D5DB;font-size:12px;">'
            f'<strong>{us_price}</strong><br>'
            f'<span style="font-size:10px;font-weight:700;color:{us_color};">[{us_badge}]</span></td>'
            f'<td style="padding:10px 12px;border:1px solid #D1D5DB;font-size:12px;">{us_summary}</td>'
            f'<td style="padding:10px 12px;border:1px solid #D1D5DB;font-size:12px;color:#065F46;">Baseline reference</td>'
            f'<td style="padding:10px 12px;border:1px solid #D1D5DB;font-size:12px;font-weight:600;color:#047857;">{us_wedge}</td>'
            f'</tr>'
        )
    ]

    for c in comps:
        if not isinstance(c, dict):
            continue
        c_status = str(c.get("verification_status") or "unverified")
        _, _, c_short, badge_color = _status_meta(c_status)
        price_txt = _esc(_ensure_inferred_label(c.get("pricing_model_and_cost"), c_status))
        badge_txt = c_short.upper()
        src = str(c.get("pricing_source") or "").strip()
        src_html = (
            f'<br><a href="{_esc(src)}" style="font-size:10px;color:#4B5563;">{_esc(src)}</a>'
            if src.startswith("http")
            else ""
        )
        rows.append(
            f'<tr>'
            f'<td style="padding:10px 12px;border:1px solid #D1D5DB;font-weight:700;color:#111827;">{_esc(c.get("competitor_name"))}<br>'
            f'<span style="font-size:11px;font-weight:400;color:#6B7280;">{_esc(c.get("competitor_domain"))}</span></td>'
            f'<td style="padding:10px 12px;border:1px solid #D1D5DB;font-size:12px;">'
            f'{price_txt}<br><span style="font-size:10px;font-weight:700;color:{badge_color};">[{badge_txt}]</span>{src_html}</td>'
            f'<td style="padding:10px 12px;border:1px solid #D1D5DB;font-size:12px;">{_esc(c.get("core_product_strength"))}</td>'
            f'<td style="padding:10px 12px;border:1px solid #D1D5DB;font-size:12px;color:#BE123C;">{_esc(c.get("exploitable_product_gap"))}</td>'
            f'<td style="padding:10px 12px;border:1px solid #D1D5DB;font-size:12px;font-weight:600;color:#047857;">{_esc(c.get("sales_displacement_wedge"))}</td>'
            f'</tr>'
        )

    return (
        f'<table style="width:100%;border-collapse:collapse;font-family:system-ui,-apple-system,sans-serif;font-size:13px;color:#111827;">'
        f'<caption style="caption-side:top;text-align:left;font-weight:700;padding-bottom:8px;color:#111827;">'
        f'{startup} — Us vs. Them Sales Battlecard (Checked {check_date} UTC)</caption>'
        f'<thead><tr style="background:#111827;color:#FFFFFF;">'
        f'<th style="padding:10px 12px;border:1px solid #111827;text-align:left;">Vendor</th>'
        f'<th style="padding:10px 12px;border:1px solid #111827;text-align:left;">Pricing &amp; Provenance</th>'
        f'<th style="padding:10px 12px;border:1px solid #111827;text-align:left;">Core Strength</th>'
        f'<th style="padding:10px 12px;border:1px solid #111827;text-align:left;">Exploitable Gap</th>'
        f'<th style="padding:10px 12px;border:1px solid #111827;text-align:left;">How We Win (Sales Wedge)</th>'
        f'</tr></thead><tbody>{"".join(rows)}</tbody></table>'
    )


def render_battlecard_html(
    scan_data: dict,
    scan_id: str,
    plan_name: str = "Unlocked",
    client_mode: bool = False,
) -> str:
    startup = _esc(scan_data.get("startup_name") or scan_data.get("domain") or "Startup")
    domain = _esc(scan_data.get("domain") or "")
    check_date = _esc(scan_data.get("check_date") or "")
    summary = _esc(scan_data.get("core_product_summary") or "")
    verdict = _esc(scan_data.get("red_team_cso_verdict") or "")

    p_strat = scan_data.get("pricing_and_packaging_strategy") or {}
    us_status = str(p_strat.get("pricing_verification_status") or "unverified")
    us_badge_cls, us_badge_lbl, us_short_lbl, _ = _status_meta(us_status)
    us_price = _esc(_ensure_inferred_label(p_strat.get("current_or_inferred_model"), us_status))
    us_src = str(p_strat.get("pricing_source") or f"https://{scan_data.get('domain', '')}/pricing")
    benchmark = _esc(p_strat.get("market_pricing_benchmark") or "")
    wedge = _esc(p_strat.get("recommended_pricing_wedge") or "")

    comps = scan_data.get("competitor_matrix") or []
    switch_leads = scan_data.get("switch_leads") or []
    observed_leads = [l for l in switch_leads if isinstance(l, dict) and l.get("provenance_status") == "observed"]

    comp_rows = []
    # Row 0: Us
    comp_rows.append(
        f"""
        <tr class="us-row">
          <td>
            <div class="vendor-name">{startup} <span class="us-pill">US</span></div>
            <div class="vendor-dom mono">{domain}</div>
          </td>
          <td>
            <div class="price-text">{us_price}</div>
            <span class="{us_badge_cls} mono">{us_badge_lbl}</span>
            <div class="src-line mono"><a href="{_esc(us_src)}" target="_blank" rel="noopener">{_esc(us_src)}</a></div>
          </td>
          <td>{summary}</td>
          <td class="muted-cell">Our baseline offering &amp; positioning</td>
          <td class="wedge-cell">{wedge}</td>
        </tr>
        """
    )

    for c in comps[:4]:
        if not isinstance(c, dict):
            continue
        c_status = str(c.get("verification_status") or "unverified")
        b_cls, b_lbl, _, _ = _status_meta(c_status)
        price_txt = _esc(_ensure_inferred_label(c.get("pricing_model_and_cost"), c_status))
        src = str(c.get("pricing_source") or "").strip()
        src_html = (
            f'<div class="src-line mono"><a href="{_esc(src)}" target="_blank" rel="noopener">{_esc(src)}</a></div>'
            if src.startswith("http")
            else ""
        )
        comp_rows.append(
            f"""
            <tr>
              <td>
                <div class="vendor-name">{_esc(c.get("competitor_name"))}</div>
                <div class="vendor-dom mono">{_esc(c.get("competitor_domain"))}</div>
              </td>
              <td>
                <div class="price-text">{price_txt}</div>
                <span class="{b_cls} mono">{b_lbl}</span>
                {src_html}
              </td>
              <td>{_esc(c.get("core_product_strength"))}</td>
              <td class="gap-cell">{_esc(c.get("exploitable_product_gap"))}</td>
              <td class="wedge-cell">{_esc(c.get("sales_displacement_wedge"))}</td>
            </tr>
            """
        )

    signal_cards = []
    for lead in observed_leads[:4]:
        recency_lbl = str(lead.get("recency_label") or "").strip()
        is_stale = bool(lead.get("is_stale"))
        age_pill = ""
        if recency_lbl:
            age_cls = "badge-inf" if is_stale else "badge-quote"
            age_pill = f' <span class="{age_cls}">{_esc(recency_lbl)}</span>'
        signal_cards.append(
            f"""
            <div class="signal-item">
              <div class="signal-meta mono">
                <span class="badge-obs">✓ OBSERVED</span>
                <span>{_esc(lead.get("source_platform"))}</span> ·
                <span>vs. {_esc(lead.get("competitor_targeted"))}</span> ·
                <span>{_esc(lead.get("published_date"))}</span>{age_pill}
              </div>
              <div class="signal-title">{_esc(lead.get("thread_title"))}</div>
              <div class="signal-quote">"{_esc(lead.get("pain_snippet"))}"</div>
              <div class="signal-url mono"><a href="{_esc(lead.get("source_url"))}" target="_blank" rel="noopener">{_esc(lead.get("source_url"))}</a></div>
            </div>
            """
        )
    signals_section = ""
    if signal_cards:
        signals_section = f"""
        <section class="card-section">
          <div class="section-heading mono">LIVE OBSERVED SWITCH-INTENT SIGNALS ({len(observed_leads)} TOTAL DETECTED • TOP {len(signal_cards)} SHOWN)</div>
          <div class="signals-grid">{"".join(signal_cards)}</div>
        </section>
        """

    export_table_html = build_exportable_comparison_table_html(scan_data)
    export_table_json = json.dumps(export_table_html)

    # Also build clean Markdown table for bonus copy
    md_lines = [
        f"### {scan_data.get('startup_name') or scan_data.get('domain')} — Us vs. Them Sales Battlecard ({scan_data.get('check_date', '')} UTC)",
        "",
        "| Vendor | Pricing & Provenance | Core Strength | Exploitable Gap | Sales Displacement Wedge |",
        "| --- | --- | --- | --- | --- |",
        f"| **{scan_data.get('startup_name') or scan_data.get('domain')} (Us)** | {_ensure_inferred_label(p_strat.get('current_or_inferred_model'), us_status)} ({us_short_lbl}) | {scan_data.get('core_product_summary', '')} | Baseline | {p_strat.get('recommended_pricing_wedge', '')} |",
    ]
    for c in comps[:4]:
        if not isinstance(c, dict):
            continue
        c_status = str(c.get("verification_status") or "unverified")
        _, _, c_short_lbl, _ = _status_meta(c_status)
        ptxt = _ensure_inferred_label(c.get("pricing_model_and_cost"), c_status).replace("|", "/")
        md_lines.append(
            f"| **{c.get('competitor_name', '')}** (`{c.get('competitor_domain', '')}`) | "
            f"{ptxt} ({c_short_lbl}) | "
            f"{str(c.get('core_product_strength', '')).replace('|', '/')} | "
            f"{str(c.get('exploitable_product_gap', '')).replace('|', '/')} | "
            f"{str(c.get('sales_displacement_wedge', '')).replace('|', '/')} |"
        )
    export_md_json = json.dumps("\n".join(md_lines))

    comp_copy = build_comparison_copy_block(scan_data)
    export_copy_text = format_comparison_copy_text(
        comp_copy, str(scan_data.get("startup_name") or scan_data.get("domain") or "")
    )
    export_copy_json = json.dumps(export_copy_text)

    adv_items_html = []
    for idx, adv in enumerate(comp_copy.get("advantages") or [], 1):
        if not isinstance(adv, dict):
            continue
        gc = str(adv.get("grounded_competitor") or "").strip()
        gc_pill = f'<span class="badge-obs mono" style="margin-left:6px;">vs. {_esc(gc)}</span>' if gc else ""
        adv_items_html.append(
            f'<div class="copy-point">'
            f'<div class="copy-point-title">{idx}. {_esc(adv.get("title"))}{gc_pill}</div>'
            f'<div class="copy-point-body">{_esc(adv.get("detail"))}</div>'
            f'</div>'
        )

    obj_items_html = []
    for idx, obj in enumerate(comp_copy.get("objection_handlers") or [], 1):
        if not isinstance(obj, dict):
            continue
        obj_items_html.append(
            f'<div class="obj-item">'
            f'<div class="obj-q"><strong>Objection #{idx}:</strong> {_esc(obj.get("objection"))}</div>'
            f'<div class="obj-a"><strong>Response:</strong> {_esc(obj.get("response"))}</div>'
            f'</div>'
        )

    comparison_copy_section = f"""
    <section class="card-section copy-panel" id="comparisonCopySection">
      <div class="copy-panel-head">
        <div>
          <div class="section-heading mono" style="color:#065F46;margin-bottom:2px;">"WHY WE BEAT THEM" — COMPARISON LANDING &amp; PITCH COPY</div>
          <div style="font-size:10.5px;color:#4B5563;">{_esc(comp_copy.get("provenance_note"))}</div>
        </div>
        <span class="copy-wrap no-print">
          <button type="button" class="inline-copy-btn" onclick="copyComparisonBlock(this)">📋 Copy Comparison Block</button>
          <span class="copy-tip" role="status"></span>
        </span>
      </div>
      <div class="copy-hero-box">
        <div class="copy-hero-title">{_esc(comp_copy.get("hero_headline"))}</div>
        <div class="copy-hero-sub">{_esc(comp_copy.get("hero_subheadline"))}</div>
      </div>
      <div class="copy-two-col">
        <div>
          <div class="section-heading mono">3-POINT ADVANTAGE SUMMARY (OBSERVED GAPS)</div>
          {"".join(adv_items_html)}
        </div>
        <div>
          <div class="section-heading mono">TOP 3 BUYER OBJECTION HANDLERS</div>
          {"".join(obj_items_html)}
        </div>
      </div>
    </section>
    """

    is_multi_section = bool(comparison_copy_section and (signal_cards or len(comps) >= 3))
    analytics_tag = "" if client_mode else get_analytics_tag()
    page_title = (
        (
            f"{startup} — Executive Competitive Battlecard & Positioning Dossier"
            if is_multi_section
            else f"{startup} — Executive Competitive Battlecard"
        )
        if client_mode
        else (
            f"{startup} — Executive Sales Battlecard (1–2 Page Dossier) | Star Intel"
            if is_multi_section
            else f"{startup} — 1-Page Sales Battlecard | Star Intel"
        )
    )
    toolbar_left_html = (
        f'<span class="mono" style="font-weight:700;color:#A7F3D0;">EXECUTIVE CLIENT DOSSIER • {startup}</span>'
        if client_mode
        else (
            f'<a href="/" class="tb-btn">← Back to Studio</a>'
            f'<span class="mono" style="opacity:0.8;">SCAN #{_esc(scan_id)} • {_esc(plan_name)}</span>'
        )
    )
    brand_row_html = (
        f'EXECUTIVE COMPETITIVE DOSSIER // {domain.upper() if domain else startup.upper()}'
        if client_mode
        else (
            '<span class="brand-mark">SI</span> STAR INTEL // EXECUTIVE SALES BATTLECARD (1–2 PAGE DOSSIER)'
            if is_multi_section
            else '<span class="brand-mark">SI</span> STAR INTEL // 1-PAGE FIELD SALES BATTLECARD'
        )
    )
    sheet_h1_title = (
        f"{startup} — Executive Competitive Battlecard &amp; Positioning Dossier"
        if is_multi_section
        else f"{startup} — Us vs. Them Competitive Battlecard"
    )
    print_btn_label = (
        "🖨️ Save PDF / Print (1–2 Pages)"
        if is_multi_section
        else "🖨️ Save 1-Page PDF / Print"
    )
    meta_box_html = (
        f"""
        <div><strong>Target Domain:</strong> {domain}</div>
        <div><strong>Verified Date:</strong> {check_date} UTC</div>
        <div><strong>Coverage:</strong> {min(len(comps), 4)} Rivals Audited</div>
        <div><strong>Provenance:</strong> ✓ Observed · ✓ Quote-Only · ⚠ Unverified</div>
        """
        if client_mode
        else f"""
        <div><strong>Target Domain:</strong> {domain}</div>
        <div><strong>Checked:</strong> {check_date} UTC</div>
        <div><strong>Scan ID:</strong> {_esc(scan_id)}</div>
        <div><strong>Provenance:</strong> ✓ Observed · ✓ Quote-Only · ⚠ Unverified</div>
        """
    )
    footer_left_html = (
        f"Prepared exclusively for {startup} ({domain}) • Executive Competitive Battlecard"
        if client_mode
        else "Generated by Star Intel AutoGTM Studio • Strict Provenance Separation Enforced"
    )
    body_cls = ' class="client-mode"' if client_mode else ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{page_title}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
{analytics_tag}
<style>
  :root {{
    --obsidian: #111827;
    --emerald: #059669;
    --emerald-bg: #ECFDF5;
    --emerald-border: #A7F3D0;
    --amber: #B45309;
    --amber-bg: #FFFBEB;
    --amber-border: #FDE68A;
    --rose: #BE123C;
    --rose-bg: #FFF1F2;
    --border: #E5E7EB;
    --muted: #6B7280;
    --surface: #FFFFFF;
    --bg: #F3F4F6;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 0;
    background: var(--bg);
    color: var(--obsidian);
    font-family: 'Plus Jakarta Sans', system-ui, -apple-system, sans-serif;
    line-height: 1.42;
    -webkit-font-smoothing: antialiased;
  }}
  .mono {{ font-family: 'JetBrains Mono', monospace; }}

  .toolbar {{
    position: sticky;
    top: 0;
    z-index: 30;
    background: rgba(17, 24, 39, 0.96);
    color: #FFFFFF;
    padding: 12px 24px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 12px;
    border-bottom: 2px solid var(--emerald);
  }}
  .toolbar-left {{
    display: flex;
    align-items: center;
    gap: 12px;
    font-size: 13px;
  }}
  .toolbar-actions {{
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }}
  .tb-btn {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    min-inline-size: 36px;
    min-block-size: 36px;
    padding: 8px 14px;
    border-radius: 8px;
    font-size: 12.5px;
    font-weight: 700;
    cursor: pointer;
    border: 1px solid rgba(255,255,255,0.2);
    background: rgba(255,255,255,0.08);
    color: #FFFFFF;
    text-decoration: none;
    transition: background 0.15s;
  }}
  .tb-btn:hover {{ background: rgba(255,255,255,0.18); }}
  .tb-btn-primary {{
    background: var(--emerald);
    border-color: var(--emerald);
    color: #FFFFFF;
  }}
  .tb-btn-primary:hover {{ background: #047857; }}

  .copy-wrap {{
    position: relative;
    display: inline-flex;
    align-items: center;
  }}
  .copy-tip {{
    position: absolute;
    inset-block-start: calc(100% + 6px);
    inset-inline-start: 50%;
    transform: translateX(-50%);
    background: #065F46;
    color: #FFFFFF;
    font-size: 11px;
    font-weight: 700;
    padding: 4px 9px;
    border-radius: 6px;
    white-space: nowrap;
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.15s;
  }}
  .copy-wrap button[data-copied] + .copy-tip,
  .copy-wrap button[data-failed] + .copy-tip {{
    opacity: 1;
  }}
  .copy-wrap button[data-failed] + .copy-tip {{
    background: var(--rose);
  }}

  .sheet {{
    max-width: 1120px;
    margin: 22px auto 40px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 26px 28px;
    box-shadow: 0 12px 30px rgba(17, 24, 39, 0.08);
  }}
  .sheet-header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 16px;
    border-bottom: 2px solid var(--obsidian);
    padding-bottom: 14px;
    margin-bottom: 16px;
    flex-wrap: wrap;
  }}
  .brand-row {{
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.8px;
    color: var(--emerald);
    text-transform: uppercase;
  }}
  .brand-mark {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 22px;
    height: 22px;
    border-radius: 5px;
    background: var(--obsidian);
    color: #FFFFFF;
    font-weight: 800;
    font-size: 11px;
  }}
  .sheet-header h1 {{
    margin: 5px 0 3px;
    font-size: 24px;
    letter-spacing: -0.025em;
    line-height: 1.15;
  }}
  .sheet-sub {{
    font-size: 13px;
    color: #374151;
    max-width: 720px;
  }}
  .meta-box {{
    text-align: right;
    font-size: 11px;
    color: var(--muted);
    line-height: 1.5;
  }}

  .anchor-grid {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
    margin-bottom: 16px;
  }}
  .anchor-card {{
    background: #F9FAFB;
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
  }}
  .anchor-card.highlight {{
    background: var(--emerald-bg);
    border-color: var(--emerald-border);
  }}
  .section-heading {{
    font-size: 10.5px;
    font-weight: 700;
    letter-spacing: 0.8px;
    text-transform: uppercase;
    color: var(--muted);
    margin-bottom: 6px;
  }}

  .table-wrap {{
    border: 1px solid #D1D5DB;
    border-radius: 10px;
    overflow: hidden;
    margin-bottom: 16px;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 12px;
  }}
  th {{
    background: var(--obsidian);
    color: #FFFFFF;
    text-align: left;
    padding: 9px 11px;
    font-size: 10.5px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    font-weight: 700;
  }}
  td {{
    padding: 9px 11px;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
  }}
  tr:last-child td {{ border-bottom: none; }}
  tr.us-row {{ background: #F0FDF4; }}
  .vendor-name {{ font-weight: 800; font-size: 12.5px; color: var(--obsidian); }}
  .vendor-dom {{ font-size: 10.5px; color: var(--muted); }}
  .us-pill {{
    display: inline-block;
    background: var(--emerald);
    color: #FFFFFF;
    font-size: 9.5px;
    font-weight: 800;
    padding: 1px 6px;
    border-radius: 99px;
    vertical-align: middle;
    margin-left: 4px;
  }}
  .price-text {{ font-weight: 600; color: var(--obsidian); margin-bottom: 4px; }}
  .badge-obs {{
    display: inline-block;
    font-size: 9.5px;
    font-weight: 700;
    color: var(--emerald);
    background: var(--emerald-bg);
    border: 1px solid var(--emerald-border);
    padding: 1px 6px;
    border-radius: 4px;
  }}
  .badge-inf {{
    display: inline-block;
    font-size: 9.5px;
    font-weight: 700;
    color: var(--amber);
    background: var(--amber-bg);
    border: 1px solid var(--amber-border);
    padding: 1px 6px;
    border-radius: 4px;
  }}
  .badge-quote {{
    display: inline-block;
    font-size: 9.5px;
    font-weight: 700;
    color: #0369A1;
    background: #F0F9FF;
    border: 1px solid #BAE6FD;
    padding: 1px 6px;
    border-radius: 4px;
  }}
  .src-line {{
    font-size: 9.5px;
    color: var(--muted);
    margin-top: 3px;
    word-break: break-all;
  }}
  .src-line a {{ color: #4B5563; text-decoration: underline; }}
  .gap-cell {{ color: var(--rose); font-weight: 500; }}
  .wedge-cell {{ color: #047857; font-weight: 600; }}
  .muted-cell {{ color: var(--muted); font-style: italic; }}

  .card-section {{ margin-bottom: 14px; }}
  .signals-grid {{
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 10px;
  }}
  .signal-item {{
    background: #F9FAFB;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 9px 11px;
    font-size: 11.5px;
    break-inside: avoid;
  }}
  .signal-meta {{
    font-size: 10px;
    color: var(--muted);
    margin-bottom: 4px;
    display: flex;
    gap: 5px;
    align-items: center;
    flex-wrap: wrap;
  }}
  .signal-title {{ font-weight: 700; color: var(--obsidian); margin-bottom: 3px; }}
  .signal-quote {{ color: #374151; font-size: 11px; margin-bottom: 3px; }}
  .signal-url {{ font-size: 9.5px; word-break: break-all; }}
  .signal-url a {{ color: var(--emerald); text-decoration: none; }}

  .cso-box {{
    background: var(--rose-bg);
    border: 1px solid #FECDD3;
    border-left: 4px solid var(--rose);
    border-radius: 8px;
    padding: 10px 14px;
    font-size: 12px;
    color: #881337;
    break-inside: avoid;
  }}
  .copy-panel {{
    background: #F9FAFB;
    border: 1.5px solid var(--emerald-border);
    border-radius: 10px;
    padding: 13px 15px;
    break-inside: avoid;
  }}
  .copy-panel-head {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 10px;
    flex-wrap: wrap;
    margin-bottom: 10px;
  }}
  .inline-copy-btn {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    min-inline-size: 32px;
    min-block-size: 32px;
    padding: 6px 11px;
    border-radius: 7px;
    border: 1px solid var(--emerald);
    background: var(--emerald);
    color: #FFFFFF;
    font-size: 11.5px;
    font-weight: 700;
    cursor: pointer;
  }}
  .inline-copy-btn:hover {{ background: #047857; }}
  .copy-hero-box {{
    background: #FFFFFF;
    border: 1px solid var(--border);
    border-left: 4px solid var(--obsidian);
    border-radius: 8px;
    padding: 10px 12px;
    margin-bottom: 10px;
  }}
  .copy-hero-title {{
    font-size: 14.5px;
    font-weight: 800;
    color: var(--obsidian);
    margin-bottom: 3px;
  }}
  .copy-hero-sub {{
    font-size: 12px;
    color: #374151;
  }}
  .copy-two-col {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
  }}
  .copy-point, .obj-item {{
    background: #FFFFFF;
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 8px 10px;
    margin-bottom: 7px;
    font-size: 11.5px;
  }}
  .copy-point-title {{
    font-weight: 700;
    color: var(--obsidian);
    margin-bottom: 2px;
  }}
  .copy-point-body {{ color: #374151; }}
  .obj-q {{ font-weight: 600; color: var(--obsidian); margin-bottom: 3px; }}
  .obj-a {{ color: #065F46; }}
  @media (max-width: 780px) {{
    .copy-two-col {{ grid-template-columns: 1fr; }}
  }}
  .sheet-footer {{
    margin-top: 12px;
    padding-top: 8px;
    border-top: 1px dashed var(--border);
    display: flex;
    justify-content: space-between;
    font-size: 10px;
    color: var(--muted);
    flex-wrap: wrap;
    gap: 8px;
  }}

  @media (max-width: 780px) {{
    .anchor-grid, .signals-grid {{ grid-template-columns: 1fr; }}
    .meta-box {{ text-align: left; }}
  }}

  @media print {{
    @page {{
      size: letter landscape;
      margin: 0.24in 0.28in;
    }}
    body {{
      background: #FFFFFF !important;
      font-size: 8.2pt;
      line-height: 1.26;
      -webkit-print-color-adjust: exact;
      print-color-adjust: exact;
    }}
    .no-print {{ display: none !important; }}
    .sheet {{
      max-width: none;
      margin: 0;
      padding: 0;
      border: none;
      border-radius: 0;
      box-shadow: none;
    }}
    .sheet-header {{
      padding-bottom: 5px;
      margin-bottom: 7px;
      gap: 10px;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .brand-row {{ font-size: 7.5pt; letter-spacing: 0.5px; }}
    .brand-mark {{ width: 16px; height: 16px; font-size: 7.5pt; }}
    .sheet-header h1 {{ font-size: 13.5pt; margin: 2px 0; }}
    .sheet-sub {{ font-size: 7.8pt; line-height: 1.25; }}
    .meta-box {{ font-size: 7.3pt; line-height: 1.3; }}
    .section-heading {{
      font-size: 7.2pt;
      margin-bottom: 3px;
      break-after: avoid;
      page-break-after: avoid;
    }}
    .anchor-grid {{
      gap: 6px;
      margin-bottom: 7px;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .anchor-card {{
      padding: 5px 8px;
      border-radius: 6px;
      font-size: 7.6pt;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .anchor-card div {{ font-size: 7.6pt !important; }}
    .table-wrap {{
      overflow: visible !important;
      border-radius: 5px;
      margin-bottom: 8px;
    }}
    table {{ font-size: 7.4pt; line-height: 1.24; }}
    thead {{ display: table-header-group; }}
    th {{ padding: 4px 6px; font-size: 7pt; }}
    td {{ padding: 4px 6px; }}
    tr {{ break-inside: avoid; page-break-inside: avoid; }}
    .vendor-name {{ font-size: 7.8pt; }}
    .vendor-dom, .src-line {{ font-size: 6.7pt; margin-top: 1px; }}
    .price-text {{ margin-bottom: 2px; }}
    .badge-obs, .badge-inf, .badge-quote {{ font-size: 6.6pt; padding: 0.5px 4px; }}
    .copy-panel {{
      padding: 6px 9px;
      border-radius: 6px;
      margin-bottom: 7px;
      break-inside: auto;
      page-break-inside: auto;
    }}
    .copy-panel-head {{
      margin-bottom: 4px;
      break-after: avoid;
      page-break-after: avoid;
    }}
    .copy-hero-box {{
      padding: 5px 8px;
      margin-bottom: 5px;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .copy-hero-title {{ font-size: 9pt; margin-bottom: 1px; }}
    .copy-hero-sub {{ font-size: 7.5pt; }}
    .copy-two-col {{ gap: 7px; }}
    .copy-point, .obj-item {{
      padding: 4px 6px;
      margin-bottom: 4px;
      font-size: 7.3pt;
      line-height: 1.24;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .signals-grid {{ gap: 6px; }}
    .signal-item {{
      padding: 4px 7px;
      font-size: 7.3pt;
      line-height: 1.24;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .signal-meta {{ font-size: 6.7pt; margin-bottom: 2px; }}
    .signal-quote {{ font-size: 7pt; margin-bottom: 1px; }}
    .signal-url {{ font-size: 6.5pt; }}
    .cso-box {{
      padding: 5px 8px;
      font-size: 7.5pt;
      line-height: 1.24;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .card-section {{ margin-bottom: 6px; }}
    .sheet-footer {{
      margin-top: 5px;
      padding-top: 4px;
      font-size: 6.8pt;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    a {{ color: inherit !important; text-decoration: none !important; }}
  }}
</style>
</head>
<body{body_cls}>
  <div class="toolbar no-print">
    <div class="toolbar-left">
      {toolbar_left_html}
    </div>
    <div class="toolbar-actions">
      <span class="copy-wrap">
        <button type="button" id="copyHtmlBtn" class="tb-btn" onclick="copyBattlecardHtml(this)">
          📋 Copy HTML "Us vs. Them" Table
        </button>
        <span class="copy-tip" role="status"></span>
      </span>
      <span class="copy-wrap">
        <button type="button" id="copyMdBtn" class="tb-btn" onclick="copyBattlecardMd(this)">
          📝 Copy Markdown Table
        </button>
        <span class="copy-tip" role="status"></span>
      </span>
      <span class="copy-wrap">
        <button type="button" id="copyWhyBtn" class="tb-btn" onclick="copyComparisonBlock(this)">
          ⚡ Copy "Why We Beat Them" Copy
        </button>
        <span class="copy-tip" role="status"></span>
      </span>
      <button type="button" class="tb-btn tb-btn-primary" onclick="window.print()">
        {print_btn_label}
      </button>
    </div>
  </div>

  <main class="sheet">
    <header class="sheet-header">
      <div>
        <div class="brand-row mono">
          {brand_row_html}
        </div>
        <h1>{sheet_h1_title}</h1>
        <div class="sheet-sub">{summary}</div>
      </div>
      <div class="meta-box mono">
        {meta_box_html}
      </div>
    </header>

    <section class="anchor-grid">
      <div class="anchor-card">
        <div class="section-heading mono">MARKET PRICING BENCHMARK</div>
        <div style="font-size:12.5px;font-weight:500;">{benchmark or "[Unverified / Inferred] Benchmark synthesized from rival pricing tiers below."}</div>
      </div>
      <div class="anchor-card highlight">
        <div class="section-heading mono" style="color:#065F46;">PRIMARY PRICING &amp; POSITIONING WEDGE</div>
        <div style="font-size:12.5px;font-weight:700;color:#065F46;">{wedge}</div>
      </div>
    </section>

    <section class="table-wrap" id="usVsThemWrap">
      <table id="usVsThemTable">
        <thead>
          <tr>
            <th style="width:15%;">Vendor</th>
            <th style="width:21%;">Pricing &amp; Provenance</th>
            <th style="width:20%;">Core Strength</th>
            <th style="width:22%;">Exploitable Gap</th>
            <th style="width:22%;">How We Win (Sales Wedge)</th>
          </tr>
        </thead>
        <tbody>
          {"".join(comp_rows)}
        </tbody>
      </table>
    </section>

    {comparison_copy_section}

    {signals_section}

    <section class="cso-box">
      <strong class="mono" style="font-size:10.5px;letter-spacing:0.6px;text-transform:uppercase;">RED-TEAM CSO WATCHOUT:</strong>
      {verdict}
    </section>

    <footer class="sheet-footer mono">
      <span>{footer_left_html}</span>
      <span>Observed facts link to live public URLs; gated estimates explicitly marked [Unverified / Inferred].</span>
    </footer>
  </main>

<script>
const EXPORT_TABLE_HTML = {export_table_json};
const EXPORT_TABLE_MD = {export_md_json};
const EXPORT_COMPARISON_COPY = {export_copy_json};
const copyTimers = new WeakMap();
let lastAnnouncement = "";

function legacyCopy(text) {{
  const prevFocus = document.activeElement;
  const ta = Object.assign(document.createElement("textarea"), {{ value: text }});
  ta.setAttribute("readonly", "");
  ta.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
  document.body.append(ta);
  ta.select();
  try {{
    return document.execCommand("copy");
  }} finally {{
    ta.remove();
    if (prevFocus && prevFocus.focus) prevFocus.focus({{ preventScroll: true }});
  }}
}}

function reportCopy(button, ok, okMsg) {{
  const tip = button.nextElementSibling;
  clearTimeout(copyTimers.get(button));
  button.removeAttribute("data-copied");
  button.removeAttribute("data-failed");
  let msg = ok ? (okMsg || "Copied!") : "Copy failed";
  if (msg === lastAnnouncement) msg += "\\u00A0";
  lastAnnouncement = msg;
  if (tip) tip.textContent = "";
  void button.offsetWidth;
  button.setAttribute(ok ? "data-copied" : "data-failed", "");
  requestAnimationFrame(() => {{ if (tip) tip.textContent = msg; }});
  copyTimers.set(button, setTimeout(() => {{
    button.removeAttribute("data-copied");
    button.removeAttribute("data-failed");
    if (tip) tip.textContent = "";
  }}, 2200));
}}

async function writeClipboard(text, btn, okMsg) {{
  try {{
    await navigator.clipboard.writeText(text);
    reportCopy(btn, true, okMsg);
  }} catch {{
    reportCopy(btn, legacyCopy(text), okMsg);
  }}
}}

function copyBattlecardHtml(btn) {{
  writeClipboard(EXPORT_TABLE_HTML, btn, "HTML Table Copied!");
}}

function copyBattlecardMd(btn) {{
  writeClipboard(EXPORT_TABLE_MD, btn, "Markdown Copied!");
}}

function copyComparisonBlock(btn) {{
  writeClipboard(EXPORT_COMPARISON_COPY, btn, "Comparison Copy Copied!");
}}
</script>
</body>
</html>"""


def _is_valid_http_url(url: str) -> bool:
    u = str(url or "").strip()
    return u.startswith("https://") or u.startswith("http://")


def _fallback_request_href(contact_email: str, plan_label: str, domain: str) -> str:
    import urllib.parse
    email = (contact_email or "jmakhanuh@gmail.com").strip()
    su = urllib.parse.quote(f"Star Intel {plan_label} — License Key Request ({domain or 'Battlecard'})")
    body = urllib.parse.quote(
        f"Hi,\n\nI would like to unlock Star Intel ({plan_label}) for {domain or 'my startup'}.\n"
        f"Please send a checkout link or license key.\n\nThanks!"
    )
    return f"mailto:{email}?subject={su}&body={body}"


def _receipt_mailto_href(contact_email: str, domain: str) -> str:
    import urllib.parse
    email = (contact_email or "jmakhanuh@gmail.com").strip()
    su = urllib.parse.quote(f"Star Intel PayPal Receipt — License Key ({domain or 'Battlecard'})")
    body = urllib.parse.quote(
        f"Hi,\n\nI just completed PayPal checkout for Star Intel ({domain or 'my startup'}). "
        "Here is my PayPal receipt / transaction ID so you can send my license key:\n\n"
        "Transaction ID / PayPal Email: \nPlan: \n\nThanks!"
    )
    return f"mailto:{email}?subject={su}&body={body}"


def render_battlecard_locked_html(
    scan_summary: dict,
    scan_id: str,
    onetime_url: str = "",
    monthly_url: str = "",
    whop_url: str = "",
    contact_email: str = "jmakhanuh@gmail.com",
) -> str:
    import urllib.parse
    startup = _esc(scan_summary.get("startup_name") or scan_summary.get("domain") or "Your Startup")
    raw_domain = str(scan_summary.get("domain") or "")
    domain = _esc(raw_domain)
    email = (contact_email or "jmakhanuh@gmail.com").strip()
    dom_suffix = f" — {raw_domain}" if raw_domain else ""

    dfy_href = onetime_url or (
        f"mailto:{email}"
        f"?subject={urllib.parse.quote(f'Star Intel Verified Competitor Teardown + 15 Live Switching Leads ($49 one-time){dom_suffix}')}"
        f"&body={urllib.parse.quote(f'Hi,\n\nI would like to purchase the Verified Competitor Teardown + 15 Live Switching Leads for $49 USD, one-time (no subscription).\n\nStartup Domain: {raw_domain}\nTop 2-4 Competitors (optional): \nTarget ICP / Buyer Role: \n\nPlease send kickoff details. Thanks!')}"
    )
    retainer_href = (
        f"mailto:{email}"
        f"?subject={urllib.parse.quote(f'Star Intel Monthly Switch Radar Retainer ($750/mo){dom_suffix}')}"
        f"&body={urllib.parse.quote(f'Hi,\n\nI would like to book the $750/month Switch Radar Retainer for {raw_domain or startup}.\n\nStartup Domain: {raw_domain}\nTop Competitors to Monitor: \nTarget ICP / Buyer Role: \n\nPlease send kickoff details & next steps. Thanks!')}"
    )

    dfy_cta = (
        f'<a class="plan-btn" href="{_esc(dfy_href)}" onclick="trackCheckoutClick(\'Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time)\', {{payment_provider: \'PayPal\'}})">Pay $49 USD one-time with PayPal →</a>'
        if onetime_url
        else f'<a class="plan-btn" href="{_esc(dfy_href)}" onclick="trackCheckoutClick(\'Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time)\')">Request $49 one-time checkout details →</a>'
    )
    whop_cta = (
        f'<a class="plan-btn" style="margin-top:8px;background:#111827;" href="{_esc(whop_url)}" onclick="trackCheckoutClick(\'Verified Competitor Teardown + 15 Live Switching Leads ($49 USD one-time)\', {{payment_provider: \'Whop\'}})">Pay with Whop →</a>'
        if whop_url
        else ""
    )
    retainer_cta = f'<a class="plan-btn" href="{_esc(retainer_href)}" onclick="trackCheckoutClick(\'Monthly Switch Radar Retainer $750/mo\')">✉️ Book Retainer ($750/mo) →</a>'

    analytics_tag = get_analytics_tag()

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Unlock Sales Battlecard — {startup} | Star Intel</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;600&display=swap" rel="stylesheet">
{analytics_tag}
<style>
  body {{
    margin: 0;
    min-height: 100vh;
    display: grid;
    place-items: center;
    padding: 24px;
    background: #F8F9FA;
    background-image: radial-gradient(#E5E7EB 1px, transparent 1px);
    background-size: 24px 24px;
    font-family: 'Plus Jakarta Sans', system-ui, sans-serif;
    color: #111827;
  }}
  .mono {{ font-family: 'JetBrains Mono', monospace; }}
  .gate-card {{
    max-width: 560px;
    width: 100%;
    background: #FFFFFF;
    border: 1.5px solid #111827;
    border-radius: 18px;
    padding: 28px;
    box-shadow: 0 20px 45px rgba(17, 24, 39, 0.1);
  }}
  .tag {{
    display: inline-block;
    background: #ECFDF5;
    color: #059669;
    border: 1px solid #A7F3D0;
    padding: 3px 10px;
    border-radius: 99px;
    font-size: 11px;
    font-weight: 700;
    margin-bottom: 10px;
  }}
  h1 {{ margin: 0 0 8px; font-size: 22px; }}
  p {{ margin: 0 0 18px; font-size: 13.5px; color: #4B5563; line-height: 1.55; }}
  .plan-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 18px; }}
  @media (max-width: 520px) {{ .plan-grid {{ grid-template-columns: 1fr; }} }}
  .plan-box {{
    border: 1.5px solid #D1D5DB;
    border-radius: 12px;
    padding: 14px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    gap: 10px;
  }}
  .plan-box.featured {{ border-color: #059669; background: #F0FDF4; }}
  .plan-btn {{
    display: block;
    text-align: center;
    padding: 10px 12px;
    border-radius: 8px;
    font-weight: 700;
    font-size: 12.5px;
    text-decoration: none;
    color: #FFFFFF;
    background: #111827;
  }}
  .plan-box.featured .plan-btn {{ background: #059669; }}
  .key-row {{ display: flex; gap: 8px; margin-top: 8px; }}
  .key-input {{
    flex: 1;
    padding: 10px 12px;
    border: 1.5px solid #D1D5DB;
    border-radius: 8px;
    font-family: 'JetBrains Mono', monospace;
    font-size: 13px;
  }}
  .key-btn {{
    background: #059669;
    color: #FFFFFF;
    border: none;
    padding: 10px 16px;
    border-radius: 8px;
    font-weight: 700;
    cursor: pointer;
  }}
  .err {{
    display: none;
    margin-top: 10px;
    padding: 8px 10px;
    border-radius: 8px;
    background: #FFF1F2;
    border: 1px solid #FECDD3;
    color: #BE123C;
    font-size: 12.5px;
    font-weight: 600;
  }}
</style>
</head>
<body>
  <div class="gate-card">
    <span class="tag mono">LOCKED SALES BATTLECARD • #{_esc(scan_id)}</span>
    <h1>Get {startup}'s 1-Page Executive Battlecard</h1>
    <p>
      The 4-competitor <strong>Us vs. Them</strong> verified teardown, comparison rewrite, client-ready PDF battlecard, and 15 live Switching Leads with source links for <code>{domain}</code> are included in the $49 USD one-time purchase (no subscription) or unlocked with a client access key.
    </p>

    <div class="plan-grid">
      <div class="plan-box featured">
        <div>
          <div class="mono" style="font-size:11px;font-weight:700;color:#059669;">ONE-TIME PURCHASE • NO SUBSCRIPTION</div>
          <div style="font-size:18px;font-weight:800;margin:4px 0;">Verified Competitor Teardown + 15 Live Switching Leads · $49 USD</div>
          <div style="font-size:12px;color:#4B5563;">4-rival source-linked teardown, client-ready PDF battlecard, comparison rewrite and 15 verified switching leads with outreach CSV.</div>
        </div>
        {dfy_cta}
        {whop_cta}
      </div>
      <div class="plan-box">
        <div>
          <div class="mono" style="font-size:11px;font-weight:700;color:#6B7280;">ONGOING GTM INTEL</div>
          <div style="font-size:18px;font-weight:800;margin:4px 0;">Monthly Retainer · $750/mo</div>
          <div style="font-size:12px;color:#4B5563;">Continuous rival pricing alerts, 30+ fresh verified switch-intent leads every month &amp; refreshed battlecards.</div>
        </div>
        {retainer_cta}
      </div>
    </div>

    <div style="border-top:1px solid #E5E7EB;padding-top:14px;">
      <label for="gateLicenseInput" class="mono" style="font-size:11px;font-weight:700;color:#6B7280;">HAVE A CLIENT ACCESS KEY? ENTER KEY</label>
      <div class="key-row">
        <input id="gateLicenseInput" class="key-input" type="text" placeholder="Enter client access key..." />
        <button type="button" class="key-btn" onclick="verifyGateKey()">Unlock →</button>
      </div>
      <div id="gateErr" class="err"></div>
    </div>

    <div style="margin-top:16px;text-align:center;">
      <a href="/" style="font-size:12.5px;color:#4B5563;text-decoration:none;font-weight:600;">← Return to Star Intel Studio</a>
    </div>
  </div>

<script>
function trackCheckoutClick(planName) {{
  try {{
    var refHost = "";
    if (document.referrer) {{
      try {{ refHost = new URL(document.referrer).hostname; }} catch (e) {{ refHost = document.referrer; }}
    }}
    var payload = {{
      event_name: "checkout_clicked",
      plan: planName || "checkout",
      scan_id: {json.dumps(scan_id)},
      domain: {json.dumps(raw_domain)},
      referrer_host: refHost
    }};
    var bodyStr = JSON.stringify(payload);
    if (navigator.sendBeacon) {{
      navigator.sendBeacon("/api/event", new Blob([bodyStr], {{ type: "application/json" }}));
    }} else {{
      fetch("/api/event", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: bodyStr,
        keepalive: true
      }});
    }}
  }} catch (e) {{}}
}}

async function verifyGateKey() {{
  const key = document.getElementById("gateLicenseInput").value.trim();
  const errEl = document.getElementById("gateErr");
  if (!key) {{
    errEl.textContent = "Please enter your license key.";
    errEl.style.display = "block";
    return;
  }}
  errEl.style.display = "none";
  try {{
    const resp = await fetch("/api/unlock", {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{
        license_key: key,
        scan_id: {json.dumps(scan_id)},
        domain: {json.dumps(raw_domain)},
        referrer: document.referrer || ""
      }})
    }});
    const res = await resp.json();
    if (!resp.ok || !res.unlocked) {{
      errEl.textContent = res.error || "Invalid or inactive license key.";
      errEl.style.display = "block";
      return;
    }}
    try {{ window.localStorage.setItem("star_intel_license_key", key); }} catch {{}}
    window.location.reload();
  }} catch {{
    errEl.textContent = "Network error verifying license key. Please try again.";
    errEl.style.display = "block";
  }}
}}
</script>
</body>
</html>"""
