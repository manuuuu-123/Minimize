"""
HTML report for Minimize assessments.

Everything else in this project terminates at CLI text, which is fine for
one app and unreadable for fifty. This renders the same AppAssessment objects
the CLI prints -- no separate assessment path, so the report can never drift
from `python -m engine.rules`.

The output is a single self-contained file: no CDN, no external CSS, no
JavaScript beyond one filter handler. It opens from disk and survives being
emailed to someone.

Deliberately carries over the framing from the rest of the project: the
number next to each app is a RANKING WEIGHT, not a score. It is rendered
without a denominator and labelled as such, because "52" invites a reader to
imagine "/100" and "68/100" is exactly the un-arguable summary this project
exists to avoid.

    python -m engine.rules --html report.html
    python -m engine.rules --html in.html --country in
"""

from __future__ import annotations

import html
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

from engine.concerns import AppAssessment, Severity

SEVERITY_ORDER = [Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM, Severity.LOW]

_CSS = """
:root {
  --bg: #ffffff; --fg: #16181d; --muted: #61666e; --line: #e3e6ea;
  --card: #f7f8fa; --accent: #2f5fd0;
  --crit: #b4232b; --high: #c2650f; --med: #8a6a12; --low: #5a6270;
  --crit-bg: #fdecec; --high-bg: #fdf1e5; --med-bg: #fbf6e4; --low-bg: #f1f3f5;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #14161a; --fg: #e8eaed; --muted: #9aa1ab; --line: #2b2f36;
    --card: #1c1f25; --accent: #7ea3f0;
    --crit: #ff8a8a; --high: #ffb066; --med: #e8ce7a; --low: #a8b0bc;
    --crit-bg: #2e1a1c; --high-bg: #2c2118; --med-bg: #2a2618; --low-bg: #21242a;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 2.5rem 1.25rem 5rem; background: var(--bg); color: var(--fg);
  font: 15px/1.6 ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
}
.wrap { max-width: 62rem; margin: 0 auto; }
h1 { font-size: 1.7rem; margin: 0 0 .3rem; letter-spacing: -.02em; }
h2 { font-size: 1.05rem; margin: 2.5rem 0 .75rem; }
.sub { color: var(--muted); margin: 0 0 2rem; font-size: .92rem; }
.stats { display: flex; flex-wrap: wrap; gap: .6rem; margin-bottom: 2rem; }
.stat {
  background: var(--card); border: 1px solid var(--line); border-radius: 8px;
  padding: .55rem .85rem; font-size: .85rem;
}
.stat b { font-size: 1.15rem; display: block; font-variant-numeric: tabular-nums; }
.scroll { overflow-x: auto; border: 1px solid var(--line); border-radius: 8px; }
table { border-collapse: collapse; width: 100%; font-size: .9rem; min-width: 40rem; }
th, td { padding: .5rem .7rem; text-align: left; border-bottom: 1px solid var(--line); }
th { font-weight: 600; color: var(--muted); font-size: .78rem;
     text-transform: uppercase; letter-spacing: .04em; white-space: nowrap; }
tbody tr:last-child td { border-bottom: 0; }
td.n { text-align: right; font-variant-numeric: tabular-nums; }
td.n.zero { color: var(--muted); opacity: .45; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
.app { border: 1px solid var(--line); border-radius: 10px; padding: 1.1rem 1.25rem;
       margin-bottom: 1rem; background: var(--card); }
.app h3 { margin: 0; font-size: 1.05rem; }
.app .meta { color: var(--muted); font-size: .83rem; margin: .15rem 0 .9rem; }
.cat { font-size: .72rem; text-transform: uppercase; letter-spacing: .06em;
       color: var(--muted); margin: 1rem 0 .45rem; font-weight: 600; }
.concern { border-left: 3px solid var(--line); padding: .1rem 0 .1rem .8rem; margin: .6rem 0; }
.concern .t { font-weight: 600; }
.concern .d { color: var(--muted); font-size: .89rem; }
.ev { font-size: .8rem; color: var(--muted); margin-top: .3rem;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; word-break: break-word; }
.badge { display: inline-block; font-size: .68rem; font-weight: 700; letter-spacing: .05em;
         padding: .1rem .4rem; border-radius: 4px; vertical-align: .1em; margin-right: .45rem; }
.CRITICAL { color: var(--crit); } .CRITICAL .badge { background: var(--crit-bg); color: var(--crit); }
.HIGH { color: var(--high); } .HIGH .badge { background: var(--high-bg); color: var(--high); }
.MEDIUM { color: var(--med); } .MEDIUM .badge { background: var(--med-bg); color: var(--med); }
.LOW { color: var(--low); } .LOW .badge { background: var(--low-bg); color: var(--low); }
.concern.CRITICAL { border-left-color: var(--crit); }
.concern.HIGH { border-left-color: var(--high); }
.concern.MEDIUM { border-left-color: var(--med); }
.concern.LOW { border-left-color: var(--low); }
.concern .t, .concern .d, .concern .ev { color: var(--fg); }
.concern .d, .concern .ev { color: var(--muted); }
.note { border-left: 3px solid var(--accent); background: var(--card); padding: .7rem .9rem;
        border-radius: 0 8px 8px 0; font-size: .87rem; color: var(--muted); margin: 2rem 0; }
.clean { color: var(--muted); font-style: italic; }
footer { margin-top: 3.5rem; padding-top: 1.2rem; border-top: 1px solid var(--line);
         color: var(--muted); font-size: .82rem; }
"""


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def _anchor(package_id: str) -> str:
    return "app-" + "".join(ch if ch.isalnum() else "-" for ch in package_id)


def _overview_rows(assessments: Sequence[AppAssessment]) -> str:
    rows = []
    for a in assessments:
        cells = []
        for sev in SEVERITY_ORDER:
            n = a.count(sev)
            cells.append(f'<td class="n{" zero" if not n else ""}">{n}</td>')
        rows.append(
            f'<tr><td><a href="#{_anchor(a.package_id)}">{_e(a.title)}</a></td>'
            f"<td>{_e(a.store_category)}</td>"
            + "".join(cells)
            + f'<td class="n">{a.points}</td></tr>'
        )
    return "\n".join(rows)


def _concern_html(concern) -> str:
    label = concern.severity.label
    parts = [
        f'<div class="concern {label}">',
        f'<div class="t"><span class="badge">{label}</span>{_e(concern.title)}</div>',
        f'<div class="d">{_e(concern.detail)}</div>',
    ]
    if concern.evidence:
        shown = concern.evidence[:8]
        more = len(concern.evidence) - len(shown)
        text = ", ".join(_e(x) for x in shown) + (f" +{more} more" if more > 0 else "")
        parts.append(f'<div class="ev">{text}</div>')
    parts.append("</div>")
    return "".join(parts)


def _app_html(a: AppAssessment) -> str:
    region = f" &middot; {_e(a.country)} store" if a.country else ""
    out = [
        f'<div class="app" id="{_anchor(a.package_id)}">',
        f"<h3>{_e(a.title)}</h3>",
        f'<div class="meta">{_e(a.package_id)} &middot; {_e(a.store_category)}{region}'
        f" &middot; {len(a.concerns)} concern(s) &middot; rank weight {a.points}</div>",
    ]
    if not a.concerns:
        out.append('<p class="clean">No concerns raised.</p>')
    for category, concerns in a.by_category():
        out.append(f'<div class="cat">{_e(category.value)}</div>')
        out.extend(_concern_html(c) for c in concerns)
    out.append("</div>")
    return "\n".join(out)


def render_report(
    assessments: Sequence[AppAssessment],
    region: Optional[str] = None,
    detail_limit: Optional[int] = None,
) -> str:
    """Render assessments to a complete standalone HTML document."""
    assessments = list(assessments)
    totals = Counter()
    for a in assessments:
        for c in a.concerns:
            totals[c.severity] += 1

    detailed = assessments if detail_limit is None else assessments[:detail_limit]
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    # No quotes around the region: the value reaches here from the CLI and is
    # escaped, so quoting it just renders &#x27; in the user's face.
    scope = f"{region} store" if region else "all regions"
    clean = sum(1 for a in assessments if not a.concerns)

    stats = [("apps assessed", len(assessments))]
    stats += [(f"{s.label.lower()} concerns", totals[s]) for s in SEVERITY_ORDER]
    stats.append(("apps with no concerns", clean))
    stat_html = "".join(
        f'<div class="stat"><b>{v}</b>{_e(k)}</div>' for k, v in stats
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Minimize &mdash; privacy concerns report</title>
<style>{_CSS}</style>
</head>
<body>
<div class="wrap">
  <h1>Minimize</h1>
  <p class="sub">Specific, evidenced privacy concerns from Play Store metadata,
     declared permissions and Data Safety disclosures.
     Scope: {_e(scope)}. Generated {_e(generated)}.</p>

  <div class="stats">{stat_html}</div>

  <div class="note">
    <strong>Rank weight is not a score.</strong> It orders apps against each
    other (critical 8, high 4, medium 2, low 1) and has no denominator &mdash;
    one critical concern should outrank a pile of minor ones. This report
    describes what each app <em>declares</em> in its own paperwork; it does not
    inspect network traffic and cannot show what an app does at runtime.
  </div>

  <h2>Ranked overview</h2>
  <div class="scroll">
  <table>
    <thead><tr>
      <th>App</th><th>Category</th>
      <th>Crit</th><th>High</th><th>Med</th><th>Low</th><th>Rank wt</th>
    </tr></thead>
    <tbody>
{_overview_rows(assessments)}
    </tbody>
  </table>
  </div>

  <h2>Detail</h2>
{chr(10).join(_app_html(a) for a in detailed)}

  <footer>
    Generated by Minimize. Every concern above traces to exactly one rule in
    <code>engine/rules.py</code> and the scraped rows that triggered it.
  </footer>
</div>
</body>
</html>
"""


def write_report(
    assessments: Sequence[AppAssessment],
    path: str | Path,
    region: Optional[str] = None,
    detail_limit: Optional[int] = None,
) -> Path:
    """Render and write the report. Returns the path written."""
    target = Path(path)
    if target.parent != Path(""):
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        render_report(assessments, region=region, detail_limit=detail_limit),
        encoding="utf-8",
    )
    return target
