"""
Tests for the HTML report.

The report renders the same AppAssessment objects the CLI prints, so these
tests cover rendering concerns only: escaping, and the framing the project
depends on (a rank weight is not a score).
"""

from engine.concerns import AppAssessment, Concern, ConcernCategory, Severity
from engine.report import render_report, write_report


def concern(code="c", severity=Severity.HIGH, title="T", detail="D", evidence=None):
    return Concern(
        code=code,
        category=ConcernCategory.SHARING,
        severity=severity,
        title=title,
        detail=detail,
        evidence=evidence or [],
    )


def assessment(package_id="com.example", title="Example", concerns=None, country="in"):
    return AppAssessment(
        package_id=package_id, title=title, store_category="Shopping",
        country=country, concerns=concerns or [],
    )


class TestRender:
    def test_produces_a_standalone_document(self):
        html = render_report([assessment(concerns=[concern()])])
        assert html.startswith("<!doctype html>")
        assert "</html>" in html

    def test_has_no_external_resources(self):
        """Must open from disk and survive being emailed."""
        html = render_report([assessment(concerns=[concern()])])
        for marker in ("http://", "https://", "<script", "cdn."):
            assert marker not in html

    def test_renders_every_app(self):
        html = render_report([
            assessment("com.a", "Alpha"), assessment("com.b", "Beta"),
        ])
        assert "Alpha" in html and "Beta" in html

    def test_states_that_the_weight_is_not_a_score(self):
        html = render_report([assessment(concerns=[concern()])])
        assert "not a score" in html.lower()

    def test_does_not_render_a_denominator(self):
        """'52/100' is exactly the un-arguable summary this project avoids."""
        html = render_report([assessment(concerns=[concern()])])
        assert "/100" not in html

    def test_severity_labels_appear(self):
        html = render_report([assessment(concerns=[concern(severity=Severity.CRITICAL)])])
        assert "CRITICAL" in html

    def test_clean_app_is_labelled_not_omitted(self):
        html = render_report([assessment()])
        assert "No concerns raised" in html

    def test_region_scope_is_stated(self):
        assert "in store" in render_report([assessment()], region="in")
        assert "all regions" in render_report([assessment()])

    def test_detail_limit_trims_detail_but_not_the_table(self):
        apps = [assessment(f"com.a{i}", f"App{i}", [concern()]) for i in range(5)]
        html = render_report(apps, detail_limit=2)
        assert html.count('class="app"') == 2
        assert "App4" in html  # still listed in the overview table


class TestEscaping:
    def test_app_title_is_escaped(self):
        html = render_report([assessment(title="<script>alert(1)</script>")])
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;" in html

    def test_evidence_is_escaped(self):
        html = render_report([assessment(concerns=[concern(evidence=["<img onerror=x>"])])])
        assert "<img onerror=x>" not in html

    def test_package_id_makes_a_safe_anchor(self):
        html = render_report([assessment(package_id='com."evil')])
        assert 'com."evil' not in html.split("<title>")[1]


class TestWrite:
    def test_writes_the_file_and_returns_the_path(self, tmp_path):
        target = write_report([assessment(concerns=[concern()])], tmp_path / "r.html")
        assert target.exists()
        assert target.read_text(encoding="utf-8").startswith("<!doctype html>")

    def test_creates_missing_parent_directories(self, tmp_path):
        target = write_report([assessment()], tmp_path / "deep" / "nested" / "r.html")
        assert target.exists()
