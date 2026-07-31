"""
Labeled training set assembly for the Stage-2 learned classifier.

A training row exists only where three sources agree on the same directed edge
``i -> j``: the hand-labeled edge CSV (the target), ``edge_features.parquet``
(the features) and Stage-1's ``citation_edgelist.csv`` (the LLM verdict, used
as an optional feature). Edges present in the labels but absent from the
feature table are reported as drops rather than silently imputed.

``groups`` holds the citing paper (``paper_i_doi``) so GroupKFold can keep all
edges of one citing paper inside a single fold; without it the CV estimate is
optimistic, because edges sharing a citing paper share most of their feature
values.
"""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np

from src.core.paths import graph_citation_edgelist_csv
from src.service.gragh.citation.index import normalize_doi
from src.service.gragh.evaluate.stage2.config import FINAL_LABELS
from src.service.gragh.evaluate.stage2.features import (
    FeatureVector,
    load_feature_table,
    lookup,
    model_feature_names,
    to_model_row,
)


EdgeKey = Tuple[str, str]


@dataclass
class LabeledDataset:
    """Design matrix plus everything needed to audit how it was built."""

    X: np.ndarray
    y: np.ndarray
    groups: np.ndarray
    edge_keys: List[EdgeKey]
    feature_names: Tuple[str, ...]
    # Raw vectors and Stage-1 verdicts of the same rows, so the rule-based
    # classifier can be scored on exactly this set as a baseline.
    feature_vectors: List[FeatureVector] = field(default_factory=list)
    stage1_labels: List[str] = field(default_factory=list)
    label_distribution: Dict[str, int] = field(default_factory=dict)
    group_distribution: Dict[str, int] = field(default_factory=dict)
    drops: Dict[str, int] = field(default_factory=dict)

    def summary(self) -> dict:
        """JSON-serialisable description for the training report."""
        return {
            "n_samples": int(len(self.y)),
            "n_features": int(self.X.shape[1]) if self.X.size else 0,
            "feature_names": list(self.feature_names),
            "label_distribution": self.label_distribution,
            "group_distribution": self.group_distribution,
            "n_groups": len(self.group_distribution),
            "drops": self.drops,
        }


def load_labels(csv_path, logger=None) -> Dict[EdgeKey, str]:
    """
    Read the hand-labeled edge CSV into ``{(i_doi, j_doi): label}``.

    Expected columns: ``source_doi``, ``target_doi``, ``label``. DOIs are
    normalized exactly like the feature table's keys so the join is exact.
    Labels outside the final label set are skipped.
    """
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"Stage-2 label CSV not found: {path}")

    labels: Dict[EdgeKey, str] = {}
    unknown_labels: Counter = Counter()
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [
            c for c in ("source_doi", "target_doi", "label")
            if c not in (reader.fieldnames or [])
        ]
        if missing:
            raise ValueError(
                f"Label CSV {path} is missing required columns {missing}; "
                f"found {reader.fieldnames}."
            )
        for row in reader:
            i_doi = normalize_doi(row.get("source_doi"))
            j_doi = normalize_doi(row.get("target_doi"))
            label = (row.get("label") or "").strip()
            if not i_doi or not j_doi:
                continue
            if label not in FINAL_LABELS:
                unknown_labels[label] += 1
                continue
            labels[(i_doi, j_doi)] = label

    if logger is not None:
        logger.info(
            "stage2-train: read {n} labeled edges from {p} (skipped {s})",
            n=len(labels), p=str(path), s=dict(unknown_labels),
        )
    return labels


def _read_stage1_labels(username: str, dataset_name: str) -> Dict[EdgeKey, str]:
    """Read Stage-1 labels for a dataset, keyed by normalized directed pair."""
    path = graph_citation_edgelist_csv(username, dataset_name)
    if not Path(path).exists():
        return {}
    stage1: Dict[EdgeKey, str] = {}
    with open(path, "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            key = (
                normalize_doi(row.get("source_doi")),
                normalize_doi(row.get("target_doi")),
            )
            if key[0] and key[1]:
                stage1[key] = (row.get("label") or "").strip()
    return stage1


def build_labeled_dataset(
    username: str,
    dataset_names,
    label_csv,
    use_stage1_label: bool = False,
    logger=None,
) -> LabeledDataset:
    """
    Join labels with features across one or more datasets into a design matrix.

    Args:
        username: Target user.
        dataset_names: Datasets supplying ``edge_features.parquet`` and Stage-1
            labels. Rows are concatenated; a duplicated edge keeps its first
            occurrence so dataset order is deterministic.
        label_csv: Path to the hand-labeled edge CSV.
        use_stage1_label: Append the Stage-1 verdict as an extra 0/1 column.
        logger: Optional loguru logger for progress and drop counts.

    Returns:
        A :class:`LabeledDataset` with ``X``/``y``/``groups`` plus drop counts.
    """
    labels = load_labels(label_csv, logger=logger)

    rows: List[List[float]] = []
    y: List[str] = []
    groups: List[str] = []
    edge_keys: List[EdgeKey] = []
    feature_vectors: List[FeatureVector] = []
    stage1_labels: List[str] = []

    seen: set = set()
    n_duplicate = 0

    for dataset_name in dataset_names:
        table = load_feature_table(username, dataset_name, logger=logger)
        stage1 = _read_stage1_labels(username, dataset_name)
        n_matched = 0
        for key, label in labels.items():
            if key not in table:
                continue
            if key in seen:
                n_duplicate += 1
                continue
            features = lookup(table, key[0], key[1])
            stage1_label = stage1.get(key, "")
            rows.append(to_model_row(features, stage1_label, use_stage1_label))
            y.append(label)
            groups.append(key[0])
            edge_keys.append(key)
            feature_vectors.append(features)
            stage1_labels.append(stage1_label)
            seen.add(key)
            n_matched += 1
        if logger is not None:
            logger.info(
                "stage2-train: dataset={d} matched {n} labeled edges "
                "({t} feature rows, {l} labels)",
                d=dataset_name, n=n_matched, t=len(table), l=len(labels),
            )

    n_no_feature_row = len(labels) - len(seen)

    X = np.array(rows, dtype=float) if rows else np.empty((0, 0), dtype=float)
    dataset = LabeledDataset(
        X=X,
        y=np.array(y, dtype=object),
        groups=np.array(groups, dtype=object),
        edge_keys=edge_keys,
        feature_names=model_feature_names(use_stage1_label),
        feature_vectors=feature_vectors,
        stage1_labels=stage1_labels,
        label_distribution=dict(Counter(y)),
        group_distribution=dict(Counter(groups)),
        drops={
            "labels_without_feature_row": int(n_no_feature_row),
            "duplicate_edges_across_datasets": int(n_duplicate),
        },
    )

    if logger is not None:
        logger.info(
            "stage2-train: dataset built n={n} labels={dist} groups={g} "
            "dropped(no feature row)={drop}",
            n=len(y), dist=dataset.label_distribution,
            g=len(dataset.group_distribution),
            drop=n_no_feature_row,
        )
    return dataset
