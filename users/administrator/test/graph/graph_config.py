"""Configuration helpers used by the standalone graph experiments.

The graph scripts intentionally read the project-level ``config.json``
directly. This keeps the experimental graph workflow independent from the
main pipeline while accepting both the legacy ``provider/model`` names and
the newer ``name/modelType`` names.
"""

import json
from pathlib import Path
from typing import Any, Dict, Optional


GRAPH_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = GRAPH_DIR.parent.parent.parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"


def load_project_config(config_path: Optional[str | Path] = None) -> Dict[str, Any]:
    """Load and validate the project configuration file.

    Args:
        config_path: Optional custom configuration path.

    Returns:
        Parsed configuration dictionary.

    Raises:
        FileNotFoundError: If the configuration file does not exist.
        ValueError: If the file does not contain a JSON object.
    """
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    with open(path, "r", encoding="utf-8") as file:
        config = json.load(file)

    if not isinstance(config, dict):
        raise ValueError("config.json must contain a JSON object")
    return config


def _normalise_model_config(config: Dict[str, Any], section: str) -> Dict[str, Any]:
    """Return a model section with consistent internal field names."""
    model_config = dict(config.get(section, {}))
    model_config["provider"] = model_config.get("provider") or model_config.get("name")
    model_config["model"] = model_config.get("model") or model_config.get("modelType")
    model_config["api_key"] = model_config.get("apiKey") or model_config.get("api_key")
    model_config["base_url"] = model_config.get("base_url") or model_config.get("baseUrl")
    return model_config


def get_chat_config(config_path: Optional[str | Path] = None) -> Dict[str, Any]:
    """Return normalized chat-model settings for graph extraction."""
    return _normalise_model_config(load_project_config(config_path), "chatmodel")


def get_embedding_config(config_path: Optional[str | Path] = None) -> Dict[str, Any]:
    """Return normalized embedding-model settings for graph merging."""
    return _normalise_model_config(load_project_config(config_path), "embedmodel")
