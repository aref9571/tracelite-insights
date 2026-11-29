from collections.abc import Sequence

import numpy as np

from insights.domain import Issue, RelatedGroup, RelatedSimilarity
from insights.related.normalise import issue_document
from insights.store import Store

SAMPLE_EVENTS = 10


class UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, item: int) -> int:
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, first: int, second: int) -> None:
        first_root = self.find(first)
        second_root = self.find(second)
        if first_root != second_root:
            self.parent[max(first_root, second_root)] = min(first_root, second_root)

    def components(self) -> list[list[int]]:
        members: dict[int, list[int]] = {}
        for item in range(len(self.parent)):
            members.setdefault(self.find(item), []).append(item)
        return list(members.values())


def connected_indices(
    similarity: np.ndarray, partitions: Sequence[tuple[str, ...]], threshold: float
) -> list[list[int]]:
    size = len(partitions)
    if similarity.shape != (size, size):
        raise ValueError("similarity must be a square matrix with one row per issue")
    union_find = UnionFind(size)
    for first in range(size):
        for second in range(first + 1, size):
            same_partition = partitions[first] == partitions[second]
            if same_partition and similarity[first, second] >= threshold:
                union_find.union(first, second)
    return [members for members in union_find.components() if len(members) > 1]


def related_groups(
    issues: Sequence[Issue], similarity: np.ndarray, threshold: float, method: str
) -> list[RelatedGroup]:
    partitions = [(issue.application, issue.environment) for issue in issues]
    components = connected_indices(similarity, partitions, threshold)
    return [
        RelatedGroup(
            group_id=group_id,
            method=method,
            threshold=threshold,
            issue_ids=tuple(issues[index].id for index in members),
        )
        for group_id, members in enumerate(components, start=1)
    ]


def group_similarities(
    issues: Sequence[Issue], similarity: np.ndarray, groups: Sequence[RelatedGroup]
) -> list[RelatedSimilarity]:
    index_of = {issue.id: index for index, issue in enumerate(issues)}
    return [
        RelatedSimilarity(
            method=group.method,
            issue_id=first,
            related_issue_id=second,
            similarity=float(similarity[index_of[first], index_of[second]]),
        )
        for group in groups
        for first in group.issue_ids
        for second in group.issue_ids
        if first != second
    ]


def issue_documents(
    store: Store, sample_size: int = SAMPLE_EVENTS
) -> tuple[list[Issue], list[str]]:
    issues = store.issues()
    samples = store.sample_events(sample_size)
    documents = [issue_document(issue, samples.get(issue.id, [])) for issue in issues]
    return issues, documents
