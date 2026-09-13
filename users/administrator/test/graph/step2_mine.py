"""Step 2: extract typed, traceable entity edges from one paper."""

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional

from pydantic import BaseModel, Field

from graph_config import get_chat_config


EdgeType = Literal["Inheritance", "Parallel", "Peripheral"]
VALID_EDGE_TYPES = {"Inheritance", "Parallel", "Peripheral"}


class Triplet(BaseModel):
    """Structured edge returned by the extraction model."""

    source: str = Field(
        description="Atomic head entity, normally one to five words."
    )
    target: str = Field(
        description="Atomic tail entity, normally one to five words."
    )
    edge_type: EdgeType = Field(
        description="Exactly one of Inheritance, Parallel, or Peripheral."
    )
    description: str = Field(
        description=(
            "A concise relation description grounded in the source text; "
            "retain quantities, units, and experimental conditions."
        )
    )


class KnowledgeGraph(BaseModel):
    """LLM output schema for one text chunk."""

    triplets: List[Triplet] = Field(description="Extracted entity edges")


def _project_root() -> Path:
    """Return the SCI4RAG project root from the experiment directory."""
    # parents[0]=graph, [1]=test, [2]=administrator, [3]=users,
    # [4]=project root.  The former four-parent expression stopped at users/
    # and produced paths such as ``users/users/...`` with empty DOI metadata.
    return Path(__file__).resolve().parents[4]


def _normalise_edge_type(value: Any) -> str:
    """Normalize an edge type and safely map unknown values to Peripheral."""
    lookup = {item.lower(): item for item in VALID_EDGE_TYPES}
    return lookup.get(str(value or "").strip().lower(), "Peripheral")


def _triplet_to_dict(triplet: Any) -> Dict[str, Any]:
    """Convert Pydantic or dictionary output to a plain dictionary."""
    if isinstance(triplet, dict):
        return dict(triplet)
    if hasattr(triplet, "model_dump"):
        return triplet.model_dump()
    if hasattr(triplet, "dict"):
        return triplet.dict()
    raise TypeError(f"Unsupported triplet value: {type(triplet)!r}")


def enrich_triplets(
    triplets: Iterable[Any],
    *,
    doi: str,
    file_id: str,
    document_path: str,
    section_path: str,
) -> List[Dict[str, Any]]:
    """Attach normalized edge types and DOI-level provenance to LLM output.

    Args:
        triplets: Parsed triplets returned by the model.
        doi: DOI of the source paper.
        file_id: Local paper identifier.
        document_path: Path to the cleaned source document.
        section_path: Markdown section path containing the evidence.

    Returns:
        A list of traceable edge dictionaries.
    """
    enriched = []
    for value in triplets:
        item = _triplet_to_dict(value)
        source = str(item.get("source", "")).strip()
        target = str(item.get("target", "")).strip()
        description = str(
            item.get("description") or item.get("relation") or ""
        ).strip()
        if not source or not target or source.casefold() == target.casefold():
            continue

        evidence = {
            "doi": doi,
            "file_id": file_id,
            "document_path": document_path,
            "section_path": section_path,
        }
        enriched.append({
            "source": source,
            "target": target,
            "type": _normalise_edge_type(item.get("edge_type") or item.get("type")),
            "description": description,
            "G_path": [evidence],
        })
    return enriched


def process_tree_node(
    node: Dict[str, Any],
    path_title: str,
    chain: Any,
    parser: Any,
    all_triplets: List[Dict[str, Any]],
    provenance: Dict[str, str],
    chunk_size: int = 3000,
    chunk_overlap: int = 200,
) -> None:
    """Recursively extract typed edges from each document section.

    Overlap is retained between adjacent chunks to reduce relation loss at a
    hard chunk boundary. Failed chunks are reported and do not abort the
    remaining paper.
    """
    current_title = (
        f"{path_title} > {node['title']}" if path_title else node["title"]
    )
    content = node.get("content", "").strip()

    if content:
        print(f"[INFO] Extracting data from: {current_title}")
        step = max(1, chunk_size - chunk_overlap)
        chunks = [content[index:index + chunk_size] for index in range(0, len(content), step)]

        for chunk in chunks:
            try:
                result = chain.invoke({
                    "section_title": current_title,
                    "text": chunk,
                    "format_instructions": parser.get_format_instructions(),
                })
                all_triplets.extend(enrich_triplets(
                    result.get("triplets", []),
                    doi=provenance["doi"],
                    file_id=provenance["file_id"],
                    document_path=provenance["document_path"],
                    section_path=current_title,
                ))
            except Exception as error:
                print(f"[ERROR] Failed to extract from chunk: {error}")

    for child in node.get("children", []):
        process_tree_node(
            child,
            current_title,
            chain,
            parser,
            all_triplets,
            provenance,
            chunk_size,
            chunk_overlap,
        )


def build_extraction_chain(
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
):
    """Build the LangChain extraction chain from project configuration."""
    try:
        from langchain_core.output_parsers import JsonOutputParser
        from langchain_core.prompts import ChatPromptTemplate
        from langchain_openai import ChatOpenAI
    except ImportError as error:
        raise RuntimeError(
            "Graph extraction requires langchain-core and langchain-openai"
        ) from error

    chat_config = get_chat_config()
    api_key = api_key or chat_config.get("api_key")
    base_url = base_url or chat_config.get("base_url")
    model = model or chat_config.get("model") or "deepseek-chat"
    if not api_key:
        raise ValueError("chatmodel.apiKey is missing from config.json")

    llm = ChatOpenAI(
        temperature=0.0,
        model=model,
        api_key=api_key,
        base_url=base_url,
    )
    parser = JsonOutputParser(pydantic_object=KnowledgeGraph)
    prompt = ChatPromptTemplate.from_messages([
        ("system", """You extract a scientific entity graph.
SECTION PATH: [{section_title}]

EDGE TYPES:
1. Inheritance: taxonomic, part-whole, composition, implementation, or a
   concept that inherits/extends a more general concept.
2. Parallel: peer-level comparison, coordination, correlation, interaction,
   or alternative concepts at the same semantic level.
3. Peripheral: attributes, measured values, examples, background facts,
   experimental settings, or weak contextual relations.

RULES:
1. Use concise atomic entities, normally one to five words.
2. Every edge must use exactly one of the three edge types.
3. description must state the relation supported by the supplied text.
4. Preserve numbers, units, materials, temperatures, and conditions in the
   description. For a property fact, represent the subject and property/value
   as entities and classify the edge as Peripheral.
5. Do not invent facts that are absent from the text.

{format_instructions}"""),
        ("human", "Text:\n{text}"),
    ])
    return prompt | llm | parser, parser


def run_step2(
    username: str,
    dataset_name: str,
    file_id: str,
    api_key: Optional[str] = None,
    chunk_size: int = 6000,
    chunk_overlap: int = 300,
) -> Dict[str, Any]:
    """Extract raw typed edges for one paper and save ``02_raw.json``.

    The API key is optional. When omitted, the chat settings are read from the
    project-level ``config.json``.
    """
    source_dir = _project_root() / "users" / username / dataset_name / "data_clean" / file_id
    artifact_dir = Path(__file__).resolve().parent / "single_papers" / file_id
    artifact_dir.mkdir(parents=True, exist_ok=True)
    document_path = source_dir / "document.md"
    with open(artifact_dir / "01_tree.json", "r", encoding="utf-8") as file:
        document_tree = json.load(file)

    doi_path = source_dir / "doi.json"
    doi_metadata = {}
    if doi_path.exists():
        with open(doi_path, "r", encoding="utf-8") as file:
            doi_metadata = json.load(file)

    provenance = {
        "doi": str(doi_metadata.get("doi") or "").lower(),
        "file_id": file_id,
        "document_path": str(document_path),
    }
    chain, parser = build_extraction_chain(api_key=api_key)
    all_raw_triplets: List[Dict[str, Any]] = []
    process_tree_node(
        document_tree,
        "",
        chain,
        parser,
        all_raw_triplets,
        provenance,
        chunk_size,
        chunk_overlap,
    )

    raw_graph = {
        "metadata": {
            **provenance,
            "title": doi_metadata.get("title"),
            "bibkey": doi_metadata.get("bibkey"),
            "schema_version": "2.0",
        },
        "edges": all_raw_triplets,
    }
    with open(artifact_dir / "02_raw.json", "w", encoding="utf-8") as file:
        json.dump(raw_graph, file, ensure_ascii=False, indent=2)

    print(f"[INFO] Step 2: Extracted {len(all_raw_triplets)} raw typed edges.")
    return raw_graph
