"""
Fetches core Play Store listing metadata + declared permissions for one app,
using the unofficial google-play-scraper library.
"""

from google_play_scraper import app as gplay_app
from google_play_scraper import permissions as gplay_permissions
import tenacity

from scraper.models import AppMetadata, PermissionEntry

# Permission GROUPS Android treats as sensitive/dangerous-tier.
# The scraper returns group names like "Location", "Camera" rather than raw
# Android constants, so we classify sensitivity at the group level.
DANGEROUS_GROUPS = {
    "Contacts",
    "Location",
    "SMS",
    "Phone",
    "Photos/Media/Files",
    "Storage",
    "Camera",
    "Microphone",
    "Calendar",
    "Device ID & call information",
    "Identity",
}


@tenacity.retry(
    stop=tenacity.stop_after_attempt(3),
    wait=tenacity.wait_exponential(multiplier=1, min=2, max=10),
    reraise=True,
)
def _fetch_raw(package_id: str, country: str = "in"):
    """Low-level fetch, retried on transient failures (timeouts, rate limits)."""
    details = gplay_app(package_id, lang="en", country=country)
    perms_raw = gplay_permissions(package_id, lang="en", country=country)
    return details, perms_raw


def fetch_app_metadata(package_id: str, country: str = "in") -> tuple[AppMetadata, list[PermissionEntry]]:
    """
    Fetch and parse metadata + permissions for one app.
    Returns (AppMetadata, list[PermissionEntry]).
    """
    details, perms_raw = _fetch_raw(package_id, country)

    metadata = AppMetadata(
        package_id=package_id,
        title=details.get("title", ""),
        category=details.get("genre", "Unknown"),
        description=details.get("description", ""),
        installs=details.get("installs"),
        rating=details.get("score"),
        developer=details.get("developer"),
        country=country,
    )

    permissions = []
    # perms_raw is a dict: {"Location": ["precise location...", ...], "Camera": [...], ...}
    for group, descriptions in perms_raw.items():
        for desc in descriptions:
            permissions.append(
                PermissionEntry(
                    group=group,
                    description=desc,
                    is_dangerous=group in DANGEROUS_GROUPS,
                )
            )

    return metadata, permissions