"""
Read the Stage-2 citation graph and enrich its nodes with paper metadata.

The node/edge set comes from ``citation_graph_final.gexf`` (or, as a fallback,
``citation_edgelist_final.csv`` -- both are written from the same Stage-2 edge
list, so they describe the same topology; only the GEXF carries the per-edge
``confidence_tier``). Papers without any in-graph citation edge are absent from
those products and therefore never drawn.

Every node is then joined against ``documents.json`` (DOI -> file_id) and
``data_clean/{file_id}/doi.json`` (publication year, canonical title). DOIs are
normalized on both sides because ``documents.json`` keeps the publisher casing
(``10.1103/PhysRevLett.127.136101``) while the graph products are lowercased.
"""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import networkx as nx

from src.core.paths import (
    clean_doi_json,
    graph_citation_edgelist_final_csv,
    graph_citation_graph_final_gexf,
)
from src.core.utils import load_json
from src.service.document.load_document import load_document_metadata
from src.service.gragh.citation.index import normalize_doi
from src.service.gragh.visualize.config import CitationVizConfig


@dataclass
class CitationGraph:
    """A loaded, metadata-enriched citation graph plus loading diagnostics."""

    graph: nx.DiGraph
    source_path: Path
    source_kind: str  # "gexf" | "csv"
    label_distribution: Dict[str, int] = field(default_factory=dict)
    max_in_degree: int = 0
    n_year_resolved: int = 0
    n_year_missing: int = 0
    unmatched_dois: List[str] = field(default_factory=list)


def _read_gexf(path: Path) -> nx.DiGraph:
    """Read the Stage-2 GEXF into a directed graph keyed by normalized DOI."""
    raw = nx.read_gexf(str(path))
    graph = nx.DiGraph()
    for node, data in raw.nodes(data=True):
        doi = normalize_doi(str(node))
        if not doi:
            continue
        # The GEXF node ``label`` is the DOI itself; the title lives in an
        # explicit attribute written by the Stage-2 serializer.
        graph.add_node(doi, title=data.get("title") or "")
    for source, target, data in raw.edges(data=True):
        s, t = normalize_doi(str(source)), normalize_doi(str(target))
        if not s or not t:
            continue
        graph.add_edge(
            s, t,
            label=(data.get("label") or "").strip(),
            confidence_tier=(data.get("confidence_tier") or "").strip(),
        )
    return graph


def _read_csv(path: Path) -> nx.DiGraph:
    """Read the Stage-2 final edge list CSV into a directed graph."""
    graph = nx.DiGraph()
    with open(path, "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            s = normalize_doi(row.get("source_doi"))
            t = normalize_doi(row.get("target_doi"))
            if not s or not t:
                continue
            for doi, title in ((s, row.get("source_title")), (t, row.get("target_title"))):
                if doi not in graph or (not graph.nodes[doi].get("title") and title):
                    graph.add_node(doi, title=title or "")
            graph.add_edge(
                s, t,
                label=(row.get("label") or "").strip(),
                confidence_tier="",
            )
    return graph


def _sorted_copy(graph: nx.DiGraph) -> nx.DiGraph:
    """Return the same graph with nodes/edges inserted in a stable order."""
    ordered = nx.DiGraph()
    for doi in sorted(graph.nodes):
        ordered.add_node(doi, **graph.nodes[doi])
    for source, target in sorted(graph.edges):
        ordered.add_edge(source, target, **graph.edges[source, target])
    return ordered


def _resolve_source(config: CitationVizConfig, logger=None):
    """Pick the input file, falling back from GEXF to CSV when necessary."""
    gexf = Path(graph_citation_graph_final_gexf(config.username, config.dataset_name))
    csv_path = Path(graph_citation_edgelist_final_csv(config.username, config.dataset_name))

    if config.source == "csv":
        if csv_path.exists():
            return csv_path, "csv"
        raise FileNotFoundError(
            f"Stage-2 edge list not found: {csv_path}. Run Stage-2 first."
        )

    if gexf.exists():
        return gexf, "gexf"
    if csv_path.exists():
        if logger:
            logger.warning(
                "visualize: {g} missing, falling back to {c}", g=str(gexf), c=str(csv_path)
            )
        return csv_path, "csv"
    raise FileNotFoundError(
        f"No Stage-2 citation graph found ({gexf} / {csv_path}). Run Stage-2 first."
    )


def _enrich_nodes(graph: nx.DiGraph, config: CitationVizConfig, loaded: CitationGraph,
                  logger=None) -> None:
    """Attach file_id / year / canonical title and the in-graph degrees."""
    documents = load_document_metadata(config.username, config.dataset_name) or {}
    doi_to_file_id: Dict[str, str] = {}
    for file_id, meta in documents.items():
        doi = normalize_doi((meta or {}).get("doi"))
        if doi and doi not in doi_to_file_id:
            doi_to_file_id[doi] = file_id

    in_degrees = dict(graph.in_degree())
    out_degrees = dict(graph.out_degree())

    for doi in graph.nodes:
        node = graph.nodes[doi]
        node["doi"] = doi
        node["in_degree"] = int(in_degrees.get(doi, 0))
        node["out_degree"] = int(out_degrees.get(doi, 0))

        file_id = doi_to_file_id.get(doi)
        node["file_id"] = file_id or ""
        year: Optional[int] = None
        if file_id:
            meta = load_json(clean_doi_json(config.username, config.dataset_name, file_id))
            raw_year = (meta or {}).get("year")
            try:
                year = int(raw_year) if raw_year not in (None, "") else None
            except (TypeError, ValueError):
                year = None
            # doi.json holds the publisher-resolved title; prefer it when the
            # graph product carried an empty or truncated one.
            title = (meta or {}).get("title")
            if title and not node.get("title"):
                node["title"] = title
        else:
            loaded.unmatched_dois.append(doi)

        node["year"] = year
        if year is None:
            loaded.n_year_missing += 1
        else:
            loaded.n_year_resolved += 1

    if loaded.unmatched_dois and logger:
        logger.warning(
            "visualize: {n} graph node(s) absent from documents.json (no year), e.g. {s}",
            n=len(loaded.unmatched_dois), s=loaded.unmatched_dois[:3],
        )


def load_citation_graph(config: CitationVizConfig, logger=None) -> CitationGraph:
    """
    Load the Stage-2 citation graph and enrich it for rendering.

    Args:
        config: Visualization configuration (selects dataset and source kind).
        logger: Optional loguru-style logger for diagnostics.

    Returns:
        A :class:`CitationGraph` whose nodes carry ``doi``, ``title``, ``year``,
        ``file_id``, ``in_degree`` and ``out_degree``, and whose edges carry
        ``label`` and ``confidence_tier``.

    Raises:
        FileNotFoundError: When neither Stage-2 product exists.
    """
    path, kind = _resolve_source(config, logger=logger)
    graph = _sorted_copy(_read_gexf(path) if kind == "gexf" else _read_csv(path))

    loaded = CitationGraph(graph=graph, source_path=path, source_kind=kind)
    _enrich_nodes(graph, config, loaded, logger=logger)

    loaded.label_distribution = dict(
        Counter(data.get("label") or "unlabeled" for _, _, data in graph.edges(data=True))
    )
    loaded.max_in_degree = max(
        (graph.nodes[doi]["in_degree"] for doi in graph.nodes), default=0
    )

    if logger:
        logger.info(
            "visualize: loaded {n} nodes / {e} edges from {p} (labels={l}, "
            "year resolved {y}/{t})",
            n=graph.number_of_nodes(), e=graph.number_of_edges(), p=str(path),
            l=loaded.label_distribution, y=loaded.n_year_resolved,
            t=graph.number_of_nodes(),
        )
    return loaded
