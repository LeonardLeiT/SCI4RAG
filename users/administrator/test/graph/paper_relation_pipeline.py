"""Build a typed, evidence-preserving paper relation graph.

This standalone module adapts the citation-context and two-stage relation work
from ``DedsecJohn/SCI4RAG`` to the local graph experiment.  It deliberately
reads the existing ``data_clean`` / ``parse`` products without modifying them;
every generated artifact is written beside this file under ``graph/``.

The directed paper edge ``i -> j`` means that paper ``i`` cites paper ``j``.
Stage 1 asks the configured chat model whether the citation is knowledge
inheritance.  Stage 2 keeps/recover inheritance first, then separates remaining
edges into Parallel or Peripheral with the fork's auditable feature rules.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import networkx as nx
import numpy as np

from graph_config import get_chat_config
from multi_kg_merge import OpenAICompatibleEmbeddingClient


GRAPH_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = GRAPH_DIR.parent.parent.parent.parent
# The fork's citation-network crawler is vendored into the combined project as
# ``PROJECT_ROOT/binet``.  ``fork_root`` remains configurable for experiments,
# but the default workflow no longer depends on a sibling desktop directory.
DEFAULT_FORK_ROOT = PROJECT_ROOT
VALID_LABELS = {"Inheritance", "Parallel", "Peripheral"}


@dataclass
class PaperRecord:
    """Local paper metadata and source paths, keyed by normalized DOI."""

    file_id: str
    doi: str
    title: str
    bibkey: str
    authors: List[str]
    abstract: str
    document_path: Path
    full_md_path: Path
    references_path: Path
    references: Dict[str, dict] = field(default_factory=dict)
    reference_dois: Set[str] = field(default_factory=set)


@dataclass
class RelationThresholds:
    """Single tuning surface for Stage-2 paper relation decisions."""

    citation_freq_recover: float = 0.10
    citation_freq_high: float = 0.15
    pagerank_target_boost: float = 0.05
    cocitation_salton: float = 0.30
    bibcoupling_jaccard: float = 0.05
    author_jaccard: float = 0.25
    title_similarity: float = 0.85
    abstract_similarity: float = 0.90


def normalize_doi(value: Any) -> str:
    """Normalize a DOI for matching across local files and the fork graph."""
    doi = str(value or "").strip().lower()
    doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", doi)
    return doi.rstrip(".,; ")


def _load_json(path: Path, default: Any = None) -> Any:
    """Load UTF-8 JSON and return ``default`` when the file is absent."""
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as file:
        return json.load(file)


def _save_json(value: Any, path: Path) -> Path:
    """Write an indented UTF-8 JSON artifact under the graph directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False, indent=2)
    return path


def _extract_abstract(document: str) -> str:
    """Extract the Abstract section from a cleaned Markdown document."""
    match = re.search(
        r"(?ims)^#{1,4}\s+abstract\s*$\s*(.*?)(?=^#{1,4}\s+|\Z)", document
    )
    if not match:
        return ""
    value = re.sub(r"\s+", " ", match.group(1)).strip()
    return re.sub(r"^abstract\s*:\s*", "", value, flags=re.IGNORECASE)


def discover_papers(username: str, dataset_name: str) -> List[PaperRecord]:
    """Discover DOI-bearing local papers and collect their reference metadata."""
    data_root = PROJECT_ROOT / "users" / username / dataset_name / "data_clean"
    parse_root = PROJECT_ROOT / "users" / username / dataset_name / "parse"
    papers: List[PaperRecord] = []
    for paper_dir in sorted(path for path in data_root.iterdir() if path.is_dir()):
        doi_data = _load_json(paper_dir / "doi.json", {}) or {}
        doi = normalize_doi(doi_data.get("doi"))
        document_path = paper_dir / "document.md"
        references_path = paper_dir / "references.json"
        if not doi or not document_path.exists() or not references_path.exists():
            continue
        document = document_path.read_text(encoding="utf-8")
        references = _load_json(references_path, {}) or {}
        reference_dois = {
            normalized
            for value in references.values()
            if (normalized := normalize_doi((value or {}).get("doi")))
        }
        papers.append(PaperRecord(
            file_id=paper_dir.name,
            doi=doi,
            title=str(doi_data.get("title") or "").strip(),
            bibkey=str(doi_data.get("bibkey") or "").strip(),
            authors=[str(author) for author in doi_data.get("author", [])],
            abstract=_extract_abstract(document),
            document_path=document_path,
            full_md_path=parse_root / paper_dir.name / "full.md",
            references_path=references_path,
            references=references,
            reference_dois=reference_dois,
        ))
    return papers


# ---------------------------------------------------------------------------
# Citation-context extraction (adapted and tightened from the fork extractor)
# ---------------------------------------------------------------------------

_REF_HEADER = re.compile(
    r"^\s*#+\s*(?:references|bibliography)(?:\s+and\s+notes?)?\s*:?\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_REF_ENTRY = re.compile(r"^\s*(?:\[(\d+)\]|\((\d+)\)|(\d{1,3})\.)\s+(.+)$")
_NUM_BODY = r"\d+(?:\s*[–—\-,]\s*\d+)*"
_BRACKET_MARKER = re.compile(rf"\[({_NUM_BODY})\]")
_PAREN_MARKER = re.compile(rf"\(({_NUM_BODY})\)")
_WORD_COMMA_MARKER = re.compile(r"\b[A-Za-z][A-Za-z-]{2,},(\d{1,3}(?:\s*[-–—,]\s*\d{1,3})*)")
_REF_KEYWORD = re.compile(
    r"(?i)\b(?:eqs?|eqn|figs?|figures?|tables?|refs?|sections?|sec|steps?|"
    r"panels?|columns?|rows?|lines?)\.?\s*$"
)
_ABBREVIATIONS = (
    "e.g.", "i.e.", "et al.", "Fig.", "Figs.", "Eq.", "Eqs.", "Ref.",
    "Refs.", "Dr.", "Prof.", "vs.", "etc.",
)


def _reference_section(full_markdown: str) -> str:
    """Return the numbered References section from parsed Markdown."""
    match = _REF_HEADER.search(full_markdown)
    if match:
        return full_markdown[match.end():]
    lines = full_markdown.splitlines()
    numbered = [index for index, line in enumerate(lines) if _REF_ENTRY.match(line)]
    if len(numbered) < 3:
        return ""
    return "\n".join(lines[min(numbered):])


def _numbered_references(section: str) -> Dict[int, str]:
    """Parse wrapped numbered bibliography entries into ``number -> text``."""
    result: Dict[int, str] = {}
    current: Optional[int] = None
    for line in section.splitlines():
        match = _REF_ENTRY.match(line)
        if match:
            current = int(match.group(1) or match.group(2) or match.group(3))
            result[current] = match.group(4).strip()
        elif current is not None and line.strip():
            result[current] = f"{result[current]} {line.strip()}"
    return result


def _normalize_reference(value: str) -> str:
    """Normalize bibliography strings for exact/containment matching."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", value.lower())).strip()


def _match_reference(raw: str, references: Dict[str, dict]) -> Optional[dict]:
    """Resolve one numbered raw reference against ``references.json``."""
    if not raw:
        return None
    if raw in references:
        return references[raw]
    normalized = _normalize_reference(raw)
    for key, value in references.items():
        if _normalize_reference(key) == normalized:
            return value
    # Avoid accidental matches on very short fragments.
    if len(normalized) >= 32:
        for key, value in references.items():
            candidate = _normalize_reference(key)
            if normalized in candidate or candidate in normalized:
                return value
    return None


def _expand_numbers(body: str, maximum: int) -> List[int]:
    """Expand ``1,3-5`` while dropping values outside the bibliography."""
    values: Set[int] = set()
    for part in re.split(r"\s*,\s*", body.replace("–", "-").replace("—", "-")):
        if "-" in part:
            ends = part.split("-", 1)
            if all(value.strip().isdigit() for value in ends):
                left, right = map(int, ends)
                if left <= right and right - left <= 100:
                    values.update(range(left, right + 1))
        elif part.strip().isdigit():
            values.add(int(part))
    return sorted(value for value in values if 1 <= value <= maximum)


def _preserve_superscript_citations(text: str) -> str:
    """Turn common LaTeX/lost-superscript citations into bracket markers."""
    # The fork removed inline math before inspecting it, which loses the common
    # ``$^{1,2}$`` form in these papers. Preserve those markers first.
    text = re.sub(
        rf"\$\s*\^\{{({_NUM_BODY})\}}\s*\$",
        lambda match: f"[{match.group(1)}]",
        text,
    )
    text = re.sub(
        rf"([A-Za-z]{{2,}})\.\s*({_NUM_BODY})(?=\s+[A-Z(]|\s*$)",
        lambda match: f"{match.group(1)} [{match.group(2)}].",
        text,
    )
    return text


def _split_sentences(text: str) -> List[str]:
    """Split Markdown prose while keeping citation markers in their sentence."""
    text = _preserve_superscript_citations(text)
    text = re.sub(r"\$\$.*?\$\$", " ", text, flags=re.DOTALL)
    text = re.sub(r"!\[[^]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\$[^$]*\$", " ", text)
    sentences: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or not re.search(r"[A-Za-z]", line):
            continue
        protected = line
        for abbreviation in _ABBREVIATIONS:
            protected = protected.replace(abbreviation, abbreviation.replace(".", "<DOT>"))
        protected = re.sub(r"(\d)\.(\d)", r"\1<DOT>\2", protected)
        for part in re.split(r"(?<=[.!?])\s+", protected):
            part = part.replace("<DOT>", ".").strip()
            if part:
                sentences.append(part)
    return sentences


def _markers(sentence: str, maximum: int) -> Tuple[List[str], List[int]]:
    """Extract supported numeric markers and their expanded reference numbers."""
    markers: List[str] = []
    numbers: Set[int] = set()
    for match in _BRACKET_MARKER.finditer(sentence):
        markers.append(match.group(0))
        numbers.update(_expand_numbers(match.group(1), maximum))
    for match in _PAREN_MARKER.finditer(sentence):
        if _REF_KEYWORD.search(sentence[:match.start()]):
            continue
        expanded = _expand_numbers(match.group(1), maximum)
        # Single parenthesized integers embedded in prose are usually equations
        # or enumerations; multi-number forms are much safer citation markers.
        if len(expanded) > 1:
            markers.append(match.group(0))
            numbers.update(expanded)
    for match in _WORD_COMMA_MARKER.finditer(sentence):
        expanded = _expand_numbers(match.group(1), maximum)
        if expanded:
            markers.append(match.group(0))
            numbers.update(expanded)
    return list(dict.fromkeys(markers)), sorted(numbers)


def extract_citation_contexts(paper: PaperRecord) -> dict:
    """Extract DOI-resolved in-text citation occurrences for one paper."""
    full_markdown = (
        paper.full_md_path.read_text(encoding="utf-8")
        if paper.full_md_path.exists() else ""
    )
    numbered = _numbered_references(_reference_section(full_markdown))
    number_to_article: Dict[int, dict] = {}
    for number, raw in numbered.items():
        info = _match_reference(raw, paper.references)
        if info:
            number_to_article[number] = {
                "doi": normalize_doi(info.get("doi")),
                "title": str(info.get("title") or ""),
                "raw_reference": raw,
            }

    document = paper.document_path.read_text(encoding="utf-8")
    sentences = _split_sentences(document)
    occurrences: Dict[str, List[dict]] = defaultdict(list)
    maximum = max(numbered, default=0)
    seen: Set[Tuple[str, int]] = set()
    unresolved_markers = 0
    for index, sentence in enumerate(sentences):
        markers, numbers = _markers(sentence, maximum)
        if not numbers:
            continue
        previous = sentences[index - 1] if index else ""
        following = sentences[index + 1] if index + 1 < len(sentences) else ""
        context = " ".join(filter(None, (previous, sentence, following)))
        for number in numbers:
            article = number_to_article.get(number)
            if not article or not article["doi"]:
                unresolved_markers += 1
                continue
            signature = (article["doi"], index)
            if signature in seen:
                continue
            seen.add(signature)
            occurrences[article["doi"]].append({
                "citation_id": len(seen),
                "ref_number": number,
                "markers": markers,
                "citation_sentence": sentence,
                "context": context,
                "title": article["title"],
            })

    articles = []
    for doi, citations in sorted(occurrences.items()):
        articles.append({
            "doi": doi,
            "title": citations[0].get("title", ""),
            "citation_count": len(citations),
            "citations": citations,
        })
    return {
        "file_id": paper.file_id,
        "source_doi": paper.doi,
        "source_title": paper.title,
        "sentence_count": len(sentences),
        "numbered_reference_count": len(numbered),
        "resolved_number_count": len(number_to_article),
        "unresolved_marker_count": unresolved_markers,
        "total_citation_mentions": sum(item["citation_count"] for item in articles),
        "articles": articles,
    }


# ---------------------------------------------------------------------------
# Paper-pair feature engineering
# ---------------------------------------------------------------------------

def _jaccard(left: Set[str], right: Set[str]) -> Optional[float]:
    """Return set Jaccard, preserving missing-data semantics."""
    if not left and not right:
        return None
    return len(left & right) / len(left | right)


def _author_tokens(authors: Sequence[str]) -> Set[str]:
    """Normalize author names sufficiently for overlap detection."""
    values = set()
    for author in authors:
        normalized = re.sub(r"[^a-z0-9 ]", " ", author.casefold())
        normalized = re.sub(r"\s+", " ", normalized).strip()
        if normalized:
            values.add(normalized)
    return values


def _load_external_network(path: Path) -> Tuple[dict, Set[str], List[Tuple[str, str]]]:
    """Load and normalize the fork's DOI network, retaining boundary endpoints."""
    raw = _load_json(path, {}) or {}
    nodes = {
        doi for node in raw.get("nodes", [])
        if (doi := normalize_doi((node or {}).get("doi")))
    }
    edges = []
    for edge in raw.get("edges", []):
        source = normalize_doi((edge or {}).get("source_doi"))
        target = normalize_doi((edge or {}).get("target_doi"))
        if source and target and source != target:
            edges.append((source, target))
            nodes.update((source, target))
    return raw.get("metadata", {}), nodes, sorted(set(edges))


def _network_features(
    path: Path, local_dois: Set[str]
) -> Tuple[Dict[str, Set[str]], Dict[str, float], dict]:
    """Compute incoming-neighbour sets and PageRank on the complete DOI network."""
    metadata, nodes, edges = _load_external_network(path)
    incoming: Dict[str, Set[str]] = defaultdict(set)
    graph = nx.DiGraph()
    graph.add_nodes_from(nodes)
    graph.add_edges_from(edges)
    for source, target in edges:
        incoming[target].add(source)
    pagerank = nx.pagerank(graph, alpha=0.85, max_iter=200, tol=1e-9)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    audit = {
        "path": str(path),
        "sha256": digest,
        "metadata": metadata,
        "loaded_nodes_including_boundary_endpoints": graph.number_of_nodes(),
        "loaded_edges": graph.number_of_edges(),
        "local_dois_present": sorted(local_dois & nodes),
    }
    return incoming, pagerank, audit


def _paper_embeddings(
    papers: Sequence[PaperRecord], embedder: Optional[Any] = None
) -> Tuple[np.ndarray, np.ndarray]:
    """Embed title and abstract separately with the configured API model."""
    client = embedder or OpenAICompatibleEmbeddingClient(batch_size=5, timeout=120)

    def encode(texts: Sequence[str]) -> np.ndarray:
        values = client(texts) if callable(client) else client.embed(texts)
        matrix = np.asarray(values, dtype=np.float32)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        return matrix / np.maximum(norms, 1e-12)

    title_embeddings = encode([paper.title for paper in papers])
    abstract_embeddings = encode([
        paper.abstract or paper.title for paper in papers
    ])
    return title_embeddings, abstract_embeddings


def _cosine(matrix: np.ndarray, left: int, right: int) -> float:
    """Cosine on the already L2-normalized embedding matrix."""
    return float(np.dot(matrix[left], matrix[right]))


def compute_features(
    papers: Sequence[PaperRecord],
    citation_contexts: Sequence[dict],
    network_path: Path,
    embedder: Optional[Any] = None,
) -> Tuple[List[dict], dict]:
    """Compute the fork feature family for directed local citation edges."""
    doi_to_index = {paper.doi: index for index, paper in enumerate(papers)}
    local_dois = set(doi_to_index)
    candidates = sorted({
        (paper.doi, cited)
        for paper in papers
        for cited in paper.reference_dois
        if cited in local_dois and cited != paper.doi
    })
    incoming, pagerank, network_audit = _network_features(network_path, local_dois)
    title_embeddings, abstract_embeddings = _paper_embeddings(papers, embedder=embedder)
    contexts_by_source = {item["source_doi"]: item for item in citation_contexts}

    rows = []
    for source_doi, target_doi in candidates:
        source_index = doi_to_index[source_doi]
        target_index = doi_to_index[target_doi]
        source = papers[source_index]
        target = papers[target_index]

        shared_references = source.reference_dois & target.reference_dois
        reference_union = source.reference_dois | target.reference_dois
        shared_citers = incoming[source_doi] & incoming[target_doi]
        cocitation_denominator = math.sqrt(
            len(incoming[source_doi]) * len(incoming[target_doi])
        )
        source_contexts = contexts_by_source.get(source_doi, {})
        article = next(
            (
                value for value in source_contexts.get("articles", [])
                if normalize_doi(value.get("doi")) == target_doi
            ),
            {},
        )
        citation_count = int(article.get("citation_count") or 0)
        citation_total = int(source_contexts.get("total_citation_mentions") or 0)
        rows.append({
            "paper_i_doi": source_doi,
            "paper_j_doi": target_doi,
            "bibcoupling_raw": len(shared_references),
            "bibcoupling_jaccard": (
                len(shared_references) / len(reference_union)
                if reference_union else None
            ),
            "cocitation_raw": len(shared_citers),
            "cocitation_salton": (
                len(shared_citers) / cocitation_denominator
                if cocitation_denominator else None
            ),
            "pagerank_target": pagerank.get(target_doi),
            "pagerank_min": min(
                pagerank.get(source_doi, 0.0), pagerank.get(target_doi, 0.0)
            ),
            "pagerank_product": (
                pagerank.get(source_doi, 0.0) * pagerank.get(target_doi, 0.0)
            ),
            "author_jaccard": _jaccard(
                _author_tokens(source.authors), _author_tokens(target.authors)
            ),
            "title_sim": _cosine(title_embeddings, source_index, target_index),
            "abstract_sim": _cosine(abstract_embeddings, source_index, target_index),
            "citation_count": citation_count,
            "citation_total": citation_total,
            "citation_freq": (
                citation_count / citation_total if citation_total else None
            ),
            "evidence_contexts": article.get("citations", []),
        })
    return rows, network_audit


# ---------------------------------------------------------------------------
# Two-stage classification
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """You are an expert in scientific citation analysis.
The directed edge CITING -> CITED means that the first paper cites the second.
Decide whether the citation is knowledge inheritance.

inheritance: the citing paper directly adopts, extends, reuses, continues, or
builds upon a method, model, theory, concept, framework, dataset, material
design, experimental result, or technique originating from the cited paper.
unknown: the evidence shows only background, a passing mention, comparison,
contrast, critique, or is insufficient to establish inheritance.

Use only the supplied citation contexts. When uncertain choose unknown.
Return exactly one JSON object:
{"label":"inheritance|unknown","reason":"one concise evidence-based sentence"}
"""


def _content_text(content: Any) -> str:
    """Flatten LangChain string/content-block responses for defensive parsing."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(item.get("text", "")) if isinstance(item, dict) else str(item)
            for item in content
        )
    return str(content or "")


def _parse_json_object(text: str) -> dict:
    """Parse a model JSON response, tolerating fenced explanatory wrappers."""
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        return {}
    try:
        value = json.loads(match.group(0))
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        return {}


def _chat_model():
    """Create the configured OpenAI-compatible chat client."""
    from langchain_openai import ChatOpenAI

    config = get_chat_config()
    return ChatOpenAI(
        model=config.get("model") or "deepseek-chat",
        api_key=config.get("api_key"),
        base_url=config.get("base_url"),
        temperature=0.0,
        timeout=120,
        max_retries=2,
    )


def classify_stage1(
    feature_rows: Sequence[dict],
    papers: Sequence[PaperRecord],
    classifier: Optional[Any] = None,
) -> List[dict]:
    """Classify each cited-local edge as inheritance or unknown with one LLM call."""
    from langchain_core.messages import HumanMessage, SystemMessage

    paper_by_doi = {paper.doi: paper for paper in papers}
    model = None if classifier is not None else _chat_model()
    results = []
    for row in feature_rows:
        source = paper_by_doi[row["paper_i_doi"]]
        target = paper_by_doi[row["paper_j_doi"]]
        contexts = row.get("evidence_contexts", [])[:12]
        if not contexts:
            label = "unknown"
            reason = "No DOI-resolved in-text citation context was found."
            raw_response = ""
        else:
            evidence = "\n\n".join(
                f"[Context {index}] {item.get('context') or item.get('citation_sentence', '')}"
                for index, item in enumerate(contexts, start=1)
            )
            query = (
                f"CITING PAPER: {source.title}\n"
                f"CITED PAPER: {target.title}\n\n{evidence}"
            )
            try:
                if classifier is not None:
                    parsed = classifier(source, target, contexts)
                    raw_response = json.dumps(parsed, ensure_ascii=False)
                else:
                    response = model.invoke([
                        SystemMessage(content=_SYSTEM_PROMPT),
                        HumanMessage(content=query),
                    ])
                    raw_response = _content_text(response.content).strip()
                    parsed = _parse_json_object(raw_response)
                label = str(parsed.get("label") or "unknown").strip().lower()
                reason = str(parsed.get("reason") or "").strip()
                if label not in {"inheritance", "unknown"}:
                    label = "inheritance" if "inheritance" in raw_response.lower() else "unknown"
                if not reason:
                    reason = "Defensive fallback parsing of the model response."
            except Exception as error:  # Preserve the batch and the audit trail.
                label = "unknown"
                reason = f"Stage-1 model error: {type(error).__name__}: {error}"
                raw_response = ""
        results.append({
            "source_doi": source.doi,
            "target_doi": target.doi,
            "source_title": source.title,
            "target_title": target.title,
            "label": label,
            "reason": reason,
            "n_contexts": len(contexts),
            "evidence_contexts": contexts,
            "raw_response": raw_response,
        })
        print(
            f"[INFO] Stage 1 {source.bibkey or source.doi} -> "
            f"{target.bibkey or target.doi}: {label} ({len(contexts)} contexts)"
        )
    return results


def _at_least(value: Optional[float], threshold: float) -> bool:
    """Return True only for present values meeting a numeric threshold."""
    return value is not None and value >= threshold


def classify_stage2(
    feature_rows: Sequence[dict],
    stage1_rows: Sequence[dict],
    thresholds: RelationThresholds,
) -> List[dict]:
    """Apply the fork's inheritance-first, then parallel/peripheral rules."""
    features = {
        (row["paper_i_doi"], row["paper_j_doi"]): row
        for row in feature_rows
    }
    final = []
    for stage1 in stage1_rows:
        key = (stage1["source_doi"], stage1["target_doi"])
        row = features[key]
        path = []
        if stage1["label"] == "inheritance":
            label = "Inheritance"
            tier = "high"
            path.append({
                "rule": "stage1_inheritance",
                "fired": True,
                "detail": "Stage-1 citation-context judgement retained.",
            })
        elif _at_least(row.get("citation_freq"), thresholds.citation_freq_recover):
            label = "Inheritance"
            high = _at_least(row.get("citation_freq"), thresholds.citation_freq_high)
            prestige = _at_least(row.get("pagerank_target"), thresholds.pagerank_target_boost)
            tier = "high" if high or prestige else "medium"
            path.append({
                "rule": "citation_frequency_recovery",
                "fired": True,
                "detail": "High directed in-text citation share recovered inheritance.",
            })
        else:
            primary = {
                "cocitation_salton": _at_least(
                    row.get("cocitation_salton"), thresholds.cocitation_salton
                ),
                "bibcoupling_jaccard": _at_least(
                    row.get("bibcoupling_jaccard"), thresholds.bibcoupling_jaccard
                ),
                "author_jaccard": _at_least(
                    row.get("author_jaccard"), thresholds.author_jaccard
                ),
            }
            fired = [name for name, value in primary.items() if value]
            content_high = (
                _at_least(row.get("title_sim"), thresholds.title_similarity)
                or _at_least(row.get("abstract_sim"), thresholds.abstract_similarity)
            )
            if fired:
                label = "Parallel"
                tier = "high" if len(fired) >= 2 or content_high else "medium"
                path.append({
                    "rule": "symmetric_parallel",
                    "fired": True,
                    "detail": f"Symmetric relation signals fired: {', '.join(fired)}.",
                })
            else:
                label = "Peripheral"
                missing = any(
                    row.get(name) is None
                    for name in (
                        "cocitation_salton", "bibcoupling_jaccard", "author_jaccard"
                    )
                )
                tier = "low" if missing else ("medium" if content_high else "high")
                path.append({
                    "rule": "peripheral_fallback",
                    "fired": True,
                    "detail": "No inheritance or symmetric parallel threshold was met.",
                })

        contexts = stage1.get("evidence_contexts", [])
        description = " | ".join(dict.fromkeys(
            str(item.get("citation_sentence") or "").strip()
            for item in contexts
            if item.get("citation_sentence")
        ))
        snapshot = {
            key: value for key, value in row.items()
            if key not in {"evidence_contexts"}
        }
        final.append({
            "source": stage1["source_doi"],
            "target": stage1["target_doi"],
            "source_doi": stage1["source_doi"],
            "target_doi": stage1["target_doi"],
            "source_title": stage1["source_title"],
            "target_title": stage1["target_title"],
            "type": label,
            "label": label.lower(),
            "description": description,
            "stage1_label": stage1["label"],
            "stage1_reason": stage1["reason"],
            "confidence_tier": tier,
            "n_contexts": len(contexts),
            "evidence_contexts": contexts,
            "decision_path": path,
            "feature_snapshot": snapshot,
            "G_path": [{
                "doi": stage1["source_doi"],
                "cited_doi": stage1["target_doi"],
                "description": description,
                "evidence_contexts": contexts,
            }],
        })
    return final


# ---------------------------------------------------------------------------
# Products and orchestration
# ---------------------------------------------------------------------------

def _write_gexf(papers: Sequence[PaperRecord], edges: Sequence[dict], path: Path) -> Path:
    """Write a directed, typed paper graph compatible with the KG merger."""
    graph = nx.DiGraph()
    for paper in papers:
        graph.add_node(
            paper.doi,
            doi=paper.doi,
            title=paper.title,
            bibkey=paper.bibkey,
            file_id=paper.file_id,
        )
    for edge in edges:
        graph.add_edge(
            edge["source"],
            edge["target"],
            type=edge["type"],
            label=edge["label"],
            description=edge["description"],
            confidence_tier=edge["confidence_tier"],
            stage1_reason=edge["stage1_reason"],
            n_contexts=int(edge["n_contexts"]),
        )
    nx.write_gexf(graph, path)
    return path


def _write_csv(edges: Sequence[dict], path: Path) -> Path:
    """Write a flat human-auditable final paper edge table."""
    with open(path, "w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow([
            "source_doi", "target_doi", "type", "confidence_tier",
            "stage1_label", "n_contexts", "description", "stage1_reason",
        ])
        for edge in edges:
            writer.writerow([
                edge["source"], edge["target"], edge["type"],
                edge["confidence_tier"], edge["stage1_label"],
                edge["n_contexts"], edge["description"], edge["stage1_reason"],
            ])
    return path


def run_paper_relation_pipeline(
    username: str = "administrator",
    dataset_name: str = "test",
    *,
    fork_root: Path = DEFAULT_FORK_ROOT,
    thresholds: Optional[RelationThresholds] = None,
    embedder: Optional[Any] = None,
    stage1_classifier: Optional[Any] = None,
) -> dict:
    """Run extraction, features and both classification stages end to end."""
    started = datetime.now(timezone.utc)
    thresholds = thresholds or RelationThresholds()
    network_path = fork_root / "binet" / "output" / "citation_network.json"
    if not network_path.exists():
        raise FileNotFoundError(f"Fork citation network not found: {network_path}")

    papers = discover_papers(username, dataset_name)
    if len(papers) < 2:
        raise ValueError("At least two DOI-bearing local papers are required")
    print(f"[INFO] Discovered {len(papers)} local papers")

    contexts = [extract_citation_contexts(paper) for paper in papers]
    _save_json({"papers": contexts}, GRAPH_DIR / "paper_citation_contexts.json")
    features, network_audit = compute_features(
        papers, contexts, network_path, embedder=embedder
    )
    _save_json({"edges": features}, GRAPH_DIR / "paper_feature_vectors.json")

    stage1 = classify_stage1(
        features, papers, classifier=stage1_classifier
    )
    _save_json({"edges": stage1}, GRAPH_DIR / "paper_relations_stage1.json")
    final_edges = classify_stage2(features, stage1, thresholds)
    distribution = dict(Counter(edge["type"] for edge in final_edges))

    nodes = [{
        "id": paper.doi,
        "doi": paper.doi,
        "title": paper.title,
        "bibkey": paper.bibkey,
        "file_id": paper.file_id,
    } for paper in papers]
    relations = {
        "metadata": {
            "schema_version": "2.0",
            "method": "fork_adapted_two_stage_paper_relation_classification",
            "edge_direction": "source cites target",
            "generated_at": started.isoformat(),
            "username": username,
            "dataset_name": dataset_name,
            "paper_count": len(papers),
            "edge_count": len(final_edges),
            "label_distribution": distribution,
            "thresholds": asdict(thresholds),
            "fork_root": str(fork_root),
            "network_audit": network_audit,
        },
        "nodes": nodes,
        "edges": final_edges,
    }
    json_path = _save_json(relations, GRAPH_DIR / "paper_relations_final.json")
    gexf_path = _write_gexf(papers, final_edges, GRAPH_DIR / "paper_relations_final.gexf")
    csv_path = _write_csv(final_edges, GRAPH_DIR / "paper_relations_final.csv")
    report = {
        "paper_count": len(papers),
        "directed_edge_count": len(final_edges),
        "label_distribution": distribution,
        "context_counts": {
            item["source_doi"]: item["total_citation_mentions"] for item in contexts
        },
        "outputs": {
            "relations_json": str(json_path),
            "relations_gexf": str(gexf_path),
            "relations_csv": str(csv_path),
        },
    }
    _save_json(report, GRAPH_DIR / "paper_relation_report.json")
    print(f"[INFO] Final paper relations: {distribution}")
    return relations


def main(argv: Optional[Sequence[str]] = None) -> dict:
    """CLI entry point for the standalone paper relation workflow."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", default="administrator")
    parser.add_argument("--dataset", default="test")
    parser.add_argument("--fork-root", type=Path, default=DEFAULT_FORK_ROOT)
    args = parser.parse_args(argv)
    return run_paper_relation_pipeline(
        username=args.username,
        dataset_name=args.dataset,
        fork_root=args.fork_root,
    )


if __name__ == "__main__":
    main()
