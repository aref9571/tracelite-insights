from datetime import UTC, datetime
from uuid import uuid4

import numpy as np
import pytest

from insights.domain import Event, Issue, IssueStatus, RelatedGroup
from insights.related.groups import (
    UnionFind,
    connected_indices,
    group_similarities,
    issue_documents,
    related_groups,
)
from insights.store import Store

MOMENT = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
CHECKOUT = ("checkout-service", "production")
STAGING = ("checkout-service", "staging")


def make_issue(partition=CHECKOUT, exception_type="java.lang.IllegalStateException"):
    application, environment = partition
    return Issue(
        id=uuid4(),
        application=application,
        environment=environment,
        fingerprint="f" * 64,
        exception_type=exception_type,
        message="Cart 42 is empty",
        status=IssueStatus.UNRESOLVED,
        occurrence_count=1,
        first_seen_at=MOMENT,
        last_seen_at=MOMENT,
    )


def chain_similarity():
    return np.array(
        [
            [1.0, 0.5, 0.1, 0.0],
            [0.5, 1.0, 0.5, 0.0],
            [0.1, 0.5, 1.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ]
    )


def test_union_find_starts_with_every_item_alone():
    union_find = UnionFind(3)

    assert union_find.components() == [[0], [1], [2]]


def test_union_find_merges_transitively():
    union_find = UnionFind(4)

    union_find.union(0, 1)
    union_find.union(1, 2)

    assert union_find.find(0) == union_find.find(2)
    assert union_find.components() == [[0, 1, 2], [3]]


def test_union_find_merging_twice_changes_nothing():
    union_find = UnionFind(2)

    union_find.union(1, 0)
    union_find.union(0, 1)

    assert union_find.components() == [[0, 1]]


def test_union_find_joins_two_groups_through_any_members():
    union_find = UnionFind(5)
    union_find.union(0, 1)
    union_find.union(3, 4)

    union_find.union(1, 4)

    assert union_find.components() == [[0, 1, 3, 4], [2]]


def test_connected_indices_chain_issues_that_are_not_directly_similar():
    components = connected_indices(chain_similarity(), [CHECKOUT] * 4, 0.4)

    assert components == [[0, 1, 2]]


def test_connected_indices_include_a_similarity_equal_to_the_threshold():
    assert connected_indices(chain_similarity(), [CHECKOUT] * 4, 0.5) == [[0, 1, 2]]


def test_a_higher_threshold_breaks_the_chain():
    assert connected_indices(chain_similarity(), [CHECKOUT] * 4, 0.6) == []


def test_connected_indices_never_join_different_partitions():
    partitions = [CHECKOUT, STAGING, CHECKOUT, CHECKOUT]

    components = connected_indices(chain_similarity(), partitions, 0.05)

    assert components == [[0, 2]]


def test_connected_indices_leave_out_issues_without_a_partner():
    assert connected_indices(np.eye(3), [CHECKOUT] * 3, 0.5) == []


def test_connected_indices_reject_a_matrix_of_the_wrong_size():
    with pytest.raises(ValueError, match="square matrix"):
        connected_indices(np.eye(3), [CHECKOUT] * 2, 0.5)


def test_related_groups_number_the_groups_and_name_their_issues():
    issues = [make_issue() for _ in range(4)]
    similarity = np.eye(4)
    similarity[0, 3] = similarity[3, 0] = 0.9
    similarity[1, 2] = similarity[2, 1] = 0.7

    groups = related_groups(issues, similarity, 0.6, "tfidf")

    assert [group.group_id for group in groups] == [1, 2]
    assert [group.issue_ids for group in groups] == [
        (issues[0].id, issues[3].id),
        (issues[1].id, issues[2].id),
    ]
    assert all(group.method == "tfidf" and group.threshold == 0.6 for group in groups)


def test_related_groups_use_application_and_environment_as_partition():
    issues = [make_issue(CHECKOUT), make_issue(STAGING)]
    similarity = np.ones((2, 2))

    assert related_groups(issues, similarity, 0.5, "tfidf") == []


def test_issue_documents_build_one_document_per_stored_issue(tmp_path):
    issue = make_issue(exception_type="org.postgresql.util.PSQLException")
    event = Event(
        id=uuid4(),
        issue_id=issue.id,
        exception_type=issue.exception_type,
        message="Connection to db-3.internal:5432 refused",
        stack_trace="\tat com.example.checkout.order.OrderRepository.save(OrderRepository.java:64)",
        occurred_at=MOMENT,
        received_at=MOMENT,
    )
    lonely = make_issue()
    with Store(tmp_path / "insights.duckdb") as store:
        store.create_schema()
        store.upsert_issues([issue, lonely], MOMENT)
        store.insert_events([event])

        issues, documents = issue_documents(store)

    by_id = dict(zip([found.id for found in issues], documents, strict=True))
    assert by_id[issue.id] == (
        "org postgresql util psql exception cart <num> is empty "
        "connection to <host> refused order repository save"
    )
    assert by_id[lonely.id] == "java lang illegal state exception cart <num> is empty"


def test_group_similarities_gives_both_directions_of_every_pair_in_a_group():
    issues = [make_issue() for _ in range(4)]
    similarity = chain_similarity()
    group = RelatedGroup(
        group_id=1, method="tfidf", threshold=0.4, issue_ids=(issues[0].id, issues[1].id)
    )

    similarities = group_similarities(issues, similarity, [group])

    assert [
        (item.issue_id, item.related_issue_id, item.similarity, item.method)
        for item in similarities
    ] == [
        (issues[0].id, issues[1].id, 0.5, "tfidf"),
        (issues[1].id, issues[0].id, 0.5, "tfidf"),
    ]


def test_group_similarities_covers_members_that_are_linked_only_through_others():
    issues = [make_issue() for _ in range(4)]
    group = RelatedGroup(
        group_id=1, method="tfidf", threshold=0.4, issue_ids=tuple(issue.id for issue in issues[:3])
    )

    similarities = group_similarities(issues, chain_similarity(), [group])

    pairs = {(item.issue_id, item.related_issue_id): item.similarity for item in similarities}
    assert len(pairs) == 6
    assert pairs[(issues[0].id, issues[2].id)] == pytest.approx(0.1)


def test_group_similarities_is_empty_without_groups():
    assert group_similarities([make_issue()], np.ones((1, 1)), []) == []
