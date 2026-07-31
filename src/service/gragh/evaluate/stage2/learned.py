"""
Supervised Stage-2 edge classifier.

:class:`LearnedClassifier` is the learned implementation of the same
``EdgeClassifier`` contract as :class:`RuleBasedClassifier`: it consumes the raw
:class:`FeatureVector` (never an aggregated scalar) and returns a
:class:`Stage2Decision`, so the pipeline and every product schema stay
untouched. Train the bundle it loads with
:func:`src.service.gragh.evaluate.stage2.training.train_stage2_model`.

Two guardrails matter here:
- the bundle's ``feature_names`` are checked against the current vectorisation
  contract, so a model can never be fed columns in a different order;
- an edge with no feature row at all would only show the model imputed medians,
  so it is handed to the rule-based classifier instead.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional

import joblib

from src.core.paths import stage2_model_bundle
from src.service.gragh.evaluate.stage2.classifier import (
    RuleBasedClassifier,
    Stage2Decision,
    trace_step,
)
from src.service.gragh.evaluate.stage2.config import (
    CLASSIFIER_LEARNED,
    CLASSIFIER_RULE,
    TIER_HIGH,
    TIER_LOW,
    TIER_MEDIUM,
    Stage2Config,
)
from src.service.gragh.evaluate.stage2.features import (
    FeatureVector,
    assert_feature_names,
    to_model_row,
)


class LearnedClassifier:
    """Supervised Stage-2 adjudicator backed by a persisted sklearn pipeline."""

    def __init__(
        self,
        config: Stage2Config,
        bundle_path=None,
        rule_fallback: Optional[RuleBasedClassifier] = None,
    ):
        self.config = config
        self.bundle_path = Path(
            bundle_path or config.model_path or stage2_model_bundle()
        )
        if not self.bundle_path.exists():
            raise FileNotFoundError(
                f"Stage-2 model bundle not found: {self.bundle_path}. Train one "
                "first: python -m example.5evaluate.2citation_relation "
                "stage2-train"
            )
        bundle = joblib.load(self.bundle_path)
        self.pipeline = bundle["pipeline"]
        self.feature_names: List[str] = list(bundle["feature_names"])
        self.classes: List[str] = [str(c) for c in bundle["classes"]]
        self.metadata: Dict = bundle.get("metadata", {})
        self.model_version: str = self.metadata.get("stage2_model_version", "")
        self.model_kind: str = self.metadata.get("model_kind", "")

        assert_feature_names(
            self.feature_names, config.use_stage1_label_feature
        )
        self._rule_fallback = rule_fallback or RuleBasedClassifier(config)

    def _tier(self, top_proba: float) -> str:
        """Map the winning probability onto a confidence tier for audit."""
        if top_proba >= self.config.learned_high_proba:
            return TIER_HIGH
        if top_proba >= self.config.learned_medium_proba:
            return TIER_MEDIUM
        return TIER_LOW

    def classify(
        self, features: FeatureVector, stage1_label: str
    ) -> Stage2Decision:
        cfg = self.config

        if features.missing and cfg.fallback_to_rules_on_missing:
            decision = self._rule_fallback.classify(features, stage1_label)
            decision.decision_path.insert(0, trace_step(
                "learned_missing_features", False,
                "No feature row for this edge; the model would only see "
                "imputed medians, so the rule-based classifier decided it.",
                model_kind=self.model_kind,
            ))
            decision.confidence_tier = TIER_LOW
            return decision

        row = to_model_row(features, stage1_label, cfg.use_stage1_label_feature)
        probabilities = self.pipeline.predict_proba([row])[0]
        # json.dump in serialize.py has no default=, so numpy scalars must be
        # converted to native floats before they reach a product.
        per_class = {
            cls: float(p) for cls, p in zip(self.classes, probabilities)
        }
        label = max(per_class, key=per_class.get)
        top_proba = per_class[label]
        tier = self._tier(top_proba)

        path = [{
            "rule": "learned_model",
            "fired": True,
            "detail": (
                f"{self.model_kind} predicted '{label}' with p={top_proba:.3f} "
                f"(tier={tier}; high>={cfg.learned_high_proba}, "
                f"medium>={cfg.learned_medium_proba}). Probabilities are "
                "uncalibrated and only rank edges for audit."
            ),
            "features": dict(zip(self.feature_names, row)),
            "probabilities": per_class,
            "model_kind": self.model_kind,
            "model_version": self.model_version,
            "stage1_label": stage1_label,
        }]

        return Stage2Decision(
            label=label,
            confidence_tier=tier,
            decision_path=path,
            feature_snapshot=features.snapshot(),
        )


def build_classifier(
    config: Stage2Config, rule_fallback: Optional[RuleBasedClassifier] = None
):
    """Instantiate the classifier selected by ``config.classifier_kind``."""
    if config.classifier_kind == CLASSIFIER_RULE:
        return rule_fallback or RuleBasedClassifier(config)
    if config.classifier_kind == CLASSIFIER_LEARNED:
        return LearnedClassifier(config, rule_fallback=rule_fallback)
    raise ValueError(
        f"Unknown classifier_kind='{config.classifier_kind}'; use "
        f"'{CLASSIFIER_RULE}' or '{CLASSIFIER_LEARNED}'."
    )
