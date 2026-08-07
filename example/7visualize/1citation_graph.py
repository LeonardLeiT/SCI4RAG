"""
Entry point for the citation-graph visualization.

This script only assembles a configuration and calls the pipeline; all core
logic lives in ``src/service/gragh/visualize``.

It reads the Stage-2 products of one dataset (``citation_graph_final.gexf``,
falling back to ``citation_edgelist_final.csv``) and writes a single
self-contained HTML page to ``users/{username}/{dataset}/visualize/``. The page
holds both views on one shared layout and switches between them with one click:

- Original citation graph : every edge is a plain solid arrow.
- Enhanced citation graph : inheritance -> solid arrow, parallel -> double
  arrow, peripheral -> dashed arrow.

Node size grows with the in-graph citation count; node labels show the first
few title words, and hovering reveals the full title plus the publication year.

Run:
    python -m example.7visualize.1citation_graph
    python -m example.7visualize.1citation_graph --username administrator --dataset leiting --open
    python -m example.7visualize.1citation_graph --dataset test-173 --view original
    python -m example.7visualize.1citation_graph --dataset leiting --source csv --layout physics
"""

import argparse
import os
import sys
import webbrowser

# Ensure the project root is importable when run as a plain script.
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.service.gragh.visualize.config import CitationVizConfig
from src.service.gragh.visualize.pipeline import run


def _parse_args(argv=None):
    defaults = CitationVizConfig()
    parser = argparse.ArgumentParser(
        description="Render the original / enhanced citation graph as one HTML page.",
    )
    parser.add_argument("--username", default=defaults.username)
    parser.add_argument("--dataset", dest="dataset_name", default=defaults.dataset_name)
    parser.add_argument("--output", dest="output_path", default=defaults.output_path,
                        help="Override the output HTML path (default: dataset "
                             "visualize/citation_graph.html).")
    parser.add_argument("--source", choices=["gexf", "csv"], default=defaults.source,
                        help="gexf: citation_graph_final.gexf (preferred); "
                             "csv: citation_edgelist_final.csv.")
    parser.add_argument("--view", dest="default_view", choices=["original", "enhanced"],
                        default=defaults.default_view,
                        help="Which view the page opens with.")
    parser.add_argument("--label-words", dest="label_word_count", type=int,
                        default=defaults.label_word_count,
                        help="Title words kept in the always-visible node label.")
    parser.add_argument("--layout", choices=["spring", "physics"], default=defaults.layout,
                        help="spring: deterministic precomputed positions; "
                             "physics: vis-network barnes-hut simulation.")
    parser.add_argument("--assets", choices=["inline", "cdn"], default=defaults.assets,
                        help="inline: embed vis-network (offline capable); "
                             "cdn: reference it remotely.")
    parser.add_argument("--open", dest="open_browser", action="store_true",
                        help="Open the rendered page in the default browser.")
    return parser.parse_args(argv)


def main(argv=None) -> dict:
    args = _parse_args(argv)
    config = CitationVizConfig(
        username=args.username,
        dataset_name=args.dataset_name,
        output_path=args.output_path,
        source=args.source,
        default_view=args.default_view,
        label_word_count=args.label_word_count,
        layout=args.layout,
        assets=args.assets,
    )
    summary = run(config)

    print("\n=== Citation graph visualization complete ===")
    print(f"Dataset             : {config.username}/{config.dataset_name}")
    print(f"Source              : {summary['source']} ({summary['source_kind']})")
    print(f"Nodes / edges       : {summary['n_nodes']} / {summary['n_edges']}")
    print(f"Label distribution  : {summary['label_distribution']}")
    if summary["n_unlabeled_edges"]:
        print(f"Unlabeled edges     : {summary['n_unlabeled_edges']} (fallback style)")
    print(f"Max in-degree       : {summary['max_in_degree']}")
    print(f"Year coverage       : {summary['year_resolved']}/{summary['n_nodes']}")
    print(f"Layout / view       : {summary['layout']} / {summary['default_view']}")
    print(f"vis-network         : {summary['vis_version']} ({summary['assets']})")
    print(f"Output page         : {summary['output_html']}")

    if args.open_browser:
        webbrowser.open(f"file://{os.path.abspath(summary['output_html'])}")
    return summary


if __name__ == "__main__":
    main()
