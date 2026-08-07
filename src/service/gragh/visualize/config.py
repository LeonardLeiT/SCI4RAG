"""
Configuration and defaults for the citation-graph visualization module.

All tunable parameters live here so the entry script only assembles a config and
calls :func:`src.service.gragh.visualize.pipeline.run`. Edges are *directed*
citation edges ``i -> j`` (paper ``i`` cites paper ``j``); the enhanced view
styles them by their Stage-2 label (inheritance / parallel / peripheral) while
the original view draws them uniformly.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass


# Version stamped into the rendered page for traceability.
VIZ_VERSION = "1.0.0"

# The two views the rendered page can switch between.
VIEW_ORIGINAL = "original"
VIEW_ENHANCED = "enhanced"


@dataclass
class CitationVizConfig:
    """Full configuration for one visualization run."""

    # ── Target dataset ─────────────────────────────────────────────────
    username: str = "administrator"
    dataset_name: str = "leiting"

    # ── Input ──────────────────────────────────────────────────────────
    # "gexf": citation_graph_final.gexf (preferred, carries confidence_tier).
    # "csv" : citation_edgelist_final.csv (fallback, label only).
    source: str = "gexf"

    # ── Output ─────────────────────────────────────────────────────────
    # When empty, the page is written to
    # users/{username}/{dataset}/visualize/citation_graph.html.
    output_path: str = ""

    # ── View ───────────────────────────────────────────────────────────
    # Which view the page opens with; the toggle switches between both.
    default_view: str = VIEW_ENHANCED

    # ── Node rendering ─────────────────────────────────────────────────
    # How many leading title words the always-visible node label keeps.
    label_word_count: int = 3
    # Pixel radius range mapped from the in-graph citation count (in-degree).
    node_size_min: float = 12.0
    node_size_max: float = 44.0
    # "sqrt" dampens hub dominance; "linear" maps in-degree proportionally.
    node_size_scale: str = "sqrt"

    # ── Layout ─────────────────────────────────────────────────────────
    # "spring" : deterministic server-side spring layout, physics disabled
    #            (identical node positions across both views and across runs).
    # "physics": let vis-network settle the graph with barnes-hut.
    layout: str = "spring"
    layout_seed: int = 42
    # Half-width of the pixel canvas the normalized layout is scaled into.
    layout_scale: float = 600.0

    # ── Page ───────────────────────────────────────────────────────────
    # "inline": embed vis-network js/css shipped with pyvis (offline capable).
    # "cdn"   : reference vis-network from a CDN (small file, needs network).
    assets: str = "inline"
    height: str = "88vh"

    # ── Logging ────────────────────────────────────────────────────────
    log_level: str = "INFO"

    def to_metadata(self) -> dict:
        """Return a JSON-serialisable snapshot for the page metadata."""
        data = asdict(self)
        data["viz_version"] = VIZ_VERSION
        return data
