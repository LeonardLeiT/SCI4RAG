"""Step 4: render a typed single-paper knowledge graph with PyVis."""

import colorsys
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import networkx as nx
from pyvis.network import Network


EDGE_COLORS = {
    "Inheritance": "#2563eb",
    "Parallel": "#16a34a",
    "Peripheral": "#94a3b8",
}


def _project_root() -> Path:
    """Return the SCI4RAG project root."""
    return Path(__file__).resolve().parent.parent.parent.parent


def _load_graph(path: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Load the current graph schema while accepting legacy triplet lists."""
    with open(path, "r", encoding="utf-8") as file:
        data = json.load(file)
    if isinstance(data, list):
        edges = [{
            "source": edge["source"],
            "target": edge["target"],
            "type": edge.get("type", "Peripheral"),
            "description": edge.get("description") or edge.get("relation", ""),
            "G_path": edge.get("G_path", []),
        } for edge in data]
        names = sorted({
            endpoint
            for edge in edges
            for endpoint in (edge["source"], edge["target"])
        })
        return [{"id": name, "name": name, "G_path": []} for name in names], edges
    return list(data.get("nodes", [])), list(data.get("edges", []))


def _edge_label(edge: Dict[str, Any], max_description: int = 70) -> str:
    """Format an edge as ``Type (description)`` for visualization."""
    description = str(edge.get("description", "")).strip()
    if len(description) > max_description:
        description = description[:max_description - 1] + "…"
    return f"{edge.get('type', 'Peripheral')} ({description})"


def run_step4(username: str, dataset_name: str, file_id: str) -> Path:
    """Generate ``final_graph.html`` for one typed knowledge graph."""
    paper_dir = Path(__file__).resolve().parent / "single_papers" / file_id
    nodes, edges = _load_graph(paper_dir / "03_final.json")
    html_path = paper_dir / "final_graph.html"

    graph = nx.MultiDiGraph()
    for node in nodes:
        graph.add_node(node.get("id") or node["name"])
    for edge in edges:
        graph.add_edge(edge["source"], edge["target"], **edge)

    network = Network(
        height="900px",
        width="100%",
        bgcolor="#f8fafc",
        font_color="#1e293b",
        directed=True,
    )
    degrees = dict(graph.degree())
    if not degrees:
        network.write_html(str(html_path))
        return html_path

    max_degree = max(degrees.values()) or 1
    min_degree = min(degrees.values()) or 1
    node_lookup = {(node.get("id") or node["name"]): node for node in nodes}
    for node_id in graph.nodes():
        degree = degrees.get(node_id, 1)
        fraction = (
            0.5 if max_degree == min_degree
            else (degree - min_degree) / (max_degree - min_degree)
        )
        hue = 0.66 * (1.0 - fraction)
        red, green, blue = [
            int(channel * 255)
            for channel in colorsys.hls_to_rgb(hue, 0.5, 0.9)
        ]
        node = node_lookup.get(node_id, {})
        dois = sorted({
            item.get("doi", "") for item in node.get("G_path", [])
            if item.get("doi")
        })
        network.add_node(
            node_id,
            label=node.get("name", node_id),
            size=15 + degree * 3,
            color=f"rgba({red}, {green}, {blue}, 0.65)",
            borderWidth=2,
            shape="dot",
            shadow=True,
            title=(
                f"Entity: {node.get('name', node_id)}\n"
                f"Connections: {degree}\n"
                f"DOI sources: {', '.join(dois) or 'unknown'}"
            ),
        )

    for edge in edges:
        edge_type = edge.get("type", "Peripheral")
        description = edge.get("description", "")
        network.add_edge(
            edge["source"],
            edge["target"],
            label=_edge_label(edge),
            title=description,
            color={
                "color": EDGE_COLORS.get(edge_type, EDGE_COLORS["Peripheral"]),
                "highlight": "#0f172a",
            },
            width=2.5 if edge_type != "Peripheral" else 1.2,
            arrows="to",
            shadow=edge_type != "Peripheral",
            font={
                "size": 10,
                "align": "middle",
                "color": "#475569",
                "strokeWidth": 2,
                "strokeColor": "#ffffff",
            },
        )

    network.force_atlas_2based(
        gravity=-70,
        central_gravity=0.015,
        spring_length=180,
        spring_strength=0.06,
    )
    network.write_html(str(html_path))
    print(f"[INFO] Step 4: graph visualization saved to {html_path}")
    return html_path
