"""Step 3: align entities and prune weak Peripheral edges in one paper."""

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
from pydantic import BaseModel, Field

from graph_config import get_chat_config


VALID_EDGE_TYPES = {"Inheritance", "Parallel", "Peripheral"}
EDGE_TYPE_WEIGHTS = {
    "Inheritance": 1.0,
    "Parallel": 0.85,
    "Peripheral": 0.35,
}


class EntityMapping(BaseModel):
    """Alias-to-canonical-name mapping returned by the chat model."""

    mapping: Dict[str, str] = Field(
        description="KEY is an alias and VALUE is its canonical entity name."
    )


def _project_root() -> Path:
    """Return the SCI4RAG project root."""
    return Path(__file__).resolve().parent.parent.parent.parent


def _unique_dicts(values: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deduplicate dictionaries while preserving their original order."""
    output = []
    seen = set()
    for value in values:
        signature = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if signature not in seen:
            seen.add(signature)
            output.append(value)
    return output


def clean_entity(text: str) -> str:
    """Normalize entity spelling without discarding scientific qualifiers.

    Unlike the earlier implementation, this function does not remove words
    such as ``high`` or blindly trim a trailing ``s``. Those transformations
    can collapse scientifically different entities or corrupt words such as
    ``physics`` and ``analysis``.
    """
    value = re.sub(r"\s+", " ", str(text or "")).strip(" \t\r\n.,;:")
    synonym_map = {
        "thermostability": "Thermal Stability",
        "cu": "Copper",
        "pt": "Platinum",
        "ni": "Nickel",
        "al": "Aluminum",
        "ag": "Silver",
        "sc": "Schwarz Crystal",
        "ctb": "Coherent Twin Boundary",
        "ctbs": "Coherent Twin Boundary",
        "gb": "Grain Boundary",
        "gbs": "Grain Boundary",
        "kc": "Kelvin Crystal",
        "tpms": "Triply Periodic Minimal Surface",
        "fcc": "Face-Centered Cubic",
        "md": "Molecular Dynamics",
    }
    if value.casefold() in synonym_map:
        return synonym_map[value.casefold()]
    if not value:
        return ""
    return value if any(char.isupper() for char in value[1:]) else value.title()


def _normalise_edge_type(value: Any) -> str:
    """Return a supported edge type, defaulting unknown legacy data safely."""
    lookup = {item.casefold(): item for item in VALID_EDGE_TYPES}
    return lookup.get(str(value or "").strip().casefold(), "Peripheral")


def _load_raw_graph(path: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Load both the current graph schema and the legacy triplet-list schema."""
    with open(path, "r", encoding="utf-8") as file:
        data = json.load(file)
    if isinstance(data, list):
        return {}, data
    if not isinstance(data, dict):
        raise ValueError(f"Unsupported graph data in {path}")
    return dict(data.get("metadata", {})), list(data.get("edges", data.get("triplets", [])))


def _build_alignment_chain(
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
):
    """Build the optional LLM alias-alignment chain."""
    try:
        from langchain_core.output_parsers import JsonOutputParser
        from langchain_core.prompts import ChatPromptTemplate
        from langchain_openai import ChatOpenAI
    except ImportError as error:
        raise RuntimeError(
            "Entity alignment requires langchain-core and langchain-openai"
        ) from error

    config = get_chat_config()
    api_key = api_key or config.get("api_key")
    base_url = base_url or config.get("base_url")
    model = model or config.get("model") or "deepseek-chat"
    if not api_key:
        raise ValueError("chatmodel.apiKey is missing from config.json")

    llm = ChatOpenAI(
        temperature=0.0,
        model=model,
        api_key=api_key,
        base_url=base_url,
    )
    parser = JsonOutputParser(pydantic_object=EntityMapping)
    prompt = ChatPromptTemplate.from_messages([
        ("system", """You normalize scientific entity names.
Return mappings only for true aliases, acronyms, spelling variants, or exact
synonyms. Do not merge merely related, broader, narrower, causal, or competing
concepts. Prefer the most explicit and scientifically precise canonical name.
{format_instructions}"""),
        ("human", "ENTITIES:\n{entities}"),
    ])
    return prompt | llm | parser, parser


def align_entities_with_llm(
    entities: List[str],
    api_key: Optional[str] = None,
) -> Dict[str, str]:
    """Return conservative within-paper alias mappings from the chat model."""
    if len(entities) < 2:
        return {}
    chain, parser = _build_alignment_chain(api_key=api_key)
    result = chain.invoke({
        "entities": json.dumps(sorted(entities), ensure_ascii=False),
        "format_instructions": parser.get_format_instructions(),
    })
    mapping = result.get("mapping", {})
    return {
        clean_entity(alias): clean_entity(canonical)
        for alias, canonical in mapping.items()
        if clean_entity(alias) and clean_entity(canonical)
    }


def normalize_and_merge_edges(
    raw_edges: Iterable[Dict[str, Any]],
    entity_mapping: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Normalize entity names and merge exact duplicate evidence edges."""
    entity_mapping = entity_mapping or {}
    merged: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}

    for raw_edge in raw_edges:
        source = clean_entity(raw_edge.get("source", ""))
        target = clean_entity(raw_edge.get("target", ""))
        source = entity_mapping.get(source, source)
        target = entity_mapping.get(target, target)
        if not source or not target or source.casefold() == target.casefold():
            continue

        edge_type = _normalise_edge_type(
            raw_edge.get("type") or raw_edge.get("edge_type")
        )
        description = str(
            raw_edge.get("description") or raw_edge.get("relation") or ""
        ).strip()
        signature = (source.casefold(), target.casefold(), edge_type, description.casefold())
        evidence = list(raw_edge.get("G_path", []))

        if signature not in merged:
            merged[signature] = {
                "source": source,
                "target": target,
                "type": edge_type,
                "description": description,
                "G_path": evidence,
                "support_count": max(1, len(evidence)),
            }
        else:
            merged[signature]["G_path"] = _unique_dicts(
                merged[signature]["G_path"] + evidence
            )
            merged[signature]["support_count"] = max(
                1, len(merged[signature]["G_path"])
            )
    return list(merged.values())


def _scale_feature(values: np.ndarray) -> np.ndarray:
    """Min-max scale a numeric graph feature."""
    minimum = float(values.min(initial=0.0))
    maximum = float(values.max(initial=0.0))
    if maximum <= minimum:
        return np.zeros_like(values, dtype=np.float32)
    return ((values - minimum) / (maximum - minimum)).astype(np.float32)


def graph_convolution_scores(
    edges: List[Dict[str, Any]],
    layers: int = 2,
    residual: float = 0.35,
) -> Tuple[Dict[str, float], Dict[int, float]]:
    """Calculate node and Peripheral-edge importance with graph convolution.

    The initial node feature combines degree, core-edge incidence, and source
    support. It is propagated over a symmetrically normalized weighted
    adjacency matrix. Inheritance and Parallel edges therefore transmit more
    importance than background Peripheral edges.

    Returns:
        A node-score mapping and an edge-index-to-score mapping.
    """
    node_names = sorted({
        endpoint
        for edge in edges
        for endpoint in (edge["source"], edge["target"])
    })
    if not node_names:
        return {}, {}

    index = {name: position for position, name in enumerate(node_names)}
    size = len(node_names)
    adjacency = np.eye(size, dtype=np.float32)
    degree_feature = np.zeros(size, dtype=np.float32)
    core_feature = np.zeros(size, dtype=np.float32)
    support_feature = np.zeros(size, dtype=np.float32)

    for edge in edges:
        left = index[edge["source"]]
        right = index[edge["target"]]
        weight = EDGE_TYPE_WEIGHTS[edge["type"]]
        adjacency[left, right] += weight
        adjacency[right, left] += weight
        degree_feature[[left, right]] += 1.0
        support = float(edge.get("support_count", 1))
        support_feature[[left, right]] += support
        if edge["type"] != "Peripheral":
            core_feature[[left, right]] += 1.0

    features = np.column_stack([
        _scale_feature(degree_feature),
        _scale_feature(core_feature),
        _scale_feature(support_feature),
    ]).astype(np.float32)
    initial = features.copy()

    degrees = adjacency.sum(axis=1)
    inv_sqrt = np.power(np.maximum(degrees, 1e-12), -0.5)
    normalized = inv_sqrt[:, None] * adjacency * inv_sqrt[None, :]
    hidden = features
    for _ in range(max(1, layers)):
        hidden = residual * initial + (1.0 - residual) * (normalized @ hidden)

    node_values = (
        0.35 * hidden[:, 0]
        + 0.45 * hidden[:, 1]
        + 0.20 * hidden[:, 2]
    )
    node_scores = {
        name: round(float(node_values[index[name]]), 6)
        for name in node_names
    }

    edge_scores = {}
    max_support = max(float(edge.get("support_count", 1)) for edge in edges)
    for edge_index, edge in enumerate(edges):
        endpoint_score = (
            node_scores[edge["source"]] + node_scores[edge["target"]]
        ) / 2.0
        support_score = float(edge.get("support_count", 1)) / max_support
        description_score = min(len(edge.get("description", "")) / 120.0, 1.0)
        core_anchor = max(
            core_feature[index[edge["source"]]],
            core_feature[index[edge["target"]]],
        )
        core_anchor = min(float(core_anchor), 1.0)
        edge_scores[edge_index] = round(
            0.55 * endpoint_score
            + 0.20 * support_score
            + 0.15 * description_score
            + 0.10 * core_anchor,
            6,
        )
    return node_scores, edge_scores


def prune_peripheral_edges(
    graph_data: Dict[str, Any],
    threshold: float = 0.38,
    min_support: int = 2,
    convolution_layers: int = 2,
) -> Dict[str, Any]:
    """Prune weak Peripheral edges while preserving all core edge types.

    Inheritance and Parallel edges are never removed. A Peripheral edge is
    kept when its convolution score reaches ``threshold`` or when independent
    DOI/section evidence reaches ``min_support``.
    """
    edges = list(graph_data.get("edges", []))
    node_scores, edge_scores = graph_convolution_scores(
        edges, layers=convolution_layers
    )
    kept_edges = []
    removed_edges = []

    for edge_index, edge in enumerate(edges):
        scored_edge = dict(edge)
        scored_edge["convolution_score"] = edge_scores.get(edge_index, 0.0)
        keep = (
            edge["type"] != "Peripheral"
            or scored_edge["convolution_score"] >= threshold
            or int(edge.get("support_count", 1)) >= min_support
        )
        (kept_edges if keep else removed_edges).append(scored_edge)

    retained_names = {
        endpoint
        for edge in kept_edges
        for endpoint in (edge["source"], edge["target"])
    }
    output = dict(graph_data)
    output["edges"] = kept_edges
    output["nodes"] = [
        {**node, "convolution_score": node_scores.get(node["name"], 0.0)}
        for node in graph_data.get("nodes", [])
        if node["name"] in retained_names
    ]
    output.setdefault("metadata", {})["peripheral_pruning"] = {
        "method": "weighted_symmetric_graph_convolution",
        "threshold": threshold,
        "min_support": min_support,
        "layers": convolution_layers,
        "kept_edges": len(kept_edges),
        "removed_peripheral_edges": len(removed_edges),
        "removed_edges": removed_edges,
    }
    return output


def build_nodes(
    edges: List[Dict[str, Any]],
    aliases: Optional[Dict[str, List[str]]] = None,
) -> List[Dict[str, Any]]:
    """Build traceable node records from normalized edges."""
    aliases = aliases or {}
    node_data: Dict[str, Dict[str, Any]] = {}
    descriptions = defaultdict(list)
    paths = defaultdict(list)

    for edge in edges:
        for entity in (edge["source"], edge["target"]):
            descriptions[entity].append(edge.get("description", ""))
            paths[entity].extend(edge.get("G_path", []))

    for entity in sorted(paths):
        entity_aliases = sorted({
            alias for alias in aliases.get(entity, [])
            if alias.casefold() != entity.casefold()
        })
        node_data[entity] = {
            "id": entity,
            "name": entity,
            "aliases": entity_aliases,
            "descriptions": list(dict.fromkeys(filter(None, descriptions[entity]))),
            "G_path": _unique_dicts(paths[entity]),
        }
    return list(node_data.values())


def run_step3(
    username: str,
    dataset_name: str,
    file_id: str,
    api_key: Optional[str] = None,
    peripheral_threshold: float = 0.38,
) -> Dict[str, Any]:
    """Align, normalize, prune, and save one paper's final knowledge graph."""
    paper_dir = Path(__file__).resolve().parent / "single_papers" / file_id
    metadata, raw_edges = _load_raw_graph(paper_dir / "02_raw.json")

    cleaned_names = sorted({
        clean_entity(edge.get(endpoint, ""))
        for edge in raw_edges
        for endpoint in ("source", "target")
        if clean_entity(edge.get(endpoint, ""))
    })
    try:
        mapping = align_entities_with_llm(cleaned_names, api_key=api_key)
    except Exception as error:
        print(f"[WARNING] LLM entity alignment skipped: {error}")
        mapping = {}

    aliases = defaultdict(list)
    for alias, canonical in mapping.items():
        aliases[canonical].append(alias)

    edges = normalize_and_merge_edges(raw_edges, mapping)
    graph_data = {
        "metadata": {
            **metadata,
            "schema_version": "2.0",
            "edge_types": sorted(VALID_EDGE_TYPES),
            "raw_edge_count": len(raw_edges),
            "normalized_edge_count": len(edges),
        },
        "nodes": build_nodes(edges, aliases),
        "edges": edges,
    }
    graph_data = prune_peripheral_edges(
        graph_data,
        threshold=peripheral_threshold,
    )

    final_path = paper_dir / "03_final.json"
    with open(final_path, "w", encoding="utf-8") as file:
        json.dump(graph_data, file, ensure_ascii=False, indent=2)

    pruning = graph_data["metadata"]["peripheral_pruning"]
    print(
        "[INFO] Step 3: aligned graph saved; "
        f"kept={pruning['kept_edges']}, "
        f"pruned={pruning['removed_peripheral_edges']}."
    )
    return graph_data
