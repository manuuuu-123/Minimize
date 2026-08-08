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

PURPOSE + OPTIONALITY (added after the base version was confirmed): each
category row has an "expand_more" accordion carrying per-data-type purposes
and an "Optional" marker. Two things make this cheaper and safer than the
click-every-row approach originally assumed:

  * The panels are ALREADY in the DOM when collapsed -- verified 17/17
    populated on com.amazon.mShop.android.shopping without a single click.
    So we never click anything: no click timeouts, no detached-node races,
    and no extra seconds per app.
  * A collapsed panel's inner_text arrives with newlines stripped
    ("...purposeinfoName · OptionalApp functionality, Analytics"), while an
    expanded one keeps them. Normalizing newlines away gives ONE code path
    that parses either form -- see _parse_purpose_panel.

Panels are located via aria-controls -> element id. That's semantic ARIA,
not a build-hash class, so it's subject to the same stability reasoning as
the text anchors above.

Manual run: python -m scraper.data_safety_scraper com.whatsapp
"""

import asyncio
import re
import sys
from dataclasses import dataclass, field
from typing import Optional

from playwright.async_api import async_playwright, Page

from scraper.models import (
    PURPOSE_SEPARATOR,
    DataSafetyEntry,
    DataSafetyCategory,
    SecurityPractices,
)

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

    # How well the purpose pass went, so a silent regression in the panel
    # parser is visible in the run log instead of just producing None columns.
    purpose_panels_found: int = 0
    purpose_rows_matched: int = 0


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


# --------------------------------------------------------------------------
# Purpose panels
# --------------------------------------------------------------------------

# Google's published purpose vocabulary -- a CLOSED set, which is what makes
# the scanner below possible: a purpose list can be located inside an
# unpunctuated run of text by looking for known names rather than by splitting.
#
# "Fraud prevention, security, and compliance" is the reason this can't be a
# naive comma split: it is ONE purpose containing two commas and an "and" of
# its own. Splitting on commas invents three purposes that don't exist, the
# same failure mode ATOMIC_DATA_TYPES guards against for data types.
DATA_PURPOSES = (
    "App functionality",
    "Analytics",
    "Developer communications",
    "Advertising or marketing",
    "Fraud prevention, security, and compliance",
    "Personalization",
    "Account management",
)

# Longest first, so a purpose that is a prefix of another can never win.
_PURPOSES_BY_LENGTH = tuple(sorted(DATA_PURPOSES, key=len, reverse=True))

PANEL_HEADING_SHARED = "Data shared and for what purpose"
PANEL_HEADING_COLLECTED = "Data collected and for what purpose"

# The panel heading is followed by an "info" tooltip ligature before the rows.
_PANEL_PREFIX_RE = re.compile(
    rf"^(?:{re.escape(PANEL_HEADING_SHARED)}|{re.escape(PANEL_HEADING_COLLECTED)})\s*(?:info)?\s*"
)

# Rendered as "Photos · Optional". The dot is U+00B7; accept the near
# neighbours Google has used elsewhere rather than depending on the exact one.
_OPTIONAL_SUFFIX_RE = re.compile(r"\s*[·•‧∙]\s*Optional\s*$")


@dataclass
class PurposeRow:
    """Per-data-type detail parsed out of one accordion panel."""
    data_type: str
    purposes: list[str] = field(default_factory=list)
    is_optional: bool = False


def _match_purpose_at(text: str, pos: int) -> str | None:
    """The longest known purpose starting exactly at `pos`, if any."""
    for purpose in _PURPOSES_BY_LENGTH:
        if text.startswith(purpose, pos):
            return purpose
    return None


def _parse_purpose_panel(panel_text: str) -> tuple[Optional[bool], list[PurposeRow]]:
    """
    Parse one accordion panel into (is_shared, rows).

    is_shared is None when the panel carries neither heading, which means it
    isn't a data-safety panel at all (the page has unrelated aria-expanded
    widgets) -- the caller skips those rather than guessing.

    Newlines are removed first so an expanded panel and a collapsed one --
    which differ ONLY by newlines -- take the same path:

        "Data collected and for what purposeinfoName · OptionalApp functionality, Analytics"
        -> (False, [PurposeRow("Name", ["App functionality", "Analytics"], True)])

    The scan alternates: text up to the next known purpose is the data type,
    then a maximal ", "-joined run of known purposes belongs to it.
    """
    flat = "".join(panel_text.split("\n")).strip()

    if flat.startswith(PANEL_HEADING_SHARED):
        is_shared: Optional[bool] = True
    elif flat.startswith(PANEL_HEADING_COLLECTED):
        is_shared = False
    else:
        return None, []

    body = _PANEL_PREFIX_RE.sub("", flat)

    rows: list[PurposeRow] = []
    pos = 0
    while pos < len(body):
        # Where does this data type's purpose list begin?
        start = -1
        for purpose in DATA_PURPOSES:
            found = body.find(purpose, pos)
            if found != -1 and (start == -1 or found < start):
                start = found
        if start == -1:
            break  # no purposes left -- trailing text we can't attribute

        raw_type = body[pos:start]

        # Consume the ", "-joined run of purposes.
        purposes: list[str] = []
        cursor = start
        while True:
            matched = _match_purpose_at(body, cursor)
            if matched is None:
                break
            purposes.append(matched)
            cursor += len(matched)
            # Only step over the separator if a real purpose follows it --
            # otherwise the comma belongs to the next data type's text.
            if body.startswith(", ", cursor) and _match_purpose_at(body, cursor + 2):
                cursor += 2
            else:
                break

        is_optional = bool(_OPTIONAL_SUFFIX_RE.search(raw_type))
        data_type = _OPTIONAL_SUFFIX_RE.sub("", raw_type).strip()
        if data_type:
            rows.append(PurposeRow(data_type=data_type, purposes=purposes, is_optional=is_optional))

        pos = cursor

    return is_shared, rows


async def _extract_purpose_panels(page: Page) -> dict[tuple[bool, str], PurposeRow]:
    """
    Read every accordion panel and key its rows by (is_shared, data_type).

    Keying on is_shared as well as the type matters: "Device or other IDs"
    routinely appears in BOTH the shared and collected blocks with different
    purposes, so data_type alone would silently overwrite one with the other.
    """
    details: dict[tuple[bool, str], PurposeRow] = {}

    for toggle in await page.query_selector_all("[aria-expanded][aria-controls]"):
        panel_id = await toggle.get_attribute("aria-controls")
        if not panel_id:
            continue
        panel = await page.query_selector(f'[id="{panel_id}"]')
        if panel is None:
            continue
        text = (await panel.inner_text()) or ""
        if not text.strip():
            # Populated-when-collapsed is what we observed, but if Google ever
            # switches to display:none the text vanishes -- fall back to
            # text_content, which survives it.
            text = (await panel.text_content()) or ""

        is_shared, rows = _parse_purpose_panel(text)
        if is_shared is None:
            continue
        for row in rows:
            details[(is_shared, row.data_type)] = row

    return details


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


async def _fetch_page(
    package_id: str,
    country: str = "in",
    headless: bool = True,
    debug_screenshot: Optional[str] = None,
) -> tuple[str, dict[tuple[bool, str], PurposeRow]]:
    """
    Navigate to the Data Safety page and return (body text, purpose details).

    debug_screenshot is a path, or None to take no screenshot. It used to fire
    unconditionally on every fetch, writing the same file 50 times a run.
    """
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        page = await browser.new_page()
        url = DATA_SAFETY_URL.format(package_id=package_id, country=country)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await _dismiss_consent_if_present(page)
        await page.wait_for_timeout(1500)  # let the SPA finish rendering
        if debug_screenshot:
            await page.screenshot(path=debug_screenshot, full_page=True)
        text = await page.locator("body").inner_text()
        details = await _extract_purpose_panels(page)
        await browser.close()
        return text, details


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


def _apply_purposes(
    result: DataSafetyResult,
    details: dict[tuple[bool, str], PurposeRow],
) -> DataSafetyResult:
    """
    Attach purpose + optionality to the entries the text parser produced.

    An entry with no matching panel keeps purpose=None / is_optional=None.
    That is deliberate and is the whole reason those fields are tri-state:
    "we never resolved this" must stay distinguishable from "the developer
    declared no purpose" and from "the developer declared it mandatory".
    """
    result.purpose_panels_found = len(details)
    for entry in result.entries:
        row = details.get((entry.is_shared, entry.data_type))
        if row is None:
            continue
        result.purpose_rows_matched += 1
        entry.purpose = PURPOSE_SEPARATOR.join(row.purposes) if row.purposes else None
        entry.is_optional = row.is_optional
    return result


async def fetch_data_safety(
    package_id: str,
    country: str = "in",
    headless: bool = True,
    debug_screenshot: Optional[str] = None,
) -> DataSafetyResult:
    """
    Fetch and parse the Data Safety page for one app.
    Raises DataSafetyPageError if the page can't be trusted.
    """
    text, details = await _fetch_page(package_id, country, headless, debug_screenshot)
    result = _parse_data_safety_text(text)
    return _apply_purposes(result, details)


if __name__ == "__main__":
    pkg = sys.argv[1] if len(sys.argv) > 1 else "com.whatsapp"
    result = asyncio.run(fetch_data_safety(pkg, headless=False))

    print(f"\nParsed {len(result.entries)} data safety entries for {pkg}:\n")
    for r in result.entries:
        optional = {True: "optional", False: "required", None: "unknown"}[r.is_optional]
        print(f"  [{'SHARED' if r.is_shared else 'collected'}] {r.category.value:22s} {r.data_type}")
        print(f"      {optional:8s} | {', '.join(r.purposes) or '(no purpose resolved)'}")

    print(
        f"\npurpose panels: {result.purpose_panels_found} rows found, "
        f"{result.purpose_rows_matched}/{len(result.entries)} entries matched"
    )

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