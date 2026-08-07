"""
End-to-end orchestration for the citation-graph visualization.

``run(config)`` wires the stages: load the Stage-2 graph and enrich its nodes
with title/year -> place the nodes -> build the two-view payload -> render one
self-contained HTML page into ``users/{username}/{dataset}/visualize/``.

The entry script only assembles a :class:`CitationVizConfig` and calls this
function; no core logic lives in the entry file.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.core.logger import get_user_logger
from src.core.paths import ensure_parent_dir, visualize_citation_html
from src.service.gragh.visualize.config import VIZ_VERSION, CitationVizConfig
from src.service.gragh.visualize.layout import compute_positions
from src.service.gragh.visualize.loader import load_citation_graph
from src.service.gragh.visualize.render import build_payload, render_html, resolve_assets


def run(config: Optional[CitationVizConfig] = None) -> dict:
    """
    Render the citation graph page and return a summary of what was drawn.

    Args:
        config: Full configuration; defaults are used when omitted.

    Returns:
        A summary dict with the output path, counts, label distribution and
        metadata-coverage diagnostics.
    """
    config = config or CitationVizConfig()
    logger = get_user_logger(config.username, config.dataset_name)
    started = datetime.now(timezone.utc)
    logger.info(
        "visualize: start user={u} dataset={d} version={v} source={s} layout={l}",
        u=config.username, d=config.dataset_name, v=VIZ_VERSION,
        s=config.source, l=config.layout,
    )

    # 1. Graph + paper metadata.
    loaded = load_citation_graph(config, logger=logger)

    # 2. Node placement shared by both views.
    positions = compute_positions(loaded.graph, config)

    # 3. Page payload (both view styles precomputed) and assets.
    payload = build_payload(loaded, positions, config)
    assets = resolve_assets(config, logger=logger)
    html = render_html(payload, config, assets)

    # 4. Write the page.
    if config.output_path:
        output = Path(config.output_path)
    else:
        output = Path(visualize_citation_html(config.username, config.dataset_name))
    ensure_parent_dir(output)
    output.write_text(html, encoding="utf-8")

    stats = payload["stats"]
    if stats["nUnlabeled"]:
        logger.warning(
            "visualize: {n} edge(s) carry no known relation label; drawn with the "
            "fallback style", n=stats["nUnlabeled"],
        )
    logger.success(
        "visualize: done nodes={n} edges={e} labels={l} assets={a} -> {p} ({ms:.0f} ms)",
        n=stats["nNodes"], e=stats["nEdges"], l=stats["labelDistribution"],
        a=assets.mode, p=str(output),
        ms=(datetime.now(timezone.utc) - started).total_seconds() * 1000,
    )

    return {
        "output_html": str(output),
        "source": str(loaded.source_path),
        "source_kind": loaded.source_kind,
        "n_nodes": stats["nNodes"],
        "n_edges": stats["nEdges"],
        "label_distribution": stats["labelDistribution"],
        "n_unlabeled_edges": stats["nUnlabeled"],
        "max_in_degree": stats["maxInDegree"],
        "year_resolved": stats["yearResolved"],
        "year_missing": stats["yearMissing"],
        "layout": config.layout,
        "default_view": config.default_view,
        "assets": assets.mode,
        "vis_version": assets.version,
    }
