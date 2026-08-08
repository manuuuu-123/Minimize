"""
Tests for the corpus statistics.

Aggregates are easy to get subtly wrong in ways that still render, so these
assert the two distinctions the numbers depend on: counting APPS rather than
rows where the headline says apps, and excluding unresolved tri-state values
from percentages instead of silently counting them as false.
"""

from engine.aggregate import BASELINE_PURPOSES, compute, render
from scraper.models import (
    PURPOSE_SEPARATOR,
    AppMetadata,
    DataSafetyCategory,
    DataSafetyEntry,
    PermissionEntry,
    ScrapedApp,
    SecurityPractices,
)


def entry(data_type, shared=False, purposes=None, optional=None,
          category=DataSafetyCategory.PERSONAL_INFO):
    return DataSafetyEntry(
        category=category, data_type=data_type, is_shared=shared,
        purpose=PURPOSE_SEPARATOR.join(purposes) if purposes else None,
        is_optional=optional,
    )


def app(package_id="com.example", category="Shopping", data_safety=None, security=None):
    return ScrapedApp(
        metadata=AppMetadata(
            package_id=package_id, title=package_id, category=category,
            description="d", country="in",
        ),
        permissions=[PermissionEntry(group="Location", description="gps", is_dangerous=True)],
        data_safety=data_safety or [],
        security_practices=security or SecurityPractices(),
    )


class TestCorpusSummary:
    def test_empty_corpus_returns_nothing(self):
        assert compute([]) == {}

    def test_counts_apps_and_rows_separately(self):
        stats = compute([
            app("com.a", data_safety=[entry("Name"), entry("Email address")]),
            app("com.b", data_safety=[entry("Name")]),
        ])
        assert stats["corpus"]["apps"] == 2
        assert stats["corpus"]["disclosure_rows"] == 3

    def test_apps_sharing_counts_apps_not_rows(self):
        """One app sharing five things is one app, not five."""
        stats = compute([
            app("com.a", data_safety=[entry(f"T{i}", shared=True) for i in range(5)]),
            app("com.b", data_safety=[entry("Name")]),
        ])
        assert stats["corpus"]["apps_sharing_anything"] == 1
        assert stats["corpus"]["shared_rows"] == 5

    def test_baseline_purposes_are_excluded_from_beyond_baseline(self):
        stats = compute([
            app("com.a", data_safety=[
                entry("Name", purposes=["App functionality"]),
                entry("Email address", purposes=["Advertising or marketing"]),
            ])
        ])
        assert stats["corpus"]["rows_beyond_baseline_purposes"] == 1

    def test_baseline_purpose_set_is_what_the_docstring_claims(self):
        assert "App functionality" in BASELINE_PURPOSES
        assert "Advertising or marketing" not in BASELINE_PURPOSES


class TestShareRates:
    def test_share_rate_is_relative_to_apps_that_disclose_it(self):
        """
        Two apps disclose Name, one shares it -> 50%, not 50% of the corpus.
        """
        stats = compute([
            app("com.a", data_safety=[entry("Name", shared=True)]),
            app("com.b", data_safety=[entry("Name")]),
            app("com.c", data_safety=[entry("Other info")]),
        ])
        row = next(r for r in stats["most_shared"] if r["data_type"] == "Name")
        assert row["apps_sharing"] == 1
        assert row["apps_disclosing"] == 2
        assert row["share_rate_pct"] == 50.0


class TestOptionality:
    def test_unresolved_rows_are_excluded_from_the_percentage(self):
        """
        Counting is_optional=None as 'required' would report data as mandatory
        on the strength of us never having looked.
        """
        # 6 resolved rows, to clear the >=5 threshold the module applies
        # before a percentage is meaningful at all.
        rows = [entry("Name", optional=False) for _ in range(6)]
        rows += [entry("Name") for _ in range(94)]  # unresolved
        stats = compute([app("com.a", data_safety=rows)])
        row = next(r for r in stats["most_often_mandatory"] if r["data_type"] == "Name")
        assert row["resolved"] == 6, "the 94 unresolved rows must not be counted"
        assert row["required_pct"] == 100.0

    def test_thin_data_types_are_suppressed(self):
        stats = compute([app("com.a", data_safety=[entry("Rare", optional=False)])])
        assert all(r["data_type"] != "Rare" for r in stats["most_often_mandatory"])


class TestSecurity:
    def test_unstated_is_counted_separately_from_no(self):
        stats = compute([
            app("com.a", security=SecurityPractices(can_request_deletion=False)),
            app("com.b", security=SecurityPractices()),  # unstated
        ])
        assert stats["security"]["no_deletion_path"] == 1
        assert stats["security"]["deletion_unstated"] == 1


class TestUninformativeRules:
    def test_flags_a_rule_that_fires_on_everything(self):
        """
        Every app here holds Location with no location disclosure, so the
        undisclosed_location rule fires on 100% of the corpus and separates
        nothing -- which is the whole point of the diagnostic.
        """
        apps = [app(f"com.a{i}", data_safety=[entry("Name")]) for i in range(10)]
        stats = compute(apps)
        codes = {r["code"] for r in stats["uninformative_rules"]}
        assert "undisclosed_location" in codes

    def test_a_selective_rule_is_not_flagged(self):
        apps = [app(f"com.a{i}", data_safety=[
            entry("Precise location", shared=True, category=DataSafetyCategory.LOCATION)
        ]) for i in range(10)]
        apps += [app(f"com.b{i}", data_safety=[
            entry("Name", category=DataSafetyCategory.LOCATION)
        ]) for i in range(10)]
        stats = compute(apps)
        codes = {r["code"] for r in stats["uninformative_rules"]}
        assert "shares_precise_location" not in codes


class TestRender:
    def test_empty_corpus_says_what_to_do(self):
        assert "run_scraper" in render({})

    def test_output_states_the_sample_is_not_representative(self):
        text = render(compute([app("com.a", data_safety=[entry("Name")])]))
        assert "not population estimates" in text

    def test_sections_are_present(self):
        text = render(compute([app("com.a", data_safety=[entry("Name", shared=True)])]))
        for heading in ["CORPUS STATISTICS", "MOST SHARED", "SECURITY PRACTICES"]:
            assert heading in text
