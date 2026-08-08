"""
Tests for the rule engine.

Rules are pure functions of (ScrapedApp, CorpusBaseline), which is what makes
them testable without a database or a network. Each test builds the smallest
app that should or should not trip one rule.
"""

import pytest

from engine.concerns import ConcernCategory, Severity
from engine.rules import (
    CorpusBaseline,
    advertising_purpose_breadth,
    collects_sensitive_for_advertising,
    evaluate_app,
    excessive_permissions_for_peers,
    irreversible_disclosure,
    mandatory_sensitive_data,
    no_encryption_in_transit,
    shares_precise_location,
    shares_sensitive_for_advertising,
    undisclosed_access,
)
from scraper.models import (
    PURPOSE_SEPARATOR,
    AppMetadata,
    DataSafetyCategory,
    DataSafetyEntry,
    PermissionEntry,
    ScrapedApp,
    SecurityPractices,
)


def entry(data_type, category=DataSafetyCategory.PERSONAL_INFO, shared=False,
          purposes=None, optional=None):
    return DataSafetyEntry(
        category=category,
        data_type=data_type,
        is_shared=shared,
        purpose=PURPOSE_SEPARATOR.join(purposes) if purposes else None,
        is_optional=optional,
    )


def app(package_id="com.example", category="Shopping", country="in",
        permissions=(), data_safety=(), security=None, no_collection=False):
    return ScrapedApp(
        metadata=AppMetadata(
            package_id=package_id,
            title="Example",
            category=category,
            description="",
            country=country,
        ),
        permissions=[
            PermissionEntry(group=g, description=f"{g} desc", is_dangerous=True)
            for g in permissions
        ],
        data_safety=list(data_safety),
        declared_no_collection=no_collection,
        security_practices=security or SecurityPractices(),
    )


EMPTY_BASELINE = CorpusBaseline({}, {}, 0.0)


def codes(concerns):
    return {c.code for c in concerns}


# --------------------------------------------------------------------------
# Purpose-driven rules -- the ones the base scraper could not support
# --------------------------------------------------------------------------


class TestPurposeRules:
    def test_sensitive_shared_for_advertising_is_critical(self):
        a = app(data_safety=[
            entry("Precise location", DataSafetyCategory.LOCATION, shared=True,
                  purposes=["App functionality", "Advertising or marketing"]),
        ])
        found = list(shares_sensitive_for_advertising(a, EMPTY_BASELINE))
        assert len(found) == 1
        assert found[0].severity is Severity.CRITICAL
        assert found[0].category is ConcernCategory.SHARING

    def test_same_data_shared_without_advertising_does_not_fire(self):
        """Purpose is what separates a finding from a non-finding here."""
        a = app(data_safety=[
            entry("Precise location", DataSafetyCategory.LOCATION, shared=True,
                  purposes=["App functionality"]),
        ])
        assert list(shares_sensitive_for_advertising(a, EMPTY_BASELINE)) == []
        # ...but the purpose-blind rule still fires, as it should.
        assert len(list(shares_precise_location(a, EMPTY_BASELINE))) == 1

    def test_unresolved_purpose_does_not_fire(self):
        """purpose=None means we never read the panel, not 'no advertising'."""
        a = app(data_safety=[
            entry("Precise location", DataSafetyCategory.LOCATION, shared=True),
        ])
        assert list(shares_sensitive_for_advertising(a, EMPTY_BASELINE)) == []

    def test_non_sensitive_type_shared_for_advertising_does_not_fire(self):
        a = app(data_safety=[
            entry("Crash logs", shared=True, purposes=["Advertising or marketing"]),
        ])
        assert list(shares_sensitive_for_advertising(a, EMPTY_BASELINE)) == []

    def test_collected_for_advertising_ranks_below_shared(self):
        collected = app(data_safety=[
            entry("Health info", DataSafetyCategory.HEALTH_FITNESS,
                  purposes=["Advertising or marketing"]),
        ])
        shared = app(data_safety=[
            entry("Health info", DataSafetyCategory.HEALTH_FITNESS, shared=True,
                  purposes=["Advertising or marketing"]),
        ])
        c = list(collects_sensitive_for_advertising(collected, EMPTY_BASELINE))[0]
        s = list(shares_sensitive_for_advertising(shared, EMPTY_BASELINE))[0]
        assert s.severity > c.severity

    def test_advertising_breadth_needs_eight_types(self):
        def build(n):
            return app(data_safety=[
                entry(f"Type {i}", purposes=["Advertising or marketing"])
                for i in range(n)
            ])
        assert list(advertising_purpose_breadth(build(7), EMPTY_BASELINE)) == []
        assert len(list(advertising_purpose_breadth(build(8), EMPTY_BASELINE))) == 1


class TestMandatorySensitiveData:
    def test_fires_on_explicit_required_flags(self):
        a = app(data_safety=[
            entry("Precise location", optional=False),
            entry("Contacts", optional=False),
            entry("Health info", optional=False),
        ])
        assert len(list(mandatory_sensitive_data(a, EMPTY_BASELINE))) == 1

    def test_unresolved_optionality_is_not_treated_as_mandatory(self):
        """
        is_optional=None means the panel was never read. Counting it as
        mandatory would manufacture a finding out of a gap in our own scrape.
        """
        a = app(data_safety=[
            entry("Precise location"), entry("Contacts"), entry("Health info"),
        ])
        assert list(mandatory_sensitive_data(a, EMPTY_BASELINE)) == []

    def test_optional_data_does_not_fire(self):
        a = app(data_safety=[
            entry("Precise location", optional=True),
            entry("Contacts", optional=True),
            entry("Health info", optional=True),
        ])
        assert list(mandatory_sensitive_data(a, EMPTY_BASELINE)) == []

    def test_below_threshold_does_not_fire(self):
        a = app(data_safety=[
            entry("Precise location", optional=False), entry("Contacts", optional=False),
        ])
        assert list(mandatory_sensitive_data(a, EMPTY_BASELINE)) == []


# --------------------------------------------------------------------------
# Tri-state security handling
# --------------------------------------------------------------------------


class TestSecurityRules:
    @pytest.mark.parametrize(
        "value, should_fire", [(False, True), (True, False), (None, False)]
    )
    def test_encryption_rule_only_fires_on_explicit_false(self, value, should_fire):
        a = app(security=SecurityPractices(encrypted_in_transit=value))
        assert bool(list(no_encryption_in_transit(a, EMPTY_BASELINE))) is should_fire

    def test_irreversible_disclosure_needs_both_halves(self):
        shared = [entry("Name", shared=True)]
        no_delete = SecurityPractices(can_request_deletion=False)

        assert list(irreversible_disclosure(app(data_safety=shared), EMPTY_BASELINE)) == []
        assert list(irreversible_disclosure(app(security=no_delete), EMPTY_BASELINE)) == []
        both = app(data_safety=shared, security=no_delete)
        assert len(list(irreversible_disclosure(both, EMPTY_BASELINE))) == 1

    def test_compound_rule_outranks_its_parts(self):
        a = app(
            data_safety=[entry("Name", shared=True)],
            security=SecurityPractices(can_request_deletion=False),
        )
        compound = list(irreversible_disclosure(a, EMPTY_BASELINE))[0]
        assert compound.severity is Severity.CRITICAL


# --------------------------------------------------------------------------
# Undisclosed access -- the cross-source signal
# --------------------------------------------------------------------------


class TestUndisclosedAccess:
    def test_permission_without_matching_disclosure_fires(self):
        a = app(permissions=["Contacts"], data_safety=[entry("Name")])
        assert "undisclosed_contacts" in codes(undisclosed_access(a, EMPTY_BASELINE))

    def test_permission_with_matching_disclosure_is_silent(self):
        a = app(
            permissions=["Contacts"],
            data_safety=[entry("Contacts", DataSafetyCategory.CONTACTS)],
        )
        assert "undisclosed_contacts" not in codes(undisclosed_access(a, EMPTY_BASELINE))

    def test_no_permission_means_no_finding(self):
        assert list(undisclosed_access(app(), EMPTY_BASELINE)) == []


# --------------------------------------------------------------------------
# Peer-relative permission footprint, incl. region handling
# --------------------------------------------------------------------------


class TestCorpusBaseline:
    def test_genre_median_needs_min_peers(self):
        apps = [app(package_id=f"a{i}", permissions=["Location"]) for i in range(2)]
        baseline = CorpusBaseline.build(apps)
        # Two apps is below MIN_PEERS, so no per-genre entry exists.
        assert ("in", "Shopping") not in baseline.dangerous_median_by_genre

    def test_genre_median_is_used_once_there_are_enough_peers(self):
        apps = [app(package_id=f"a{i}", permissions=["Location"]) for i in range(3)]
        baseline = CorpusBaseline.build(apps)
        median, compared_to = baseline.expected_dangerous("Shopping", "in")
        assert median == 1
        assert "Shopping" in compared_to and "in" in compared_to

    def test_baselines_are_kept_separate_per_region(self):
        """
        An app is measured against peers from its OWN store. Pooling regions
        would report a regional permission difference as a fact about the app.
        """
        apps = [app(package_id=f"in{i}", country="in", permissions=["Location"])
                for i in range(3)]
        apps += [app(package_id=f"us{i}", country="us",
                     permissions=["Location", "Contacts", "SMS"]) for i in range(3)]
        baseline = CorpusBaseline.build(apps)
        assert baseline.expected_dangerous("Shopping", "in")[0] == 1
        assert baseline.expected_dangerous("Shopping", "us")[0] == 3

    def test_fallback_widens_and_says_so(self):
        apps = [app(package_id=f"a{i}", permissions=["Location"]) for i in range(3)]
        baseline = CorpusBaseline.build(apps)
        _, compared_to = baseline.expected_dangerous("Genre With No Peers", "in")
        assert "all 'in' store apps" in compared_to

    def test_cross_region_fallback_is_named(self):
        apps = [app(package_id=f"a{i}", permissions=["Location"]) for i in range(3)]
        baseline = CorpusBaseline.build(apps)
        _, compared_to = baseline.expected_dangerous("Shopping", "jp")
        assert "across regions" in compared_to


class TestExcessivePermissions:
    def test_app_at_the_median_is_not_a_finding(self):
        baseline = CorpusBaseline({("in", "Maps"): 4.0}, {"in": 4.0}, 4.0)
        a = app(category="Maps", permissions=["Location", "Camera", "SMS", "Contacts"])
        assert list(excessive_permissions_for_peers(a, baseline)) == []

    def test_well_above_median_is_high(self):
        baseline = CorpusBaseline({("in", "Maps"): 2.0}, {"in": 2.0}, 2.0)
        a = app(category="Maps",
                permissions=["Location", "Camera", "SMS", "Contacts", "Calendar"])
        found = list(excessive_permissions_for_peers(a, baseline))
        assert found and found[0].severity is Severity.HIGH


# --------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------


class TestEvaluateApp:
    def test_clean_app_raises_nothing(self):
        assessment = evaluate_app(app(no_collection=True), EMPTY_BASELINE)
        assert assessment.concerns == []
        assert assessment.points == 0

    def test_concerns_sort_by_severity_descending(self):
        a = app(
            permissions=["Contacts", "SMS"],
            data_safety=[
                entry("Precise location", DataSafetyCategory.LOCATION, shared=True,
                      purposes=["Advertising or marketing"]),
            ],
            security=SecurityPractices(can_request_deletion=False),
        )
        severities = [c.severity for c in evaluate_app(a, EMPTY_BASELINE).concerns]
        assert severities == sorted(severities, reverse=True)

    def test_points_are_superlinear(self):
        """One critical must outrank a pile of lows -- it isn't a 0-100 score."""
        assert Severity.CRITICAL.points > 4 * Severity.LOW.points

    def test_country_is_carried_onto_the_assessment(self):
        assessment = evaluate_app(app(country="us"), EMPTY_BASELINE)
        assert assessment.country == "us"
