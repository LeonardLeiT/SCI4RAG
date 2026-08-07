"""
Node placement for the rendered citation graph.

The default ``spring`` layout is computed here rather than in the browser so
that both views share one identical set of coordinates (toggling the view never
moves a node) and repeated runs of the same dataset produce the same picture.
Choosing ``physics`` instead hands placement to vis-network's barnes-hut solver.
"""

from __future__ import annotations

from typing import Dict, Tuple

import networkx as nx

from src.service.gragh.visualize.config import CitationVizConfig


def compute_positions(graph: nx.DiGraph,
                      config: CitationVizConfig) -> Dict[str, Tuple[float, float]]:
    """
    Compute pixel coordinates for every node.

    Args:
        graph: The loaded citation graph.
        config: Visualization configuration (``layout``, ``layout_seed``,
            ``layout_scale``).

    Returns:
        ``{doi: (x, y)}`` in pixels, or an empty dict when ``layout ==
        "physics"`` (vis-network then places the nodes itself).
    """
    if config.layout == "physics" or graph.number_of_nodes() == 0:
        return {}

    # Undirected view: edge direction should not bias where a node is drawn.
    raw = nx.spring_layout(graph.to_undirected(as_view=True), seed=config.layout_seed)
    return {
        doi: (round(float(x) * config.layout_scale, 2),
              round(float(y) * config.layout_scale, 2))
        for doi, (x, y) in raw.items()
    }
