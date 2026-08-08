"""
Triage model: predict whether the expensive scrape will find something.

See ml/features.py for the framing. In short -- features come from the cheap
metadata+permissions pass, the label comes from the costly Data Safety pass,
and the model exists to decide which apps are worth spending a browser on.

ON THE SAMPLE SIZE
------------------
The corpus is 50 apps. That is small enough that a single train/test split
would be close to meaningless: one 10-app test fold moves accuracy in 10-point
steps, so a lucky split can manufacture any result you like. Everything here
is therefore reported over RepeatedStratifiedKFold (5 folds x 10 repeats = 50
fits per model), and every score is printed with its standard deviation and
against a majority-class baseline.

A model that does not clearly beat that baseline is reported as not beating
it. The point of building this on 50 apps is to have the pipeline ready and
honest for when the corpus is 500 -- not to claim a result the sample cannot
support.

    python -m ml.model evaluate            # cross-validated comparison
    python -m ml.model train               # evaluate, fit on all data, save
    python -m ml.model predict com.tinder  # cheap scrape -> prediction
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

from engine.concerns import Severity
from engine.rules import evaluate_corpus
from ml.features import feature_names, to_vector
from scraper.models import ScrapedApp

MODEL_PATH = Path(__file__).resolve().parent / "artifacts" / "triage.joblib"

TARGETS = {
    "critical": "app has at least one CRITICAL concern",
    "above_median": "app's rank weight is above the corpus median",
}


class MissingMLDependencies(RuntimeError):
    """scikit-learn isn't installed."""


def _require_sklearn():
    try:
        import numpy  # noqa: F401
        import sklearn  # noqa: F401
    except ImportError as exc:  # pragma: no cover - exercised by hand
        raise MissingMLDependencies(
            "the ML extras are not installed -- run:\n"
            "    pip install -r requirements-ml.txt"
        ) from exc


# --------------------------------------------------------------------------
# Dataset
# --------------------------------------------------------------------------


@dataclass
class Dataset:
    X: list[list[float]]
    y: list[int]
    package_ids: list[str] = field(default_factory=list)
    target: str = "critical"

    def __len__(self) -> int:
        return len(self.y)

    @property
    def positives(self) -> int:
        return sum(self.y)

    @property
    def base_rate(self) -> float:
        return self.positives / len(self.y) if self.y else 0.0


def build_dataset(
    apps: Optional[Sequence[ScrapedApp]] = None,
    target: str = "critical",
) -> Dataset:
    if target not in TARGETS:
        raise ValueError(f"unknown target {target!r}; expected one of {sorted(TARGETS)}")

    if apps is None:
        from scraper import storage
        apps = storage.get_latest_snapshots()
    apps = list(apps)

    assessments = {a.package_id: a for a in evaluate_corpus(apps)}

    if target == "above_median":
        points = sorted(a.points for a in assessments.values())
        median = points[len(points) // 2] if points else 0

    X, y, ids = [], [], []
    for app in apps:
        assessment = assessments.get(app.metadata.package_id)
        if assessment is None:
            continue
        if target == "critical":
            label = int(assessment.count(Severity.CRITICAL) > 0)
        else:
            label = int(assessment.points > median)
        X.append(to_vector(app))
        y.append(label)
        ids.append(app.metadata.package_id)

    return Dataset(X=X, y=y, package_ids=ids, target=target)


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------


def _candidates():
    from sklearn.dummy import DummyClassifier
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler
    from sklearn.tree import DecisionTreeClassifier

    return {
        # The bar every real model has to clear. With a 36% base rate,
        # "always predict no" already scores 64% accuracy -- which is exactly
        # why accuracy alone is not reported below.
        "baseline (majority)": DummyClassifier(strategy="most_frequent"),
        "logistic regression": Pipeline([
            ("scale", StandardScaler()),
            # Strong L2 and liblinear: 22 features against 50 rows will happily
            # separate the training set perfectly and generalise not at all.
            ("clf", LogisticRegression(C=0.1, max_iter=2000, solver="liblinear",
                                       class_weight="balanced", random_state=0)),
        ]),
        "decision tree (depth 3)": DecisionTreeClassifier(
            max_depth=3, min_samples_leaf=5, class_weight="balanced", random_state=0
        ),
        # n_jobs=1 on purpose: cross_validate already parallelises across
        # folds, and nesting the two makes sklearn warn on every fit.
        "random forest": RandomForestClassifier(
            n_estimators=400, max_depth=4, min_samples_leaf=3,
            class_weight="balanced", random_state=0, n_jobs=1
        ),
    }


def cross_validate(dataset: Dataset, repeats: int = 10, seed: int = 0) -> dict[str, dict]:
    _require_sklearn()
    import numpy as np
    from sklearn.model_selection import RepeatedStratifiedKFold, cross_validate as cv

    X = np.asarray(dataset.X, dtype=float)
    y = np.asarray(dataset.y, dtype=int)

    splitter = RepeatedStratifiedKFold(n_splits=5, n_repeats=repeats, random_state=seed)

    # The majority baseline predicts no positives at all, which makes
    # precision and F1 genuinely undefined rather than zero. zero_division=0
    # states that choice once here instead of emitting a warning per fold.
    from sklearn.metrics import f1_score, make_scorer, precision_score

    scoring = {
        "accuracy": "accuracy",
        "precision": make_scorer(precision_score, zero_division=0),
        "recall": "recall",
        "f1": make_scorer(f1_score, zero_division=0),
        "roc_auc": "roc_auc",
    }

    results = {}
    for name, estimator in _candidates().items():
        scores = cv(
            estimator, X, y, cv=splitter, scoring=scoring,
            n_jobs=-1, error_score="raise", return_train_score=False,
        )
        results[name] = {
            metric: (float(np.mean(scores[f"test_{metric}"])),
                     float(np.std(scores[f"test_{metric}"])))
            for metric in scoring
        }
    return results


def _fmt_results(dataset: Dataset, results: dict[str, dict]) -> str:
    lines = []
    add = lines.append
    add("=" * 78)
    add("TRIAGE MODEL -- CROSS-VALIDATED COMPARISON")
    add("=" * 78)
    add(f"  target        {dataset.target}  ({TARGETS[dataset.target]})")
    add(f"  samples       {len(dataset)}  ({dataset.positives} positive, "
        f"base rate {dataset.base_rate:.0%})")
    add(f"  features      {len(feature_names())}")
    add("  validation    RepeatedStratifiedKFold(5 folds x 10 repeats)")
    add("")
    add(f"  {'model':26s} {'ROC-AUC':>14s} {'F1':>14s} {'recall':>14s} {'accuracy':>14s}")
    add("  " + "-" * 74)
    for name, scores in results.items():
        def cell(metric: str) -> str:
            mean, std = scores[metric]
            return f"{mean:.2f}+-{std:.2f}"
        add(f"  {name:26s} {cell('roc_auc'):>14s} {cell('f1'):>14s} "
            f"{cell('recall'):>14s} {cell('accuracy'):>14s}")

    baseline_acc = results["baseline (majority)"]["accuracy"][0]
    best_name, best = max(
        ((n, s) for n, s in results.items() if not n.startswith("baseline")),
        key=lambda kv: kv[1]["roc_auc"][0],
    )
    best_auc, best_auc_std = best["roc_auc"]

    add("")
    add("  " + "-" * 74)
    add(f"  best by ROC-AUC: {best_name} ({best_auc:.2f} +- {best_auc_std:.2f})")
    add(f"  majority-class accuracy to beat: {baseline_acc:.0%}")

    # An AUC whose error bar reaches 0.5 has not demonstrated anything.
    if best_auc - best_auc_std <= 0.5:
        add("")
        add("  VERDICT: not distinguishable from chance. The AUC error bar")
        add("  reaches 0.50, which at n=50 is the expected outcome rather than")
        add("  a surprise. Treat the pipeline as ready, not the model as usable.")
    elif best_auc >= 0.75:
        add("")
        add(f"  VERDICT: {best_name} separates the classes (AUC {best_auc:.2f}).")
        add("  Still a 50-app sample -- confirm on a larger corpus before")
        add("  relying on it to skip scrapes.")
    else:
        add("")
        add(f"  VERDICT: weak but better than chance (AUC {best_auc:.2f}).")
        add("  Usable to ORDER a scrape queue, not to skip apps outright.")
    return "\n".join(lines)


def permutation_importance_report(dataset: Dataset, top: int = 12) -> str:
    _require_sklearn()
    import numpy as np
    from sklearn.inspection import permutation_importance
    from sklearn.model_selection import train_test_split

    X = np.asarray(dataset.X, dtype=float)
    y = np.asarray(dataset.y, dtype=int)
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.3, stratify=y, random_state=0
    )

    model = _candidates()["random forest"]
    model.fit(X_train, y_train)
    result = permutation_importance(
        model, X_test, y_test, n_repeats=30, random_state=0, scoring="roc_auc"
    )

    names = feature_names()
    order = np.argsort(result.importances_mean)[::-1][:top]
    lines = ["", "FEATURE IMPORTANCE (permutation, held-out 30%)", "-" * 78]
    for i in order:
        lines.append(f"  {names[i]:34s} {result.importances_mean[i]:+.3f} "
                     f"+-{result.importances_std[i]:.3f}")
    lines.append("  Computed on a single 15-app split -- indicative of direction only.")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Fit / persist / predict
# --------------------------------------------------------------------------


def fit_final(dataset: Dataset, model_name: str = "random forest"):
    _require_sklearn()
    import numpy as np

    estimator = _candidates()[model_name]
    estimator.fit(np.asarray(dataset.X, dtype=float), np.asarray(dataset.y, dtype=int))
    return estimator


def save_model(estimator, dataset: Dataset, path: Path = MODEL_PATH) -> Path:
    _require_sklearn()
    import joblib

    path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(
        {
            "estimator": estimator,
            "feature_names": feature_names(),
            "target": dataset.target,
            "n_train": len(dataset),
            "base_rate": dataset.base_rate,
        },
        path,
    )
    return path


def load_model(path: Path = MODEL_PATH) -> dict:
    _require_sklearn()
    import joblib

    if not path.exists():
        raise FileNotFoundError(
            f"no model at {path} -- train one first:\n    python -m ml.model train"
        )
    bundle = joblib.load(path)
    if bundle.get("feature_names") != feature_names():
        raise ValueError(
            "saved model's features don't match ml/features.py -- retrain:\n"
            "    python -m ml.model train"
        )
    return bundle


def predict_app(app: ScrapedApp, path: Path = MODEL_PATH) -> tuple[int, float]:
    """Returns (label, probability) for one app using cheap-pass features only."""
    import numpy as np

    bundle = load_model(path)
    estimator = bundle["estimator"]
    row = np.asarray([to_vector(app)], dtype=float)
    proba = float(estimator.predict_proba(row)[0][1])
    return int(proba >= 0.5), proba


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _cmd_evaluate(args) -> int:
    dataset = build_dataset(target=args.target)
    if len(dataset) < 10:
        print(f"only {len(dataset)} apps in the database -- scrape more first", file=sys.stderr)
        return 1
    results = cross_validate(dataset, repeats=args.repeats)
    print(_fmt_results(dataset, results))
    if args.importance:
        print(permutation_importance_report(dataset))
    return 0


def _cmd_train(args) -> int:
    dataset = build_dataset(target=args.target)
    if len(dataset) < 10:
        print(f"only {len(dataset)} apps in the database -- scrape more first", file=sys.stderr)
        return 1
    results = cross_validate(dataset, repeats=args.repeats)
    print(_fmt_results(dataset, results))
    print(permutation_importance_report(dataset))

    estimator = fit_final(dataset, args.model)
    path = save_model(estimator, dataset)
    print(f"\nfitted '{args.model}' on all {len(dataset)} apps -> {path}")
    return 0


def _cmd_predict(args) -> int:
    from scraper.metadata_scraper import fetch_app_metadata

    bundle = load_model()
    target = bundle["target"]
    # Wording follows the target the model was actually trained on -- a model
    # trained on above_median saying "likely critical" would misreport itself.
    positive, negative = {
        "critical": ("likely has a CRITICAL concern", "probably no critical concern"),
        "above_median": ("worth scraping first", "lower priority"),
    }[target]

    print(f"model target: {target}  ({TARGETS[target]})")
    print(f"trained on {bundle['n_train']} apps, base rate {bundle['base_rate']:.0%}\n")

    for package_id in args.packages:
        try:
            metadata, permissions = fetch_app_metadata(package_id, args.country)
        except Exception as exc:
            print(f"{package_id:38s}     --  scrape failed: {type(exc).__name__}")
            continue
        app = ScrapedApp(metadata=metadata, permissions=permissions)
        label, proba = predict_app(app)
        print(f"{package_id:38s} {proba:6.1%}  {positive if label else negative}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Predict which apps need the expensive Data Safety scrape."
    )
    # Default is above_median, not critical, and the reason is the sample size
    # rather than the score. `critical` is a rare-event target (18/50) whose
    # cross-validated AUC error bar reaches chance at n=50; `above_median` is
    # balanced (24/50) and separates cleanly. Both stay available, and the
    # README reports the failing one rather than quietly dropping it.
    parser.add_argument("--target", choices=sorted(TARGETS), default="above_median",
                        help="What to predict (default: above_median).")
    parser.add_argument("--repeats", type=int, default=10,
                        help="CV repeats (default: 10).")
    sub = parser.add_subparsers(dest="command", required=True)

    ev = sub.add_parser("evaluate", help="Cross-validated model comparison.")
    ev.add_argument("--importance", action="store_true", help="Also show feature importance.")
    ev.set_defaults(func=_cmd_evaluate)

    tr = sub.add_parser("train", help="Evaluate, fit on all data, and save.")
    tr.add_argument("--model", default="random forest",
                    choices=["logistic regression", "decision tree (depth 3)", "random forest"])
    tr.set_defaults(func=_cmd_train)

    pr = sub.add_parser("predict", help="Predict for package ids (cheap scrape only).")
    pr.add_argument("packages", nargs="+")
    pr.add_argument("--country", default="in")
    pr.set_defaults(func=_cmd_predict)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except MissingMLDependencies as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
