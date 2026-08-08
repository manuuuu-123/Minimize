"""
Dataset export for Minimize.

The corpus is the part of this project that can't be regenerated in an
afternoon: 50 Indian apps with purpose-resolved Data Safety disclosures, which
is not something you can query from anywhere else. While it only exists as
terminal text nobody can use it, so this writes it out in formats other tools
read.

Three tables, not one, because they're at different grains and flattening
them would either duplicate app rows per disclosure or bury the disclosures
in a JSON blob inside a CSV cell:

    apps          one row per app  -- metadata + concern counts
    disclosures   one row per (app, data type)  -- the Data Safety rows
    concerns      one row per (app, concern)    -- what the rules found

JSON keeps them nested under one object; CSV writes one file per table.

    python -m engine.export --json dataset.json
    python -m engine.export --csv-dir dataset/
    python -m engine.export --json - | jq '.apps[0]'
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from engine.concerns import AppAssessment, Severity
from engine.rules import evaluate_corpus
from scraper.models import ScrapedApp

SCHEMA_VERSION = 1

APP_FIELDS = [
    "package_id", "title", "developer", "store_category", "country",
    "installs", "installs_estimate", "rating", "scraped_at",
    "permission_count", "dangerous_permission_count",
    "disclosure_count", "shared_count", "optional_count",
    "declared_no_collection", "declared_no_sharing",
    "encrypted_in_transit", "can_request_deletion",
    "concern_count", "critical", "high", "medium", "low", "rank_weight",
]

DISCLOSURE_FIELDS = [
    "package_id", "category", "data_type", "is_shared", "is_optional", "purposes",
]

CONCERN_FIELDS = [
    "package_id", "code", "concern_category", "severity", "severity_points",
    "title", "detail", "evidence",
]


def parse_installs(raw: Optional[str]) -> Optional[int]:
    """
    "1,000,000,000+" -> 1000000000.

    Returned as a separate column rather than replacing the raw string: the
    raw value is what the store actually said, and the store only ever reports
    these as coarse buckets, so the number is an interpretation of it.
    """
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    return int(digits) if digits else None


@dataclass
class Dataset:
    apps: list[dict[str, Any]]
    disclosures: list[dict[str, Any]]
    concerns: list[dict[str, Any]]

    def counts(self) -> dict[str, int]:
        return {
            "apps": len(self.apps),
            "disclosures": len(self.disclosures),
            "concerns": len(self.concerns),
        }


def _app_row(app: ScrapedApp, assessment: AppAssessment) -> dict[str, Any]:
    md = app.metadata
    sec = app.security_practices
    return {
        "package_id": md.package_id,
        "title": md.title,
        "developer": md.developer,
        "store_category": md.category,
        "country": md.country,
        "installs": md.installs,
        "installs_estimate": parse_installs(md.installs),
        "rating": md.rating,
        "scraped_at": app.scraped_at.isoformat(),
        "permission_count": len(app.permissions),
        "dangerous_permission_count": sum(1 for p in app.permissions if p.is_dangerous),
        "disclosure_count": len(app.data_safety),
        "shared_count": sum(1 for d in app.data_safety if d.is_shared),
        # Counts an explicit True only -- None means unresolved, and folding
        # that into "not optional" is the confusion the tri-state exists for.
        "optional_count": sum(1 for d in app.data_safety if d.is_optional is True),
        "declared_no_collection": app.declared_no_collection,
        "declared_no_sharing": app.declared_no_sharing,
        "encrypted_in_transit": sec.encrypted_in_transit,
        "can_request_deletion": sec.can_request_deletion,
        "concern_count": len(assessment.concerns),
        "critical": assessment.count(Severity.CRITICAL),
        "high": assessment.count(Severity.HIGH),
        "medium": assessment.count(Severity.MEDIUM),
        "low": assessment.count(Severity.LOW),
        "rank_weight": assessment.points,
    }


def _disclosure_rows(app: ScrapedApp) -> Iterator[dict[str, Any]]:
    for d in app.data_safety:
        yield {
            "package_id": app.metadata.package_id,
            "category": d.category.value,
            "data_type": d.data_type,
            "is_shared": d.is_shared,
            "is_optional": d.is_optional,
            # Semicolon-joined for CSV. The stored separator is " | ", which
            # survives commas inside a purpose name; this keeps that property
            # while staying readable in a spreadsheet cell.
            "purposes": "; ".join(d.purposes),
        }


def _concern_rows(assessment: AppAssessment) -> Iterator[dict[str, Any]]:
    for c in assessment.concerns:
        yield {
            "package_id": assessment.package_id,
            "code": c.code,
            "concern_category": c.category.value,
            "severity": c.severity.label,
            "severity_points": c.severity.points,
            "title": c.title,
            "detail": c.detail,
            "evidence": "; ".join(c.evidence),
        }


def build_dataset(
    apps: Optional[Sequence[ScrapedApp]] = None,
    country: Optional[str] = None,
) -> Dataset:
    """Assemble the three tables from the latest snapshot of every app."""
    if apps is None:
        from scraper import storage
        apps = storage.get_latest_snapshots()

    if country is not None:
        apps = [a for a in apps if a.metadata.country == country]

    assessments = {a.package_id: a for a in evaluate_corpus(list(apps), country=country)}

    app_rows, disclosure_rows, concern_rows = [], [], []
    for app in apps:
        assessment = assessments.get(app.metadata.package_id)
        if assessment is None:
            continue
        app_rows.append(_app_row(app, assessment))
        disclosure_rows.extend(_disclosure_rows(app))
        concern_rows.extend(_concern_rows(assessment))

    app_rows.sort(key=lambda r: (-r["rank_weight"], r["title"]))
    return Dataset(app_rows, disclosure_rows, concern_rows)


def to_json(dataset: Dataset, region: Optional[str] = None, indent: int = 2) -> str:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "region": region,
        "counts": dataset.counts(),
        "notes": {
            "rank_weight": (
                "Ordering weight only (critical 8, high 4, medium 2, low 1). "
                "Not a score and not on a 0-100 scale."
            ),
            "is_optional": (
                "Tri-state. null means optionality was never resolved for that "
                "row, which is not the same as the data being mandatory."
            ),
            "scope": (
                "Describes what each app declares in its store listing and its "
                "own Data Safety submission. Not runtime behaviour."
            ),
        },
        "apps": dataset.apps,
        "disclosures": dataset.disclosures,
        "concerns": dataset.concerns,
    }
    return json.dumps(payload, indent=indent, ensure_ascii=False)


def write_csvs(dataset: Dataset, directory: str | Path) -> list[Path]:
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)

    written = []
    for name, rows, fields in [
        ("apps", dataset.apps, APP_FIELDS),
        ("disclosures", dataset.disclosures, DISCLOSURE_FIELDS),
        ("concerns", dataset.concerns, CONCERN_FIELDS),
    ]:
        path = target / f"{name}.csv"
        # newline="" per the csv module's contract -- without it Windows
        # writes \r\r\n and every other row reads as blank.
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        written.append(path)
    return written


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export the assessed corpus as JSON or CSV."
    )
    parser.add_argument("--json", metavar="PATH", help="Write JSON here. Use '-' for stdout.")
    parser.add_argument("--csv-dir", metavar="DIR", help="Write apps/disclosures/concerns CSVs here.")
    parser.add_argument("--country", help="Only export apps from this store region.")
    args = parser.parse_args(argv)

    if not args.json and not args.csv_dir:
        parser.error("nothing to do: pass --json and/or --csv-dir")

    dataset = build_dataset(country=args.country)
    if not dataset.apps:
        print("no apps to export -- run: python -m scraper.run_scraper", file=sys.stderr)
        return 1

    if args.json:
        payload = to_json(dataset, region=args.country)
        if args.json == "-":
            print(payload)
        else:
            path = Path(args.json)
            if str(path.parent) not in ("", "."):
                path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(payload, encoding="utf-8")
            print(f"wrote {path}")

    if args.csv_dir:
        for path in write_csvs(dataset, args.csv_dir):
            print(f"wrote {path}")

    counts = dataset.counts()
    print(
        f"exported {counts['apps']} apps, "
        f"{counts['disclosures']} disclosures, {counts['concerns']} concerns",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
