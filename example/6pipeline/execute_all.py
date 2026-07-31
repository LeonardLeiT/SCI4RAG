"""
End-to-end pipeline that assembles every workflow sub-step into one runner.

This script chains the individual example entry points (originally executed by
hand, one after another) into a single command. The per-file steps (MinerU
parsing, DOI resolution, section cleaning, reference/citation extraction) are
run concurrently with a configurable thread pool (``--workers``, default 10),
while the dataset-level steps (citation feature engineering, relation
evaluation Stage-1/Stage-2) run once, serially, after all files are processed.

Stage-2 uses the supervised edge classifier by default. Its model is a shared,
dataset-independent artifact (``models/stage2/edge_classifier.joblib``): S11
trains it only when it is missing or when ``--retrain-stage2`` is given, and the
labeled edges it trains on come from ``--stage2-train-datasets`` (which is
independent of the dataset being processed, since a fresh dataset has no
labels). Pass ``--stage2-classifier rule`` to fall back to the threshold table.

Manual order reproduced here:
    1load_document -> 2mineru_parse -> 1identify_doi -> 2resolve_doi ->
    3update_by_doi -> 1identify_doc_section -> 2combine_label -> 1reference ->
    2citation -> 1citation_feature -> 2citation_relation (Stage-1 +
    Stage-2 train + Stage-2 adjudicate)

Run:
    python -m example.6pipeline.execute_all
    python example/6pipeline/execute_all.py --username administrator --dataset test-20 --workers 10
    python example/6pipeline/execute_all.py --skip-stage2
    python example/6pipeline/execute_all.py --retrain-stage2 --stage2-train-datasets test-173
    python example/6pipeline/execute_all.py --stage2-classifier rule
"""

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Dict, List, Sequence

# Ensure the project root is importable when run as a plain script.
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# ── Stage 0 / per-file services ────────────────────────────────────────────
from src.core.states import DoiStatus
from src.service.document.load_document import (
    register_new_pdfs, load_document_metadata,
)
from src.service.document.delete_document import delete_document
from src.service.parse.mineru.api.parser import parse_doc
from src.service.extractor.doi import identify_DOI
from src.service.doimeta.fetcher import fetch_DOI_metadata, update_doc_info
from src.service.document.clean_markdown import (
    identify_main_section, identify_detail,
    combine_label_structure, clean_document,
)
from src.service.extractor.reference import process_references
from src.service.extractor.citation import (
    process_citations, process_citation_aggregation,
)

# ── Dataset-level pipelines ─────────────────────────────────────────────────
from src.core.paths import stage2_model_bundle
from src.service.gragh.citation.config import CitationFeatureConfig
from src.service.gragh.citation.pipeline import run as run_citation_features
from src.service.gragh.evaluate.config import RelationEvalConfig
from src.service.gragh.evaluate.pipeline import run as run_relation_stage1
from src.service.gragh.evaluate.stage2.config import (
    CLASSIFIER_LEARNED, CLASSIFIER_RULE, Stage2Config, Stage2TrainConfig,
)
from src.service.gragh.evaluate.stage2.pipeline import run_stage2
from src.service.gragh.evaluate.stage2.training import train_stage2_model


# ============================================================================
# Concurrency helper
# ============================================================================

def run_stage_concurrently(
    stage_name: str,
    func: Callable[[dict], object],
    username: str,
    dataset_name: str,
    workers: int,
) -> Dict[str, int]:
    """
    Run a per-file step concurrently over every document in the dataset.

    Metadata is reloaded fresh here so this stage sees any documents.json
    changes made by the previous stage (e.g. renames from update_doc_info).
    Each file is an isolated task: a failure is logged and counted but never
    aborts the batch. The thread-pool size doubles as the per-batch concurrency
    (``workers`` files processed at a time).

    Args:
        stage_name: Human-readable label used in progress output.
        func: Callable applied to a single ``file_data`` dict.
        username: Dataset owner.
        dataset_name: Dataset name.
        workers: Maximum number of files processed concurrently.

    Returns:
        Dict with ``total`` / ``ok`` / ``failed`` counts.
    """
    pdf_files_data = load_document_metadata(username, dataset_name)
    total = len(pdf_files_data)

    print(f"\n{'='*70}")
    print(f"[{stage_name}] start | files={total} | workers={workers}")
    print(f"{'='*70}")

    if total == 0:
        print(f"[{stage_name}] no files to process, skipping.")
        return {"total": 0, "ok": 0, "failed": 0}

    ok = 0
    failed: List[str] = []
    started = time.time()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_id = {
            executor.submit(func, file_data): file_id
            for file_id, file_data in pdf_files_data.items()
        }
        done = 0
        for future in as_completed(future_to_id):
            file_id = future_to_id[future]
            done += 1
            try:
                future.result()
                ok += 1
                print(f"[{stage_name}] ({done}/{total}) OK   {file_id}")
            except Exception as exc:  # noqa: BLE001 - isolate per-file failure
                failed.append(file_id)
                print(f"[{stage_name}] ({done}/{total}) FAIL {file_id}: "
                      f"{type(exc).__name__}: {exc}")

    elapsed = time.time() - started
    print(f"[{stage_name}] done | ok={ok} failed={len(failed)} "
          f"| {elapsed:.1f}s")
    if failed:
        print(f"[{stage_name}] failed file_ids: {failed}")

    return {"total": total, "ok": ok, "failed": len(failed)}


# ============================================================================
# Per-file stage callables (some chain two sub-steps for one file)
# ============================================================================

def _stage_update_by_doi(file_data: dict) -> None:
    """
    S4: rename resolved documents by their DOI title, and purge documents whose
    DOI could not be resolved after S3 (DOI_state still Not_DOI).

    Unresolved documents have no doi.json/title, so downstream stages (S5-S8)
    would waste LLM/CrossRef calls on them and produce incomplete artifacts,
    while the dataset-level stages (S9-S11) exclude them anyway. Removing the
    record together with its PDF, parse and clean directories here keeps the
    dataset consistent. delete_document is lock-safe under concurrency.
    """
    if file_data.get("DOI_state") == DoiStatus.NOT_DOI:
        print(f"[S4 update by DOI] purge unresolved (Not_DOI): "
              f"{file_data['file_id']} ({(file_data.get('file_name') or '')[:50]})")
        delete_document(file_data)
        return
    update_doc_info(file_data)


def _stage_doc_section(file_data: dict) -> None:
    identify_main_section(file_data)
    identify_detail(file_data)


def _stage_combine_label(file_data: dict) -> None:
    combine_label_structure(file_data)
    clean_document(file_data)


def _stage_citation(file_data: dict) -> None:
    process_citations(file_data)
    process_citation_aggregation(file_data)


# ============================================================================
# Orchestration
# ============================================================================

def run_per_file_stages(username: str, dataset_name: str, workers: int) -> None:
    """Execute S1-S8 in order; each stage runs its files concurrently."""
    stages = [
        ("S1 mineru parse", parse_doc),
        ("S2 identify DOI", identify_DOI),
        ("S3 resolve DOI", fetch_DOI_metadata),
        ("S4 update by DOI", _stage_update_by_doi),
        ("S5 identify section", _stage_doc_section),
        ("S6 combine label", _stage_combine_label),
        ("S7 references", process_references),
        ("S8 citations", _stage_citation),
    ]
    for stage_name, func in stages:
        run_stage_concurrently(stage_name, func, username, dataset_name, workers)


def ensure_stage2_model(
    username: str,
    train_datasets: Sequence[str],
    label_csv: str,
    retrain: bool,
) -> str:
    """
    S11: make sure a trained Stage-2 model exists, then report which one is used.

    The model is a shared artifact rather than a per-dataset one, so it is
    trained only when missing or when a retrain is explicitly requested. A
    training failure (e.g. the training datasets have no labeled edge with
    features yet) degrades Stage-2 to the rule-based table instead of aborting
    the whole pipeline.

    Args:
        username: Owner of the training datasets.
        train_datasets: Datasets whose labeled edges train the model; empty
            falls back to the Stage2TrainConfig default.
        label_csv: Hand-labeled edge CSV (source_doi,target_doi,label); empty
            falls back to the Stage2TrainConfig default.
        retrain: Retrain even when a model already exists.

    Returns:
        The classifier kind Stage-2 should use: ``learned`` when a model is
        available, ``rule`` when training failed.
    """
    train_defaults = Stage2TrainConfig()
    train_datasets = tuple(train_datasets) or train_defaults.train_datasets
    label_csv = label_csv or train_defaults.label_csv

    bundle = stage2_model_bundle()
    print(f"\n{'='*70}\n[S11 stage2 model] start\n{'='*70}")

    if bundle.exists() and not retrain:
        print(f"[S11 stage2 model] reusing existing model: {bundle}")
        print("[S11 stage2 model] pass --retrain-stage2 to retrain it.")
        return CLASSIFIER_LEARNED

    reason = ("--retrain-stage2 requested" if retrain
              else f"no model found at {bundle}")
    print(f"[S11 stage2 model] training ({reason}) | "
          f"datasets={list(train_datasets)} labels={label_csv}")
    try:
        summary = train_stage2_model(Stage2TrainConfig(
            username=username,
            train_datasets=train_datasets,
            label_csv=label_csv,
        ))
    except Exception as exc:  # noqa: BLE001 - never abort the pipeline for this
        print(f"[S11 stage2 model] FAILED: {type(exc).__name__}: {exc}")
        print("[S11 stage2 model] falling back to the rule-based classifier "
              "for Stage-2.")
        return CLASSIFIER_RULE

    print(f"[S11 stage2 model] trained {summary['model_kind']} on "
          f"{summary['n_samples']} labeled edges "
          f"({summary['n_groups']} citing papers)")
    print(f"[S11 stage2 model] CV ({summary['cv_strategy']}): "
          f"accuracy={summary['cv_accuracy']:.3f} "
          f"macro_f1={summary['cv_macro_f1']:.3f}")
    for name, metrics in summary["baselines"].items():
        print(f"[S11 stage2 model] baseline {name}: "
              f"accuracy={metrics['accuracy']:.3f} "
              f"macro_f1={metrics['macro_f1']:.3f}")
    print(f"[S11 stage2 model] bundle : {summary['model_bundle']}")
    print(f"[S11 stage2 model] report : {summary['training_report']}")
    return CLASSIFIER_LEARNED


def run_dataset_stages(
    username: str,
    dataset_name: str,
    skip_stage2: bool,
    stage2_classifier: str = CLASSIFIER_LEARNED,
    stage2_train_datasets: Sequence[str] = (),
    stage2_label_csv: str = "",
    retrain_stage2: bool = False,
) -> None:
    """Execute S9-S12 once, serially, after per-file processing completes."""
    # S9: citation feature engineering.
    print(f"\n{'='*70}\n[S9 citation feature] start\n{'='*70}")
    feat_summary = run_citation_features(
        CitationFeatureConfig(username=username, dataset_name=dataset_name)
    )
    print("=== Citation feature engineering complete ===")
    print(f"Local papers       : {feat_summary['n_local_papers']}")
    print(f"Candidate edges    : {feat_summary['n_candidate_rows']}")
    print(f"Output directory   : {feat_summary['output_dir']}")

    # S10: relation evaluation Stage-1 (per-edge LLM loop stays serial).
    print(f"\n{'='*70}\n[S10 relation Stage-1] start\n{'='*70}")
    s1_summary = run_relation_stage1(
        RelationEvalConfig(username=username, dataset_name=dataset_name)
    )
    print("=== Stage-1 citation edge relation evaluation complete ===")
    print(f"Local papers        : {s1_summary['n_local_papers']}")
    print(f"Directed edges      : {s1_summary['n_directed_edges']}")
    print(f"Label distribution  : {s1_summary['label_distribution']}")
    print(f"Output directory    : {s1_summary['output_dir']}")

    # S11-S12: relation evaluation Stage-2 (adjudicate Stage-1 unknown edges).
    if skip_stage2:
        print(f"\n[S11 stage2 model] skipped (--skip-stage2).")
        print(f"[S12 relation Stage-2] skipped (--skip-stage2).")
        return

    # S11: provision the learned model (train on first run / on request).
    classifier_kind = stage2_classifier
    if classifier_kind == CLASSIFIER_LEARNED:
        classifier_kind = ensure_stage2_model(
            username=username,
            train_datasets=stage2_train_datasets,
            label_csv=stage2_label_csv,
            retrain=retrain_stage2,
        )
    else:
        print(f"\n[S11 stage2 model] skipped "
              f"(--stage2-classifier {classifier_kind}).")

    # S12: adjudicate every edge with the selected classifier.
    print(f"\n{'='*70}\n[S12 relation Stage-2] start "
          f"(classifier={classifier_kind})\n{'='*70}")
    s2_summary = run_stage2(
        Stage2Config(
            username=username,
            dataset_name=dataset_name,
            classifier_kind=classifier_kind,
        )
    )
    print("=== Stage-2 feature adjudication complete ===")
    print(f"Classifier          : {s2_summary['classifier']} "
          f"({s2_summary['classifier_kind']})")
    print(f"Edges               : {s2_summary['n_edges']}")
    print(f"Stage-1 labels      : {s2_summary['stage1_label_distribution']}")
    print(f"Final labels        : {s2_summary['final_label_distribution']}")
    print(f"Confidence tiers    : {s2_summary['confidence_tier_distribution']}")
    print(f"Output directory    : {s2_summary['output_dir']}")


def parse_args(argv=None) -> argparse.Namespace:
    train_defaults = Stage2TrainConfig()
    parser = argparse.ArgumentParser(
        description="Run the full SCI4RAG document-to-graph pipeline end to end.",
    )
    parser.add_argument("--username", default="administrator",
                        help="Dataset owner (default: administrator).")
    parser.add_argument("--dataset", dest="dataset_name", default="test-20",
                        help="Dataset name (default: test-20).")
    parser.add_argument("--workers", type=int, default=10,
                        help="Concurrent files per batch for per-file stages "
                             "(default: 10).")
    parser.add_argument("--skip-stage2", action="store_true",
                        help="Skip relation-evaluation Stage-2 (runs by default).")
    # ── Stage-2 classifier / model provisioning ──────────────────────────
    parser.add_argument("--stage2-classifier", dest="stage2_classifier",
                        choices=[CLASSIFIER_LEARNED, CLASSIFIER_RULE],
                        default=CLASSIFIER_LEARNED,
                        help="learned: supervised model, trained on first run "
                             "(default); rule: threshold decision table.")
    parser.add_argument("--retrain-stage2", dest="retrain_stage2",
                        action="store_true",
                        help="Retrain the Stage-2 model even if one exists "
                             "(otherwise it is trained only when missing).")
    parser.add_argument("--stage2-train-datasets", dest="stage2_train_datasets",
                        nargs="+", default=list(train_defaults.train_datasets),
                        help="Datasets whose labeled edges train the Stage-2 "
                             "model, independent of --dataset "
                             f"(default: {list(train_defaults.train_datasets)}).")
    parser.add_argument("--stage2-label-csv", dest="stage2_label_csv",
                        default=train_defaults.label_csv,
                        help="Hand-labeled edges for Stage-2 training "
                             f"(default: {train_defaults.label_csv}).")
    return parser.parse_args(argv)


def main(argv=None) -> None:
    args = parse_args(argv)
    username, dataset_name, workers = args.username, args.dataset_name, args.workers

    overall_started = time.time()
    print(f"\n{'#'*70}")
    print(f"# SCI4RAG pipeline | user={username} dataset={dataset_name} "
          f"workers={workers}")
    if not args.skip_stage2:
        print(f"# Stage-2 classifier={args.stage2_classifier}"
              f"{' (forced retrain)' if args.retrain_stage2 else ''}"
              f" | train datasets={args.stage2_train_datasets}")
    print(f"{'#'*70}")

    # Stage 0: register any new PDFs in the dataset (once).
    print(f"\n{'='*70}\n[S0 register PDFs] start\n{'='*70}")
    new_count = register_new_pdfs(username, dataset_name)
    print(f"[S0 register PDFs] registered {new_count} new PDF(s).")

    # S1-S8: per-file concurrent stages.
    run_per_file_stages(username, dataset_name, workers)

    # S9-S12: dataset-level serial stages.
    run_dataset_stages(
        username=username,
        dataset_name=dataset_name,
        skip_stage2=args.skip_stage2,
        stage2_classifier=args.stage2_classifier,
        stage2_train_datasets=args.stage2_train_datasets,
        stage2_label_csv=args.stage2_label_csv,
        retrain_stage2=args.retrain_stage2,
    )

    elapsed = time.time() - overall_started
    print(f"\n{'#'*70}")
    print(f"# Pipeline complete in {elapsed:.1f}s")
    print(f"{'#'*70}")


if __name__ == "__main__":
    main()
