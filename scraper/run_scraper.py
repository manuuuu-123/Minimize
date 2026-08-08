"""
Batch scrape orchestrator for Minimize.

Ties the three pieces together, one app at a time:

    metadata_scraper.fetch_app_metadata   ->  metadata + permissions
    data_safety_scraper.fetch_data_safety ->  disclosed data collection
    storage.save_app                      ->  one immutable snapshot

Failure policy: an app is only saved if BOTH scrapers succeed. A data-safety
failure that still wrote a row would be recorded as "this app discloses no
data collection", which is indistinguishable from a genuinely clean app and
would quietly poison the dataset. Pass --allow-partial to override when you
explicitly want metadata-only rows. One app failing never aborts the run.

Each app is committed in its own transaction, so an interrupted run keeps
everything scraped up to that point -- rerun with --skip-recent to resume.

Usage:
    python -m scraper.run_scraper                          # scrape data/seed_apps.csv
    python -m scraper.run_scraper --packages com.whatsapp,com.spotify.music
    python -m scraper.run_scraper --skip-recent 7          # resume: skip apps done in last 7d
    python -m scraper.run_scraper --limit 10 --delay 3
    python -m scraper.run_scraper --no-data-safety         # fast metadata-only pass
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from scraper import storage
from scraper.data_safety_scraper import DataSafetyResult, fetch_data_safety
from scraper.metadata_scraper import fetch_app_metadata
from scraper.models import ScrapedApp

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SEED_PATH = PROJECT_ROOT / "data" / "seed_apps.csv"

# Play Store package ids look like com.whatsapp / com.google.android.gm.
# Anything without a dot is almost certainly a stray header or a typo.
def _looks_like_package_id(value: str) -> bool:
    return "." in value and " " not in value


# --------------------------------------------------------------------------
# Seed list
# --------------------------------------------------------------------------


def load_seed_packages(path: Path = DEFAULT_SEED_PATH) -> list[str]:
    """
    Read package ids from a CSV. Accepts either a header row with a
    'package_id' column (extra columns like name/category are ignored), or a
    bare one-id-per-line file. Blank lines, '#' comments and duplicates are
    dropped; order is preserved.
    """
    if not path.exists():
        raise FileNotFoundError(f"seed file not found: {path}")

    with path.open(newline="", encoding="utf-8") as fh:
        rows = [row for row in csv.reader(fh) if row and row[0].strip()]

    if not rows:
        raise ValueError(
            f"seed file is empty: {path}\n"
            "Expected a CSV with a 'package_id' column, e.g.\n"
            "    package_id,name\n"
            "    com.whatsapp,WhatsApp\n"
            "...or one package id per line. "
            "Alternatively pass --packages com.example.app"
        )

    header = [c.strip().lower() for c in rows[0]]
    if "package_id" in header:
        col = header.index("package_id")
        values = [row[col].strip() for row in rows[1:] if len(row) > col]
    else:
        values = [row[0].strip() for row in rows]

    packages: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not value or value.startswith("#"):
            continue
        if not _looks_like_package_id(value):
            print(f"[seed] skipping unrecognized package id: {value!r}")
            continue
        if value not in seen:
            seen.add(value)
            packages.append(value)

    if not packages:
        raise ValueError(f"no usable package ids found in {path}")
    return packages


# --------------------------------------------------------------------------
# Scrape one app
# --------------------------------------------------------------------------


@dataclass
class RunSummary:
    saved: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (package_id, reason)
    purpose_gaps: int = 0  # data-safety rows whose purpose panel didn't match


async def scrape_one(
    package_id: str,
    country: str = "in",
    headless: bool = True,
    with_data_safety: bool = True,
    allow_partial: bool = False,
    debug_screenshot: Optional[str] = None,
) -> tuple[ScrapedApp, DataSafetyResult]:
    """
    Scrape one app and return (unsaved ScrapedApp, raw data-safety result).

    The raw result comes back too so the caller can log how the purpose pass
    went -- those counters describe the scrape, not the app, so they don't
    belong on the stored snapshot.

    Raises if metadata fails, or if data safety fails without --allow-partial.
    """
    # fetch_app_metadata is blocking network I/O (and retries internally via
    # tenacity), so keep it off the event loop.
    metadata, permissions = await asyncio.to_thread(fetch_app_metadata, package_id, country)

    result = DataSafetyResult()
    if with_data_safety:
        try:
            result = await fetch_data_safety(
                package_id,
                country=country,
                headless=headless,
                debug_screenshot=debug_screenshot,
            )
        except Exception as exc:
            if not allow_partial:
                raise RuntimeError(f"data safety scrape failed: {exc}") from exc
            print(f"    [warn] data safety failed, saving metadata only: {exc}")

    scraped = ScrapedApp(
        metadata=metadata,
        permissions=permissions,
        data_safety=result.entries,
        declared_no_collection=result.declared_no_collection,
        declared_no_sharing=result.declared_no_sharing,
        security_practices=result.security,
    )
    return scraped, result


# --------------------------------------------------------------------------
# Batch run
# --------------------------------------------------------------------------


async def run(
    packages: list[str],
    country: str = "in",
    headless: bool = True,
    with_data_safety: bool = True,
    allow_partial: bool = False,
    skip_recent_days: float = 0.0,
    delay: float = 2.0,
    debug_screenshot: Optional[str] = None,
) -> RunSummary:
    storage.init_db()
    summary = RunSummary()

    cutoff: Optional[datetime] = None
    if skip_recent_days > 0:
        cutoff = storage._utcnow() - timedelta(days=skip_recent_days)

    total = len(packages)
    for index, package_id in enumerate(packages, start=1):
        if cutoff is not None and storage.has_scraped(package_id, since=cutoff):
            summary.skipped.append(package_id)
            print(f"[{index}/{total}] {package_id} -- skipped (scraped within {skip_recent_days}d)")
            continue

        print(f"[{index}/{total}] {package_id} ...")
        try:
            scraped, raw = await scrape_one(
                package_id,
                country=country,
                headless=headless,
                with_data_safety=with_data_safety,
                allow_partial=allow_partial,
                debug_screenshot=debug_screenshot,
            )
        except Exception as exc:
            summary.failed.append((package_id, str(exc)))
            print(f"    [fail] {type(exc).__name__}: {exc}")
        else:
            snapshot_id = storage.save_app(scraped)
            summary.saved.append(package_id)
            dangerous = sum(1 for p in scraped.permissions if p.is_dangerous)
            shared = sum(1 for d in scraped.data_safety if d.is_shared)
            notes = []
            if scraped.declared_no_collection:
                notes.append("declares no collection")
            if scraped.security_practices.encrypted_in_transit is False:
                notes.append("NOT encrypted in transit")
            if scraped.security_practices.can_request_deletion is False:
                notes.append("no deletion request")
            # A shortfall here means the panel parser matched fewer rows than
            # the text parser found -- i.e. Google's purpose vocabulary drifted.
            # Surface it per-app instead of leaving silent NULLs in the column.
            unresolved = len(scraped.data_safety) - raw.purpose_rows_matched
            if unresolved > 0:
                notes.append(f"{unresolved} purpose(s) unresolved")
                summary.purpose_gaps += unresolved
            suffix = f"  [{'; '.join(notes)}]" if notes else ""
            print(
                f"    [ok] snapshot {snapshot_id} -- "
                f"{len(scraped.permissions)} perms ({dangerous} dangerous), "
                f"{len(scraped.data_safety)} data-safety ({shared} shared){suffix}"
            )

        # Be polite to the Play Store; skip the wait after the final app.
        if delay > 0 and index < total:
            await asyncio.sleep(delay)

    return summary


def print_summary(summary: RunSummary) -> None:
    print("\n" + "=" * 60)
    print(
        f"saved {len(summary.saved)}  |  "
        f"skipped {len(summary.skipped)}  |  "
        f"failed {len(summary.failed)}"
    )
    if summary.failed:
        print("\nfailures:")
        for package_id, reason in summary.failed:
            print(f"  {package_id:40s} {reason}")
    if summary.purpose_gaps:
        print(
            f"\n[warn] {summary.purpose_gaps} data-safety row(s) stored without a purpose.\n"
            "       Those rows keep purpose=NULL / is_optional=NULL rather than a guess.\n"
            "       If this count is large, check DATA_PURPOSES in data_safety_scraper.py\n"
            "       against the labels the Play Store is currently rendering."
        )
    print("\ndatabase:", storage.get_database_url())
    for key, value in storage.stats().items():
        print(f"  {key:22s} {value}")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape Play Store metadata, permissions and data safety into the Minimize DB.",
    )
    parser.add_argument(
        "--packages",
        help="Comma-separated package ids to scrape instead of the seed file.",
    )
    parser.add_argument(
        "--seed",
        type=Path,
        default=DEFAULT_SEED_PATH,
        help=f"Seed CSV of package ids (default: {DEFAULT_SEED_PATH}).",
    )
    parser.add_argument("--country", default="in", help="Store region (default: in).")
    parser.add_argument("--limit", type=int, help="Only scrape the first N apps.")
    parser.add_argument(
        "--skip-recent",
        type=float,
        default=0.0,
        metavar="DAYS",
        help="Skip apps already scraped within this many days. Use to resume a run.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=2.0,
        help="Seconds to wait between apps (default: 2.0).",
    )
    parser.add_argument(
        "--no-data-safety",
        action="store_true",
        help="Metadata + permissions only. Much faster; skips the browser entirely.",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Save an app even if its data-safety scrape fails (records it as empty).",
    )
    parser.add_argument(
        "--no-headless",
        action="store_true",
        help="Show the browser window -- useful for debugging the data-safety parser.",
    )
    parser.add_argument(
        "--debug-screenshot",
        nargs="?",
        const="data_safety_debug.png",
        default=None,
        metavar="PATH",
        help=(
            "Save a full-page screenshot of each Data Safety page. Off by default; "
            "it used to fire on every fetch, overwriting one file 50 times a run."
        ),
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)

    if args.packages:
        packages = [p.strip() for p in args.packages.split(",") if p.strip()]
    else:
        try:
            packages = load_seed_packages(args.seed)
        except (FileNotFoundError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    if args.limit is not None:
        packages = packages[: args.limit]

    print(f"scraping {len(packages)} app(s) from region '{args.country}'")

    try:
        summary = asyncio.run(
            run(
                packages,
                country=args.country,
                headless=not args.no_headless,
                with_data_safety=not args.no_data_safety,
                allow_partial=args.allow_partial,
                skip_recent_days=args.skip_recent,
                delay=args.delay,
                debug_screenshot=args.debug_screenshot,
            )
        )
    except KeyboardInterrupt:
        # Each app commits on its own, so whatever finished is already durable.
        print("\ninterrupted -- snapshots saved so far are committed.", file=sys.stderr)
        return 130

    print_summary(summary)
    return 1 if summary.failed and not summary.saved else 0


if __name__ == "__main__":
    raise SystemExit(main())
