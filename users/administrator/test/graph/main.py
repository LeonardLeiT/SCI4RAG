"""Standalone entry point for one-paper knowledge-graph construction."""

from step1_parse import run_step1
from step2_mine import run_step2
from step3_ultra_align import run_step3
from step4_visualize import run_step4


USERNAME = "administrator"
DATASET = "test"
FILE_ID = "20260206T140845_24126d3a8c"


def run_single_paper_graph(
    username: str,
    dataset_name: str,
    file_id: str,
    peripheral_threshold: float = 0.38,
):
    """Run all four single-paper KG stages with project configuration."""
    run_step1(username, dataset_name, file_id)
    run_step2(username, dataset_name, file_id)
    graph = run_step3(
        username,
        dataset_name,
        file_id,
        peripheral_threshold=peripheral_threshold,
    )
    run_step4(username, dataset_name, file_id)
    return graph


if __name__ == "__main__":
    print("[INFO] Starting SCI4RAG single-paper knowledge graph pipeline")
    run_single_paper_graph(USERNAME, DATASET, FILE_ID)
    print("[INFO] Pipeline completed; open final_graph.html to inspect the graph")
