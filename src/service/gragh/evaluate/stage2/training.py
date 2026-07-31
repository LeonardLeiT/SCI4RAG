"""
Training of the Stage-2 supervised edge classifier.

``train_stage2_model(config)`` assembles the labeled edge set, cross-validates
the chosen estimator, refits it on everything and writes two artifacts:
``edge_classifier.joblib`` (the fitted pipeline plus the feature contract it was
fitted on) and ``training_report.json`` (CV metrics next to the rule-based and
majority-class baselines, so a model is never adopted on faith).

Cross-validation defaults to GroupKFold over the citing paper: edges that share
a citing paper share most of their feature values, so letting them span folds
inflates the score. The report also carries the in-distribution StratifiedKFold
number when asked, but the grouped one is the honest estimate.

New estimators are added to :data:`MODEL_REGISTRY` only. ``xgboost`` and
``lightgbm`` are wired up but imported lazily: on the current labeled set they
have no headroom over the bagging models (see the report's baselines), so they
are not installed by default.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

import joblib
import sklearn
from sklearn.ensemble import (
    ExtraTreesClassifier,
    GradientBoostingClassifier,
    HistGradientBoostingClassifier,
    RandomForestClassifier,
)
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    classification_report,
    confusion_matrix,
    f1_score,
)
from sklearn.model_selection import GroupKFold, StratifiedKFold, cross_val_predict
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from src.core.logger import get_user_logger
from src.core.paths import ensure_dir, stage2_model_dir
from src.service.gragh.evaluate.stage2.classifier import RuleBasedClassifier
from src.service.gragh.evaluate.stage2.config import (
    FINAL_LABELS,
    STAGE2_MODEL_VERSION,
    Stage2Config,
    Stage2TrainConfig,
)
from src.service.gragh.evaluate.stage2.dataset import (
    LabeledDataset,
    build_labeled_dataset,
)

MODEL_BUNDLE_FILENAME = "edge_classifier.joblib"
MODEL_REPORT_FILENAME = "training_report.json"


# ── Model registry ─────────────────────────────────────────────────────
# Defaults are tuned for the small labeled set (~100 edges, 3 classes, one
# minority class of ~20): shallow, strongly regularized, class-weighted.

def _random_forest(params: Dict, seed: int):
    kwargs = dict(
        n_estimators=500, max_depth=6, min_samples_leaf=2,
        class_weight="balanced_subsample", random_state=seed,
    )
    kwargs.update(params)
    return RandomForestClassifier(**kwargs)


def _extra_trees(params: Dict, seed: int):
    kwargs = dict(
        n_estimators=500, max_depth=6, min_samples_leaf=2,
        class_weight="balanced", random_state=seed,
    )
    kwargs.update(params)
    return ExtraTreesClassifier(**kwargs)


def _logreg(params: Dict, seed: int):
    kwargs = dict(max_iter=3000, class_weight="balanced", random_state=seed)
    kwargs.update(params)
    return LogisticRegression(**kwargs)


def _gbdt(params: Dict, seed: int):
    kwargs = dict(
        max_depth=3, learning_rate=0.1, n_estimators=200, random_state=seed,
    )
    kwargs.update(params)
    return GradientBoostingClassifier(**kwargs)


def _hist_gbdt(params: Dict, seed: int):
    kwargs = dict(
        max_depth=2, learning_rate=0.05, max_iter=200, min_samples_leaf=5,
        l2_regularization=1.0, class_weight="balanced", random_state=seed,
    )
    kwargs.update(params)
    return HistGradientBoostingClassifier(**kwargs)


def _xgboost(params: Dict, seed: int):
    try:
        from xgboost import XGBClassifier
    except ImportError as exc:
        raise ImportError(
            "model_kind='xgboost' requires the optional xgboost package "
            "(pip install xgboost). It is not part of requirements.txt: on the "
            "current labeled set the bagging models score higher, so xgboost is "
            "only worth installing once the labeled set grows substantially."
        ) from exc
    kwargs = dict(
        max_depth=3, learning_rate=0.1, n_estimators=200,
        reg_lambda=1.0, random_state=seed,
    )
    kwargs.update(params)
    return XGBClassifier(**kwargs)


def _lightgbm(params: Dict, seed: int):
    try:
        from lightgbm import LGBMClassifier
    except ImportError as exc:
        raise ImportError(
            "model_kind='lightgbm' requires the optional lightgbm package "
            "(pip install lightgbm; on macOS also brew install libomp). It is "
            "not part of requirements.txt: its default min_child_samples=20 "
            "blocks nearly every split at the current labeled-set size."
        ) from exc
    kwargs = dict(
        max_depth=3, learning_rate=0.05, n_estimators=200,
        min_child_samples=5, class_weight="balanced",
        random_state=seed, verbose=-1,
    )
    kwargs.update(params)
    return LGBMClassifier(**kwargs)


MODEL_REGISTRY = {
    "random_forest": _random_forest,
    "extra_trees": _extra_trees,
    "logreg": _logreg,
    "gbdt": _gbdt,
    "hist_gbdt": _hist_gbdt,
    "xgboost": _xgboost,
    "lightgbm": _lightgbm,
}


def build_estimator(config: Stage2TrainConfig) -> Pipeline:
    """
    Build the full estimator pipeline for one training run.

    Median imputation with a missingness indicator keeps partially-covered
    edges usable; scaling is a no-op for the tree models but keeps ``logreg``
    comparable without a second code path.
    """
    if config.model_kind not in MODEL_REGISTRY:
        raise ValueError(
            f"Unknown model_kind='{config.model_kind}'. "
            f"Available: {sorted(MODEL_REGISTRY)}."
        )
    estimator = MODEL_REGISTRY[config.model_kind](
        dict(config.model_params or {}), config.random_state
    )
    return Pipeline([
        ("impute", SimpleImputer(strategy="median", add_indicator=True)),
        ("scale", StandardScaler()),
        ("model", estimator),
    ])


# ── Metrics ────────────────────────────────────────────────────────────

def _metrics(y_true, y_pred) -> dict:
    """Accuracy plus macro-F1 and the full per-class breakdown."""
    labels = list(FINAL_LABELS)
    return {
        "accuracy": float(accuracy_score(y_true, y_pred)),
        "macro_f1": float(f1_score(y_true, y_pred, average="macro",
                                   labels=labels, zero_division=0)),
        "per_class": classification_report(
            y_true, y_pred, labels=labels, output_dict=True, zero_division=0,
        ),
        "confusion_matrix": {
            "labels": labels,
            "rows_true_cols_pred": confusion_matrix(
                y_true, y_pred, labels=labels
            ).tolist(),
        },
        "prediction_distribution": dict(Counter(y_pred)),
    }


def _rule_baseline(dataset: LabeledDataset) -> dict:
    """Score the existing rule-based classifier on the same labeled edges."""
    rule = RuleBasedClassifier(Stage2Config())
    predicted = [
        rule.classify(fv, s1).label
        for fv, s1 in zip(dataset.feature_vectors, dataset.stage1_labels)
    ]
    return _metrics(dataset.y, predicted)


def _majority_baseline(dataset: LabeledDataset) -> dict:
    """Score the trivial always-predict-the-majority-class baseline."""
    majority = Counter(dataset.y).most_common(1)[0][0]
    predicted = [majority] * len(dataset.y)
    metrics = _metrics(dataset.y, predicted)
    metrics["majority_class"] = majority
    return metrics


def _build_cv(config: Stage2TrainConfig, dataset: LabeledDataset):
    """Return (cv_splits, description) for the configured CV strategy."""
    n_groups = len(dataset.group_distribution)
    if config.cv_strategy == "group":
        n_splits = min(config.n_splits, n_groups)
        if n_splits < 2:
            raise ValueError(
                f"GroupKFold needs >=2 citing papers, found {n_groups}. "
                "Use cv_strategy='stratified' or label more citing papers."
            )
        cv = GroupKFold(n_splits=n_splits)
        return (
            list(cv.split(dataset.X, dataset.y, dataset.groups)),
            f"GroupKFold(n_splits={n_splits}) grouped by citing paper "
            f"({n_groups} groups); no citing paper spans folds.",
        )
    if config.cv_strategy == "stratified":
        min_class = min(Counter(dataset.y).values())
        n_splits = min(config.n_splits, min_class)
        if n_splits < 2:
            raise ValueError(
                f"StratifiedKFold needs >=2 samples in the rarest class, "
                f"found {min_class}."
            )
        cv = StratifiedKFold(
            n_splits=n_splits, shuffle=True, random_state=config.random_state
        )
        return (
            list(cv.split(dataset.X, dataset.y)),
            f"StratifiedKFold(n_splits={n_splits}, shuffled); in-distribution "
            "upper bound, optimistic because edges of one citing paper "
            "span folds.",
        )
    raise ValueError(
        f"Unknown cv_strategy='{config.cv_strategy}'; use 'group' or "
        "'stratified'."
    )


# ── Entry point ────────────────────────────────────────────────────────

def train_stage2_model(config: Optional[Stage2TrainConfig] = None) -> dict:
    """
    Train, evaluate and persist the Stage-2 edge classifier.

    Args:
        config: Full training configuration; defaults are used when omitted.

    Returns:
        A summary dict with artifact paths, dataset shape and CV metrics.
    """
    config = config or Stage2TrainConfig()
    logger = get_user_logger(config.username)
    started = datetime.now(timezone.utc)
    logger.info(
        "stage2-train: start user={u} datasets={d} model={m} cv={cv} "
        "version={v}",
        u=config.username, d=list(config.train_datasets),
        m=config.model_kind, cv=config.cv_strategy, v=STAGE2_MODEL_VERSION,
    )

    # 1. Labeled design matrix.
    dataset = build_labeled_dataset(
        username=config.username,
        dataset_names=config.train_datasets,
        label_csv=config.label_csv,
        use_stage1_label=config.use_stage1_label_feature,
        logger=logger,
    )
    if len(dataset.y) == 0:
        raise ValueError(
            "No labeled edge matched a feature row. Check that "
            f"{config.label_csv} covers edges of datasets "
            f"{list(config.train_datasets)} and that Stage-1 / feature "
            "engineering have been run for them."
        )

    # 2. Cross-validated out-of-fold predictions.
    cv_splits, cv_description = _build_cv(config, dataset)
    estimator = build_estimator(config)
    oof_pred = cross_val_predict(estimator, dataset.X, dataset.y, cv=cv_splits)
    cv_metrics = _metrics(dataset.y, oof_pred)
    logger.info(
        "stage2-train: cv({cv}) accuracy={a:.3f} macro_f1={f:.3f}",
        cv=config.cv_strategy, a=cv_metrics["accuracy"],
        f=cv_metrics["macro_f1"],
    )

    # 3. Baselines on the very same edges, so the comparison is apples-to-apples.
    baselines = {
        "rule_based": _rule_baseline(dataset),
        "majority_class": _majority_baseline(dataset),
    }
    logger.info(
        "stage2-train: baselines rule accuracy={r:.3f}/macro_f1={rf:.3f} "
        "majority accuracy={m:.3f}/macro_f1={mf:.3f}",
        r=baselines["rule_based"]["accuracy"],
        rf=baselines["rule_based"]["macro_f1"],
        m=baselines["majority_class"]["accuracy"],
        mf=baselines["majority_class"]["macro_f1"],
    )

    # 4. Refit on all labeled data and persist.
    estimator = build_estimator(config)
    estimator.fit(dataset.X, dataset.y)

    base = Path(config.model_dir) if config.model_dir else stage2_model_dir()
    ensure_dir(base)
    bundle_path = base / MODEL_BUNDLE_FILENAME
    report_path = base / MODEL_REPORT_FILENAME

    metadata = {
        "stage2_model_version": STAGE2_MODEL_VERSION,
        "trained_at": started.isoformat(),
        "model_kind": config.model_kind,
        "use_stage1_label_feature": config.use_stage1_label_feature,
        "feature_names": list(dataset.feature_names),
        "classes": [str(c) for c in estimator.classes_],
        "n_samples": int(len(dataset.y)),
        "label_distribution": dataset.label_distribution,
        "sklearn_version": sklearn.__version__,
        "config": config.to_metadata(),
    }
    joblib.dump(
        {
            "pipeline": estimator,
            "feature_names": list(dataset.feature_names),
            "classes": [str(c) for c in estimator.classes_],
            "metadata": metadata,
        },
        bundle_path,
    )

    report = {
        "metadata": metadata,
        "dataset": dataset.summary(),
        "cross_validation": {
            "strategy": config.cv_strategy,
            "description": cv_description,
            "n_splits": len(cv_splits),
            **cv_metrics,
        },
        "baselines": baselines,
        "notes": [
            "Probabilities are NOT calibrated (the labeled set is too small "
            "for CalibratedClassifierCV); confidence tiers only rank edges "
            "for human audit.",
            "The grouped CV number is the honest cross-paper estimate; "
            "compare it against both baselines, not against the accuracy of "
            "an in-distribution split.",
            "The labeled set size, not model capacity, is the binding "
            "constraint here: more labels (especially for the minority class) "
            "beat swapping estimators.",
        ],
    }
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    logger.success(
        "stage2-train: done n={n} model={m} cv_accuracy={a:.3f} "
        "cv_macro_f1={f:.3f} -> {p}",
        n=len(dataset.y), m=config.model_kind, a=cv_metrics["accuracy"],
        f=cv_metrics["macro_f1"], p=str(bundle_path),
    )

    return {
        "model_bundle": str(bundle_path),
        "training_report": str(report_path),
        "model_kind": config.model_kind,
        "n_samples": int(len(dataset.y)),
        "n_groups": len(dataset.group_distribution),
        "feature_names": list(dataset.feature_names),
        "label_distribution": dataset.label_distribution,
        "cv_strategy": config.cv_strategy,
        "cv_description": cv_description,
        "cv_accuracy": cv_metrics["accuracy"],
        "cv_macro_f1": cv_metrics["macro_f1"],
        "cv_per_class": cv_metrics["per_class"],
        "cv_confusion_matrix": cv_metrics["confusion_matrix"],
        "baselines": {
            name: {
                "accuracy": m["accuracy"], "macro_f1": m["macro_f1"],
            }
            for name, m in baselines.items()
        },
        "drops": dataset.drops,
    }
