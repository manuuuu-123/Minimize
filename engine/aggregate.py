"""
Corpus-wide statistics for Minimize.

Everything else in this project answers "what about THIS app?". With 50 apps
and 967 purpose-resolved disclosures there are questions only the whole corpus
can answer -- which data types are most often handed to third parties, what
advertising actually touches, which data is never optional -- and none of them
were reachable before.

These are descriptive statistics over a 50-app convenience sample of the
Indian store, not population estimates. A "share rate" here means "of the apps
we scraped", and the corpus was chosen for prominence, which is exactly the
kind of app that shares the most. The output says so rather than implying a
generalisation the sample can't support.

    python -m engine.aggregate                 # all sections
    python -m engine.aggregate --top 15        # longer tables
    python -m engine.aggregate --json          # machine-readable
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from typing import Any, Optional, Sequence

from engine.concerns import Severity
from engine.rules import evaluate_corpus
from scraper.models import ScrapedApp

# Purposes a user implicitly agrees to by installing the app at all. Separated
# out because "collected for App functionality" and "collected for Advertising"
# are not the same claim, and lumping them hides the entire finding.
BASELINE_PURPOSES = {"App functionality", "Fraud prevention, security, and compliance"}


def _apps(apps: Optional[Sequence[ScrapedApp]] = None) -> list[ScrapedApp]:
    if apps is not None:
        return list(apps)
    from scraper import storage
    return storage.get_latest_snapshots()


def compute(apps: Optional[Sequence[ScrapedApp]] = None, top: int = 10) -> dict[str, Any]:
    apps = _apps(apps)
    n = len(apps)
    if not n:
        return {}

    assessments = evaluate_corpus(apps)
    rows = [d for a in apps for d in a.data_safety]

    # --- how many APPS (not rows) do each thing -------------------------
    apps_disclosing: Counter[str] = Counter()
    apps_sharing: Counter[str] = Counter()
    apps_by_purpose: Counter[str] = Counter()
    for a in apps:
        for dt in {d.data_type for d in a.data_safety}:
            apps_disclosing[dt] += 1
        for dt in {d.data_type for d in a.data_safety if d.is_shared}:
            apps_sharing[dt] += 1
        for p in {p for d in a.data_safety for p in d.purposes}:
            apps_by_purpose[p] += 1

    # --- what advertising reaches ---------------------------------------
    ad_types: Counter[str] = Counter()
    for a in apps:
        for dt in {d.data_type for d in a.data_safety
                   if d.has_purpose("Advertising or marketing")}:
            ad_types[dt] += 1

    # --- optionality, only over rows where it was actually resolved -----
    optional_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [required, resolved]
    for d in rows:
        if d.is_optional is None:
            continue
        optional_stats[d.data_type][1] += 1
        if d.is_optional is False:
            optional_stats[d.data_type][0] += 1

    mandatory = sorted(
        (
            {
                "data_type": dt,
                "required": req,
                "resolved": res,
                "required_pct": round(100 * req / res, 1),
            }
            for dt, (req, res) in optional_stats.items()
            if res >= 5  # below this the percentage is noise
        ),
        key=lambda r: (-r["required_pct"], -r["resolved"]),
    )

    # --- security practices ---------------------------------------------
    def count_sec(attr: str, value: Optional[bool]) -> int:
        return sum(1 for a in apps if getattr(a.security_practices, attr) is value)

    # --- rules ------------------------------------------------------------
    rule_hits: Counter[str] = Counter()
    rule_meta: dict[str, tuple[str, str]] = {}
    for assessment in assessments:
        for c in assessment.concerns:
            rule_hits[c.code] += 1
            rule_meta[c.code] = (c.severity.label, c.title)

    severity_totals = {
        s.label: sum(a.count(s) for a in assessments) for s in Severity
    }

    # --- genres ------------------------------------------------------------
    by_genre: dict[str, list] = defaultdict(list)
    for a, assessment in zip(apps, sorted(assessments, key=lambda x: x.package_id)):
        by_genre[a.metadata.category].append(a)
    genre_rows = []
    for genre, members in by_genre.items():
        if len(members) < 3:
            continue
        shared = [sum(1 for d in m.data_safety if d.is_shared) for m in members]
        genre_rows.append({
            "genre": genre,
            "apps": len(members),
            "median_shared": sorted(shared)[len(shared) // 2],
            "apps_sharing_any": sum(1 for s in shared if s),
        })
    genre_rows.sort(key=lambda r: -r["median_shared"])

    ad_rows = sum(1 for d in rows if d.has_purpose("Advertising or marketing"))
    beyond_baseline = sum(
        1 for d in rows if set(d.purposes) - BASELINE_PURPOSES
    )

    return {
        "corpus": {
            "apps": n,
            "disclosure_rows": len(rows),
            "shared_rows": sum(1 for d in rows if d.is_shared),
            "apps_sharing_anything": sum(
                1 for a in apps if any(d.is_shared for d in a.data_safety)
            ),
            "apps_declaring_no_collection": sum(1 for a in apps if a.declared_no_collection),
            "rows_with_purpose": sum(1 for d in rows if d.purpose),
            "rows_used_for_advertising": ad_rows,
            "rows_beyond_baseline_purposes": beyond_baseline,
            "total_concerns": sum(len(a.concerns) for a in assessments),
            "severity_totals": severity_totals,
        },
        "most_shared": [
            {"data_type": dt, "apps_sharing": c, "apps_disclosing": apps_disclosing[dt],
             "share_rate_pct": round(100 * c / apps_disclosing[dt], 1)}
            for dt, c in apps_sharing.most_common(top)
        ],
        "most_disclosed": [
            {"data_type": dt, "apps": c, "pct_of_corpus": round(100 * c / n, 1)}
            for dt, c in apps_disclosing.most_common(top)
        ],
        "purpose_prevalence": [
            {"purpose": p, "apps": c, "pct_of_corpus": round(100 * c / n, 1)}
            for p, c in apps_by_purpose.most_common()
        ],
        "advertising_reaches": [
            {"data_type": dt, "apps": c} for dt, c in ad_types.most_common(top)
        ],
        "most_often_mandatory": mandatory[:top],
        "security": {
            "no_encryption_in_transit": count_sec("encrypted_in_transit", False),
            "encryption_confirmed": count_sec("encrypted_in_transit", True),
            "encryption_unstated": count_sec("encrypted_in_transit", None),
            "no_deletion_path": count_sec("can_request_deletion", False),
            "deletion_confirmed": count_sec("can_request_deletion", True),
            "deletion_unstated": count_sec("can_request_deletion", None),
        },
        "rule_frequency": [
            {"code": code, "apps": c,
             "severity": rule_meta[code][0], "title": rule_meta[code][1]}
            for code, c in rule_hits.most_common()
        ],
        # A rule that fires on nearly every app separates nothing -- it adds a
        # line to every report and moves no app relative to any other. Worth
        # surfacing automatically, because it looks like signal per-app and
        # only reveals itself as noise across the corpus.
        "uninformative_rules": [
            {"code": code, "apps": c, "pct_of_corpus": round(100 * c / n, 1),
             "severity": rule_meta[code][0]}
            for code, c in rule_hits.most_common()
            if c >= 0.9 * n
        ],
        "by_genre": genre_rows,
    }


# --------------------------------------------------------------------------
# Terminal rendering
# --------------------------------------------------------------------------


def _bar(value: float, total: float, width: int = 22) -> str:
    filled = 0 if total <= 0 else round(width * value / total)
    return "#" * filled + "." * (width - filled)


def render(stats: dict[str, Any], top: int = 10) -> str:
    if not stats:
        return "no apps in the database -- run: python -m scraper.run_scraper"

    c = stats["corpus"]
    n = c["apps"]
    out: list[str] = []
    add = out.append

    def header(text: str) -> None:
        add("")
        add(text.upper())
        add("-" * 74)

    add("=" * 74)
    add(f"MINIMIZE -- CORPUS STATISTICS ({n} apps)")
    add("=" * 74)
    add(f"  disclosure rows            {c['disclosure_rows']}")
    add(f"    shared with third parties {c['shared_rows']}")
    add(f"    purpose resolved          {c['rows_with_purpose']}")
    add(f"    used for advertising      {c['rows_used_for_advertising']}")
    add(f"    beyond baseline purposes  {c['rows_beyond_baseline_purposes']}"
        "   (anything past app functionality / fraud prevention)")
    add(f"  apps sharing anything      {c['apps_sharing_anything']} / {n}")
    add(f"  apps declaring no collection {c['apps_declaring_no_collection']} / {n}")
    sev = c["severity_totals"]
    add(f"  concerns raised            {c['total_concerns']}"
        f"   (crit {sev['CRITICAL']}, high {sev['HIGH']}, "
        f"med {sev['MEDIUM']}, low {sev['LOW']})")

    header("most shared with third parties")
    add(f"  {'data type':32s} {'apps':>5s} {'of those':>9s}  {'':22s}")
    for r in stats["most_shared"][:top]:
        add(f"  {r['data_type'][:31]:32s} {r['apps_sharing']:5d} "
            f"{r['share_rate_pct']:8.0f}%  {_bar(r['apps_sharing'], n)}")
    add(f"  ('of those' = share rate among the apps that disclose it at all)")

    header("what advertising reaches")
    for r in stats["advertising_reaches"][:top]:
        add(f"  {r['data_type'][:31]:32s} {r['apps']:5d}  {_bar(r['apps'], n)}")

    header("declared purposes, by how many apps name them")
    for r in stats["purpose_prevalence"]:
        marker = "  " if r["purpose"] in BASELINE_PURPOSES else " *"
        add(f" {marker}{r['purpose'][:41]:42s} {r['apps']:3d} "
            f"{r['pct_of_corpus']:5.0f}%  {_bar(r['apps'], n)}")
    add("  (* = beyond what installing the app implicitly agrees to)")

    header("most often mandatory")
    add(f"  {'data type':32s} {'required':>9s} {'resolved':>9s}")
    for r in stats["most_often_mandatory"][:top]:
        add(f"  {r['data_type'][:31]:32s} {r['required_pct']:8.0f}% "
            f"{r['resolved']:9d}")
    add("  (rows where optionality was resolved; >=5 rows required to appear)")

    header("security practices")
    s = stats["security"]
    add(f"  encrypted in transit    yes {s['encryption_confirmed']:3d}   "
        f"no {s['no_encryption_in_transit']:3d}   unstated {s['encryption_unstated']:3d}")
    add(f"  deletion available      yes {s['deletion_confirmed']:3d}   "
        f"no {s['no_deletion_path']:3d}   unstated {s['deletion_unstated']:3d}")
    add("  ('unstated' is its own answer -- the developer said nothing)")

    header("which rules fire most")
    add(f"  {'rule':40s} {'sev':>8s} {'apps':>5s}")
    for r in stats["rule_frequency"][:top]:
        add(f"  {r['code'][:39]:40s} {r['severity']:>8s} {r['apps']:5d}")

    if stats["uninformative_rules"]:
        header("rules that fire on almost everything")
        for r in stats["uninformative_rules"]:
            add(f"  {r['code'][:39]:40s} {r['severity']:>8s} "
                f"{r['apps']:3d}/{n}  ({r['pct_of_corpus']:.0f}%)")
        add("  These separate no app from any other. Either the threshold is")
        add("  wrong, the mapping behind them is too broad, or the behaviour")
        add("  is simply universal and isn't a finding.")

    header("by genre (>=3 apps)")
    add(f"  {'genre':28s} {'apps':>5s} {'median shared':>14s} {'any sharing':>12s}")
    for r in stats["by_genre"]:
        add(f"  {r['genre'][:27]:28s} {r['apps']:5d} {r['median_shared']:14d} "
            f"{r['apps_sharing_any']:12d}")

    add("")
    add("-" * 74)
    add("Descriptive statistics over a 50-app convenience sample of prominent")
    add("Indian apps -- not population estimates. Prominent apps are exactly")
    add("the ones that share most, so these rates run high by construction.")
    return "\n".join(out)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Corpus-wide statistics over the assessed apps.")
    parser.add_argument("--top", type=int, default=10, help="Rows per table (default: 10).")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of tables.")
    parser.add_argument("--country", help="Restrict to one store region.")
    args = parser.parse_args(argv)

    apps = None
    if args.country:
        from scraper import storage
        apps = [a for a in storage.get_latest_snapshots()
                if a.metadata.country == args.country]

    stats = compute(apps, top=args.top)
    if not stats:
        print("no apps in the database -- run: python -m scraper.run_scraper")
        return 1

    print(json.dumps(stats, indent=2) if args.json else render(stats, top=args.top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
