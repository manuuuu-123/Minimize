"""
Tests for the Data Safety text parsers.

Every fixture in this file is REAL text captured from a live Play Store page
(com.amazon.mShop.android.shopping, com.whatsapp), not invented. That matters:
the parsers exist to survive Google's actual formatting, and a fixture written
from memory would only prove the parser agrees with its author.
"""

import pytest

from scraper.data_safety_scraper import (
    DataSafetyPageError,
    _parse_data_safety_text,
    _parse_purpose_panel,
    _split_data_types,
)
from scraper.models import DataSafetyCategory


# --------------------------------------------------------------------------
# _split_data_types
# --------------------------------------------------------------------------


class TestSplitDataTypes:
    def test_two_items_joined_by_and(self):
        assert _split_data_types("User payment info and Purchase history") == [
            "User payment info",
            "Purchase history",
        ]

    def test_oxford_comma_list(self):
        assert _split_data_types("Email address, User IDs, and Phone number") == [
            "Email address",
            "User IDs",
            "Phone number",
        ]

    def test_single_item(self):
        assert _split_data_types("Health info") == ["Health info"]

    @pytest.mark.parametrize(
        "line, expected",
        [
            # Splitting naively on "and" invents types that aren't in Google's
            # taxonomy -- these two are the reason ATOMIC_DATA_TYPES exists.
            ("Race and ethnicity", ["Race and ethnicity"]),
            ("Files and docs", ["Files and docs"]),
            (
                "Race and ethnicity and Political or religious beliefs",
                ["Race and ethnicity", "Political or religious beliefs"],
            ),
        ],
    )
    def test_atomic_types_survive(self, line, expected):
        assert _split_data_types(line) == expected

    def test_blank_yields_nothing(self):
        assert _split_data_types("   ") == []


# --------------------------------------------------------------------------
# _parse_purpose_panel
#
# Collapsed panels arrive with newlines stripped; expanded ones keep them.
# Both forms are tested because the scraper reads whichever the page gives it.
# --------------------------------------------------------------------------

# Captured verbatim from com.amazon.mShop.android.shopping.
PANEL_SHARED_FINANCIAL = (
    "Data shared and for what purposeinfoUser payment infoApp functionality, "
    "Fraud prevention, security, and complianceOther financial infoApp functionality"
)

PANEL_COLLECTED_LOCATION = (
    "Data collected and for what purposeinfoApproximate location · OptionalApp "
    "functionality, Analytics, Advertising or marketingPrecise location · "
    "OptionalApp functionality, Analytics"
)

PANEL_COLLECTED_MIXED = (
    "Data collected and for what purposeinfoApp interactionsApp functionality, "
    "Analytics, Developer communications, Advertising or marketing, Fraud "
    "prevention, security, and compliance, PersonalizationIn-app search history · "
    "OptionalApp functionality, Analytics, Advertising or marketing, "
    "Personalization, Account management"
)

PANEL_EXPANDED = """Data shared and for what purpose
info
Photos
App functionality, Fraud prevention, security, and compliance
Videos
App functionality, Fraud prevention, security, and compliance"""


class TestParsePurposePanel:
    def test_shared_panel_is_flagged_shared(self):
        is_shared, rows = _parse_purpose_panel(PANEL_SHARED_FINANCIAL)
        assert is_shared is True
        assert [r.data_type for r in rows] == ["User payment info", "Other financial info"]

    def test_collected_panel_is_flagged_collected(self):
        is_shared, _ = _parse_purpose_panel(PANEL_COLLECTED_LOCATION)
        assert is_shared is False

    def test_comma_bearing_purpose_stays_one_purpose(self):
        """
        "Fraud prevention, security, and compliance" contains two commas and an
        "and". A comma split would report three purposes that do not exist in
        Google's vocabulary.
        """
        _, rows = _parse_purpose_panel(PANEL_SHARED_FINANCIAL)
        assert rows[0].purposes == [
            "App functionality",
            "Fraud prevention, security, and compliance",
        ]

    def test_optional_marker_sets_flag_and_is_stripped_from_type(self):
        _, rows = _parse_purpose_panel(PANEL_COLLECTED_LOCATION)
        assert [r.data_type for r in rows] == ["Approximate location", "Precise location"]
        assert all(r.is_optional is True for r in rows)

    def test_absent_optional_marker_means_required_not_unknown(self):
        _, rows = _parse_purpose_panel(PANEL_SHARED_FINANCIAL)
        assert all(r.is_optional is False for r in rows)

    def test_optional_and_required_rows_in_one_panel(self):
        _, rows = _parse_purpose_panel(PANEL_COLLECTED_MIXED)
        by_type = {r.data_type: r for r in rows}
        assert set(by_type) == {"App interactions", "In-app search history"}
        assert by_type["App interactions"].is_optional is False
        assert by_type["In-app search history"].is_optional is True

    def test_purposes_are_fully_recovered_from_a_long_run(self):
        _, rows = _parse_purpose_panel(PANEL_COLLECTED_MIXED)
        assert [r for r in rows if r.data_type == "App interactions"][0].purposes == [
            "App functionality",
            "Analytics",
            "Developer communications",
            "Advertising or marketing",
            "Fraud prevention, security, and compliance",
            "Personalization",
        ]

    def test_expanded_panel_parses_identically_to_collapsed(self):
        """Expanded and collapsed panels differ only by newlines."""
        expanded = _parse_purpose_panel(PANEL_EXPANDED)
        collapsed = _parse_purpose_panel("".join(PANEL_EXPANDED.split("\n")))
        assert expanded == collapsed
        is_shared, rows = expanded
        assert is_shared is True
        assert [r.data_type for r in rows] == ["Photos", "Videos"]

    def test_non_panel_element_is_rejected_rather_than_guessed(self):
        """The page has aria-expanded widgets that aren't data-safety panels."""
        assert _parse_purpose_panel("Sort byinfoRelevance") == (None, [])

    def test_panel_with_no_known_purpose_yields_no_rows(self):
        is_shared, rows = _parse_purpose_panel(
            "Data shared and for what purposeinfoSomething Unrecognised"
        )
        assert is_shared is True
        assert rows == []


# --------------------------------------------------------------------------
# _parse_data_safety_text
# --------------------------------------------------------------------------

PAGE_WITH_SHARING = """Data safety
Data shared
Data that may be shared with other companies or organizations
Personal info
Name and Email address
expand_more
Data collected
Data this app may collect
Location
Approximate location and Precise location
expand_more
Security practices
Data is encrypted in transit
You can request that data be deleted
"""

PAGE_NO_COLLECTION = """Data safety
No data collected
This app doesn't collect any user data
Security practices
Data is encrypted in transit
"""

PAGE_NOT_RENDERED = """Data safety
Before you continue to Google
"""


class TestParseDataSafetyText:
    def test_shared_and_collected_are_kept_apart(self):
        result = _parse_data_safety_text(PAGE_WITH_SHARING)
        shared = {e.data_type for e in result.entries if e.is_shared}
        collected = {e.data_type for e in result.entries if not e.is_shared}
        assert shared == {"Name", "Email address"}
        assert collected == {"Approximate location", "Precise location"}

    def test_categories_are_mapped(self):
        result = _parse_data_safety_text(PAGE_WITH_SHARING)
        assert {e.category for e in result.entries} == {
            DataSafetyCategory.PERSONAL_INFO,
            DataSafetyCategory.LOCATION,
        }

    def test_security_practices_are_read(self):
        result = _parse_data_safety_text(PAGE_WITH_SHARING)
        assert result.security.encrypted_in_transit is True
        assert result.security.can_request_deletion is True

    def test_unstated_security_field_stays_none_not_false(self):
        """None means the developer said nothing -- not that they said 'no'."""
        result = _parse_data_safety_text(PAGE_NO_COLLECTION)
        assert result.security.can_request_deletion is None

    def test_curly_apostrophe_negatives_are_matched(self):
        page = PAGE_WITH_SHARING.replace(
            "Data is encrypted in transit", "Data isn’t encrypted"
        ).replace("You can request that data be deleted", "Data can’t be deleted")
        result = _parse_data_safety_text(page)
        assert result.security.encrypted_in_transit is False
        assert result.security.can_request_deletion is False

    def test_declared_no_collection_is_a_fact_not_an_empty_list(self):
        result = _parse_data_safety_text(PAGE_NO_COLLECTION)
        assert result.entries == []
        assert result.declared_no_collection is True

    def test_unrendered_page_raises_instead_of_returning_empty(self):
        """
        An empty list from a broken page is indistinguishable from a genuinely
        clean app, and would silently poison the dataset.
        """
        with pytest.raises(DataSafetyPageError):
            _parse_data_safety_text(PAGE_NOT_RENDERED)

    def test_renamed_category_labels_raise_rather_than_fail_silently(self):
        """A label rename would otherwise break every app at once, quietly."""
        page = PAGE_WITH_SHARING.replace("Location", "Geolocation").replace(
            "Personal info", "Personal information"
        )
        with pytest.raises(DataSafetyPageError):
            _parse_data_safety_text(page)
