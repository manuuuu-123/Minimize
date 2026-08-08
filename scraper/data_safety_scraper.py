"""
Scrapes the Play Store "Data safety" page for one app using Playwright.

Unlike metadata_scraper.py, this section isn't exposed through
google-play-scraper's API wrapper -- it lives on a dedicated rendered page:
https://play.google.com/store/apps/datasafety?id={package_id}
Google's CSS class names here are auto-generated build hashes that change
on every frontend deploy, so we never anchor on classes -- everything below
anchors on the page's stable, human-readable text and structure instead.

CONFIRMED STRUCTURE (from a real com.whatsapp scrape, no third-party sharing):
    Data collected
    Data this app may collect
    <Category label>
    <comma/and-separated data types>
    expand_more
    <Category label>
    ...
    Security practices
    ...

ASSUMED STRUCTURE (not yet verified against a real app that shares data):
    Data shared
    Data this app may share
    <Category label>
    <data types>
    expand_more
    ...
    Data collected
    ...
Test this against an app that DOES share data (e.g. a finance/ad-supported
app) before trusting is_shared=True output.

CONFIRMED: the "Data shared" branch is verified against real apps that share
data (Amazon, Flipkart, IRCTC and 28 others in the seed corpus).

EMPTY IS NOT A RESULT: a page that declares "No data collected" (e.g.
com.jio.myjio) and a page that failed to render both used to produce an empty
list, which is indistinguishable and quietly poisons the dataset. The parser
now resolves the collection question explicitly and raises
DataSafetyPageError when it can't -- see _parse_data_safety_text.

KNOWN GAP: this version captures category + data type + whether it's in the
"shared" vs "collected" block. It does NOT yet capture per-item purpose
(e.g. "App functionality", "Analytics") or is_optional -- those live behind
each row's "expand_more" accordion toggle, which requires clicking each row
open. Left for a follow-up increment once this base version is confirmed.

Manual run: python -m scraper.data_safety_scraper com.whatsapp
"""

import asyncio
import re
import sys
from dataclasses import dataclass, field

from playwright.async_api import async_playwright, Page

from scraper.models import DataSafetyEntry, DataSafetyCategory, SecurityPractices

DATA_SAFETY_URL = "https://play.google.com/store/apps/datasafety?id={package_id}&hl=en&gl={country}"

# Exact label text as rendered on the Data Safety page, mapped to our enum.
CATEGORY_LABELS: dict[str, DataSafetyCategory] = {
    "Location": DataSafetyCategory.LOCATION,
    "Personal info": DataSafetyCategory.PERSONAL_INFO,
    "Financial info": DataSafetyCategory.FINANCIAL_INFO,
    "Health and fitness": DataSafetyCategory.HEALTH_FITNESS,
    "Messages": DataSafetyCategory.MESSAGES,
    "Photos and videos": DataSafetyCategory.PHOTOS_VIDEOS,
    "Audio files": DataSafetyCategory.AUDIO_FILES,
    "Files and docs": DataSafetyCategory.FILES_DOCS,
    "Calendar": DataSafetyCategory.CALENDAR,
    "Contacts": DataSafetyCategory.CONTACTS,
    "App activity": DataSafetyCategory.APP_ACTIVITY,
    "Web browsing": DataSafetyCategory.WEB_BROWSING,
    "App info and performance": DataSafetyCategory.APP_INFO_PERFORMANCE,
    "Device or other IDs": DataSafetyCategory.DEVICE_OR_OTHER_IDS,
}


# Block headings. Every real Data Safety page answers the collection question
# with exactly one of COLLECTED / NO_COLLECTED -- that pair is what makes
# "declares nothing" distinguishable from "we failed to read the page".
HEADING_SHARED = "Data shared"
HEADING_COLLECTED = "Data collected"
HEADING_NO_SHARED = "No data shared with third parties"
HEADING_NO_COLLECTED = "No data collected"
HEADING_SECURITY = "Security practices"

# Security-practice headlines, mapped to (SecurityPractices field, value).
# Deliberately matched on these short headlines rather than the explanatory
# sentence below each one: the prose mixes ASCII and curly apostrophes even
# between adjacent lines on the same page.
SECURITY_MARKERS: dict[str, tuple[str, bool]] = {
    "Data is encrypted in transit": ("encrypted_in_transit", True),
    "Data isn't encrypted": ("encrypted_in_transit", False),
    "You can request that data be deleted": ("can_request_deletion", True),
    "Data can't be deleted": ("can_request_deletion", False),
    "Independent security review": ("independent_security_review", True),
    "Committed to follow the Play Families Policy": ("committed_to_families_policy", True),
}


class DataSafetyPageError(RuntimeError):
    """
    The page didn't render, or Google changed the layout.

    Raised rather than returning an empty list so the caller can tell this
    apart from an app that genuinely declares no data collection.
    """


@dataclass
class DataSafetyResult:
    """Everything one Data Safety page tells us."""
    entries: list[DataSafetyEntry] = field(default_factory=list)
    declared_no_collection: bool = False
    declared_no_sharing: bool = False
    security: SecurityPractices = field(default_factory=SecurityPractices)


def _norm(line: str) -> str:
    """
    Normalize the curly apostrophe Google uses inconsistently -- "Data isn't
    encrypted" and "Data can't be deleted" render with U+2019 while the
    positive forms have no apostrophe at all.
    """
    return line.replace("’", "'").strip()


def _map_category(label: str) -> DataSafetyCategory:
    return CATEGORY_LABELS.get(label.strip(), DataSafetyCategory.OTHER)


# Data types whose own names contain " and ". Splitting on "and" without
# protecting these invents types that don't exist in Google's taxonomy --
# "Race and ethnicity" becomes "Race" + "ethnicity", "Files and docs" becomes
# "Files" + "docs" -- which silently breaks any rule matching the real name.
ATOMIC_DATA_TYPES = ("Race and ethnicity", "Files and docs")


def _split_data_types(line: str) -> list[str]:
    """
    Play Store renders multiple data types as an English list:
      "User payment info and Purchase history"
      "Email address, User IDs, and Phone number"
    Normalize " and " -> ", " (handles both Oxford-comma and two-item cases),
    then split on commas -- while keeping ATOMIC_DATA_TYPES intact.
    """
    protected = line.strip()
    placeholders: dict[str, str] = {}
    for index, atomic in enumerate(ATOMIC_DATA_TYPES):
        if atomic in protected:
            token = f"\x00{index}\x00"
            protected = protected.replace(atomic, token)
            placeholders[token] = atomic

    normalized = re.sub(r",?\s+and\s+", ", ", protected)
    parts = [part.strip() for part in normalized.split(",") if part.strip()]
    return [placeholders.get(part, part) for part in parts]


async def _dismiss_consent_if_present(page: Page) -> None:
    for label in ["Reject all", "I agree", "Accept all"]:
        btn = page.get_by_text(label, exact=True).first
        if await btn.count() > 0:
            try:
                await btn.click(timeout=2000)
                print(f"[consent] dismissed dialog via '{label}'")
            except Exception:
                pass
            return


async def _fetch_page_text(package_id: str, country: str = "in", headless: bool = True) -> str:
    """Navigates to the Data Safety page and returns its raw body text."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        page = await browser.new_page()
        url = DATA_SAFETY_URL.format(package_id=package_id, country=country)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await _dismiss_consent_if_present(page)
        await page.wait_for_timeout(1500)  # let the SPA finish rendering
        await page.screenshot(path="data_safety_debug.png", full_page=True)
        text = await page.locator("body").inner_text()
        await browser.close()
        return text


def _parse_data_safety_text(text: str) -> DataSafetyResult:
    """
    Line-by-line state machine parser. Walks the page's rendered text,
    tracks which block we're inside ("Data shared", "Data collected" or
    "Security practices"), and treats any line matching a known category
    label as the start of a (category, data_types) pair.

    Raises DataSafetyPageError when the page can't be trusted:
      * neither "Data collected" nor "No data collected" appears -- the page
        didn't render, or a consent/geo interstitial replaced it;
      * a block heading appeared but produced no rows -- which means
        CATEGORY_LABELS stopped matching, i.e. Google renamed a label. That
        would otherwise fail silently across every app at once.
    """
    lines = [_norm(l) for l in text.split("\n") if l.strip()]
    result = DataSafetyResult()
    mode: str | None = None  # "shared" | "collected" | "security" | None

    saw_collected_block = False
    saw_shared_block = False

    i = 0
    while i < len(lines):
        line = lines[i]

        if line == HEADING_SHARED:
            mode = "shared"
            saw_shared_block = True
        elif line == HEADING_COLLECTED:
            mode = "collected"
            saw_collected_block = True
        elif line == HEADING_NO_SHARED:
            mode = None
            result.declared_no_sharing = True
        elif line == HEADING_NO_COLLECTED:
            mode = None
            result.declared_no_collection = True
        elif line == HEADING_SECURITY:
            mode = "security"
        elif mode == "security":
            marker = SECURITY_MARKERS.get(line)
            if marker is not None:
                attr, value = marker
                setattr(result.security, attr, value)
        elif mode in ("shared", "collected") and line in CATEGORY_LABELS:
            category_label = line
            if i + 1 < len(lines):
                data_types_line = lines[i + 1]
                for data_type in _split_data_types(data_types_line):
                    result.entries.append(DataSafetyEntry(
                        category=_map_category(category_label),
                        data_type=data_type,
                        is_shared=(mode == "shared"),
                    ))
                i += 1  # consumed the data-types line

        i += 1

    # --- the page has to have answered the collection question one way or the other ---
    if not saw_collected_block and not result.declared_no_collection:
        raise DataSafetyPageError(
            "no 'Data collected' or 'No data collected' heading found -- "
            "page likely did not render"
        )

    # --- a block that yielded nothing means the labels drifted ---
    if saw_collected_block and not any(not e.is_shared for e in result.entries):
        raise DataSafetyPageError(
            "'Data collected' heading present but no category rows parsed -- "
            "CATEGORY_LABELS is probably out of date"
        )
    if saw_shared_block and not any(e.is_shared for e in result.entries):
        raise DataSafetyPageError(
            "'Data shared' heading present but no category rows parsed -- "
            "CATEGORY_LABELS is probably out of date"
        )

    return result


async def fetch_data_safety(package_id: str, country: str = "in", headless: bool = True) -> DataSafetyResult:
    """
    Fetch and parse the Data Safety page for one app.
    Raises DataSafetyPageError if the page can't be trusted.
    """
    text = await _fetch_page_text(package_id, country, headless)
    return _parse_data_safety_text(text)


if __name__ == "__main__":
    pkg = sys.argv[1] if len(sys.argv) > 1 else "com.whatsapp"
    result = asyncio.run(fetch_data_safety(pkg, headless=False))

    print(f"\nParsed {len(result.entries)} data safety entries for {pkg}:\n")
    for r in result.entries:
        print(f"  [{'SHARED' if r.is_shared else 'collected'}] {r.category.value:22s} {r.data_type}")

    if result.declared_no_collection:
        print("\n  declares: collects no data")
    if result.declared_no_sharing:
        print("  declares: shares no data with third parties")

    sec = result.security
    print("\nSecurity practices:")
    print(f"  encrypted in transit:  {sec.encrypted_in_transit}")
    print(f"  can request deletion:  {sec.can_request_deletion}")
    print(f"  independent review:    {sec.independent_security_review}")
    print(f"  families policy:       {sec.committed_to_families_policy}")