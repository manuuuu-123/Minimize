"""
Tests for the triage model.

The most important test in this file is test_features_ignore_data_safety.
The model's entire justification is that it predicts the expensive scrape's
findings from the cheap scrape's inputs. If a feature ever reads
`app.data_safety`, the model is predicting the label from the label and every
score it reports is meaningless -- so that separation is asserted directly
rather than trusted to code review.
"""

import pytest

from ml.features import extract, feature_names, genre_bucket, parse_installs, to_vector
from scraper.models import (
    AppMetadata,
    DataSafetyCategory,
    DataSafetyEntry,
    PermissionEntry,
    ScrapedApp,
    SecurityPractices,
)

def app(package_id="com.example", category="Shopping", description="",
        installs="1,000,000+", rating=4.2, permissions=(), data_safety=(), **kw):
    return ScrapedApp(
        metadata=AppMetadata(
            package_id=package_id, title="Example", category=category,
            description=description, installs=installs, rating=rating,
            developer="Dev", country="in",
        ),
        permissions=[
            PermissionEntry(group=g, description=f"{g} desc",
                            is_dangerous=g not in {"Other"})
            for g in permissions
        ],
        data_safety=list(data_safety),
        **kw,
    )


class TestNoLabelLeakage:
    def test_features_ignore_data_safety(self):
        """
        Two apps identical on the cheap pass but wildly different on the
        expensive one must produce identical feature vectors.
        """
        cheap = dict(category="Shopping", description="Shop now",
                     installs="1,000,000+", rating=4.2, permissions=["Location"])

        clean = app(**cheap, data_safety=[])
        dirty = app(
            **cheap,
            data_safety=[
                DataSafetyEntry(
                    category=DataSafetyCategory.LOCATION,
                    data_type="Precise location",
                    is_shared=True,
                    purpose="Advertising or marketing",
                    is_optional=False,
                )
            ],
            declared_no_collection=False,
            security_practices=SecurityPractices(
                encrypted_in_transit=False, can_request_deletion=False
            ),
        )
        assert to_vector(clean) == to_vector(dirty)

    def test_no_feature_name_references_the_label_side(self):
        forbidden = ("shared", "disclos", "purpose", "optional", "encrypt", "deletion")
        for name in feature_names():
            assert not any(word in name.lower() for word in forbidden), name


class TestFeatureExtraction:
    def test_vector_length_matches_names(self):
        assert len(to_vector(app())) == len(feature_names())

    def test_feature_names_are_unique(self):
        assert len(feature_names()) == len(set(feature_names()))

    def test_permission_indicators_fire(self):
        f = extract(app(permissions=["Location", "SMS"]))
        assert f["perm_location"] == 1 and f["perm_sms"] == 1
        assert f["perm_camera"] == 0

    def test_dangerous_count(self):
        f = extract(app(permissions=["Location", "Contacts", "Other"]))
        assert f["permission_count"] == 3
        assert f["dangerous_permission_count"] == 2

    @pytest.mark.parametrize(
        "raw, expected",
        [("1,000,000,000+", 1000000000), ("10,000+", 10000), (None, None), ("", None)],
    )
    def test_parse_installs(self, raw, expected):
        assert parse_installs(raw) == expected

    def test_missing_installs_is_flagged_not_faked(self):
        f = extract(app(installs=None))
        assert f["has_installs"] == 0
        assert f["log_installs"] == 0.0

    def test_missing_rating_is_flagged_not_faked(self):
        """0.0 alone would read as 'rated zero stars' rather than 'unrated'."""
        f = extract(app(rating=None))
        assert f["has_rating"] == 0

    def test_log_installs_compresses_scale(self):
        small = extract(app(installs="10,000+"))["log_installs"]
        huge = extract(app(installs="1,000,000,000+"))["log_installs"]
        assert small == pytest.approx(4.0)
        assert huge == pytest.approx(9.0)

    def test_description_keywords(self):
        f = extract(app(description="Personalised ads from our partners near you"))
        assert f["desc_mentions_ads"] == 1
        assert f["desc_mentions_partners"] == 1
        assert f["desc_mentions_personalisation"] == 1
        assert f["desc_mentions_location"] == 1

    def test_description_keywords_absent(self):
        f = extract(app(description="A simple calculator."))
        assert sum(f[k] for k in f if k.startswith("desc_mentions")) == 0

    @pytest.mark.parametrize(
        "genre, bucket",
        [("Shopping", "commerce"), ("Finance", "finance"), ("Social", "social"),
         ("Maps & Navigation", "mobility"), ("Medical", "health"),
         ("Music & Audio", "media"), ("Weather", "other")],
    )
    def test_genre_buckets(self, genre, bucket):
        assert genre_bucket(genre) == bucket

    def test_exactly_one_genre_bucket_is_set(self):
        f = extract(app(category="Shopping"))
        assert sum(v for k, v in f.items() if k.startswith("genre_")) == 1


# --------------------------------------------------------------------------
# Everything below needs scikit-learn, which is an optional extra.
# --------------------------------------------------------------------------

pytest.importorskip("sklearn", reason="ML extras not installed (requirements-ml.txt)")


from ml.model import (  # noqa: E402
    TARGETS,
    build_dataset,
    cross_validate,
    fit_final,
    load_model,
    predict_app,
    save_model,
)


def corpus(n=30):
    """A synthetic corpus where commerce apps carry more permissions."""
    apps = []
    for i in range(n):
        commerce = i % 2 == 0
        apps.append(app(
            package_id=f"com.app{i}",
            category="Shopping" if commerce else "Productivity",
            permissions=["Location", "Contacts", "SMS"] if commerce else ["Storage"],
            data_safety=[
                DataSafetyEntry(
                    category=DataSafetyCategory.LOCATION,
                    data_type="Precise location",
                    is_shared=True,
                    purpose="Advertising or marketing",
                )
            ] if commerce else [],
            security_practices=SecurityPractices(can_request_deletion=not commerce),
        ))
    return apps


class TestDataset:
    def test_builds_matching_X_and_y(self):
        ds = build_dataset(corpus(), target="critical")
        assert len(ds.X) == len(ds.y) == 30
        assert len(ds.X[0]) == len(feature_names())

    def test_rejects_unknown_target(self):
        with pytest.raises(ValueError):
            build_dataset(corpus(), target="nonsense")

    @pytest.mark.parametrize("target", sorted(TARGETS))
    def test_labels_are_binary(self, target):
        ds = build_dataset(corpus(), target=target)
        assert set(ds.y) <= {0, 1}

    def test_base_rate_is_reported(self):
        ds = build_dataset(corpus(), target="critical")
        assert 0.0 < ds.base_rate < 1.0


class TestCrossValidation:
    def test_reports_every_model_and_metric(self):
        results = cross_validate(build_dataset(corpus(), target="critical"), repeats=1)
        assert "baseline (majority)" in results
        for scores in results.values():
            assert set(scores) == {"accuracy", "precision", "recall", "f1", "roc_auc"}

    def test_scores_carry_a_standard_deviation(self):
        """A mean without spread invites over-reading a 50-app result."""
        results = cross_validate(build_dataset(corpus(), target="critical"), repeats=1)
        mean, std = results["random forest"]["roc_auc"]
        assert 0.0 <= mean <= 1.0 and std >= 0.0

    def test_a_learnable_signal_beats_chance(self):
        """Sanity check on the harness itself, not a claim about real apps."""
        results = cross_validate(build_dataset(corpus(40), target="critical"), repeats=2)
        assert results["random forest"]["roc_auc"][0] > 0.7


class TestPersistence:
    def test_round_trip_and_predict(self, tmp_path):
        ds = build_dataset(corpus(), target="critical")
        path = save_model(fit_final(ds), ds, tmp_path / "m.joblib")
        assert path.exists()

        bundle = load_model(path)
        assert bundle["target"] == "critical"
        assert bundle["n_train"] == 30

        label, proba = predict_app(corpus()[0], path)
        assert label in (0, 1)
        assert 0.0 <= proba <= 1.0

    def test_missing_model_says_how_to_make_one(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="train"):
            load_model(tmp_path / "absent.joblib")

    def test_stale_feature_set_is_rejected(self, tmp_path):
        """A model saved before a features.py change must not silently predict."""
        import joblib

        ds = build_dataset(corpus(), target="critical")
        path = tmp_path / "stale.joblib"
        joblib.dump(
            {"estimator": fit_final(ds), "feature_names": ["only_one"],
             "target": "critical", "n_train": 30, "base_rate": 0.5},
            path,
        )
        with pytest.raises(ValueError, match="retrain"):
            load_model(path)
