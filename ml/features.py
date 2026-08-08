"""
Feature extraction for the Minimize triage model.

THE PREDICTION PROBLEM
----------------------
Scraping an app has two halves with very different costs:

    cheap   metadata + permissions   google-play-scraper, ~1s, no browser
    costly  Data Safety disclosures  Playwright, ~6s, a Chromium process

Only the costly half can raise a CRITICAL concern. So the useful question is:
**from the cheap half alone, can we predict whether the costly half will find
something critical?** A model that can do that turns a 5,000-app scrape from
"run it for nine hours" into "run the cheap pass, then spend the browser
budget on the apps most likely to matter".

WHY THIS ISN'T CIRCULAR
-----------------------
Features here come exclusively from the store listing and the permission
manifest. The label comes from the Data Safety page. They are two independent
accounts written by the same developer for different audiences -- the same
split the whole project is built on. Nothing in this module may read
`app.data_safety`, `declared_no_collection`, or `security_practices`; those
are all label-side, and using them would leak the answer into the question.

This module deliberately has no numpy/sklearn import, so feature extraction
stays testable without the ML extras installed.
"""

from __future__ import annotations

import math
import re
from typing import Any

from scraper.models import ScrapedApp

# Permission groups worth their own indicator. Chosen because each maps to a
# distinct Data Safety category, not because they scored well -- picking
# features by looking at the labels is how a 50-row dataset gets overfit.
PERMISSION_INDICATORS = [
    "Location",
    "Contacts",
    "SMS",
    "Camera",
    "Microphone",
    "Phone",
    "Storage",
    "Calendar",
]

# 19 store genres across 50 apps means one-hot encoding would add 19 columns
# with a median of 2 apps each. These buckets group by what an app plausibly
# needs rather than by how the store files it.
GENRE_BUCKETS: dict[str, str] = {
    "Shopping": "commerce",
    "Food & Drink": "commerce",
    "Travel & Local": "commerce",
    "Finance": "finance",
    "Business": "finance",
    "Social": "social",
    "Communication": "social",
    "Dating": "social",
    "Maps & Navigation": "mobility",
    "Medical": "health",
    "Health & Fitness": "health",
    "Music & Audio": "media",
    "Video Players & Editors": "media",
    "Entertainment": "media",
    "News & Magazines": "media",
    "Action": "media",
    "Board": "media",
}
GENRE_BUCKET_NAMES = ["commerce", "finance", "social", "mobility", "health", "media", "other"]

# Listing copy that hints at data practices. Matched on the description the
# developer wrote, which is listing-side and so stays on the feature side.
DESCRIPTION_PATTERNS: dict[str, str] = {
    "desc_mentions_ads": r"\bad(s|vertis\w*)\b",
    "desc_mentions_partners": r"\b(partner|third[- ]party|affiliate)s?\b",
    "desc_mentions_personalisation": r"\bpersonali[sz]\w*\b",
    # "near you" / "near me" are how store listings usually phrase location
    # without using the word, so matching only "nearby" misses most of them.
    "desc_mentions_location": r"\b(location|gps|nearby|near (you|me)|track\w*)\b",
}

_COMPILED = {name: re.compile(p, re.IGNORECASE) for name, p in DESCRIPTION_PATTERNS.items()}


def genre_bucket(store_category: str) -> str:
    return GENRE_BUCKETS.get(store_category, "other")


def parse_installs(raw: str | None) -> int | None:
    """'1,000,000,000+' -> 1000000000."""
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    return int(digits) if digits else None


def extract(app: ScrapedApp) -> dict[str, Any]:
    """
    One app -> one flat feature dict.

    Reads app.metadata and app.permissions only. See the module docstring for
    why touching app.data_safety here would invalidate the whole exercise.
    """
    md = app.metadata
    groups = {p.group for p in app.permissions}
    description = md.description or ""

    features: dict[str, Any] = {
        "permission_count": len(app.permissions),
        "dangerous_permission_count": sum(1 for p in app.permissions if p.is_dangerous),
        "distinct_permission_groups": len(groups),
    }

    for group in PERMISSION_INDICATORS:
        features[f"perm_{group.lower().replace(' ', '_')}"] = int(group in groups)

    installs = parse_installs(md.installs)
    # log10: install counts span 10^4 to 10^9, so the raw number would let one
    # billion-install app dominate the scale entirely.
    features["log_installs"] = math.log10(installs) if installs else 0.0
    features["has_installs"] = int(installs is not None)
    features["rating"] = md.rating if md.rating is not None else 0.0
    features["has_rating"] = int(md.rating is not None)
    features["description_length"] = len(description)

    for name, pattern in _COMPILED.items():
        features[name] = int(bool(pattern.search(description)))

    bucket = genre_bucket(md.category)
    for candidate in GENRE_BUCKET_NAMES:
        features[f"genre_{candidate}"] = int(bucket == candidate)

    return features


def feature_names() -> list[str]:
    """Stable column order, so a saved model and a fresh extract agree."""
    names = ["permission_count", "dangerous_permission_count", "distinct_permission_groups"]
    names += [f"perm_{g.lower().replace(' ', '_')}" for g in PERMISSION_INDICATORS]
    names += ["log_installs", "has_installs", "rating", "has_rating", "description_length"]
    names += list(DESCRIPTION_PATTERNS)
    names += [f"genre_{b}" for b in GENRE_BUCKET_NAMES]
    return names


def to_vector(app: ScrapedApp) -> list[float]:
    """Feature dict -> ordered numeric row."""
    features = extract(app)
    return [float(features[name]) for name in feature_names()]
