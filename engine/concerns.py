"""
Concern vocabulary for the Minimize rule engine.

The output of this project is deliberately NOT a single opaque privacy score.
A score of "68/100" tells a user nothing actionable and can't be argued with.
Instead every rule emits a Concern: a named, categorised, severity-ranked
statement about one specific thing an app does, carrying the evidence that
triggered it.

That means every line of output can be traced back to a rule and to the
scraped rows that fired it -- which is also why this project doesn't need
SHAP: the explanation IS the output.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, IntEnum


class Severity(IntEnum):
    """Ordered so concerns sort by severity descending with a plain sort()."""
    CRITICAL = 4
    HIGH = 3
    MEDIUM = 2
    LOW = 1

    @property
    def label(self) -> str:
        return self.name

    @property
    def points(self) -> int:
        """
        Weight used ONLY to rank apps against each other. Deliberately
        super-linear: one CRITICAL should outrank a pile of LOWs, because
        "shares your precise location" is not offset by good hygiene elsewhere.
        """
        return {Severity.CRITICAL: 8, Severity.HIGH: 4, Severity.MEDIUM: 2, Severity.LOW: 1}[self]


class ConcernCategory(str, Enum):
    """Groups concerns into themes a user can reason about."""
    SHARING = "Third-party sharing"
    SENSITIVE_DATA = "Sensitive data collection"
    UNDISCLOSED = "Undisclosed access"
    SECURITY = "Security practices"
    PERMISSIONS = "Permission footprint"
    TRANSPARENCY = "Transparency"


# Display order for grouped output: worst themes first.
CATEGORY_ORDER = [
    ConcernCategory.SHARING,
    ConcernCategory.SECURITY,
    ConcernCategory.SENSITIVE_DATA,
    ConcernCategory.UNDISCLOSED,
    ConcernCategory.TRANSPARENCY,
    ConcernCategory.PERMISSIONS,
]


@dataclass
class Concern:
    """One specific, evidenced statement about one app."""
    code: str                      # stable slug, e.g. "shares_precise_location"
    category: ConcernCategory
    severity: Severity
    title: str                     # short headline
    detail: str                    # one sentence a non-technical user can read
    evidence: list[str] = field(default_factory=list)  # the rows that fired it

    def sort_key(self) -> tuple:
        # severity desc, then category display order, then code for stability
        return (-self.severity, CATEGORY_ORDER.index(self.category), self.code)


@dataclass
class AppAssessment:
    """All concerns raised for one app, ranked."""
    package_id: str
    title: str
    store_category: str
    country: str = ""  # store region the snapshot came from
    concerns: list[Concern] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.concerns.sort(key=lambda c: c.sort_key())

    @property
    def points(self) -> int:
        """Ranking weight only -- not a score, and not on a 0-100 scale."""
        return sum(c.severity.points for c in self.concerns)

    def count(self, severity: Severity) -> int:
        return sum(1 for c in self.concerns if c.severity is severity)

    def by_category(self) -> list[tuple[ConcernCategory, list[Concern]]]:
        grouped = []
        for category in CATEGORY_ORDER:
            matching = [c for c in self.concerns if c.category is category]
            if matching:
                grouped.append((category, matching))
        return grouped
