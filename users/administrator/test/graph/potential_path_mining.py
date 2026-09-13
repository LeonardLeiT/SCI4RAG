"""Discover observed and potentially novel two-hop paths in a merged KG.

A path ``A -> B -> C`` is observed when at least one DOI jointly supports
both constituent edges. It is a potential path when each edge has DOI-level
support but the two support sets are disjoint, meaning that no loaded paper
reports the complete path. Node ``G_path`` metadata is used together with edge
evidence so every decision remains source traceable.
"""

import json
import math
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


def _normalize_doi(value: Any) -> str:
    """Normalize DOI values before provenance-set operations."""
    doi = str(value or "").strip().lower()
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi)
    return doi.rstrip(".,; ")


def _path_dois(records: Iterable[Dict[str, Any]]) -> Set[str]:
    """Extract normalized, non-empty DOI values from G_path records."""
    return {
        doi
        for record in records
        if (doi := _normalize_doi(record.get("doi")))
    }


def _node_dois(node: Dict[str, Any]) -> Set[str]:
    """Return DOI sources recorded directly on a merged entity node."""
    return _path_dois(node.get("G_path", [])) | {
        doi
        for value in node.get("source_dois", [])
        if (doi := _normalize_doi(value))
    }


def _edge_dois(edge: Dict[str, Any]) -> Set[str]:
    """Return DOI sources recorded on an entity relation edge."""
    return _path_dois(edge.get("G_path", [])) | {
        doi
        for value in edge.get("source_dois", [])
        if (doi := _normalize_doi(value))
    }


def segment_support_dois(
    edge: Dict[str, Any],
    source_node: Dict[str, Any],
    target_node: Dict[str, Any],
) -> Set[str]:
    """Calculate DOI support for one path segment.

    Edge evidence is intersected with both endpoint-node ``G_path`` sets when
    all are available. For legacy data without edge provenance, co-occurrence
    in the endpoint node provenance is used as a conservative fallback.
    """
    source_dois = _node_dois(source_node)
    target_dois = _node_dois(target_node)
    edge_dois = _edge_dois(edge)
    node_joint = source_dois & target_dois

    if edge_dois and node_joint:
        return edge_dois & node_joint
    if edge_dois:
        return edge_dois
    return node_joint


def _relation_description(edge: Dict[str, Any]) -> str:
    """Return a displayable relation description from either graph schema."""
    if edge.get("description"):
        return str(edge["description"])
    return " | ".join(str(value) for value in edge.get("descriptions", []) if value)


def _path_score(first_edge: Dict[str, Any], second_edge: Dict[str, Any]) -> float:
    """Rank candidates by the geometric mean of edge support and graph scores."""
    first_support = max(1.0, float(first_edge.get("support_count", 1)))
    second_support = max(1.0, float(second_edge.get("support_count", 1)))
    support_score = math.sqrt(first_support * second_support)
    first_graph = max(0.05, float(first_edge.get("convolution_score", 1.0)))
    second_graph = max(0.05, float(second_edge.get("convolution_score", 1.0)))
    return round(support_score * math.sqrt(first_graph * second_graph), 6)


def classify_two_hop_paths(
    graph: Dict[str, Any],
    *,
    allowed_edge_types: Optional[Sequence[str]] = None,
    include_cycles: bool = False,
) -> Dict[str, Any]:
    """Classify all directed ``A -> B -> C`` paths by DOI co-support.

    Args:
        graph: Unified graph produced by ``multi_kg_merge.py``.
        allowed_edge_types: Optional subset of edge types to search.
        include_cycles: Whether to retain paths where A equals C.

    Returns:
        Dictionary containing ``observed_paths`` and ``potential_paths``.
    """
    nodes = {
        str(node.get("id") or node.get("name")): node
        for node in graph.get("nodes", [])
    }
    allowed = set(allowed_edge_types or [])
    edges = [
        edge for edge in graph.get("edges", [])
        if not allowed or edge.get("type") in allowed
    ]
    outgoing = defaultdict(list)
    for edge in edges:
        if edge.get("source") in nodes and edge.get("target") in nodes:
            outgoing[str(edge["source"])].append(edge)

    observed_paths = []
    potential_paths = []
    seen = set()

    for first_edge in edges:
        source_id = str(first_edge.get("source", ""))
        middle_id = str(first_edge.get("target", ""))
        if source_id not in nodes or middle_id not in nodes:
            continue

        for second_edge in outgoing.get(middle_id, []):
            target_id = str(second_edge.get("target", ""))
            if target_id not in nodes:
                continue
            if not include_cycles and source_id == target_id:
                continue

            signature = (
                source_id,
                middle_id,
                target_id,
                first_edge.get("type"),
                _relation_description(first_edge),
                second_edge.get("type"),
                _relation_description(second_edge),
            )
            if signature in seen:
                continue
            seen.add(signature)

            first_support = segment_support_dois(
                first_edge, nodes[source_id], nodes[middle_id]
            )
            second_support = segment_support_dois(
                second_edge, nodes[middle_id], nodes[target_id]
            )
            if not first_support or not second_support:
                # A segment without source evidence cannot be used to claim an
                # observed fact or propose a traceable potential path.
                continue

            joint_support = first_support & second_support
            path_type = "observed" if joint_support else "potential"
            record = {
                "path_type": path_type,
                "nodes": [
                    {"id": source_id, "name": nodes[source_id].get("name", source_id)},
                    {"id": middle_id, "name": nodes[middle_id].get("name", middle_id)},
                    {"id": target_id, "name": nodes[target_id].get("name", target_id)},
                ],
                "segments": [
                    {
                        "source": source_id,
                        "target": middle_id,
                        "type": first_edge.get("type"),
                        "description": _relation_description(first_edge),
                        "support_dois": sorted(first_support),
                        "G_path": first_edge.get("G_path", []),
                    },
                    {
                        "source": middle_id,
                        "target": target_id,
                        "type": second_edge.get("type"),
                        "description": _relation_description(second_edge),
                        "support_dois": sorted(second_support),
                        "G_path": second_edge.get("G_path", []),
                    },
                ],
                "joint_support_dois": sorted(joint_support),
                "candidate_score": _path_score(first_edge, second_edge),
            }
            if path_type == "potential":
                record["novelty_reason"] = (
                    "Both relations have DOI-level evidence, but their DOI "
                    "support sets do not intersect; no loaded paper jointly "
                    "reports the complete two-hop path."
                )
                potential_paths.append(record)
            else:
                observed_paths.append(record)

    observed_paths.sort(key=lambda item: item["candidate_score"], reverse=True)
    potential_paths.sort(key=lambda item: item["candidate_score"], reverse=True)
    return {
        "metadata": {
            "method": "doi_joint_support_two_hop_path_classification",
            "searched_edge_count": len(edges),
            "observed_path_count": len(observed_paths),
            "potential_path_count": len(potential_paths),
            "allowed_edge_types": sorted(allowed) if allowed else "all",
        },
        "observed_paths": observed_paths,
        "potential_paths": potential_paths,
    }


def load_merged_kg(path: str | Path) -> Dict[str, Any]:
    """Load a merged knowledge graph JSON file."""
    with open(path, "r", encoding="utf-8") as file:
        graph = json.load(file)
    if not isinstance(graph, dict):
        raise ValueError("Merged KG must be a JSON object")
    return graph


def save_path_candidates(result: Dict[str, Any], output_path: str | Path) -> Path:
    """Save observed and potential path candidates to JSON."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, indent=2)
    return path


def run_potential_path_mining(
    merged_kg_path: str | Path,
    output_path: str | Path,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Load a final KG, classify two-hop paths, and save the candidates."""
    result = classify_two_hop_paths(load_merged_kg(merged_kg_path), **kwargs)
    save_path_candidates(result, output_path)
    print(
        "[INFO] Knowledge paths saved: "
        f"observed={len(result['observed_paths'])}, "
        f"potential={len(result['potential_paths'])}, path={output_path}"
    )
    return result
