"""
Pydantic schemas for Minimize.
These define the shape of data we scrape and store — every other file
(scraper, storage, rule engine) depends on these being correct.
"""

from __future__ import annotations
from datetime import datetime
from enum import Enum
from typing import Optional
from pydantic import BaseModel, Field


class PermissionEntry(BaseModel):
    """A single Android permission declared by an app."""
    group: str = Field(..., description="Permission group as reported by the store, e.g. 'Location', 'Camera'")
    description: str = Field(..., description="Human-readable description, e.g. 'precise location (GPS and network-based)'")
    is_dangerous: bool = Field(
        default=False,
        description="Whether this permission's group is sensitive/dangerous-tier"
    )


class DataSafetyCategory(str, Enum):
    """Top-level categories used in the Play Store's Data Safety section."""
    LOCATION = "location"
    PERSONAL_INFO = "personal_info"
    FINANCIAL_INFO = "financial_info"
    HEALTH_FITNESS = "health_fitness"
    MESSAGES = "messages"
    PHOTOS_VIDEOS = "photos_videos"
    AUDIO_FILES = "audio_files"
    FILES_DOCS = "files_docs"
    CALENDAR = "calendar"
    CONTACTS = "contacts"
    APP_ACTIVITY = "app_activity"
    WEB_BROWSING = "web_browsing"
    APP_INFO_PERFORMANCE = "app_info_performance"
    DEVICE_OR_OTHER_IDS = "device_or_other_ids"
    OTHER = "other"


class DataSafetyEntry(BaseModel):
    """One disclosed data-collection item from the Play Store Data Safety modal."""
    category: DataSafetyCategory
    data_type: str = Field(..., description="Specific data type disclosed, e.g. 'Precise location'")
    purpose: Optional[str] = Field(None, description="Stated purpose, e.g. 'App functionality', 'Analytics'")
    is_shared: bool = Field(default=False, description="Shared with third parties, not just collected")
    is_optional: bool = Field(default=False, description="Whether the user can opt out")


class SecurityPractices(BaseModel):
    """
    The "Security practices" block of the Data Safety page.

    The two main fields are deliberately tri-state: None means the developer
    said nothing, which is NOT the same as declaring "no". Collapsing the two
    into a bool would invent reassurance the page never gave.
    """
    encrypted_in_transit: Optional[bool] = Field(
        None, description="True: 'Data is encrypted in transit'. False: 'Data isn't encrypted'. None: not stated."
    )
    can_request_deletion: Optional[bool] = Field(
        None, description="True: 'You can request that data be deleted'. False: 'Data can't be deleted'. None: not stated."
    )
    independent_security_review: bool = Field(
        default=False, description="Developer claims an independent security review"
    )
    committed_to_families_policy: bool = Field(
        default=False, description="Developer committed to follow the Play Families Policy"
    )


class AppMetadata(BaseModel):
    """Core Play Store listing metadata for one app."""
    package_id: str = Field(..., description="e.g. 'com.whatsapp'")
    title: str
    category: str = Field(..., description="Play Store category, e.g. 'Communication'")
    description: str
    installs: Optional[str] = Field(None, description="Raw install count string, e.g. '1,000,000,000+'")
    rating: Optional[float] = None
    developer: Optional[str] = None
    country: str = Field(default="in", description="Store region the data was scraped from")


class ScrapedApp(BaseModel):
    """Full snapshot of one app: metadata + permissions + data safety, at a point in time."""
    metadata: AppMetadata
    permissions: list[PermissionEntry] = Field(default_factory=list)
    data_safety: list[DataSafetyEntry] = Field(default_factory=list)

    # An empty data_safety list is meaningless on its own -- it could mean the
    # app declares no collection, or that the page never rendered. These record
    # what the page explicitly *said*, so the two are never confused.
    declared_no_collection: bool = Field(
        default=False, description="Page showed 'No data collected' -- app declares it collects nothing"
    )
    declared_no_sharing: bool = Field(
        default=False, description="Page showed 'No data shared with third parties'"
    )
    security_practices: SecurityPractices = Field(default_factory=SecurityPractices)

    scraped_at: datetime = Field(default_factory=datetime.utcnow)