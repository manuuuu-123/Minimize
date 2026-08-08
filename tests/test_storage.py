"""
Tests for the persistence layer.

Runs against a throwaway SQLite file per test, so nothing here can touch
data/minimize.db. The focus is the two properties the schema exists to
guarantee: snapshots are immutable, and tri-state fields survive a round trip
without collapsing into booleans.
"""

from datetime import datetime

import pytest

from scraper import storage

T1 = datetime(2026, 1, 1, 12, 0, 0)
T2 = datetime(2026, 6, 1, 12, 0, 0)
from scraper.models import (
    PURPOSE_SEPARATOR,
    AppMetadata,
    DataSafetyCategory,
    DataSafetyEntry,
    PermissionEntry,
    ScrapedApp,
    SecurityPractices,
)


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Fresh database per test, with the module-level engine cache reset."""
    url = f"sqlite:///{(tmp_path / 'test.db').as_posix()}"
    monkeypatch.setattr(storage, "_engine", None)
    monkeypatch.setattr(storage, "_SessionFactory", None)
    monkeypatch.setenv("DATABASE_URL", url)
    storage.init_db(url)
    yield url
    storage._engine = None
    storage._SessionFactory = None


def make_app(package_id="com.example", title="Example", data_safety=None, **kw):
    return ScrapedApp(
        metadata=AppMetadata(
            package_id=package_id, title=title, category="Shopping",
            description="d", country=kw.pop("country", "in"),
        ),
        permissions=[PermissionEntry(group="Location", description="gps", is_dangerous=True)],
        data_safety=data_safety if data_safety is not None else [],
        **kw,
    )


class TestRoundTrip:
    def test_saves_and_reads_back(self, db):
        storage.save_app(make_app())
        loaded = storage.get_latest_snapshot("com.example")
        assert loaded is not None
        assert loaded.metadata.title == "Example"
        assert len(loaded.permissions) == 1

    def test_purposes_survive_the_round_trip(self, db):
        storage.save_app(make_app(data_safety=[
            DataSafetyEntry(
                category=DataSafetyCategory.LOCATION,
                data_type="Precise location",
                purpose=PURPOSE_SEPARATOR.join(
                    ["App functionality", "Fraud prevention, security, and compliance"]
                ),
                is_shared=True,
                is_optional=True,
            )
        ]))
        entry = storage.get_latest_snapshot("com.example").data_safety[0]
        # The separator has to survive a purpose that contains commas of its own.
        assert entry.purposes == [
            "App functionality",
            "Fraud prevention, security, and compliance",
        ]
        assert entry.has_purpose("App functionality")
        assert entry.is_optional is True

    @pytest.mark.parametrize("value", [True, False, None])
    def test_is_optional_is_tri_state_in_the_database(self, db, value):
        """
        None must come back as None. If the column collapsed it to False, a row
        we never resolved would read as 'the developer declared this mandatory'.
        """
        storage.save_app(make_app(data_safety=[
            DataSafetyEntry(
                category=DataSafetyCategory.LOCATION,
                data_type="Precise location",
                is_optional=value,
            )
        ]))
        assert storage.get_latest_snapshot("com.example").data_safety[0].is_optional is value

    @pytest.mark.parametrize("value", [True, False, None])
    def test_security_fields_are_tri_state(self, db, value):
        storage.save_app(make_app(
            security_practices=SecurityPractices(can_request_deletion=value)
        ))
        loaded = storage.get_latest_snapshot("com.example")
        assert loaded.security_practices.can_request_deletion is value

    def test_declared_no_collection_is_persisted(self, db):
        storage.save_app(make_app(declared_no_collection=True))
        assert storage.get_latest_snapshot("com.example").declared_no_collection is True


class TestSnapshotsAreImmutable:
    """
    Timestamps are passed explicitly here rather than letting them default.

    snapshots carries UNIQUE(package_id, scraped_at) to reject a re-scrape at
    the identical instant, and datetime.now() only advances every ~15.6ms on
    Windows -- so two back-to-back saves in a test land on the same value and
    trip the constraint. Real scrapes are seconds apart, but the tests should
    exercise the append behaviour rather than the clock.
    """

    def test_rescrape_appends_rather_than_overwrites(self, db):
        storage.save_app(make_app(title="Old", scraped_at=T1))
        storage.save_app(make_app(title="New", scraped_at=T2))
        history = storage.get_snapshots("com.example")
        assert [s.metadata.title for s in history] == ["Old", "New"]

    def test_latest_snapshot_is_the_newest(self, db):
        storage.save_app(make_app(title="Old", scraped_at=T1))
        storage.save_app(make_app(title="New", scraped_at=T2))
        assert storage.get_latest_snapshot("com.example").metadata.title == "New"

    def test_older_snapshot_saved_late_does_not_become_latest(self, db):
        storage.save_app(make_app(title="New", scraped_at=T2))
        storage.save_app(make_app(title="Old", scraped_at=T1))
        assert storage.get_latest_snapshot("com.example").metadata.title == "New"

    def test_latest_snapshots_returns_one_row_per_app(self, db):
        storage.save_app(make_app("com.a", title="A1", scraped_at=T1))
        storage.save_app(make_app("com.a", title="A2", scraped_at=T2))
        storage.save_app(make_app("com.b", title="B1", scraped_at=T1))
        latest = {s.metadata.package_id: s.metadata.title
                  for s in storage.get_latest_snapshots()}
        assert latest == {"com.a": "A2", "com.b": "B1"}


class TestQueries:
    def test_missing_app_returns_none(self, db):
        assert storage.get_latest_snapshot("com.nope") is None

    def test_has_scraped(self, db):
        assert storage.has_scraped("com.example") is False
        storage.save_app(make_app())
        assert storage.has_scraped("com.example") is True

    def test_stats_counts_rows(self, db):
        storage.save_app(make_app(data_safety=[
            DataSafetyEntry(category=DataSafetyCategory.LOCATION, data_type="Precise location")
        ]))
        s = storage.stats()
        assert s["apps"] == 1 and s["snapshots"] == 1
        assert s["permissions"] == 1 and s["data_safety_entries"] == 1

    def test_delete_removes_app_and_children(self, db):
        storage.save_app(make_app(data_safety=[
            DataSafetyEntry(category=DataSafetyCategory.LOCATION, data_type="Precise location")
        ]))
        assert storage.delete_app("com.example") is True
        assert storage.stats()["data_safety_entries"] == 0
        assert storage.delete_app("com.example") is False

    def test_unknown_category_value_does_not_break_a_read(self, db):
        """A row written by a newer enum must not blow up an older reader."""
        assert storage._safe_category("not_a_real_category") is DataSafetyCategory.OTHER
