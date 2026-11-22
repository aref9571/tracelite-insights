import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import numpy as np
import pytest

from insights.domain import Issue, IssueStatus, RelatedGroup
from insights.evaluation.pairs import (
    RELATED_SWEEP,
    PairMetrics,
    RelatedEvaluation,
    best_related_row,
    issue_families,
    pair_metrics,
    predicted_pairs,
    read_failure_families,
    related_rows,
    related_sweep,
    related_table,
    true_pairs,
)

A, B, C, D = (UUID(int=number) for number in range(1, 5))
MOMENT = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)


def make_issue():
    return Issue(
        id=uuid4(),
        application="checkout-service",
        environment="production",
        fingerprint="f" * 64,
        exception_type="java.lang.IllegalStateException",
        status=IssueStatus.UNRESOLVED,
        occurrence_count=1,
        first_seen_at=MOMENT,
        last_seen_at=MOMENT,
    )


def pair(first, second):
    return frozenset((first, second))


def group(*issue_ids, group_id=1):
    return RelatedGroup(group_id=group_id, method="tfidf", threshold=0.5, issue_ids=issue_ids)


def test_pair_metrics_on_a_four_issue_example_computed_by_hand():
    families = {A: {"db-outage"}, B: {"db-outage"}, C: {"db-outage"}, D: set()}
    groups = [group(A, B), group(C, D, group_id=2)]

    metrics = pair_metrics(predicted_pairs(groups), true_pairs(families))

    assert metrics == PairMetrics(true_positives=1, false_positives=1, false_negatives=2)
    assert metrics.precision == pytest.approx(1 / 2)
    assert metrics.recall == pytest.approx(1 / 3)
    assert metrics.f1 == pytest.approx(2 * (1 / 2) * (1 / 3) / (1 / 2 + 1 / 3))


def test_true_pairs_are_issues_sharing_a_family():
    families = {A: {"db-outage"}, B: {"db-outage", "payment"}, C: {"payment"}, D: set()}

    assert true_pairs(families) == {pair(A, B), pair(B, C)}


def test_issues_without_a_family_are_never_a_true_pair():
    assert true_pairs({A: set(), B: set()}) == set()


def test_predicted_pairs_hold_every_pair_inside_a_group():
    pairs = predicted_pairs([group(A, B, C)])

    assert pairs == {pair(A, B), pair(A, C), pair(B, C)}


def test_pair_metrics_without_predictions_have_zero_precision():
    metrics = pair_metrics(set(), {pair(A, B)})

    assert (metrics.precision, metrics.recall, metrics.f1) == (0.0, 0.0, 0.0)


def test_read_failure_families_keeps_failures_with_a_family(tmp_path):
    path = tmp_path / "truth.json"
    path.write_text(
        json.dumps(
            {
                "failure_types": [
                    {"id": "db-refused", "family_id": "db-outage"},
                    {"id": "empty-cart", "family_id": None},
                ]
            }
        ),
        encoding="utf-8",
    )

    assert read_failure_families(path) == {"db-refused": "db-outage"}


def test_issue_families_translate_failures_into_families():
    issue_failures = {A: {"db-refused", "db-timeout"}, B: {"empty-cart"}}
    failure_families = {"db-refused": "db-outage", "db-timeout": "db-outage"}

    assert issue_families(issue_failures, failure_families) == {A: {"db-outage"}, B: set()}


def test_related_sweep_scores_each_threshold():
    issues = [make_issue() for _ in range(3)]
    similarity = np.array([[1.0, 0.8, 0.3], [0.8, 1.0, 0.3], [0.3, 0.3, 1.0]])
    families = {issues[0].id: {"db-outage"}, issues[1].id: {"db-outage"}, issues[2].id: set()}

    sweep = related_sweep(issues, similarity, families, [0.2, 0.5, 0.9], "tfidf")

    assert [point.threshold for point in sweep] == [0.2, 0.5, 0.9]
    assert [point.groups for point in sweep] == [1, 1, 0]
    assert sweep[0].pairs == PairMetrics(1, 2, 0)
    assert sweep[1].pairs == PairMetrics(1, 0, 0)
    assert sweep[2].pairs == PairMetrics(0, 0, 1)


def evaluation(threshold, true_positives, false_positives, false_negatives, groups=1):
    metrics = PairMetrics(true_positives, false_positives, false_negatives)
    return RelatedEvaluation(threshold=threshold, groups=groups, pairs=metrics)


def test_related_rows_average_each_threshold_over_the_seeds():
    first_seed = [evaluation(0.2, 2, 2, 0), evaluation(0.5, 1, 0, 1)]
    second_seed = [evaluation(0.2, 2, 0, 0, groups=3), evaluation(0.5, 1, 0, 1)]

    rows = related_rows([first_seed, second_seed])

    assert [row.threshold for row in rows] == [0.2, 0.5]
    precision, recall, f1, groups, predicted = rows[0].summaries
    assert precision.mean == pytest.approx(0.75)
    assert recall.mean == pytest.approx(1.0)
    assert groups.mean == pytest.approx(2.0)
    assert predicted.mean == pytest.approx(3.0)
    assert rows[1].summaries[1].std == pytest.approx(0.0)


def test_related_rows_need_a_sweep():
    with pytest.raises(ValueError, match="at least one sweep"):
        related_rows([])


def test_related_rows_refuse_sweeps_with_different_thresholds():
    with pytest.raises(ValueError, match="same thresholds"):
        related_rows([[evaluation(0.2, 1, 0, 0)], [evaluation(0.3, 1, 0, 0)]])


def test_best_related_row_has_the_highest_mean_f1_and_the_lowest_threshold_on_ties():
    sweep = [evaluation(0.2, 1, 1, 1), evaluation(0.3, 2, 0, 0), evaluation(0.4, 2, 0, 0)]

    assert best_related_row(related_rows([sweep])).threshold == 0.3


def test_best_related_row_needs_a_row():
    with pytest.raises(ValueError, match="at least one row"):
        best_related_row([])


def test_related_table_has_one_line_per_threshold():
    rows = related_rows([[evaluation(0.2, 1, 1, 0, groups=1), evaluation(0.25, 0, 0, 1)]])

    lines = related_table(rows).splitlines()

    assert lines[0] == "| Threshold | Precision | Recall | F1 | Groups | Predicted pairs |"
    assert lines[1] == "|--:|--:|--:|--:|--:|--:|"
    assert (
        lines[2] == "| 0.2 | 0.50 ± 0.00 | 1.00 ± 0.00 | 0.67 ± 0.00 | 1.00 ± 0.00 | 2.00 ± 0.00 |"
    )
    assert lines[3].startswith("| 0.25 | 0.00 ± 0.00 |")


def test_related_sweep_runs_from_a_tenth_to_nine_tenths():
    assert RELATED_SWEEP[0] == 0.1
    assert RELATED_SWEEP[-1] == 0.9
    assert len(RELATED_SWEEP) == 17
