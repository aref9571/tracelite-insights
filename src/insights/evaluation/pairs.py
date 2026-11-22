import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from uuid import UUID

import numpy as np

from insights.domain import Issue, RelatedGroup
from insights.evaluation.incidents import safe_ratio
from insights.evaluation.report import Summary, format_summary, summarise
from insights.related.groups import related_groups

IssuePair = frozenset[UUID]

RELATED_SWEEP = tuple(round(0.1 + 0.05 * step, 2) for step in range(17))
RELATED_COLUMNS = ("Precision", "Recall", "F1", "Groups", "Predicted pairs")
RELATED_F1_COLUMN = RELATED_COLUMNS.index("F1")


@dataclass(frozen=True)
class PairMetrics:
    true_positives: int
    false_positives: int
    false_negatives: int

    @property
    def precision(self) -> float:
        return safe_ratio(self.true_positives, self.true_positives + self.false_positives)

    @property
    def recall(self) -> float:
        return safe_ratio(self.true_positives, self.true_positives + self.false_negatives)

    @property
    def f1(self) -> float:
        return safe_ratio(2 * self.precision * self.recall, self.precision + self.recall)


@dataclass(frozen=True)
class RelatedEvaluation:
    threshold: float
    groups: int
    pairs: PairMetrics


@dataclass(frozen=True)
class RelatedRow:
    threshold: float
    summaries: tuple[Summary, ...]


def read_failure_families(path: Path) -> dict[str, str]:
    document = json.loads(path.read_text(encoding="utf-8"))
    return {
        failure["id"]: failure["family_id"]
        for failure in document["failure_types"]
        if failure["family_id"] is not None
    }


def issue_families(
    issue_failures: Mapping[UUID, set[str]], failure_families: Mapping[str, str]
) -> dict[UUID, set[str]]:
    return {
        issue_id: {failure_families[failure] for failure in failures if failure in failure_families}
        for issue_id, failures in issue_failures.items()
    }


def true_pairs(families: Mapping[UUID, set[str]]) -> set[IssuePair]:
    return {
        frozenset((first, second))
        for first, second in combinations(sorted(families), 2)
        if families[first] & families[second]
    }


def predicted_pairs(groups: Sequence[RelatedGroup]) -> set[IssuePair]:
    return {frozenset(pair) for group in groups for pair in combinations(group.issue_ids, 2)}


def pair_metrics(predicted: set[IssuePair], truth: set[IssuePair]) -> PairMetrics:
    return PairMetrics(
        true_positives=len(predicted & truth),
        false_positives=len(predicted - truth),
        false_negatives=len(truth - predicted),
    )


def related_sweep(
    issues: Sequence[Issue],
    similarity: np.ndarray,
    families: Mapping[UUID, set[str]],
    thresholds: Sequence[float],
    method: str,
) -> list[RelatedEvaluation]:
    truth = true_pairs(families)
    evaluations = []
    for threshold in thresholds:
        groups = related_groups(issues, similarity, threshold, method)
        metrics = pair_metrics(predicted_pairs(groups), truth)
        evaluations.append(RelatedEvaluation(threshold, len(groups), metrics))
    return evaluations


def related_rows(sweeps: Sequence[Sequence[RelatedEvaluation]]) -> list[RelatedRow]:
    if not sweeps:
        raise ValueError("related rows need at least one sweep")
    rows = []
    for points in zip(*sweeps, strict=True):
        thresholds = {point.threshold for point in points}
        if len(thresholds) != 1:
            raise ValueError("every sweep must use the same thresholds in the same order")
        columns = zip(*(related_values(point) for point in points), strict=True)
        summaries = tuple(summarise(values) for values in columns)
        rows.append(RelatedRow(points[0].threshold, summaries))
    return rows


def related_values(evaluation: RelatedEvaluation) -> tuple[float, ...]:
    pairs = evaluation.pairs
    return (
        pairs.precision,
        pairs.recall,
        pairs.f1,
        float(evaluation.groups),
        float(pairs.true_positives + pairs.false_positives),
    )


def best_related_row(rows: Sequence[RelatedRow]) -> RelatedRow:
    if not rows:
        raise ValueError("choosing the best row needs at least one row")
    best = rows[0]
    for row in rows[1:]:
        if row.summaries[RELATED_F1_COLUMN].mean > best.summaries[RELATED_F1_COLUMN].mean:
            best = row
    return best


def related_table(rows: Sequence[RelatedRow]) -> str:
    header = ["Threshold", *RELATED_COLUMNS]
    lines = [
        "| " + " | ".join(header) + " |",
        "|--:|" + "--:|" * len(RELATED_COLUMNS),
    ]
    for row in rows:
        cells = [f"{row.threshold:g}", *map(format_summary, row.summaries)]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
