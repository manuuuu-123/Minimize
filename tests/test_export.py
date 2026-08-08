"""
Tests for the dataset export.

The export is what makes the corpus usable outside this repo, so the things
worth asserting are the ones a downstream consumer would be broken by:
stable columns, tri-state values that survive as null rather than false, and
purposes that don't get shredded by the CSV writer.
"""

import csv
import json

from engine.export import (
    APP_FIELDS,
    CONCERN_FIELDS,
    DISCLOSURE_FIELDS,
    build_dataset,
    parse_installs,
    to_json,
    write_csvs,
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


def app(package_id="com.example", data_safety=None, **kw):
    return ScrapedApp(
        metadata=AppMetadata(
            package_id=package_id, title="Example", category="Shopping",
            description="d", installs="1,000,000+", rating=4.1,
            developer="Dev", country="in",
        ),
        permissions=[PermissionEntry(group="Location", description="gps", is_dangerous=True)],
        data_safety=data_safety or [],
        **kw,
    )


AD_ENTRY = DataSafetyEntry(
    category=DataSafetyCategory.LOCATION,
    data_type="Precise location",
    is_shared=True,
    purpose=PURPOSE_SEPARATOR.join(
        ["App functionality", "Fraud prevention, security, and compliance"]
    ),
    is_optional=True,
)


class TestParseInstalls:
    def test_strips_formatting(self):
        assert parse_installs("1,000,000,000+") == 1000000000

    def test_missing_is_none_not_zero(self):
        assert parse_installs(None) is None
        assert parse_installs("") is None


class TestBuildDataset:
    def test_three_tables_at_their_own_grain(self):
        ds = build_dataset([app(data_safety=[AD_ENTRY])])
        assert len(ds.apps) == 1
        assert len(ds.disclosures) == 1
        assert ds.counts()["apps"] == 1

    def test_app_row_has_the_declared_columns(self):
        ds = build_dataset([app()])
        assert set(ds.apps[0]) == set(APP_FIELDS)

    def test_disclosure_row_has_the_declared_columns(self):
        ds = build_dataset([app(data_safety=[AD_ENTRY])])
        assert set(ds.disclosures[0]) == set(DISCLOSURE_FIELDS)

    def test_concern_row_has_the_declared_columns(self):
        ds = build_dataset([app(data_safety=[AD_ENTRY])])
        assert ds.concerns, "expected the shared-location rule to fire"
        assert set(ds.concerns[0]) == set(CONCERN_FIELDS)

    def test_optional_count_ignores_unresolved_rows(self):
        """None means unresolved and must not be counted as 'not optional'."""
        unresolved = DataSafetyEntry(
            category=DataSafetyCategory.LOCATION, data_type="Precise location"
        )
        ds = build_dataset([app(data_safety=[AD_ENTRY, unresolved])])
        assert ds.apps[0]["optional_count"] == 1

    def test_apps_are_ranked_worst_first(self):
        ds = build_dataset([
            app("com.clean"),
            app("com.bad", data_safety=[AD_ENTRY]),
        ])
        assert ds.apps[0]["package_id"] == "com.bad"


class TestJson:
    def test_is_valid_json_with_a_schema_version(self):
        payload = json.loads(to_json(build_dataset([app(data_safety=[AD_ENTRY])])))
        assert payload["schema_version"] >= 1
        assert set(payload) >= {"counts", "notes", "apps", "disclosures", "concerns"}

    def test_tri_state_survives_as_null(self):
        unresolved = DataSafetyEntry(
            category=DataSafetyCategory.LOCATION, data_type="Precise location"
        )
        payload = json.loads(to_json(build_dataset([app(data_safety=[unresolved])])))
        assert payload["disclosures"][0]["is_optional"] is None

    def test_security_tri_state_survives_as_null(self):
        payload = json.loads(to_json(build_dataset([app()])))
        assert payload["apps"][0]["can_request_deletion"] is None

    def test_notes_say_rank_weight_is_not_a_score(self):
        payload = json.loads(to_json(build_dataset([app()])))
        assert "not a score" in payload["notes"]["rank_weight"].lower()


class TestCsv:
    def test_writes_three_files(self, tmp_path):
        paths = write_csvs(build_dataset([app(data_safety=[AD_ENTRY])]), tmp_path)
        assert {p.name for p in paths} == {"apps.csv", "disclosures.csv", "concerns.csv"}

    def test_comma_bearing_purpose_survives_a_csv_round_trip(self, tmp_path):
        """
        "Fraud prevention, security, and compliance" contains commas, so an
        unquoted writer would split one purpose across two columns.
        """
        write_csvs(build_dataset([app(data_safety=[AD_ENTRY])]), tmp_path)
        with (tmp_path / "disclosures.csv").open(newline="", encoding="utf-8") as fh:
            row = next(iter(csv.DictReader(fh)))
        assert row["purposes"] == (
            "App functionality; Fraud prevention, security, and compliance"
        )

    def test_header_matches_the_declared_field_order(self, tmp_path):
        write_csvs(build_dataset([app()]), tmp_path)
        with (tmp_path / "apps.csv").open(newline="", encoding="utf-8") as fh:
            assert next(csv.reader(fh)) == APP_FIELDS

    def test_creates_missing_directories(self, tmp_path):
        paths = write_csvs(build_dataset([app()]), tmp_path / "deep" / "nested")
        assert all(p.exists() for p in paths)
