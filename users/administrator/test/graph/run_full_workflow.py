"""Run the complete five-paper graph workflow with resumable artifacts.

Order:
1. classify typed paper relations from the bundled ``binet`` network;
2. build and prune every single-paper entity KG;
3. merge entities in Inheritance, Parallel, GlobalFAISS order;
4. discover observed and potential two-hop knowledge paths.

All generated files remain below ``users/<user>/<dataset>/graph``. Existing
stage products are reused unless ``--force`` is supplied.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

import networkx as nx

from multi_kg_merge import run_multi_kg_merge
from paper_relation_pipeline import DEFAULT_FORK_ROOT, run_paper_relation_pipeline
from potential_path_mining import classify_two_hop_paths, save_path_candidates
from step1_parse import run_step1
from step2_mine import run_step2
from step3_ultra_align import run_step3
from step4_visualize import run_step4


GRAPH_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = GRAPH_DIR.parent.parent.parent.parent


def discover_file_ids(username: str, dataset_name: str) -> list[str]:
    """Return DOI-bearing paper directories in stable order."""
    root = PROJECT_ROOT / "users" / username / dataset_name / "data_clean"
    return [
        path.name for path in sorted(root.iterdir())
        if path.is_dir()
        and (path / "document.md").exists()
        and (path / "doi.json").exists()
    ]


def _single_paper_paths(file_id: str) -> Dict[str, Path]:
    """Return the four resumable single-paper stage products."""
    root = GRAPH_DIR / "single_papers" / file_id
    return {
        "tree": root / "01_tree.json",
        "raw": root / "02_raw.json",
        "final": root / "03_final.json",
        "html": root / "final_graph.html",
    }


def repair_single_paper_provenance(
    username: str, dataset_name: str, file_id: str
) -> None:
    """Repair DOI/path metadata in cached products from the former root bug.

    This is intentionally deterministic: no LLM calls are repeated. Both live
    edges/nodes and the pruning audit's removed edges are traversed so every
    ``G_path`` record receives the same DOI-level source identity.
    """
    source_dir = (
        PROJECT_ROOT / "users" / username / dataset_name / "data_clean" / file_id
    )
    with open(source_dir / "doi.json", "r", encoding="utf-8") as file:
        doi_metadata = json.load(file)
    doi = str(doi_metadata.get("doi") or "").strip().lower()
    document_path = str(source_dir / "document.md")

    def repair(value: Any) -> None:
        if isinstance(value, dict):
            # Provenance records always carry one of these locator fields.
            if "file_id" in value and (
                "section_path" in value
                or "local_entity" in value
                or "document_path" in value
            ):
                value["doi"] = doi
                value["file_id"] = file_id
                value["document_path"] = document_path
            for child in value.values():
                repair(child)
        elif isinstance(value, list):
            for child in value:
                repair(child)

    for name in ("02_raw.json", "03_final.json"):
        path = _single_paper_paths(file_id)["raw" if name.startswith("02") else "final"]
        if not path.exists():
            continue
        with open(path, "r", encoding="utf-8") as file:
            data = json.load(file)
        metadata = data.setdefault("metadata", {})
        metadata.update({
            "doi": doi,
            "file_id": file_id,
            "document_path": document_path,
            "title": doi_metadata.get("title"),
            "bibkey": doi_metadata.get("bibkey"),
        })
        repair(data)
        with open(path, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)


def run_single_papers(
    username: str,
    dataset_name: str,
    *,
    force: bool = False,
    peripheral_threshold: float = 0.38,
) -> list[dict]:
    """Build all local single-paper KGs, reusing successful prior stages."""
    summaries = []
    for file_id in discover_file_ids(username, dataset_name):
        paths = _single_paper_paths(file_id)
        print(f"\n[INFO] Single-paper KG: {file_id}")
        if force or not paths["tree"].exists():
            run_step1(username, dataset_name, file_id)
        if force or not paths["raw"].exists():
            run_step2(username, dataset_name, file_id)
        if force or not paths["final"].exists():
            graph = run_step3(
                username,
                dataset_name,
                file_id,
                peripheral_threshold=peripheral_threshold,
            )
        else:
            with open(paths["final"], "r", encoding="utf-8") as file:
                graph = json.load(file)
        repair_single_paper_provenance(username, dataset_name, file_id)
        # Reload after repair so the summary and merger see the corrected data.
        with open(paths["final"], "r", encoding="utf-8") as file:
            graph = json.load(file)
        if force or not paths["html"].exists():
            run_step4(username, dataset_name, file_id)
        pruning = graph.get("metadata", {}).get("peripheral_pruning", {})
        summaries.append({
            "file_id": file_id,
            "path": str(paths["final"]),
            "node_count": len(graph.get("nodes", [])),
            "edge_count": len(graph.get("edges", [])),
            "pruned_peripheral_edge_count": int(
                pruning.get("removed_peripheral_edges", 0)
            ),
            "edge_types": dict(Counter(
                edge.get("type") for edge in graph.get("edges", [])
            )),
        })
    return summaries


def write_unified_gexf(graph: dict, path: Path) -> Path:
    """Write a compact GEXF view of the merged entity graph."""
    output = nx.MultiDiGraph()
    for node in graph.get("nodes", []):
        output.add_node(
            node["id"],
            name=node.get("name", ""),
            aliases=" | ".join(node.get("aliases", [])),
            source_dois=" | ".join(node.get("source_dois", [])),
        )
    for edge in graph.get("edges", []):
        output.add_edge(
            edge["source"],
            edge["target"],
            type=edge.get("type", ""),
            description=edge.get("description", ""),
            source_dois=" | ".join(edge.get("source_dois", [])),
            support_count=int(edge.get("support_count", 1)),
        )
    nx.write_gexf(output, path)
    return path


def run_full_workflow(
    username: str = "administrator",
    dataset_name: str = "test",
    *,
    fork_root: Path = DEFAULT_FORK_ROOT,
    force: bool = False,
    relation_embedder: Optional[Any] = None,
    stage1_classifier: Optional[Any] = None,
    merge_embedder: Optional[Any] = None,
) -> dict:
    """Execute the complete workflow and persist a final audit report."""
    started = datetime.now(timezone.utc)
    relations_path = GRAPH_DIR / "paper_relations_final.json"
    if force or not relations_path.exists():
        relations = run_paper_relation_pipeline(
            username,
            dataset_name,
            fork_root=fork_root,
            embedder=relation_embedder,
            stage1_classifier=stage1_classifier,
        )
    else:
        with open(relations_path, "r", encoding="utf-8") as file:
            relations = json.load(file)

    single_papers = run_single_papers(
        username, dataset_name, force=force
    )
    kg_paths = [item["path"] for item in single_papers]
    unified_path = GRAPH_DIR / "unified_kg.json"
    unified = run_multi_kg_merge(
        kg_paths,
        relations_path,
        unified_path,
        embedder=merge_embedder,
    )
    gexf_path = write_unified_gexf(unified, GRAPH_DIR / "unified_kg.gexf")

    paths = classify_two_hop_paths(unified)
    potential_path = GRAPH_DIR / "potential_paths.json"
    save_path_candidates(paths, potential_path)

    report = {
        "generated_at": started.isoformat(),
        "username": username,
        "dataset_name": dataset_name,
        "paper_relations": {
            "node_count": len(relations.get("nodes", [])),
            "edge_count": len(relations.get("edges", [])),
            "label_distribution": dict(Counter(
                edge.get("type") for edge in relations.get("edges", [])
            )),
            "path": str(relations_path),
        },
        "single_papers": single_papers,
        "unified_kg": {
            "node_count": len(unified.get("nodes", [])),
            "edge_count": len(unified.get("edges", [])),
            "merge_event_count": len(
                unified.get("metadata", {}).get("merge_events", [])
            ),
            "json_path": str(unified_path),
            "gexf_path": str(gexf_path),
        },
        "path_mining": {
            **paths.get("metadata", {}),
            "path": str(potential_path),
        },
    }
    report_path = GRAPH_DIR / "workflow_report.json"
    with open(report_path, "w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    print(f"\n[INFO] Full workflow report saved to {report_path}")
    return report


def main(argv: Optional[Sequence[str]] = None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", default="administrator")
    parser.add_argument("--dataset", default="test")
    parser.add_argument("--fork-root", type=Path, default=DEFAULT_FORK_ROOT)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    return run_full_workflow(
        args.username,
        args.dataset,
        fork_root=args.fork_root,
        force=args.force,
    )


if __name__ == "__main__":
    main()
