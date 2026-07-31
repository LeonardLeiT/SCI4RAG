"""
Configuration for Stage-2 edge adjudication (rule thresholds + learned model).

Every threshold lives here (the single tuning surface) with a comment stating
its domain rationale. The entry script only assembles a :class:`Stage2Config`
and calls :func:`src.service.gragh.evaluate.stage2.pipeline.run_stage2`;
:class:`Stage2TrainConfig` plays the same role for
:func:`src.service.gragh.evaluate.stage2.training.train_stage2_model`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict, Tuple


# Version stamped into every Stage-2 product's metadata for traceability.
STAGE2_VERSION = "1.1.0"
# Bumped whenever the model bundle format or feature contract changes.
STAGE2_MODEL_VERSION = "1.0.0"

# Final label set after Stage-2 adjudication.
INHERITANCE_LABEL = "inheritance"
PARALLEL_LABEL = "parallel"
PERIPHERAL_LABEL = "peripheral"
FINAL_LABELS = (INHERITANCE_LABEL, PARALLEL_LABEL, PERIPHERAL_LABEL)

# Confidence tiers attached to each decision for human audit.
TIER_HIGH = "high"
TIER_MEDIUM = "medium"
TIER_LOW = "low"

# Classifier kinds selectable from the entry script.
CLASSIFIER_RULE = "rule"
CLASSIFIER_LEARNED = "learned"


@dataclass
class Stage2Config:
    """Full configuration for one Stage-2 adjudication run."""

    # ── Target dataset ─────────────────────────────────────────────────
    username: str = "administrator"
    # dataset_name: str = "leiting"
    dataset_name: str = "test-173"

    # When empty, products are written to users/{username}/{dataset}/graph/.
    output_dir: str = ""

    # ── Classifier selection ───────────────────────────────────────────
    # "rule": transparent threshold decision table (no training needed).
    # "learned": supervised model trained by stage2-train on labeled edges.
    classifier_kind: str = CLASSIFIER_RULE
    # When empty, the learned classifier loads paths.stage2_model_bundle().
    model_path: str = ""
    # Confidence tiers for the learned classifier, from max(predict_proba).
    # Probabilities are NOT calibrated (too few labels), so these only rank
    # edges for human audit; they are not true probabilities.
    learned_high_proba: float = 0.60
    learned_medium_proba: float = 0.45
    # Feed the Stage-1 LLM verdict to the model as an extra 0/1 column. Measured
    # to give no gain on the current labeled set (GroupKFold acc 0.551 vs
    # 0.559), so off by default; must match the training run's setting.
    use_stage1_label_feature: bool = False
    # When no feature row exists for an edge, the model would only see imputed
    # medians; delegate to the rule-based classifier instead.
    fallback_to_rules_on_missing: bool = True

    # ── Subtask A: false-negative inheritance recovery (asymmetric) ─────
    # citation_freq = N_ij / T_i = share of paper i's in-text citation
    # discussion devoted to j. A high share means i engages deeply with j,
    # the hallmark of building upon (inheriting) j's work.
    # Domain prior: >=0.10 (one tenth of all in-text discussion on a single
    # reference) is a strong "deep engagement" signal worth recovering.
    cf_recover_threshold: float = 0.10
    # >=0.15 is an even more decisive share -> high-confidence recovery.
    cf_high_threshold: float = 0.15
    # pagerank_target is the prestige/centrality of the cited paper j. A more
    # central target is more likely to be a foundational work being inherited;
    # used only as a confidence booster (never as the sole trigger), since its
    # absolute scale is dataset-dependent.
    pagerank_target_boost: float = 0.05

    # ── Subtask B: parallel vs peripheral (symmetric coupling) ─────────
    # Primary symmetric signals of "related/parallel work":
    # cocitation_salton: how often i and j are cited together by others
    # (normalized). Strong co-citation => the community treats them as related.
    # Domain prior: Salton index >=0.30 is a conventional "related" threshold.
    cocitation_salton_threshold: float = 0.30
    # bibcoupling_jaccard: shared references between i and j (Jaccard). Sharing
    # >=5% of the combined bibliography indicates overlapping foundations.
    bibcoupling_jaccard_threshold: float = 0.05
    # author_jaccard: author overlap. >=0.25 implies a shared research group,
    # a strong indicator of parallel/related (not peripheral) work.
    author_jaccard_threshold: float = 0.25

    # Content-similarity boosters (NOT primary): in tight topical corpora these
    # are uniformly high, so they only raise confidence, never decide alone.
    title_sim_threshold: float = 0.85
    abstract_sim_threshold: float = 0.90

    # ── Logging ────────────────────────────────────────────────────────
    log_level: str = "INFO"

    def to_metadata(self) -> dict:
        """Return a JSON-serialisable snapshot for product metadata."""
        data = asdict(self)
        data["stage2_version"] = STAGE2_VERSION
        return data


# Default location of the hand-labeled edge set (source_doi,target_doi,label).
DEFAULT_LABEL_CSV = "evaluate/CG-evalutate/citation_edges.csv"


@dataclass
class Stage2TrainConfig:
    """Full configuration for one Stage-2 model training run."""

    # ── Training data ──────────────────────────────────────────────────
    username: str = "administrator"
    # Datasets whose edge_features.parquet + citation_edgelist.csv supply the
    # feature rows; only edges also present in the label CSV are used.
    train_datasets: Tuple[str, ...] = ("test-173",)
    label_csv: str = DEFAULT_LABEL_CSV

    # ── Model ──────────────────────────────────────────────────────────
    # Key into training.MODEL_REGISTRY. random_forest wins on the current
    # labeled set (GroupKFold acc 0.559 / macro-F1 0.529); the boosting
    # variants overfit 118 samples (gbdt 0.537/0.504, hist_gbdt <=0.500).
    model_kind: str = "random_forest"
    # Overrides merged over the registry's small-sample defaults.
    model_params: Dict = field(default_factory=dict)
    random_state: int = 0

    # ── Evaluation ─────────────────────────────────────────────────────
    # "group": GroupKFold by citing paper, so no citing paper's edges span
    # folds (the honest cross-paper estimate).
    # "stratified": StratifiedKFold, an in-distribution upper bound only.
    cv_strategy: str = "group"
    n_splits: int = 4

    # Must match Stage2Config.use_stage1_label_feature at inference time.
    use_stage1_label_feature: bool = False

    # When empty, artifacts go to paths.stage2_model_dir() (models/stage2/).
    model_dir: str = ""

    # ── Logging ────────────────────────────────────────────────────────
    log_level: str = "INFO"

    def to_metadata(self) -> dict:
        """Return a JSON-serialisable snapshot for the training report."""
        data = asdict(self)
        data["train_datasets"] = list(self.train_datasets)
        data["stage2_model_version"] = STAGE2_MODEL_VERSION
        return data
