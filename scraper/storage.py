"""
Persistence layer for Minimize.

Every scrape of an app is stored as an immutable *snapshot*, so we can answer
"when did this app start collecting precise location?" rather than only
"what does it collect right now". Nothing is ever overwritten by a re-scrape.

Schema (normalized, so the rule engine and feature extraction can filter in
SQL rather than unpacking JSON):

    apps                    one row per package_id -- stable identity
      |
      +-- snapshots         one row per scrape (metadata is versioned here,
            |               since title/rating/installs drift over time)
            +-- permissions
            +-- data_safety_entries

Backend is chosen by the DATABASE_URL env var and defaults to a local SQLite
file at data/minimize.db. psycopg2 is installed, so pointing this at Postgres
is a one-variable change -- no code edits:

    set DATABASE_URL=postgresql+psycopg2://user:pass@localhost/minimize

Manual run (creates tables, prints what's stored):
    python -m scraper.storage
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional, Sequence

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    func,
    select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    selectinload,
    sessionmaker,
)

from scraper.models import (
    AppMetadata,
    DataSafetyCategory,
    DataSafetyEntry,
    PermissionEntry,
    ScrapedApp,
    SecurityPractices,
)

# Repo root, so the default SQLite file lands in data/ no matter where the
# process was launched from.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "minimize.db"
DEFAULT_DATABASE_URL = f"sqlite:///{DEFAULT_DB_PATH.as_posix()}"


def _utcnow() -> datetime:
    """Naive UTC, matching the convention ScrapedApp.scraped_at already uses."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------
# ORM models
# --------------------------------------------------------------------------


class Base(DeclarativeBase):
    pass


class App(Base):
    """Stable identity row for one package. Mutable fields live on Snapshot."""

    __tablename__ = "apps"

    package_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    last_scraped_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    snapshots: Mapped[list["Snapshot"]] = relationship(
        back_populates="app",
        cascade="all, delete-orphan",
        order_by="Snapshot.scraped_at",
    )


class Snapshot(Base):
    """One scrape of one app at one point in time."""

    __tablename__ = "snapshots"
    __table_args__ = (
        # A re-scrape at the exact same microsecond would be a duplicate run.
        UniqueConstraint("package_id", "scraped_at", name="uq_snapshot_pkg_time"),
        Index("ix_snapshot_pkg_time", "package_id", "scraped_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    package_id: Mapped[str] = mapped_column(
        ForeignKey("apps.package_id", ondelete="CASCADE"), nullable=False
    )
    scraped_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)

    # --- versioned listing metadata (AppMetadata) ---
    title: Mapped[str] = mapped_column(String(512), default="")
    category: Mapped[str] = mapped_column(String(128), default="Unknown")
    description: Mapped[str] = mapped_column(Text, default="")
    installs: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    rating: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    developer: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    country: Mapped[str] = mapped_column(String(8), default="in")

    # --- what the Data Safety page explicitly declared ---
    # Without these, an empty data_safety child list is ambiguous: it could
    # mean the app declares no collection, or that we failed to read the page.
    declared_no_collection: Mapped[bool] = mapped_column(Boolean, default=False)
    declared_no_sharing: Mapped[bool] = mapped_column(Boolean, default=False)

    # --- security practices (1:1 with a snapshot, so flat columns rather
    # --- than a child table, matching how AppMetadata is flattened above).
    # Nullable on purpose: NULL means the developer said nothing, which is
    # not the same as declaring "no".
    encrypted_in_transit: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    can_request_deletion: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    independent_security_review: Mapped[bool] = mapped_column(Boolean, default=False)
    committed_to_families_policy: Mapped[bool] = mapped_column(Boolean, default=False)

    app: Mapped[App] = relationship(back_populates="snapshots")
    permissions: Mapped[list["Permission"]] = relationship(
        back_populates="snapshot", cascade="all, delete-orphan"
    )
    data_safety: Mapped[list["DataSafetyRow"]] = relationship(
        back_populates="snapshot", cascade="all, delete-orphan"
    )


class Permission(Base):
    """One declared Android permission, as of one snapshot."""

    __tablename__ = "permissions"
    __table_args__ = (Index("ix_permission_group", "permission_group"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # "group" is a reserved word in Postgres, so the column is renamed even
    # though the Python attribute stays `group` to match PermissionEntry.
    group: Mapped[str] = mapped_column("permission_group", String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    is_dangerous: Mapped[bool] = mapped_column(Boolean, default=False)

    snapshot: Mapped[Snapshot] = relationship(back_populates="permissions")


class DataSafetyRow(Base):
    """One disclosed data-collection item, as of one snapshot."""

    __tablename__ = "data_safety_entries"
    __table_args__ = (Index("ix_data_safety_category", "category"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Stored as the enum's string value rather than a DB-native enum type:
    # portable across SQLite/Postgres, and a new Play Store category won't
    # need a migration to land.
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    data_type: Mapped[str] = mapped_column(String(255), nullable=False)
    # Purposes joined by models.PURPOSE_SEPARATOR. 512 rather than 255: an
    # entry can carry all seven purposes, and one of them is 42 chars on its
    # own ("Fraud prevention, security, and compliance").
    purpose: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    is_shared: Mapped[bool] = mapped_column(Boolean, default=False)
    # Nullable for the same reason as the security columns above: NULL means
    # optionality was never resolved for this row, which is not the same as
    # the developer declaring the data mandatory.
    is_optional: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True, default=None)

    snapshot: Mapped[Snapshot] = relationship(back_populates="data_safety")


# --------------------------------------------------------------------------
# Engine / session plumbing
# --------------------------------------------------------------------------

_engine: Optional[Engine] = None
_SessionFactory: Optional[sessionmaker] = None


def get_database_url() -> str:
    return os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)


def get_engine(url: Optional[str] = None, echo: bool = False) -> Engine:
    """Process-wide engine, created on first use and cached."""
    global _engine, _SessionFactory
    if _engine is not None and url is None:
        return _engine

    url = url or get_database_url()
    if url.startswith("sqlite"):
        # SQLAlchemy won't create the directory for us; a missing data/ dir
        # otherwise surfaces as an opaque "unable to open database file".
        db_path = url.split("sqlite:///")[-1]
        if db_path and db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(url, echo=echo, future=True)

    if engine.dialect.name == "sqlite":
        # SQLite ignores foreign keys unless asked, which would silently
        # break the ON DELETE CASCADEs above.
        @event.listens_for(engine, "connect")
        def _fk_pragma(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    _engine = engine
    _SessionFactory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    return engine


def init_db(url: Optional[str] = None, echo: bool = False) -> Engine:
    """Create tables if they don't exist. Safe to call repeatedly."""
    engine = get_engine(url, echo=echo)
    Base.metadata.create_all(engine)
    return engine


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional session: commits on success, rolls back on error."""
    if _SessionFactory is None:
        init_db()
    assert _SessionFactory is not None
    session = _SessionFactory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# --------------------------------------------------------------------------
# ORM <-> Pydantic conversion
# --------------------------------------------------------------------------


def _to_orm(scraped: ScrapedApp) -> Snapshot:
    md = scraped.metadata
    return Snapshot(
        package_id=md.package_id,
        scraped_at=scraped.scraped_at,
        title=md.title,
        category=md.category,
        description=md.description,
        installs=md.installs,
        rating=md.rating,
        developer=md.developer,
        country=md.country,
        declared_no_collection=scraped.declared_no_collection,
        declared_no_sharing=scraped.declared_no_sharing,
        encrypted_in_transit=scraped.security_practices.encrypted_in_transit,
        can_request_deletion=scraped.security_practices.can_request_deletion,
        independent_security_review=scraped.security_practices.independent_security_review,
        committed_to_families_policy=scraped.security_practices.committed_to_families_policy,
        permissions=[
            Permission(
                group=p.group,
                description=p.description,
                is_dangerous=p.is_dangerous,
            )
            for p in scraped.permissions
        ],
        data_safety=[
            DataSafetyRow(
                category=d.category.value,
                data_type=d.data_type,
                purpose=d.purpose,
                is_shared=d.is_shared,
                is_optional=d.is_optional,
            )
            for d in scraped.data_safety
        ],
    )


def _safe_category(value: str) -> DataSafetyCategory:
    """A row written by an older/newer enum shouldn't blow up a read."""
    try:
        return DataSafetyCategory(value)
    except ValueError:
        return DataSafetyCategory.OTHER


def _to_pydantic(snapshot: Snapshot) -> ScrapedApp:
    return ScrapedApp(
        metadata=AppMetadata(
            package_id=snapshot.package_id,
            title=snapshot.title,
            category=snapshot.category,
            description=snapshot.description,
            installs=snapshot.installs,
            rating=snapshot.rating,
            developer=snapshot.developer,
            country=snapshot.country,
        ),
        permissions=[
            PermissionEntry(
                group=p.group,
                description=p.description,
                is_dangerous=p.is_dangerous,
            )
            for p in snapshot.permissions
        ],
        data_safety=[
            DataSafetyEntry(
                category=_safe_category(d.category),
                data_type=d.data_type,
                purpose=d.purpose,
                is_shared=d.is_shared,
                is_optional=d.is_optional,
            )
            for d in snapshot.data_safety
        ],
        declared_no_collection=snapshot.declared_no_collection,
        declared_no_sharing=snapshot.declared_no_sharing,
        security_practices=SecurityPractices(
            encrypted_in_transit=snapshot.encrypted_in_transit,
            can_request_deletion=snapshot.can_request_deletion,
            independent_security_review=snapshot.independent_security_review,
            committed_to_families_policy=snapshot.committed_to_families_policy,
        ),
        scraped_at=snapshot.scraped_at,
    )


# --------------------------------------------------------------------------
# Writes
# --------------------------------------------------------------------------


def save_app(scraped: ScrapedApp, session: Optional[Session] = None) -> int:
    """
    Persist one scrape as a new snapshot. Returns the snapshot id.
    Existing snapshots for this package are left untouched.
    """
    if session is None:
        with session_scope() as s:
            return save_app(scraped, session=s)

    package_id = scraped.metadata.package_id
    app = session.get(App, package_id)
    if app is None:
        app = App(
            package_id=package_id,
            first_seen_at=scraped.scraped_at,
            last_scraped_at=scraped.scraped_at,
        )
        session.add(app)
    elif scraped.scraped_at > app.last_scraped_at:
        app.last_scraped_at = scraped.scraped_at

    snapshot = _to_orm(scraped)
    session.add(snapshot)
    session.flush()  # populate snapshot.id before the caller sees it
    return snapshot.id


def save_apps(scraped_apps: Sequence[ScrapedApp]) -> list[int]:
    """Persist a batch in one transaction. All-or-nothing."""
    with session_scope() as session:
        return [save_app(s, session=session) for s in scraped_apps]


def delete_app(package_id: str) -> bool:
    """Remove an app and all of its snapshots. Returns False if not found."""
    with session_scope() as session:
        app = session.get(App, package_id)
        if app is None:
            return False
        session.delete(app)
        return True


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------


def _snapshot_query():
    return select(Snapshot).options(
        selectinload(Snapshot.permissions),
        selectinload(Snapshot.data_safety),
    )


def get_latest_snapshot(package_id: str) -> Optional[ScrapedApp]:
    """Most recent scrape of one app, or None if we've never scraped it."""
    with session_scope() as session:
        stmt = (
            _snapshot_query()
            .where(Snapshot.package_id == package_id)
            .order_by(Snapshot.scraped_at.desc(), Snapshot.id.desc())
            .limit(1)
        )
        snapshot = session.scalars(stmt).first()
        return _to_pydantic(snapshot) if snapshot else None


def get_snapshots(package_id: str, newest_first: bool = False) -> list[ScrapedApp]:
    """Full scrape history for one app, oldest first by default."""
    order = (
        (Snapshot.scraped_at.desc(), Snapshot.id.desc())
        if newest_first
        else (Snapshot.scraped_at.asc(), Snapshot.id.asc())
    )
    with session_scope() as session:
        stmt = _snapshot_query().where(Snapshot.package_id == package_id).order_by(*order)
        return [_to_pydantic(s) for s in session.scalars(stmt).all()]


def get_latest_snapshots() -> list[ScrapedApp]:
    """
    Most recent scrape of every app -- the working dataset for the rule engine
    and feature extraction.
    """
    with session_scope() as session:
        latest = (
            select(
                Snapshot.package_id,
                func.max(Snapshot.scraped_at).label("scraped_at"),
            )
            .group_by(Snapshot.package_id)
            .subquery()
        )
        stmt = (
            _snapshot_query()
            .join(
                latest,
                (Snapshot.package_id == latest.c.package_id)
                & (Snapshot.scraped_at == latest.c.scraped_at),
            )
            .order_by(Snapshot.package_id)
        )
        return [_to_pydantic(s) for s in session.scalars(stmt).unique().all()]


def list_packages() -> list[str]:
    """Every package_id we've ever scraped."""
    with session_scope() as session:
        return list(session.scalars(select(App.package_id).order_by(App.package_id)).all())


def has_scraped(package_id: str, since: Optional[datetime] = None) -> bool:
    """
    True if we already have a snapshot for this app (optionally, one newer
    than `since`). Lets run_scraper skip recently-scraped apps instead of
    re-hitting the Play Store.
    """
    with session_scope() as session:
        stmt = (
            select(func.count())
            .select_from(Snapshot)
            .where(Snapshot.package_id == package_id)
        )
        if since is not None:
            stmt = stmt.where(Snapshot.scraped_at >= since)
        return (session.scalar(stmt) or 0) > 0


def stats() -> dict[str, int]:
    """Row counts, for sanity-checking a scrape run."""
    with session_scope() as session:
        return {
            "apps": session.scalar(select(func.count()).select_from(App)) or 0,
            "snapshots": session.scalar(select(func.count()).select_from(Snapshot)) or 0,
            "permissions": session.scalar(select(func.count()).select_from(Permission)) or 0,
            "data_safety_entries": (
                session.scalar(select(func.count()).select_from(DataSafetyRow)) or 0
            ),
        }


if __name__ == "__main__":
    init_db()
    print(f"database: {get_database_url()}")
    for key, value in stats().items():
        print(f"  {key:22s} {value}")

    packages = list_packages()
    if packages:
        print(f"\npackages ({len(packages)}):")
        for pkg in packages:
            latest = get_latest_snapshot(pkg)
            if latest is None:
                continue
            print(
                f"  {pkg:35s} {latest.scraped_at:%Y-%m-%d %H:%M}  "
                f"{len(latest.permissions)} perms, "
                f"{len(latest.data_safety)} data-safety"
            )
