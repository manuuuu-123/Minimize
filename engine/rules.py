"""
The Minimize rule engine.

Each rule is a small function that takes one ScrapedApp (plus corpus context)
and yields zero or more Concerns. Rules are deliberately independent and
side-effect free, so they can be added, reordered or dropped without touching
each other, and so any single line of output can be traced to exactly one rule.

Three design choices worth stating up front:

1. SHARING OUTWEIGHS COLLECTING. An app holding your phone number is ordinary;
   an app handing it to third parties is the thing users can't undo. Every
   sharing rule outranks its collection counterpart.

2. CONCERNS COMPOUND. "Shares your data" and "won't let you delete it" are
   each bad; together they mean an irreversible disclosure, which is worse
   than the sum. A few rules fire only on those combinations.

3. PURPOSE DECIDES. "Shares your precise location" and "shares your precise
   location so it can be advertised against" are different claims, and only
   the second is hard to defend as necessary. Purpose-aware rules require
   advertising to be NAMED before they fire.

A note on tri-state fields: is_optional and the security practices are
Optional[bool], where None means "we never resolved this". Rules that read
them fire only on an explicit False. Treating None as False would let a gap
in our own scrape manufacture a finding about an app.

Manual run:
    python -m engine.rules                  # ranked corpus overview
    python -m engine.rules --top 10         # worst 10 apps, full detail
    python -m engine.rules --app com.tinder # one app
    python -m engine.rules --html out.html  # standalone HTML report
"""

from __future__ import annotations

import argparse
import statistics
from dataclasses import dataclass
from typing import Callable, Iterable, Iterator, Optional

from engine.concerns import AppAssessment, Concern, ConcernCategory, Severity
from scraper.models import DataSafetyCategory, ScrapedApp

# --------------------------------------------------------------------------
# Vocabulary -- grounded in the data types actually observed in the corpus,
# not guessed at. See the Play Store's published data-type taxonomy.
# --------------------------------------------------------------------------

# Special-category data under India's DPDP Act / GDPR Art. 9 reasoning:
# disclosure is potentially discriminatory and can never be walked back.
SPECIAL_CATEGORY_TYPES = {
    "Sexual orientation",
    "Race and ethnicity",
    "Political or religious beliefs",
}

HEALTH_TYPES = {"Health info", "Fitness info"}

MESSAGE_TYPES = {"SMS or MMS", "Emails", "Other in-app messages"}

FINANCIAL_TYPES = {
    "User payment info",
    "Credit score",
    "Other financial info",
    "Purchase history",
}

PHOTO_VIDEO_TYPES = {"Photos", "Videos"}

# The four fields that together make a person directly contactable and
# cross-referenceable across data brokers.
IDENTITY_TYPES = {"Name", "Phone number", "Email address", "Address"}

# Data whose disclosure a reasonable user would want a reason for. The union
# of the specific sets above plus the types that are sensitive on their own.
SENSITIVE_TYPES = (
    SPECIAL_CATEGORY_TYPES
    | HEALTH_TYPES
    | MESSAGE_TYPES
    | FINANCIAL_TYPES
    | PHOTO_VIDEO_TYPES
    | {
        "Precise location",
        "Approximate location",
        "Contacts",
        "Web browsing history",
        "Voice or sound recordings",
        "Calendar events",
    }
)

# Purposes, as declared in each row's accordion panel. "App functionality" and
# "Fraud prevention, security, and compliance" are the two a user implicitly
# agrees to by installing the app at all; the rest are the developer's benefit,
# not the user's, which is what makes them worth naming separately.
PURPOSE_ADVERTISING = "Advertising or marketing"
PURPOSE_ANALYTICS = "Analytics"
PURPOSE_PERSONALIZATION = "Personalization"

# Permission group -> the data-safety category that SHOULD accompany it.
# A permission held without the matching disclosure is the "gap" signal.
PERMISSION_TO_CATEGORY: dict[str, tuple[DataSafetyCategory, Severity]] = {
    "Contacts": (DataSafetyCategory.CONTACTS, Severity.HIGH),
    "SMS": (DataSafetyCategory.MESSAGES, Severity.HIGH),
    "Location": (DataSafetyCategory.LOCATION, Severity.HIGH),
    "Camera": (DataSafetyCategory.PHOTOS_VIDEOS, Severity.MEDIUM),
    "Calendar": (DataSafetyCategory.CALENDAR, Severity.MEDIUM),
    "Microphone": (DataSafetyCategory.AUDIO_FILES, Severity.MEDIUM),
}

# A genre needs at least this many apps before peer comparison means anything.
MIN_PEERS = 3


# --------------------------------------------------------------------------
# Corpus context
# --------------------------------------------------------------------------


@dataclass
class CorpusBaseline:
    """
    Peer statistics, so rules can judge an app against similar apps.

    Keyed by (country, genre), not genre alone. The same app ships different
    permission sets per region, and a corpus is usually dominated by one store
    -- so a single pooled median would quietly measure a US app against Indian
    peers and report the difference as a finding about the app. Falling back
    across regions is still better than nothing, but the fallback has to be
    NAMED in the output rather than hidden, which is what `compared_to` does.
    """
    dangerous_median_by_genre: dict[tuple[str, str], float]
    dangerous_median_by_country: dict[str, float]
    dangerous_median_overall: float

    @classmethod
    def build(cls, apps: Iterable[ScrapedApp]) -> "CorpusBaseline":
        apps = list(apps)
        by_genre: dict[tuple[str, str], list[int]] = {}
        by_country: dict[str, list[int]] = {}
        for app in apps:
            count = _dangerous_count(app)
            key = (app.metadata.country, app.metadata.category)
            by_genre.setdefault(key, []).append(count)
            by_country.setdefault(app.metadata.country, []).append(count)

        return cls(
            dangerous_median_by_genre={
                key: statistics.median(counts)
                for key, counts in by_genre.items()
                if len(counts) >= MIN_PEERS
            },
            dangerous_median_by_country={
                country: statistics.median(counts)
                for country, counts in by_country.items()
                if len(counts) >= MIN_PEERS
            },
            dangerous_median_overall=statistics.median(
                [_dangerous_count(a) for a in apps]
            ) if apps else 0.0,
        )

    def expected_dangerous(self, genre: str, country: str) -> tuple[float, str]:
        """
        Returns (median, what we compared against) for honest reporting.

        Widens the comparison group only as far as it has to, and says how far
        it went -- so a reader can discount a finding that rests on a thin or
        cross-region baseline.
        """
        exact = self.dangerous_median_by_genre.get((country, genre))
        if exact is not None:
            return exact, f"{genre} apps in the '{country}' store"

        same_country = self.dangerous_median_by_country.get(country)
        if same_country is not None:
            return same_country, f"all '{country}' store apps in the corpus"

        return self.dangerous_median_overall, "all apps in the corpus, across regions"


def _dangerous_count(app: ScrapedApp) -> int:
    return sum(1 for p in app.permissions if p.is_dangerous)


def _shared(app: ScrapedApp) -> list:
    return [d for d in app.data_safety if d.is_shared]


def _types(entries: Iterable) -> set[str]:
    return {e.data_type for e in entries}


def _fmt(items: Iterable[str], limit: int = 6) -> str:
    items = sorted(items)
    if len(items) <= limit:
        return ", ".join(items)
    return ", ".join(items[:limit]) + f", +{len(items) - limit} more"


# --------------------------------------------------------------------------
# Rules: third-party sharing
# --------------------------------------------------------------------------

Rule = Callable[[ScrapedApp, CorpusBaseline], Iterator[Concern]]
RULES: list[Rule] = []


def rule(func: Rule) -> Rule:
    RULES.append(func)
    return func


@rule
def shares_special_category(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = _types(_shared(app)) & SPECIAL_CATEGORY_TYPES
    if hits:
        yield Concern(
            code="shares_special_category",
            category=ConcernCategory.SHARING,
            severity=Severity.CRITICAL,
            title="Shares protected personal characteristics with third parties",
            detail=(
                f"Discloses {_fmt(hits)} to other companies. This kind of data can be "
                "used to discriminate and cannot be un-disclosed once shared."
            ),
            evidence=sorted(hits),
        )


@rule
def shares_precise_location(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    if "Precise location" in _types(_shared(app)):
        yield Concern(
            code="shares_precise_location",
            category=ConcernCategory.SHARING,
            severity=Severity.CRITICAL,
            title="Shares your precise location with third parties",
            detail=(
                "GPS-level location goes to other companies. Precise location traces "
                "reveal home and workplace even when stripped of your name."
            ),
            evidence=["Precise location"],
        )


@rule
def shares_messages(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = _types(_shared(app)) & MESSAGE_TYPES
    if hits:
        yield Concern(
            code="shares_messages",
            category=ConcernCategory.SHARING,
            severity=Severity.CRITICAL,
            title="Shares message content with third parties",
            detail=f"Discloses {_fmt(hits)} to other companies.",
            evidence=sorted(hits),
        )


@rule
def shares_health(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = _types(_shared(app)) & HEALTH_TYPES
    if hits:
        yield Concern(
            code="shares_health",
            category=ConcernCategory.SHARING,
            severity=Severity.CRITICAL,
            title="Shares health data with third parties",
            detail=f"Discloses {_fmt(hits)} to other companies.",
            evidence=sorted(hits),
        )


@rule
def shares_financial(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = _types(_shared(app)) & FINANCIAL_TYPES
    if hits:
        yield Concern(
            code="shares_financial",
            category=ConcernCategory.SHARING,
            severity=Severity.HIGH,
            title="Shares financial information with third parties",
            detail=f"Discloses {_fmt(hits)} to other companies.",
            evidence=sorted(hits),
        )


@rule
def shares_contacts(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    if "Contacts" in _types(_shared(app)):
        yield Concern(
            code="shares_contacts",
            category=ConcernCategory.SHARING,
            severity=Severity.HIGH,
            title="Shares your contact list with third parties",
            detail=(
                "Your address book goes to other companies. This exposes people who "
                "never installed the app and never agreed to anything."
            ),
            evidence=["Contacts"],
        )


@rule
def shares_photos_videos(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = _types(_shared(app)) & PHOTO_VIDEO_TYPES
    if hits:
        yield Concern(
            code="shares_photos_videos",
            category=ConcernCategory.SHARING,
            severity=Severity.HIGH,
            title="Shares your photos or videos with third parties",
            detail=f"Discloses {_fmt(hits)} to other companies.",
            evidence=sorted(hits),
        )


@rule
def shares_identity_bundle(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = _types(_shared(app)) & IDENTITY_TYPES
    if len(hits) >= 3:
        yield Concern(
            code="shares_identity_bundle",
            category=ConcernCategory.SHARING,
            severity=Severity.MEDIUM,
            title="Shares enough identity data to link you across services",
            detail=(
                f"Discloses {_fmt(hits)} together. Any three of these are enough for "
                "a data broker to match your records across unrelated databases."
            ),
            evidence=sorted(hits),
        )


@rule
def shares_advertising_ids(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    if "Device or other IDs" in _types(_shared(app)):
        yield Concern(
            code="shares_advertising_ids",
            category=ConcernCategory.SHARING,
            severity=Severity.MEDIUM,
            title="Shares device identifiers with third parties",
            detail=(
                "Device IDs let advertisers follow you between apps, and persist "
                "even when you avoid signing in."
            ),
            evidence=["Device or other IDs"],
        )


@rule
def sharing_breadth(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    shared = _shared(app)
    if len(shared) >= 10:
        yield Concern(
            code="sharing_breadth",
            category=ConcernCategory.SHARING,
            severity=Severity.HIGH,
            title=f"Shares {len(shared)} different data types with third parties",
            detail="Unusually broad disclosure -- most apps in the corpus share none.",
            evidence=sorted(_types(shared)),
        )


# --------------------------------------------------------------------------
# Rules: declared purpose
#
# These are the rules the base scraper couldn't support at all. "Shares your
# precise location" and "shares your precise location SO IT CAN BE ADVERTISED
# AGAINST" are different claims, and only the second is hard to defend as
# necessary -- so purpose is what separates a finding from a non-finding, not
# just extra colour on one.
# --------------------------------------------------------------------------


def _for_purpose(entries: Iterable, purpose: str) -> list:
    return [e for e in entries if e.has_purpose(purpose)]


@rule
def shares_sensitive_for_advertising(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = {
        e.data_type
        for e in _for_purpose(_shared(app), PURPOSE_ADVERTISING)
        if e.data_type in SENSITIVE_TYPES
    }
    if hits:
        yield Concern(
            code="shares_sensitive_for_advertising",
            category=ConcernCategory.SHARING,
            severity=Severity.CRITICAL,
            title="Shares sensitive data with third parties for advertising",
            detail=(
                f"Discloses {_fmt(hits)} to other companies with advertising or "
                "marketing named as a purpose. This is not data the app needs to "
                "function -- it is the product being sold."
            ),
            evidence=sorted(hits),
        )


@rule
def collects_sensitive_for_advertising(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = {
        e.data_type
        for e in _for_purpose(_collected(app), PURPOSE_ADVERTISING)
        if e.data_type in SENSITIVE_TYPES
    }
    if hits:
        yield Concern(
            code="collects_sensitive_for_advertising",
            category=ConcernCategory.SENSITIVE_DATA,
            severity=Severity.HIGH,
            title="Uses sensitive data for advertising",
            detail=(
                f"Collects {_fmt(hits)} with advertising or marketing named as a "
                "purpose, rather than only to make the app work."
            ),
            evidence=sorted(hits),
        )


@rule
def mandatory_sensitive_data(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    """
    Sensitive data the developer explicitly marked as NOT optional.

    is_optional is tri-state, and this rule deliberately fires only on an
    explicit False. A None means the purpose panel was never resolved, and
    treating that as "mandatory" would manufacture a finding out of a gap in
    our own scrape.
    """
    hits = {
        e.data_type
        for e in app.data_safety
        if e.is_optional is False and e.data_type in SENSITIVE_TYPES
    }
    if len(hits) >= 3:
        yield Concern(
            code="mandatory_sensitive_data",
            category=ConcernCategory.SENSITIVE_DATA,
            severity=Severity.MEDIUM,
            title=f"Requires {len(hits)} kinds of sensitive data with no opt-out",
            detail=(
                f"{_fmt(hits)} are all marked as required rather than optional, so "
                "there is no way to use the app while declining them."
            ),
            evidence=sorted(hits),
        )


@rule
def advertising_purpose_breadth(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = {e.data_type for e in _for_purpose(app.data_safety, PURPOSE_ADVERTISING)}
    if len(hits) >= 8:
        yield Concern(
            code="advertising_purpose_breadth",
            category=ConcernCategory.SHARING,
            severity=Severity.MEDIUM,
            title=f"Uses {len(hits)} different data types for advertising",
            detail=(
                "Advertising is named as a purpose across an unusually wide slice of "
                "what this app collects."
            ),
            evidence=sorted(hits),
        )


# --------------------------------------------------------------------------
# Rules: security practices
# --------------------------------------------------------------------------


@rule
def no_encryption_in_transit(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    if app.security_practices.encrypted_in_transit is False:
        yield Concern(
            code="no_encryption_in_transit",
            category=ConcernCategory.SECURITY,
            severity=Severity.CRITICAL,
            title="Data is not encrypted in transit",
            detail=(
                "The developer states data travels over an insecure connection, so "
                "anyone on the same network may be able to read it."
            ),
            evidence=["Developer declares: data isn't encrypted in transit"],
        )


@rule
def no_deletion_path(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    if app.security_practices.can_request_deletion is False:
        yield Concern(
            code="no_deletion_path",
            category=ConcernCategory.SECURITY,
            severity=Severity.HIGH,
            title="No way to request deletion of your data",
            detail="The developer provides no mechanism to request your data be deleted.",
            evidence=["Developer declares: data can't be deleted"],
        )


@rule
def irreversible_disclosure(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    """Compounding rule: shared data you can never claw back."""
    shared = _shared(app)
    if shared and app.security_practices.can_request_deletion is False:
        yield Concern(
            code="irreversible_disclosure",
            category=ConcernCategory.SECURITY,
            severity=Severity.CRITICAL,
            title="Shares your data AND provides no way to delete it",
            detail=(
                f"{len(shared)} data type(s) go to third parties, and the developer "
                "offers no deletion request. Once disclosed, it stays disclosed."
            ),
            evidence=sorted(_types(shared)),
        )


# --------------------------------------------------------------------------
# Rules: sensitive collection (not shared, but still held)
# --------------------------------------------------------------------------


def _collected(app: ScrapedApp) -> list:
    return [d for d in app.data_safety if not d.is_shared]


@rule
def collects_special_category(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = _types(_collected(app)) & SPECIAL_CATEGORY_TYPES
    if hits:
        yield Concern(
            code="collects_special_category",
            category=ConcernCategory.SENSITIVE_DATA,
            severity=Severity.HIGH,
            title="Collects protected personal characteristics",
            detail=f"Collects {_fmt(hits)}.",
            evidence=sorted(hits),
        )


@rule
def collects_messages(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    hits = _types(_collected(app)) & MESSAGE_TYPES
    if hits:
        yield Concern(
            code="collects_messages",
            category=ConcernCategory.SENSITIVE_DATA,
            severity=Severity.HIGH,
            title="Collects your messages",
            detail=f"Collects {_fmt(hits)}.",
            evidence=sorted(hits),
        )


@rule
def collects_precise_location(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    if "Precise location" in _types(_collected(app)):
        yield Concern(
            code="collects_precise_location",
            category=ConcernCategory.SENSITIVE_DATA,
            severity=Severity.MEDIUM,
            title="Collects your precise location",
            detail="Records GPS-level location.",
            evidence=["Precise location"],
        )


@rule
def collects_contacts(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    if "Contacts" in _types(_collected(app)):
        yield Concern(
            code="collects_contacts",
            category=ConcernCategory.SENSITIVE_DATA,
            severity=Severity.MEDIUM,
            title="Collects your contact list",
            detail="Uploads your address book, including people who never used the app.",
            evidence=["Contacts"],
        )


@rule
def collects_browsing_history(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    if "Web browsing history" in _types(app.data_safety):
        yield Concern(
            code="collects_browsing_history",
            category=ConcernCategory.SENSITIVE_DATA,
            severity=Severity.MEDIUM,
            title="Collects your web browsing history",
            detail="Records which sites you visit -- rarely necessary outside a browser.",
            evidence=["Web browsing history"],
        )


# --------------------------------------------------------------------------
# Rules: undisclosed access (the permission/disclosure gap)
# --------------------------------------------------------------------------


@rule
def undisclosed_access(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    """
    The app holds a permission but discloses nothing in the matching data-safety
    category. Not proof of misuse -- the permission may be unused, or the
    disclosure merely incomplete -- but it's the one signal neither scraper
    produces alone, and it marks exactly where the two accounts disagree.
    """
    groups = {p.group for p in app.permissions}
    disclosed = {d.category for d in app.data_safety}

    for group, (expected, severity) in PERMISSION_TO_CATEGORY.items():
        if group in groups and expected not in disclosed:
            yield Concern(
                code=f"undisclosed_{expected.value}",
                category=ConcernCategory.UNDISCLOSED,
                severity=severity,
                title=f"Requests {group} access but discloses no {expected.value.replace('_', ' ')} data",
                detail=(
                    f"The app can access {group.lower()}, yet its Data Safety section "
                    f"lists nothing under {expected.value.replace('_', ' ')}."
                ),
                evidence=[
                    p.description for p in app.permissions if p.group == group
                ][:4],
            )


# --------------------------------------------------------------------------
# Rules: transparency
# --------------------------------------------------------------------------


@rule
def declares_nothing_but_asks_plenty(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    dangerous = _dangerous_count(app)
    if app.declared_no_collection and dangerous >= 5:
        yield Concern(
            code="declares_nothing_but_asks_plenty",
            category=ConcernCategory.TRANSPARENCY,
            severity=Severity.CRITICAL,
            title="Claims to collect no data while requesting sensitive permissions",
            detail=(
                f"Declares it collects no user data at all, yet requests {dangerous} "
                "sensitive permissions. The two accounts cannot both be complete."
            ),
            evidence=sorted({p.group for p in app.permissions if p.is_dangerous}),
        )


# --------------------------------------------------------------------------
# Rules: permission footprint (peer-relative)
# --------------------------------------------------------------------------


@rule
def excessive_permissions_for_peers(app: ScrapedApp, baseline: CorpusBaseline) -> Iterator[Concern]:
    """
    Absolute permission counts punish complex apps unfairly -- a maps app
    needing location is not a finding. Compare against apps of the same genre.
    """
    dangerous = _dangerous_count(app)
    expected, compared_to = baseline.expected_dangerous(
        app.metadata.category, app.metadata.country
    )
    if expected <= 0:
        return

    ratio = dangerous / expected
    if ratio >= 1.5:
        severity = Severity.HIGH
    elif ratio >= 1.25:
        severity = Severity.MEDIUM
    else:
        return

    yield Concern(
        code="excessive_permissions_for_peers",
        category=ConcernCategory.PERMISSIONS,
        severity=severity,
        title=f"Requests {ratio:.1f}x more sensitive permissions than comparable apps",
        detail=(
            f"{dangerous} sensitive permissions, versus a median of {expected:.0f} "
            f"across {compared_to}."
        ),
        evidence=sorted({p.group for p in app.permissions if p.is_dangerous}),
    )


@rule
def sms_access(app: ScrapedApp, _: CorpusBaseline) -> Iterator[Concern]:
    if any(p.group == "SMS" for p in app.permissions):
        yield Concern(
            code="sms_access",
            category=ConcernCategory.PERMISSIONS,
            severity=Severity.MEDIUM,
            title="Can read your SMS messages",
            detail=(
                "SMS access exposes one-time passcodes and bank alerts. Android has "
                "provided narrower APIs for OTP autofill since 2019."
            ),
            evidence=[p.description for p in app.permissions if p.group == "SMS"][:4],
        )


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------


def evaluate_app(app: ScrapedApp, baseline: CorpusBaseline) -> AppAssessment:
    concerns: list[Concern] = []
    for rule_func in RULES:
        concerns.extend(rule_func(app, baseline))

    return AppAssessment(
        package_id=app.metadata.package_id,
        title=app.metadata.title,
        store_category=app.metadata.category,
        country=app.metadata.country,
        concerns=concerns,
    )


def evaluate_corpus(
    apps: Optional[list[ScrapedApp]] = None,
    country: Optional[str] = None,
) -> list[AppAssessment]:
    """
    Assess every app, ranked worst-first.

    Filtering by country happens BEFORE the baseline is built, so a
    single-region view compares apps only against peers from that same store.
    """
    if apps is None:
        from scraper import storage
        apps = storage.get_latest_snapshots()

    if country is not None:
        apps = [a for a in apps if a.metadata.country == country]

    baseline = CorpusBaseline.build(apps)
    assessments = [evaluate_app(app, baseline) for app in apps]
    assessments.sort(key=lambda a: (-a.points, a.title))
    return assessments


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def print_overview(assessments: list[AppAssessment]) -> None:
    print(f"{'app':28s} {'crit':>4s} {'high':>4s} {'med':>4s} {'low':>4s} {'rank pts':>9s}")
    print("-" * 60)
    for a in assessments:
        print(
            f"{a.title[:27]:28s} "
            f"{a.count(Severity.CRITICAL):4d} {a.count(Severity.HIGH):4d} "
            f"{a.count(Severity.MEDIUM):4d} {a.count(Severity.LOW):4d} "
            f"{a.points:9d}"
        )


def print_detail(assessment: AppAssessment) -> None:
    print("\n" + "=" * 74)
    print(f"{assessment.title}  ({assessment.package_id})")
    print(f"{assessment.store_category} -- {len(assessment.concerns)} concern(s)")
    print("=" * 74)

    if not assessment.concerns:
        print("  No concerns raised.")
        return

    for category, concerns in assessment.by_category():
        print(f"\n  {category.value.upper()}")
        for c in concerns:
            print(f"    [{c.severity.label:8s}] {c.title}")
            print(f"               {c.detail}")
            if c.evidence:
                print(f"               evidence: {_fmt(c.evidence, limit=8)}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Rank apps by specific privacy concerns.")
    parser.add_argument("--app", help="Show full detail for one package id.")
    parser.add_argument("--top", type=int, help="Show full detail for the worst N apps.")
    parser.add_argument(
        "--category", help="Only show concerns in one category, e.g. 'Third-party sharing'."
    )
    parser.add_argument(
        "--country",
        help="Only assess apps scraped from this store region, e.g. 'in'. "
             "Peer baselines are rebuilt from just that region.",
    )
    parser.add_argument(
        "--html",
        metavar="PATH",
        help="Write a standalone HTML report to PATH instead of printing.",
    )
    args = parser.parse_args(argv)

    assessments = evaluate_corpus(country=args.country)
    if not assessments:
        if args.country:
            print(f"no apps scraped from region '{args.country}'")
        else:
            print("no apps in the database -- run: python -m scraper.run_scraper")
        return 1

    if args.category:
        valid = {c.value.lower(): c for c in ConcernCategory}
        target = valid.get(args.category.strip().lower())
        if target is None:
            print(f"unknown category: {args.category}")
            print("valid: " + ", ".join(repr(c.value) for c in ConcernCategory))
            return 1
        assessments = [
            AppAssessment(
                package_id=a.package_id,
                title=a.title,
                store_category=a.store_category,
                country=a.country,
                concerns=[c for c in a.concerns if c.category is target],
            )
            for a in assessments
        ]
        assessments = sorted(
            (a for a in assessments if a.concerns),
            key=lambda a: (-a.points, a.title),
        )

    if args.html:
        from engine.report import write_report

        path = write_report(assessments, args.html, region=args.country)
        print(f"wrote {path}")
        return 0

    if args.app:
        match = next((a for a in assessments if a.package_id == args.app), None)
        if match is None:
            print(f"not found: {args.app}")
            return 1
        print_detail(match)
        return 0

    print_overview(assessments)
    if args.top:
        for assessment in assessments[: args.top]:
            print_detail(assessment)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
