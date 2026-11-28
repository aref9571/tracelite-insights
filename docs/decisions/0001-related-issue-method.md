# 0001. Method for finding related issues

Status: accepted

## Context

TraceLite groups events by exception type and normalised stack frames. One root cause can therefore appear as several issues. TraceLite Insights should suggest which issues belong together, without changing TraceLite and without a service that needs a GPU, a model server or a large download. The suggestions are measured on the simulator, where the failure families are known: pairwise precision, recall and F1 on seeds 2 to 5, with the threshold tuned on other seeds.

## Options

1. **TF-IDF with cosine similarity** over the normalised text of each issue (exception type words, templated messages, application stack frames). Light, deterministic, explainable: the shared words show why two issues look related.
2. **Sentence embeddings** (`all-MiniLM-L6-v2`) with cosine similarity over the same text. It can relate words with similar meaning, but it needs `sentence-transformers` with PyTorch and a model download.
3. **A fine-tuned or hosted language model.** Not considered further: there is no labelled real data to tune it on, it would add a network dependency, and results would be harder to reproduce.

## Evidence

From [the evaluation](../evaluation.md), seeds 2 to 5, each method at its own tuned threshold:

| Method | Precision | Recall | F1 | Evaluate time (4 seeds) | Peak memory |
|:--|--:|--:|--:|--:|--:|
| TF-IDF, threshold 0.2 | 0.62 | 0.40 | 0.48 | 19.5 s | about 317 MB |
| Embeddings, threshold 0.6 | 0.58 ± 0.03 | 0.43 ± 0.05 | 0.49 ± 0.05 | 52.0 s | about 753 MB |

The scores are equal within the spread over the seeds. Embeddings are less stable (F1 0.42 on seed 5) and have a best F1 only in a narrow threshold band (0.55 to 0.65). Both were measured on one fixed catalogue of 43 failure types, so the comparison says little about other data.

## Decision

TF-IDF is the default method. The embedding method is kept as an optional extra, `pip install -e ".[embeddings]"`, selected with `--method embeddings`. It is never installed or run in CI. The default install has no model download and works offline.

## Consequences

- The default install stays small and fast, and every result is reproducible without network access.
- A user can see which words made two issues similar.
- TF-IDF cannot relate issues whose wording differs; about 60% of the truly related pairs are missed on the simulator. That limit is accepted for now and reported in the README and the evaluation.
- Both methods share the same documents, grouping and metric, so a better method only has to provide a similarity matrix.
- The comparison should be repeated if real TraceLite data with more varied wording becomes available, or if the simulator gets failure families that the thresholds were not tuned on.
- The optional path has tests only for the import check and the CLI wiring; the model itself is covered by one test that is skipped when the extra is missing.
