"""Merge multiple paper KGs with relation-constrained entity alignment.

The merger follows three ordered stages:

1. Align entities only between paper pairs connected by Inheritance edges.
2. Align entities only between paper pairs connected by Parallel edges.
3. Use a global FAISS Top-N search to recover high-confidence aliases missed
   by the relation-constrained stages. This is nearest-neighbour retrieval,
   not an exhaustive all-pairs comparison.

Entity equivalence is accumulated with a union-find structure. Every merged
node and edge retains DOI-level ``G_path`` provenance.
"""

import hashlib
import json
import re
import urllib.error
import urllib.request
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from graph_config import get_embedding_config


VALID_RELATION_TYPES = {"Inheritance", "Parallel", "Peripheral"}


class UnionFind:
    """Disjoint-set structure used to accumulate entity equivalence groups."""

    def __init__(self, size: int):
        self.parent = list(range(size))
        self.rank = [0] * size

    def find(self, item: int) -> int:
        """Return the representative with path compression."""
        if self.parent[item] != item:
            self.parent[item] = self.find(self.parent[item])
        return self.parent[item]

    def union(self, left: int, right: int) -> bool:
        """Join two sets and report whether a new merge occurred."""
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root == right_root:
            return False
        if self.rank[left_root] < self.rank[right_root]:
            left_root, right_root = right_root, left_root
        self.parent[right_root] = left_root
        if self.rank[left_root] == self.rank[right_root]:
            self.rank[left_root] += 1
        return True


class OpenAICompatibleEmbeddingClient:
    """Minimal OpenAI-compatible embedding client backed by ``urllib``."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        batch_size: int = 10,
        timeout: int = 60,
        max_retries: int = 5,
        cache_path: Optional[str | Path] = None,
    ):
        config = get_embedding_config()
        self.api_key = api_key or config.get("api_key")
        self.base_url = (base_url or config.get("base_url") or "").rstrip("/")
        self.model = model or config.get("model")
        self.batch_size = max(1, batch_size)
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.cache_path = Path(cache_path) if cache_path else (
            Path(__file__).resolve().parent / "entity_embedding_cache.json"
        )
        if not self.api_key:
            raise ValueError("embedmodel.apiKey is missing from config.json")
        if not self.base_url or not self.model:
            raise ValueError("embedmodel.base_url/modelType is incomplete")

    def _embed_batch(self, texts: Sequence[str]) -> List[List[float]]:
        """Request one embedding batch and restore the API response order."""
        payload = json.dumps({
            "model": self.model,
            "input": list(texts),
            "encoding_format": "float",
        }).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/embeddings",
            data=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    result = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as error:
                detail = error.read().decode("utf-8", errors="replace")
                last_error = RuntimeError(
                    f"Embedding API returned HTTP {error.code}: {detail[:500]}"
                )
                if error.code not in {408, 409, 429, 500, 502, 503, 504}:
                    raise last_error from error
            except (urllib.error.URLError, TimeoutError) as error:
                last_error = error
            if attempt + 1 < self.max_retries:
                delay = min(2 ** attempt, 8)
                print(
                    f"[WARNING] Embedding batch failed; retrying in {delay}s "
                    f"({attempt + 1}/{self.max_retries}): {last_error}"
                )
                time.sleep(delay)
        else:
            raise RuntimeError(
                f"Embedding API request failed after {self.max_retries} attempts: "
                f"{last_error}"
            ) from last_error

        ordered = sorted(result.get("data", []), key=lambda item: item.get("index", 0))
        vectors = [item["embedding"] for item in ordered]
        if len(vectors) != len(texts):
            raise RuntimeError(
                f"Embedding count mismatch: requested={len(texts)}, returned={len(vectors)}"
            )
        return vectors

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        """Embed texts in bounded batches with crash-safe hash-keyed caching."""
        cache: Dict[str, List[float]] = {}
        if self.cache_path.exists():
            try:
                with open(self.cache_path, "r", encoding="utf-8") as file:
                    loaded = json.load(file)
                if loaded.get("model") == self.model:
                    cache = dict(loaded.get("vectors", {}))
            except (OSError, json.JSONDecodeError, AttributeError):
                cache = {}

        def key_for(text: str) -> str:
            value = f"{self.model}\0{text}".encode("utf-8")
            return hashlib.sha256(value).hexdigest()

        keys = [key_for(str(text)) for text in texts]
        missing = [
            (index, str(text), keys[index])
            for index, text in enumerate(texts)
            if keys[index] not in cache
        ]
        for start in range(0, len(missing), self.batch_size):
            batch = missing[start:start + self.batch_size]
            new_vectors = self._embed_batch([item[1] for item in batch])
            for (_, _, key), vector in zip(batch, new_vectors):
                cache[key] = vector
            # Persist after every successful batch so a later network failure can
            # resume instead of repeating completed, billable API requests.
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.cache_path.with_suffix(self.cache_path.suffix + ".tmp")
            with open(temporary, "w", encoding="utf-8") as file:
                json.dump({"model": self.model, "vectors": cache}, file)
            temporary.replace(self.cache_path)
            print(
                f"[INFO] Embedding cache: {min(start + len(batch), len(missing))}/"
                f"{len(missing)} new texts"
            )

        return np.asarray([cache[key] for key in keys], dtype=np.float32)


class SimilarityIndex:
    """Cosine Top-N nearest-neighbour index backed strictly by FAISS."""

    def __init__(self, vectors: np.ndarray):
        self.vectors = _normalize_vectors(vectors)
        self.backend = "faiss"
        try:
            import faiss

            self.index = faiss.IndexFlatIP(self.vectors.shape[1])
            self.index.add(np.ascontiguousarray(self.vectors, dtype=np.float32))
        except ImportError as error:
            raise RuntimeError(
                "FAISS is required for entity retrieval. Install the graph "
                "dependencies with: pip install -r requirements.txt"
            ) from error

    def search(self, query_vectors: np.ndarray, top_n: int) -> Tuple[np.ndarray, np.ndarray]:
        """Return descending cosine similarities and neighbour indices."""
        queries = _normalize_vectors(query_vectors)
        top_n = min(max(1, top_n), len(self.vectors))
        return self.index.search(
            np.ascontiguousarray(queries, dtype=np.float32), top_n
        )


def _normalize_vectors(vectors: np.ndarray) -> np.ndarray:
    """L2-normalize embeddings so inner product equals cosine similarity."""
    matrix = np.asarray(vectors, dtype=np.float32)
    if matrix.ndim != 2 or not len(matrix):
        raise ValueError("Embedding vectors must be a non-empty 2-D matrix")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return matrix / np.maximum(norms, 1e-12)


def _normalize_doi(value: Any) -> str:
    """Normalize a DOI for cross-file matching."""
    doi = str(value or "").strip().lower()
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi)
    return doi.rstrip(".,; ")


def _unique(values: Iterable[Any]) -> List[Any]:
    """Deduplicate JSON-compatible values without changing order."""
    output = []
    seen = set()
    for value in values:
        signature = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if signature not in seen:
            seen.add(signature)
            output.append(value)
    return output


def _relation_type(value: Any) -> Optional[str]:
    """Normalize paper-relation labels used to constrain merge passes."""
    label = str(value or "").strip().casefold()
    # A bare citation does not reveal whether the cited work is inherited,
    # parallel, or merely background.  Treating every legacy ``citation`` edge
    # as Inheritance silently bypasses the paper-relation classifier and causes
    # over-merging, so only explicit typed labels are accepted here.
    if label in {"inheritance", "extends"}:
        return "Inheritance"
    if label in {"parallel", "peer", "similar", "comparison"}:
        return "Parallel"
    if label == "peripheral":
        return "Peripheral"
    return None


def _entity_text(node: Dict[str, Any]) -> str:
    """Build embedding text from canonical name, aliases, and descriptions."""
    fields = [str(node.get("name") or node.get("id") or "")]
    fields.extend(str(value) for value in node.get("aliases", []) if value)
    fields.extend(str(value) for value in node.get("descriptions", [])[:3] if value)
    return ". ".join(dict.fromkeys(filter(None, fields)))


def _add_default_provenance(
    values: Iterable[Dict[str, Any]],
    metadata: Dict[str, Any],
    **extra: Any,
) -> List[Dict[str, Any]]:
    """Fill missing DOI/file/path provenance fields."""
    defaults = {
        "doi": _normalize_doi(metadata.get("doi")),
        "file_id": metadata.get("file_id", ""),
        "document_path": metadata.get("document_path", ""),
        **extra,
    }
    output = []
    source_values = list(values)
    if not source_values:
        source_values = [{}]
    for value in source_values:
        record = {**defaults, **dict(value)}
        record["doi"] = _normalize_doi(record.get("doi"))
        output.append(record)
    return _unique(output)


def load_article_kg(path: str | Path) -> Dict[str, Any]:
    """Load one current or legacy KG and guarantee node provenance."""
    graph_path = Path(path)
    with open(graph_path, "r", encoding="utf-8") as file:
        raw = json.load(file)

    if isinstance(raw, list):
        raw = {"metadata": {}, "edges": raw}
    if not isinstance(raw, dict):
        raise ValueError(f"Unsupported KG format: {graph_path}")

    metadata = dict(raw.get("metadata", {}))
    doi_path = graph_path.parent / "doi.json"
    if doi_path.exists():
        with open(doi_path, "r", encoding="utf-8") as file:
            doi_metadata = json.load(file)
        for key in ("doi", "title", "bibkey"):
            metadata.setdefault(key, doi_metadata.get(key))
    metadata["doi"] = _normalize_doi(metadata.get("doi"))
    metadata.setdefault("file_id", graph_path.parent.name)
    metadata.setdefault("document_path", str(graph_path.parent / "document.md"))
    metadata["kg_path"] = str(graph_path)
    article_id = metadata.get("doi") or metadata.get("file_id") or str(graph_path)
    metadata["article_id"] = article_id

    edges = []
    node_names = set()
    for raw_edge in raw.get("edges", raw.get("triplets", [])):
        source = str(raw_edge.get("source", "")).strip()
        target = str(raw_edge.get("target", "")).strip()
        if not source or not target or source.casefold() == target.casefold():
            continue
        edge_type = _relation_type(
            raw_edge.get("type") or raw_edge.get("edge_type")
        ) or "Peripheral"
        description = str(
            raw_edge.get("description") or raw_edge.get("relation") or ""
        ).strip()
        paths = _add_default_provenance(
            raw_edge.get("G_path", []), metadata,
            description=description,
        )
        edges.append({
            "source": source,
            "target": target,
            "type": edge_type,
            "description": description,
            "G_path": paths,
            "support_count": max(1, len(paths)),
        })
        node_names.update((source, target))

    supplied_nodes = {
        str(node.get("id") or node.get("name")): dict(node)
        for node in raw.get("nodes", [])
        if node.get("id") or node.get("name")
    }
    nodes = []
    for name in sorted(node_names | set(supplied_nodes)):
        node = supplied_nodes.get(name, {})
        canonical_name = str(node.get("name") or name).strip()
        paths = _add_default_provenance(
            node.get("G_path", []), metadata,
            local_entity=canonical_name,
        )
        nodes.append({
            "id": name,
            "name": canonical_name,
            "aliases": list(node.get("aliases", [])),
            "descriptions": list(node.get("descriptions", [])),
            "G_path": paths,
        })

    return {"metadata": metadata, "nodes": nodes, "edges": edges}


def load_paper_relations(path: str | Path) -> Dict[str, Any]:
    """Load paper nodes and typed paper edges from GEXF or JSON.

    Legacy ``citation`` edges are interpreted as Inheritance edges. Parallel
    merging therefore requires an explicit ``Parallel`` relation in the paper
    graph.
    """
    relation_path = Path(path)
    if relation_path.suffix.lower() == ".gexf":
        try:
            import networkx as nx
        except ImportError as error:
            raise RuntimeError("Reading GEXF requires networkx") from error
        graph = nx.read_gexf(relation_path)
        nodes = {
            str(node_id): {**dict(attributes), "id": str(node_id)}
            for node_id, attributes in graph.nodes(data=True)
        }
        edges = []
        for source, target, attributes in graph.edges(data=True):
            relation = _relation_type(
                attributes.get("label")
                or attributes.get("type")
                or attributes.get("edge_type")
                or attributes.get("relation")
            )
            if relation:
                edges.append({
                    "source": str(source),
                    "target": str(target),
                    "type": relation,
                })
        return {"nodes": nodes, "edges": edges}

    with open(relation_path, "r", encoding="utf-8") as file:
        data = json.load(file)
    raw_nodes = data.get("nodes", {})
    if isinstance(raw_nodes, list):
        nodes = {
            str(node.get("id") or node.get("doi")): dict(node)
            for node in raw_nodes
        }
    else:
        nodes = {
            str(node_id): {**dict(attributes), "id": str(node_id)}
            for node_id, attributes in raw_nodes.items()
        }
    edges = []
    for edge in data.get("edges", []):
        relation = _relation_type(
            edge.get("label")
            or edge.get("type")
            or edge.get("edge_type")
            or edge.get("relation")
        )
        if relation:
            edges.append({**edge, "type": relation})
    return {"nodes": nodes, "edges": edges}


def _paper_lookup(articles: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    """Map DOI, file ID, bibkey, title, and article ID to article IDs."""
    lookup = {}
    for article in articles:
        metadata = article["metadata"]
        article_id = metadata["article_id"]
        for value in (
            article_id,
            metadata.get("doi"),
            metadata.get("file_id"),
            metadata.get("bibkey"),
            metadata.get("title"),
        ):
            if value:
                lookup[str(value).strip().casefold()] = article_id
        if metadata.get("doi"):
            lookup[_normalize_doi(metadata["doi"])] = article_id
    return lookup


def resolve_relation_pairs(
    articles: Sequence[Dict[str, Any]],
    paper_graph: Dict[str, Any],
) -> List[Dict[str, str]]:
    """Resolve paper-graph node identifiers to loaded article identifiers."""
    lookup = _paper_lookup(articles)
    graph_nodes = paper_graph.get("nodes", {})

    def resolve(node_id: str) -> Optional[str]:
        attributes = graph_nodes.get(str(node_id), {})
        candidates = (
            attributes.get("doi"),
            attributes.get("file_id"),
            attributes.get("bibkey"),
            attributes.get("title"),
            node_id,
        )
        for candidate in candidates:
            if candidate:
                key = _normalize_doi(candidate) if "10." in str(candidate) else str(candidate).strip().casefold()
                if key in lookup:
                    return lookup[key]
        return None

    resolved = []
    seen = set()
    for edge in paper_graph.get("edges", []):
        relation = _relation_type(edge.get("type"))
        if relation not in {"Inheritance", "Parallel"}:
            continue
        left = resolve(str(edge["source"]))
        right = resolve(str(edge["target"]))
        if not left or not right or left == right:
            continue
        unordered_pair = tuple(sorted((left, right)))
        signature = (relation, *unordered_pair)
        if signature not in seen:
            seen.add(signature)
            resolved.append({"left": left, "right": right, "type": relation})
    return resolved


def _acronym(value: str) -> str:
    """Return a compact acronym for lexical alias validation."""
    tokens = re.findall(r"[A-Za-z0-9]+", value)
    return "".join(token[0] for token in tokens if token).casefold()


def default_alias_validator(
    left: Dict[str, Any],
    right: Dict[str, Any],
    similarity: float,
    threshold: float,
) -> bool:
    """Conservatively validate global FAISS candidates as likely synonyms."""
    left_name = str(left["name"]).casefold().strip()
    right_name = str(right["name"]).casefold().strip()
    if left_name == right_name:
        return True
    if _acronym(left_name) == right_name.replace(" ", ""):
        return True
    if _acronym(right_name) == left_name.replace(" ", ""):
        return True

    def normalized_tokens(value: str) -> set[str]:
        tokens = set(re.findall(r"[a-z0-9]+", value))
        # Singularization is deliberately narrow and only supports transparent
        # spelling variants (boundary/boundaries is left to the embedding score,
        # while crystals/crystal and surfaces/surface normalize safely).
        return {
            token[:-1] if token.endswith("s") and len(token) > 4 else token
            for token in tokens
        }

    left_tokens = normalized_tokens(left_name)
    right_tokens = normalized_tokens(right_name)
    union = left_tokens | right_tokens
    overlap = len(left_tokens & right_tokens) / max(1, len(union))
    # Embedding proximity alone is not identity: scientific neighbours such as
    # "SEM samples" and "TEM samples" can score above 0.97 while remaining
    # different entities. A high token-set agreement allows punctuation and
    # singular/plural variants without collapsing broader/narrower concepts.
    return similarity >= threshold and overlap >= 0.8


def _canonical_name(nodes: Sequence[Dict[str, Any]]) -> str:
    """Select a stable, explicit canonical name for one union-find group."""
    counts = Counter(str(node["name"]).strip() for node in nodes)

    def score(name: str) -> Tuple[int, int, int, str]:
        acronym_penalty = int(len(name.split()) == 1 and name.isupper())
        return (-counts[name], acronym_penalty, -len(name), name.casefold())

    return sorted(counts, key=score)[0]


def _entity_id(name: str, members: Sequence[Dict[str, Any]]) -> str:
    """Build a readable, stable, group-unique canonical entity identifier.

    The display name alone is not unique: two papers can contain an entity
    named ``Thermal Stability`` without satisfying the configured embedding
    threshold and therefore remain separate union-find groups.  Hashing the
    sorted source-article/local-node identities prevents those unmerged groups
    from colliding while giving a genuinely merged group one shared ID.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:48] or "entity"
    identity = "\n".join(sorted(
        f"{member.get('article_id', '')}\0{member.get('id', member.get('name', ''))}"
        for member in members
    ))
    digest = hashlib.sha1(identity.encode("utf-8")).hexdigest()[:10]
    return f"{slug}-{digest}"


def _embed_entities(
    entities: Sequence[Dict[str, Any]],
    embedder: Optional[Any] = None,
) -> np.ndarray:
    """Embed flattened entities using a callable or configured API client."""
    texts = [_entity_text(entity) for entity in entities]
    provider = embedder or OpenAICompatibleEmbeddingClient()
    vectors = provider(texts) if callable(provider) else provider.embed(texts)
    return _normalize_vectors(np.asarray(vectors, dtype=np.float32))


def _candidate_pairs(
    left_indices: Sequence[int],
    right_indices: Sequence[int],
    embeddings: np.ndarray,
    top_n: int,
) -> Tuple[List[Tuple[float, int, int]], str]:
    """Retrieve relation-constrained Top-N candidates in descending order."""
    if not left_indices or not right_indices:
        return [], "none"
    index = SimilarityIndex(embeddings[list(right_indices)])
    scores, neighbours = index.search(embeddings[list(left_indices)], top_n)
    candidates = []
    for left_offset, left_index in enumerate(left_indices):
        for score, right_offset in zip(scores[left_offset], neighbours[left_offset]):
            candidates.append((float(score), left_index, right_indices[int(right_offset)]))
    candidates.sort(reverse=True)
    return candidates, index.backend


def merge_article_kgs(
    kg_paths: Sequence[str | Path],
    paper_relation_path: str | Path,
    *,
    inheritance_threshold: float = 0.72,
    parallel_threshold: float = 0.72,
    global_threshold: float = 0.78,
    top_n: int = 5,
    embedder: Optional[Any] = None,
    alias_validator: Optional[Callable[[Dict[str, Any], Dict[str, Any], float, float], bool]] = None,
) -> Dict[str, Any]:
    """Merge paper KGs in Inheritance, Parallel, then global-FAISS order.

    Args:
        kg_paths: Paths to per-paper ``03_final.json`` files.
        paper_relation_path: GEXF/JSON paper graph with typed relations.
        inheritance_threshold: Similarity required in the first pass.
        parallel_threshold: Similarity required in the second pass.
        global_threshold: Conservative threshold for global alias recovery.
        top_n: Number of nearest neighbours retrieved per entity.
        embedder: Optional callable/object for tests or custom embedding APIs.
        alias_validator: Optional validation callback for global candidates.

    Returns:
        A unified KG with DOI-level provenance and merge statistics.
    """
    articles = [load_article_kg(path) for path in kg_paths]
    if not articles:
        raise ValueError("At least one single-paper KG is required")

    paper_graph = load_paper_relations(paper_relation_path)
    relation_pairs = resolve_relation_pairs(articles, paper_graph)
    article_by_id = {article["metadata"]["article_id"]: article for article in articles}

    entities = []
    entity_indices_by_article = defaultdict(list)
    local_index = {}
    for article in articles:
        article_id = article["metadata"]["article_id"]
        for node in article["nodes"]:
            entity_index = len(entities)
            record = {**node, "article_id": article_id}
            entities.append(record)
            entity_indices_by_article[article_id].append(entity_index)
            local_index[(article_id, str(node["id"]))] = entity_index

    embeddings = _embed_entities(entities, embedder)
    union_find = UnionFind(len(entities))
    merge_events = []
    backends = set()
    validator = alias_validator or default_alias_validator

    def merge_relation_phase(relation_type: str, threshold: float) -> None:
        pairs = [pair for pair in relation_pairs if pair["type"] == relation_type]
        for pair in pairs:
            candidates, backend = _candidate_pairs(
                entity_indices_by_article[pair["left"]],
                entity_indices_by_article[pair["right"]],
                embeddings,
                top_n,
            )
            backends.add(backend)
            for similarity, left, right in candidates:
                if similarity < threshold:
                    continue
                if not validator(entities[left], entities[right], similarity, threshold):
                    continue
                if union_find.union(left, right):
                    merge_events.append({
                        "stage": relation_type,
                        "similarity": round(similarity, 6),
                        "left": entities[left]["name"],
                        "right": entities[right]["name"],
                        "left_article": pair["left"],
                        "right_article": pair["right"],
                    })

    # Strict priority: Inheritance must complete before Parallel starts.
    merge_relation_phase("Inheritance", inheritance_threshold)
    merge_relation_phase("Parallel", parallel_threshold)

    # Global FAISS supplement retrieves only Top-N neighbours. It considers
    # candidates missed by relation-constrained merging and applies a stricter
    # synonym validator before unioning them.
    global_index = SimilarityIndex(embeddings)
    backends.add(global_index.backend)
    scores, neighbours = global_index.search(embeddings, top_n + 1)
    global_candidates = []
    for left in range(len(entities)):
        for similarity, right in zip(scores[left], neighbours[left]):
            right = int(right)
            if left == right or left > right:
                continue
            # The global supplement exists to recover aliases missed across
            # papers. Within-paper aliases have already been handled in Step 3;
            # reconsidering them here creates topic-neighbour false positives.
            if entities[left]["article_id"] == entities[right]["article_id"]:
                continue
            global_candidates.append((float(similarity), left, right))
    global_candidates.sort(reverse=True)

    for similarity, left, right in global_candidates:
        if similarity < global_threshold:
            continue
        if union_find.find(left) == union_find.find(right):
            continue
        if validator(entities[left], entities[right], similarity, global_threshold):
            if union_find.union(left, right):
                merge_events.append({
                    "stage": "GlobalFAISS",
                    "similarity": round(similarity, 6),
                    "left": entities[left]["name"],
                    "right": entities[right]["name"],
                    "left_article": entities[left]["article_id"],
                    "right_article": entities[right]["article_id"],
                })

    groups = defaultdict(list)
    for entity_index in range(len(entities)):
        groups[union_find.find(entity_index)].append(entity_index)

    merged_nodes = []
    merged_id_by_entity_index = {}
    for member_indices in groups.values():
        members = [entities[index] for index in member_indices]
        canonical = _canonical_name(members)
        merged_id = _entity_id(canonical, members)
        aliases = sorted({
            alias
            for member in members
            for alias in [member["name"], *member.get("aliases", [])]
            if alias.casefold() != canonical.casefold()
        })
        paths = _unique(
            path for member in members for path in member.get("G_path", [])
        )
        descriptions = list(dict.fromkeys(
            description
            for member in members
            for description in member.get("descriptions", [])
            if description
        ))
        merged_nodes.append({
            "id": merged_id,
            "name": canonical,
            "aliases": aliases,
            "descriptions": descriptions,
            "G_path": paths,
            "source_dois": sorted({
                path.get("doi") for path in paths if path.get("doi")
            }),
        })
        for entity_index in member_indices:
            merged_id_by_entity_index[entity_index] = merged_id

    merged_edges: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    collapsed_self_edges = 0
    for article_id, article in article_by_id.items():
        for edge in article["edges"]:
            source_index = local_index.get((article_id, str(edge["source"])))
            target_index = local_index.get((article_id, str(edge["target"])))
            if source_index is None or target_index is None:
                continue
            source = merged_id_by_entity_index[source_index]
            target = merged_id_by_entity_index[target_index]
            if source == target:
                collapsed_self_edges += 1
                continue
            key = (source, target, edge["type"])
            if key not in merged_edges:
                merged_edges[key] = {
                    "source": source,
                    "target": target,
                    "type": edge["type"],
                    "descriptions": [],
                    "G_path": [],
                }
            if edge.get("description"):
                merged_edges[key]["descriptions"].append(edge["description"])
            merged_edges[key]["G_path"].extend(edge.get("G_path", []))

    final_edges = []
    for edge in merged_edges.values():
        edge["descriptions"] = list(dict.fromkeys(edge["descriptions"]))
        edge["description"] = " | ".join(edge["descriptions"])
        edge["G_path"] = _unique(edge["G_path"])
        edge["support_count"] = max(1, len(edge["G_path"]))
        edge["source_dois"] = sorted({
            path.get("doi") for path in edge["G_path"] if path.get("doi")
        })
        final_edges.append(edge)

    return {
        "metadata": {
            "schema_version": "2.0",
            "article_count": len(articles),
            "input_entity_count": len(entities),
            "merged_entity_count": len(merged_nodes),
            "merged_edge_count": len(final_edges),
            "collapsed_self_edges": collapsed_self_edges,
            "paper_relation_pairs": relation_pairs,
            "merge_priority": ["Inheritance", "Parallel", "GlobalFAISS"],
            "thresholds": {
                "Inheritance": inheritance_threshold,
                "Parallel": parallel_threshold,
                "GlobalFAISS": global_threshold,
            },
            "top_n": top_n,
            "similarity_backend": sorted(backends),
            "merge_events": merge_events,
        },
        "nodes": sorted(merged_nodes, key=lambda node: node["name"].casefold()),
        "edges": sorted(
            final_edges,
            key=lambda edge: (edge["source"], edge["target"], edge["type"]),
        ),
    }


def save_merged_kg(graph: Dict[str, Any], output_path: str | Path) -> Path:
    """Save a unified multi-paper KG as UTF-8 JSON."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        json.dump(graph, file, ensure_ascii=False, indent=2)
    return path


def run_multi_kg_merge(
    kg_paths: Sequence[str | Path],
    paper_relation_path: str | Path,
    output_path: str | Path,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Merge multiple article KGs and persist the unified result."""
    graph = merge_article_kgs(
        kg_paths,
        paper_relation_path,
        **kwargs,
    )
    save_merged_kg(graph, output_path)
    print(
        "[INFO] Multi-paper KG saved: "
        f"nodes={len(graph['nodes'])}, edges={len(graph['edges'])}, "
        f"path={output_path}"
    )
    return graph
