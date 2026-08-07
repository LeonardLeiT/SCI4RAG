"""
Interactive visualization of the local directed citation graph.

Reads the Stage-2 products (``citation_graph_final.gexf``, with
``citation_edgelist_final.csv`` as a fallback), enriches every node with the
title and publication year taken from ``documents.json`` /
``data_clean/{file_id}/doi.json``, and renders one self-contained HTML page.

The page holds both views on a single shared layout, toggled by one button:

- Original citation graph : every edge drawn as a plain solid arrow.
- Enhanced citation graph : edges styled by their Stage-2 relation label
  (inheritance -> solid arrow, parallel -> double arrow, peripheral -> dashed
  arrow).

Node size is proportional to the in-graph citation count (in-degree); node
labels show only the first few title words, with the full title and the
publication year revealed on hover.
"""

from src.service.gragh.visualize.config import CitationVizConfig

__all__ = ["CitationVizConfig", "run"]

__version__ = "1.0.0"


def __getattr__(name):
    # Lazy import so that ``import src.service.gragh.visualize`` stays cheap
    # (and free of jinja2/networkx imports) for callers that only need config.
    if name == "run":
        from src.service.gragh.visualize.pipeline import run
        return run
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
