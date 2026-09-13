"""Repository-level entry point for the complete citation-aware KG workflow."""

from pathlib import Path
import sys


GRAPH_WORKFLOW_DIR = (
    Path(__file__).resolve().parent
    / "users"
    / "administrator"
    / "test"
    / "graph"
)
sys.path.insert(0, str(GRAPH_WORKFLOW_DIR))

from run_full_workflow import main  # noqa: E402


if __name__ == "__main__":
    main()
