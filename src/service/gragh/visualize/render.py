"""
Turn the enriched citation graph into a self-contained HTML page.

The payload holds one node list plus one edge list in which *both* view styles
are pre-computed, so switching views in the browser is a pure style update on
an unchanged DataSet -- no relayout, no re-simulation.

vis-network itself is taken from the copy shipped inside the installed ``pyvis``
package (a pinned project dependency) and inlined into the page, which keeps the
output usable with no network access. ``assets="cdn"`` swaps that for a CDN
reference, and the same fallback kicks in if the bundled files ever move.
"""

from __future__ import annotations

import importlib.util
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

import networkx as nx
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from src.service.gragh.visualize import style as style_mod
from src.service.gragh.visualize.config import (
    VIEW_ENHANCED,
    VIEW_ORIGINAL,
    VIZ_VERSION,
    CitationVizConfig,
)


TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
TEMPLATE_NAME = "citation_graph.html.j2"

VIS_CDN_JS = "https://cdnjs.cloudflare.com/ajax/libs/vis-network/9.1.2/dist/vis-network.min.js"
VIS_CDN_CSS = "https://cdnjs.cloudflare.com/ajax/libs/vis-network/9.1.2/dist/dist/vis-network.min.css"


@dataclass
class VisAssets:
    """Where the page gets vis-network from."""

    mode: str  # "inline" | "cdn"
    js: str = ""
    css: str = ""
    version: str = ""


def _locate_pyvis_lib() -> Optional[Tuple[Path, str]]:
    """Find the newest ``lib/vis-*`` directory bundled with pyvis."""
    spec = importlib.util.find_spec("pyvis")
    if not spec or not spec.origin:
        return None
    candidates = sorted(
        (Path(spec.origin).parent / "templates" / "lib").glob("vis-*"),
        key=lambda p: [int(part) for part in p.name.split("-")[-1].split(".")
                       if part.isdigit()],
    )
    for path in reversed(candidates):
        if (path / "vis-network.min.js").exists():
            return path, path.name.split("-", 1)[-1]
    return None


def resolve_assets(config: CitationVizConfig, logger=None) -> VisAssets:
    """Load the vis-network assets according to ``config.assets``."""
    if config.assets == "cdn":
        return VisAssets(mode="cdn", version="9.1.2")

    located = _locate_pyvis_lib()
    if not located:
        if logger:
            logger.warning(
                "visualize: bundled vis-network not found in pyvis, using CDN instead"
            )
        return VisAssets(mode="cdn", version="9.1.2")

    lib_dir, version = located
    css_path = lib_dir / "vis-network.css"
    return VisAssets(
        mode="inline",
        js=(lib_dir / "vis-network.min.js").read_text(encoding="utf-8"),
        css=css_path.read_text(encoding="utf-8") if css_path.exists() else "",
        version=version,
    )


def build_payload(loaded, positions, config: CitationVizConfig) -> dict:
    """
    Build the JSON payload consumed by the page.

    Args:
        loaded: The :class:`~src.service.gragh.visualize.loader.CitationGraph`.
        positions: ``{doi: (x, y)}`` from the layout step (may be empty).
        config: Visualization configuration.

    Returns:
        A JSON-serialisable dict with ``nodes``, ``edges``, ``legend``,
        ``stats`` and ``meta``.
    """
    graph: nx.DiGraph = loaded.graph

    nodes = []
    for doi in graph.nodes:
        data = graph.nodes[doi]
        node = {
            "id": doi,
            "label": style_mod.truncate_title(
                data.get("title", ""), config.label_word_count, doi
            ),
            "size": style_mod.node_size(
                data["in_degree"], loaded.max_in_degree, config
            ),
            "fullTitle": data.get("title") or "",
            "year": data.get("year"),
            "doi": doi,
            "inDegree": data["in_degree"],
            "outDegree": data["out_degree"],
        }
        if doi in positions:
            node["x"], node["y"] = positions[doi]
        nodes.append(node)

    edges = []
    n_unlabeled = 0
    for index, (source, target) in enumerate(graph.edges):
        data = graph.edges[source, target]
        label = data.get("label") or ""
        if not style_mod.is_known_label(label):
            n_unlabeled += 1
        edges.append({
            "id": f"e{index}",
            "from": source,
            "to": target,
            "relation": label,
            "confidenceTier": data.get("confidence_tier") or "",
            "styles": {
                VIEW_ORIGINAL: style_mod.edge_style(VIEW_ORIGINAL, label),
                VIEW_ENHANCED: style_mod.edge_style(VIEW_ENHANCED, label),
            },
        })

    return {
        "nodes": nodes,
        "edges": edges,
        "legend": style_mod.legend_entries(loaded.label_distribution),
        "stats": {
            "nNodes": graph.number_of_nodes(),
            "nEdges": graph.number_of_edges(),
            "labelDistribution": loaded.label_distribution,
            "maxInDegree": loaded.max_in_degree,
            "nUnlabeled": n_unlabeled,
            "yearResolved": loaded.n_year_resolved,
            "yearMissing": loaded.n_year_missing,
        },
        "meta": {
            "username": config.username,
            "dataset": config.dataset_name,
            "source": str(loaded.source_path),
            "sourceKind": loaded.source_kind,
            "layout": config.layout,
            "defaultView": config.default_view,
            "vizVersion": VIZ_VERSION,
        },
    }


def render_html(payload: dict, config: CitationVizConfig, assets: VisAssets) -> str:
    """Render the page. ``</`` inside the payload is escaped so that no string
    value can terminate the inline ``<script>`` block early."""
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    payload_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return env.get_template(TEMPLATE_NAME).render(
        payload_json=payload_json,
        assets=assets,
        config=config,
        cdn_js=VIS_CDN_JS,
        cdn_css=VIS_CDN_CSS,
        view_original=VIEW_ORIGINAL,
        view_enhanced=VIEW_ENHANCED,
        node_color=style_mod.NODE_COLOR,
        node_border=style_mod.NODE_BORDER_COLOR,
        node_highlight=style_mod.NODE_HIGHLIGHT_COLOR,
        node_font=style_mod.NODE_FONT_COLOR,
    )
