"""
email_formatter.py — Convert writer plain-text briefing to styled HTML email.
Parses section markers, renders pick cards, quick-scan table, and sector snapshot.
Falls back to <pre> wrapped plain text if markers aren't found.
"""

import re
from datetime import datetime


# ── Risk level → color mapping ────────────────────────────────────────────────

RISK_COLORS = {
    "Low":        "#22c55e",
    "Elevated":   "#f59e0b",
    "High":       "#ef4444",
    "Critical":   "#7f1d1d",
}

PICK_RISK_COLORS = {
    "Low":         "#22c55e",
    "Medium":      "#3b82f6",
    "High":        "#f97316",
    "Speculative": "#a855f7",
}

# ── Section detection ─────────────────────────────────────────────────────────

SECTION_KEYS = [
    ("macro",      ["🌍", "MACRO OVERVIEW"]),
    ("geo",        ["⚔️", "GEOPOLITICAL RISK"]),
    ("pulse",      ["📡", "MARKET PULSE"]),
    ("sector",     ["📊", "SECTOR SNAPSHOT"]),
    ("trending",   ["📈", "TRENDING STOCKS"]),
    ("watchlist",  ["👀", "WATCHLIST"]),
    ("table",      ["📋", "QUICK-SCAN TABLE", "QUICK SCAN TABLE"]),
    ("picks",      ["🎯", "TODAY'S PICKS", "TODAY S PICKS"]),
    ("risk_notes", ["⚠️", "RISK NOTES"]),
    ("disclaimer", ["DISCLAIMER", "Disclaimer"]),
]


def _find_section_start(text, markers):
    for marker in markers:
        idx = text.find(marker)
        if idx != -1:
            # Walk back to the start of the line
            line_start = text.rfind("\n", 0, idx)
            return line_start + 1 if line_start != -1 else 0
    return -1


def split_sections(text):
    """Return ordered list of (key, section_text) tuples."""
    positions = []
    for key, markers in SECTION_KEYS:
        pos = _find_section_start(text, markers)
        if pos != -1:
            positions.append((pos, key))
    positions.sort(key=lambda x: x[0])

    sections = []
    for i, (pos, key) in enumerate(positions):
        end = positions[i + 1][0] if i + 1 < len(positions) else len(text)
        sections.append((key, text[pos:end].strip()))

    # Capture any text before the first detected section as a header block
    if positions:
        header_text = text[:positions[0][0]].strip()
    else:
        header_text = text.strip()

    detected = [key for key, _ in sections]
    missed   = [key for key, _ in SECTION_KEYS if key not in detected]
    print(f"[email_formatter] sections detected: {detected}", flush=True)
    if missed:
        print(f"[email_formatter] sections NOT found: {missed}", flush=True)
    return header_text, sections


# ── Macro risk extraction ─────────────────────────────────────────────────────

def extract_macro_risk(text):
    for line in text.splitlines():
        if "macro risk" in line.lower():
            for level in ("Critical", "High", "Elevated", "Low"):
                if level.lower() in line.lower():
                    return level
    return None


# ── HTML helpers ──────────────────────────────────────────────────────────────

def _escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _text_to_paragraphs(text):
    """Convert plain text block to HTML paragraphs."""
    paras = re.split(r"\n{2,}", text.strip())
    html = ""
    for p in paras:
        lines = p.strip().splitlines()
        html += "<p style='margin:0 0 10px 0;line-height:1.6;'>" + "<br>".join(_escape(l) for l in lines) + "</p>"
    return html


# ── Section renderers ─────────────────────────────────────────────────────────

def render_plain_section(title, content):
    return f"""
<div style='margin:0 0 24px 0;'>
  <h2 style='font-size:16px;font-weight:700;color:#1e293b;margin:0 0 12px 0;
             padding-bottom:6px;border-bottom:2px solid #e2e8f0;'>{_escape(title)}</h2>
  {_text_to_paragraphs(content)}
</div>"""


def render_table_section(content):
    """Parse pipe-delimited table lines and render as HTML table."""
    lines = [l.strip() for l in content.splitlines() if l.strip()]
    # Find header — first line with multiple | characters
    header_idx = next((i for i, l in enumerate(lines) if l.count("|") >= 3), None)
    if header_idx is None:
        return render_plain_section("📋 Quick-Scan Table", content)

    pre_text = "\n".join(lines[:header_idx]).strip()
    table_lines = [l for l in lines[header_idx:] if "|" in l and not re.match(r"^[\|\-\+\s]+$", l)]

    if not table_lines:
        return render_plain_section("📋 Quick-Scan Table", content)

    rows_html = ""
    for i, line in enumerate(table_lines):
        cells = [c.strip() for c in line.strip("|").split("|")]
        tag = "th" if i == 0 else "td"
        style = (
            "background:#f1f5f9;font-weight:600;color:#475569;font-size:12px;text-transform:uppercase;"
            if i == 0 else
            "color:#1e293b;font-size:13px;"
        )
        cells_html = "".join(f"<{tag} style='padding:8px 12px;text-align:left;{style}'>{_escape(c)}</{tag}>" for c in cells)
        row_bg = "" if i == 0 else ("background:#f8fafc;" if i % 2 == 0 else "")
        rows_html += f"<tr style='{row_bg}'>{cells_html}</tr>"

    return f"""
<div style='margin:0 0 24px 0;'>
  <h2 style='font-size:16px;font-weight:700;color:#1e293b;margin:0 0 12px 0;
             padding-bottom:6px;border-bottom:2px solid #e2e8f0;'>📋 Quick-Scan Table</h2>
  {_text_to_paragraphs(pre_text) if pre_text else ''}
  <div style='overflow-x:auto;'>
    <table style='width:100%;border-collapse:collapse;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;'>
      {rows_html}
    </table>
  </div>
</div>"""


def render_picks_section(content):
    """Split numbered picks and render each as a styled card."""
    # Split by numbered pick entries: lines starting with 1., 2., etc.
    raw_picks = re.split(r"\n(?=[0-9]+\.\s)", content)
    # Remove any header line (the section title itself)
    header_lines = []
    pick_blocks = []
    for block in raw_picks:
        if re.match(r"^\d+\.\s", block.strip()):
            pick_blocks.append(block.strip())
        else:
            header_lines.append(block.strip())

    if not pick_blocks:
        return render_plain_section("🎯 Today's Picks", content)

    cards_html = ""
    for block in pick_blocks:
        lines = block.splitlines()
        title_line = lines[0] if lines else ""

        # Detect risk level for border color
        border_color = "#3b82f6"
        for risk, color in PICK_RISK_COLORS.items():
            if risk.lower() in block.lower():
                border_color = color
                break

        # Detect conviction stars
        stars = "".join(c for c in block if c == "⭐")

        # Format remaining lines as detail rows
        detail_lines = lines[1:]
        details_html = ""
        for line in detail_lines:
            line = line.strip()
            if not line:
                continue
            if ":" in line:
                key, _, val = line.partition(":")
                details_html += (
                    f"<div style='display:flex;gap:8px;margin-bottom:4px;'>"
                    f"<span style='color:#64748b;font-size:12px;min-width:90px;'>{_escape(key.strip())}:</span>"
                    f"<span style='color:#1e293b;font-size:13px;'>{_escape(val.strip())}</span>"
                    f"</div>"
                )
            else:
                details_html += f"<p style='color:#475569;font-size:12px;margin:4px 0;'>{_escape(line)}</p>"

        cards_html += f"""
<div style='border-left:4px solid {border_color};background:#fff;border-radius:4px;
            padding:14px 16px;margin-bottom:16px;box-shadow:0 1px 3px rgba(0,0,0,0.06);'>
  <div style='font-size:14px;font-weight:700;color:#1e293b;margin-bottom:8px;'>{_escape(title_line)}</div>
  {details_html}
</div>"""

    return f"""
<div style='margin:0 0 24px 0;'>
  <h2 style='font-size:16px;font-weight:700;color:#1e293b;margin:0 0 12px 0;
             padding-bottom:6px;border-bottom:2px solid #e2e8f0;'>🎯 Today's Picks</h2>
  {cards_html}
</div>"""


SECTION_RENDERERS = {
    "table":      render_table_section,
    "picks":      render_picks_section,
}

SECTION_TITLES = {
    "macro":      "🌍 Macro Overview",
    "geo":        "⚔️ Geopolitical Risk",
    "pulse":      "📡 Market Pulse",
    "sector":     "📊 Sector Snapshot",
    "trending":   "📈 Trending Stocks",
    "watchlist":  "👀 Watchlist",
    "risk_notes": "⚠️ Risk Notes",
    "disclaimer": "Disclaimer",
}


# ── Main formatter ────────────────────────────────────────────────────────────

def format_html_email(writer_output: str) -> str:
    """Convert writer plain-text output to a styled HTML email. Returns HTML string."""

    header_text, sections = split_sections(writer_output)

    # Extract macro risk for the badge
    macro_risk = None
    full_text = writer_output
    macro_risk = extract_macro_risk(full_text)
    risk_color = RISK_COLORS.get(macro_risk, "#64748b")

    date_str = datetime.now().strftime("%B %d, %Y")
    risk_badge = (
        f"<span style='background:{risk_color};color:#fff;padding:4px 10px;"
        f"border-radius:12px;font-size:12px;font-weight:600;margin-left:12px;'>"
        f"{'⚠️ ' if macro_risk in ('High','Critical') else ''}{macro_risk or 'Unknown'} Risk</span>"
        if macro_risk else ""
    )

    # If no sections found, fall back to plain <pre>
    if not sections:
        return f"""<!DOCTYPE html><html><body style='font-family:monospace;padding:20px;'>
<pre style='font-size:13px;white-space:pre-wrap;'>{_escape(writer_output)}</pre>
</body></html>"""

    # Render each section
    body_html = ""
    for key, content in sections:
        renderer = SECTION_RENDERERS.get(key)
        if renderer:
            body_html += renderer(content)
        else:
            title = SECTION_TITLES.get(key, key.replace("_", " ").title())
            # Strip the section title line from content if it's the first line
            first_line = content.splitlines()[0] if content else ""
            rest = content[len(first_line):].strip() if content.startswith(first_line) else content
            body_html += render_plain_section(title, rest or content)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Hermes Daily Briefing</title>
</head>
<body style="margin:0;padding:0;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">

<table width="100%" cellpadding="0" cellspacing="0" style="background:#f1f5f9;padding:24px 0;">
<tr><td>
<table width="100%" cellpadding="0" cellspacing="0" style="max-width:680px;margin:0 auto;">

  <!-- Header -->
  <tr><td style="background:#0f172a;border-radius:12px 12px 0 0;padding:28px 32px;">
    <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
      <div>
        <div style="color:#94a3b8;font-size:12px;text-transform:uppercase;letter-spacing:1px;margin-bottom:4px;">
          Hermes Trading Desk
        </div>
        <div style="color:#ffffff;font-size:22px;font-weight:700;">
          Daily Briefing {risk_badge}
        </div>
        <div style="color:#64748b;font-size:13px;margin-top:6px;">{date_str}</div>
      </div>
    </div>
  </td></tr>

  <!-- Body -->
  <tr><td style="background:#ffffff;padding:28px 32px;border-radius:0 0 12px 12px;">
    {body_html}
  </td></tr>

  <!-- Footer -->
  <tr><td style="padding:16px 32px;text-align:center;">
    <div style="color:#94a3b8;font-size:11px;">
      Generated by Hermes — AI-powered trading desk · {date_str}
    </div>
  </td></tr>

</table>
</td></tr>
</table>

</body>
</html>"""
