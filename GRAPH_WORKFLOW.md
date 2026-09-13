# Citation-aware multi-paper knowledge graph workflow

This repository combines the original SCI4RAG project, the downloaded
DedsecJohn citation-relation fork, and the completed entity-graph workflow in
one self-contained project.

## What is included

1. `binet/`: bidirectional DOI citation-network crawler. It creates the raw
   directed paper graph used for co-citation, bibliographic coupling, and
   PageRank features.
2. `src/service/extractor/citation.py`: in-text citation extraction and
   DOI-level citation-context grouping.
3. `src/service/gragh/citation/`: citation candidate generation and feature
   engineering from paper metadata, network structure, and semantic content.
4. `src/service/gragh/evaluate/`: Stage-1 inheritance classification and
   Stage-2 relation adjudication.
5. `users/administrator/test/graph/`: the completed standalone workflow for
   typed single-paper KGs, Peripheral convolution pruning, relation-constrained
   multi-paper entity merging, global FAISS alias recovery, and potential-path
   mining.

## Relation semantics

- `Inheritance`: adoption, extension, taxonomy, composition, implementation,
  or direct knowledge continuation.
- `Parallel`: peer-level comparison, coordination, correlation, interaction,
  or alternative approaches.
- `Peripheral`: attributes, values, experimental settings, background facts,
  examples, and other weak contextual relations.

Every entity edge retains a natural-language `description`. Nodes and edges
carry DOI-level `G_path` records containing their source paper and local
document path.

## Installation and configuration

```bash
python -m pip install -r requirements.txt
cp config.example.json config.json
```

Fill the DeepSeek and Aliyun keys in the local `config.json`. That file is
ignored by Git. Paper text is sent to those APIs during extraction and
embedding, so run the workflow only for documents whose disclosure is
permitted.

## Build or refresh the citation network

The combined repository contains the citation network used for the included
five-paper experiment. A new network can be generated with:

```bash
python -m binet.main --seed-file binet/seeds.txt --output-dir binet/output
```

See `binet/README.md` for depth, direction, source, rate-limit, and resume
options.

## Run the complete workflow

Place cleaned paper directories below
`users/<username>/<dataset>/data_clean/<file_id>/` and parsed Markdown below
`users/<username>/<dataset>/parse/<file_id>/full.md`, then run:

```bash
python run_graph_workflow.py --username administrator --dataset test
```

Execution order:

1. Resolve in-text citation contexts and classify paper edges.
2. Extract three typed entity-edge classes for each paper.
3. Prune weak single-paper `Peripheral` edges with weighted graph convolution.
4. Merge entities along `Inheritance` paper pairs, then `Parallel` pairs.
5. Use a global FAISS Top-N pass and union-find to recover remaining aliases.
6. Rebuild all edges and provenance against canonical entity IDs.
7. Classify directed two-hop paths `A -> B -> C` from DOI support sets.

For the final step, an observed path has at least one DOI jointly supporting
both segments. A potential path has evidence for each segment, but the two DOI
support sets are disjoint.

## Main generated outputs

Generated data remains below `users/<username>/<dataset>/graph/` and is ignored
by Git:

- `paper_relations_final.json`, `.gexf`, `.csv`: typed paper relation graph.
- `single_papers/<file_id>/03_final.json`: pruned, traceable single-paper KG.
- `single_papers/<file_id>/final_graph.html`: interactive paper visualization.
- `unified_kg.json`, `.gexf`: canonical multi-paper KG.
- `potential_paths.json`: observed and potential two-hop paths.
- `workflow_report.json`: counts and output paths for the complete run.

The reusable Python source and graph-specific requirements are explicitly
included by `.gitignore`; raw papers, local keys, caches, and generated
artifacts are excluded from GitHub uploads.
