"""
Visual encoding of the citation graph: the single source of truth for how a
node size, a node label and an edge style are derived from the data.

Edge encoding (requirement):

===============  =======================================  =========================
Stage-2 label    Enhanced view                            Original view
===============  =======================================  =========================
inheritance      solid line, arrow into cited             solid line, single arrow
parallel         solid line, arrows into both endpoints   (uniform, unlabeled)
peripheral       dashed line, arrow into cited
===============  =======================================  =========================

The "double arrow" on a parallel edge is drawn with arrowheads at *both*
endpoints: ``arrows.to`` points into the cited paper and ``arrows.from`` points
into the citing paper. That opposing-head reading matches the parallel design
intent without claiming the underlying citation edge is bidirectional.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional

from src.service.gragh.visualize.config import (
    VIEW_ENHANCED,
    VIEW_ORIGINAL,
    CitationVizConfig,
)


LABEL_INHERITANCE = "inheritance"
LABEL_PARALLEL = "parallel"
LABEL_PERIPHERAL = "peripheral"

# Labels the enhanced view knows how to draw; anything else (e.g. a leftover
# Stage-1 "unknown") is drawn with the fallback style and reported.
KNOWN_LABELS = (LABEL_INHERITANCE, LABEL_PARALLEL, LABEL_PERIPHERAL)

# Node palette: nodes are deliberately uniform so that *size* is the only
# visual channel encoding the in-graph citation count.
NODE_COLOR = "#5b8ff9"
NODE_BORDER_COLOR = "#2f5fa8"
NODE_HIGHLIGHT_COLOR = "#ffb45b"
NODE_FONT_COLOR = "#2c3e50"

# Arrow scale used across both views; larger than vis-network's 1.0 so
# arrowheads stay readable on dense graphs and on zoomed-out screens.
_DEFAULT_ARROW_SCALE = 2.0


def _arrows(to_scale: float = _DEFAULT_ARROW_SCALE,
            from_enabled: bool = False,
            from_scale: float = _DEFAULT_ARROW_SCALE) -> dict:
    """
    Build a complete ``arrows`` option block.

    All three arrow ends are always stated: vis-network *deep-merges* an edge's
    arrow options on update, so an omitted ``from`` / ``middle`` would keep the
    previous view's arrowheads alive when switching back. Parallel edges enable
    ``from`` so one head points at the citing paper.
    """
    return {
        "to": {"enabled": True, "type": "arrow", "scaleFactor": to_scale},
        "middle": {"enabled": False, "type": "arrow", "scaleFactor": 1.0},
        "from": {
            "enabled": from_enabled,
            "type": "arrow",
            "scaleFactor": from_scale if from_enabled else 1.0,
        },
    }


_EDGE_STYLES: Dict[str, Dict[str, dict]] = {
    VIEW_ENHANCED: {
        LABEL_INHERITANCE: {
            "color": {"color": "#2f6fb3", "highlight": "#14406f", "opacity": 0.95},
            "dashes": False,
            "width": 2.4,
            "arrows": _arrows(),
        },
        LABEL_PARALLEL: {
            "color": {"color": "#2e8b57", "highlight": "#14603a", "opacity": 0.95},
            "dashes": False,
            "width": 2.2,
            # Opposing heads: into the cited paper AND into the citing paper.
            "arrows": _arrows(from_enabled=True),
        },
        LABEL_PERIPHERAL: {
            "color": {"color": "#8c93a8", "highlight": "#4d5468", "opacity": 0.9},
            "dashes": [6, 6],
            "width": 1.8,
            "arrows": _arrows(),
        },
    },
    VIEW_ORIGINAL: {
        "": {
            "color": {"color": "#90a4ae", "highlight": "#455a64", "opacity": 0.9},
            "dashes": False,
            "width": 1.8,
            "arrows": _arrows(),
        },
    },
}

# Applied to enhanced-view edges whose label is missing or unrecognised.
_UNKNOWN_STYLE = {
    "color": {"color": "#c8ccd6", "highlight": "#8c93a8", "opacity": 0.8},
    "dashes": [2, 6],
    "width": 1.6,
    "arrows": _arrows(),
}

_LEGEND_TEXT = {
    LABEL_INHERITANCE: ("inheritance / 继承", "实线箭头"),
    LABEL_PARALLEL: ("parallel / 并列", "双箭头"),
    LABEL_PERIPHERAL: ("peripheral / 边缘", "虚线箭头"),
}


def edge_style(view: str, label: str) -> dict:
    """Return the vis-network style options for one edge under one view."""
    if view == VIEW_ORIGINAL:
        return _EDGE_STYLES[VIEW_ORIGINAL][""]
    return _EDGE_STYLES[VIEW_ENHANCED].get(label, _UNKNOWN_STYLE)


def is_known_label(label: str) -> bool:
    """Whether the enhanced view has a dedicated style for this label."""
    return label in KNOWN_LABELS


def truncate_title(title: str, word_count: int, doi: str = "") -> str:
    """
    Shorten a title to its leading ``word_count`` words for the node label.

    Falls back to the DOI suffix when the title is empty; appends an ellipsis
    only when words were actually dropped.
    """
    words = (title or "").split()
    if not words:
        return doi.rsplit("/", 1)[-1] if doi else "(untitled)"
    if len(words) <= word_count:
        return " ".join(words)
    return " ".join(words[:word_count]) + "…"


def node_size(in_degree: int, max_in_degree: int, config: CitationVizConfig) -> float:
    """
    Map the in-graph citation count to a node radius.

    The square-root scale (default) keeps a heavily cited hub from dwarfing the
    rest while still being monotonically increasing in the citation count.
    """
    lo, hi = config.node_size_min, config.node_size_max
    if max_in_degree <= 0:
        return lo
    ratio = max(0.0, min(1.0, in_degree / max_in_degree))
    if config.node_size_scale == "sqrt":
        ratio = math.sqrt(ratio)
    return round(lo + (hi - lo) * ratio, 2)


def legend_entries(label_distribution: Optional[Dict[str, int]] = None) -> Dict[str, List[dict]]:
    """
    Build the legend rows for both views.

    Each row carries the drawing primitives (colour, dash pattern, whether a
    mid-edge arrowhead is shown) so the page renders its preview from the same
    table that styles the graph itself.
    """
    counts = label_distribution or {}

    enhanced = []
    for label in KNOWN_LABELS:
        style = _EDGE_STYLES[VIEW_ENHANCED][label]
        name, shape = _LEGEND_TEXT[label]
        enhanced.append({
            "key": label,
            "name": name,
            "shape": shape,
            "color": style["color"]["color"],
            "dash": " ".join(str(v) for v in style["dashes"]) if style["dashes"] else "",
            # Parallel edges enable arrows.from so both endpoints carry a head.
            "bothEnds": bool(style["arrows"]["from"]["enabled"]),
            "count": int(counts.get(label, 0)),
        })

    unknown = sum(n for label, n in counts.items() if label not in KNOWN_LABELS)
    if unknown:
        enhanced.append({
            "key": "unlabeled",
            "name": "unlabeled / 未分类",
            "shape": "点线箭头",
            "color": _UNKNOWN_STYLE["color"]["color"],
            "dash": " ".join(str(v) for v in _UNKNOWN_STYLE["dashes"]),
            "bothEnds": False,
            "count": unknown,
        })

    original_style = _EDGE_STYLES[VIEW_ORIGINAL][""]
    original = [{
        "key": "cites",
        "name": "cites / 引用",
        "shape": "实线箭头",
        "color": original_style["color"]["color"],
        "dash": "",
        "bothEnds": False,
        "count": int(sum(counts.values())),
    }]

    return {VIEW_ORIGINAL: original, VIEW_ENHANCED: enhanced}
