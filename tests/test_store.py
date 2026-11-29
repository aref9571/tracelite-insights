import json
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID, uuid4

import duckdb
import pytest

from insights import store as store_module
from insights.domain import Anomaly, Event, Issue, IssueStatus, RelatedGroup, RelatedSimilarity
from insights.store import ROWS_PER_INSERT, Store

FIRST_SEEN = datetime(2026, 10, 1, 8, 0, tzinfo=UTC)
SYNCED_AT = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


def make_issue(**changes):
    values = {
        "id": uuid4(),
        "application": "checkout-service",
        "environment": "production",
        "fingerprint": "f" * 64,
        "exception_type": "java.lang.IllegalStateException",
        "message": "Cart 42 is empty",
        "status": IssueStatus.UNRESOLVED,
        "occurrence_count": 1,
        "first_seen_at": FIRST_SEEN,
        "last_seen_at": FIRST_SEEN,
    }
    return Issue(**(values | changes))


def make_event(issue_id, **changes):
    values = {
        "id": uuid4(),
        "issue_id": issue_id,
        "exception_type": "java.lang.IllegalStateException",
        "message": "Cart 42 is empty",
        "stack_trace": "java.lang.IllegalStateException: Cart 42 is empty",
        "occurred_at": FIRST_SEEN,
        "received_at": FIRST_SEEN,
        "correlation_id": "req-1",
        "context": None,
    }
    return Event(**(values | changes))


def make_anomaly(**changes):
    values = {
        "detector": "zscore",
        "series_key": ("checkout-service", "production"),
        "hour": FIRST_SEEN,
        "count": 40,
        "expected": 5.5,
        "score": 12.25,
    }
    return Anomaly(**(values | changes))


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "insights.duckdb") as opened:
        opened.create_schema()
        yield opened


def fetch_all(store, sql, parameters=()):
    return store.connection.execute(sql, list(parameters)).fetchall()


def count_rows(store, table):
    return fetch_all(store, f"SELECT count(*) FROM {table}")[0][0]


def test_create_schema_creates_tables_and_indexes(store):
    tables = fetch_all(store, "SELECT table_name FROM duckdb_tables() ORDER BY table_name")
    indexes = fetch_all(store, "SELECT index_name FROM duckdb_indexes() ORDER BY index_name")

    assert tables == [
        ("anomalies",),
        ("events",),
        ("issues",),
        ("related_groups",),
        ("related_similarities",),
        ("sim_event_failures",),
    ]
    assert indexes == [("events_issue_id_idx",), ("events_occurred_at_idx",)]


def test_create_schema_twice_keeps_existing_rows(store):
    issue = make_issue()
    store.upsert_issues([issue], SYNCED_AT)

    store.create_schema()

    assert count_rows(store, "issues") == 1


def test_data_survives_reopening_the_database(tmp_path):
    path = tmp_path / "insights.duckdb"
    issue = make_issue()
    with Store(path) as first:
        first.create_schema()
        first.upsert_issues([issue], SYNCED_AT)
        first.insert_events([make_event(issue.id)])

    with Store(path) as second:
        assert count_rows(second, "issues") == 1
        assert count_rows(second, "events") == 1


def test_upsert_issues_inserts_all_columns(store):
    resolved_at = FIRST_SEEN + timedelta(days=1)
    issue = make_issue(status=IssueStatus.RESOLVED, occurrence_count=3, resolved_at=resolved_at)

    written = store.upsert_issues([issue], SYNCED_AT)

    assert written == 1
    assert fetch_all(store, "SELECT * FROM issues") == [
        (
            issue.id,
            "checkout-service",
            "production",
            "f" * 64,
            "java.lang.IllegalStateException",
            "Cart 42 is empty",
            "RESOLVED",
            3,
            FIRST_SEEN,
            FIRST_SEEN,
            resolved_at,
            SYNCED_AT,
        )
    ]


def test_upsert_issues_updates_an_existing_issue(store):
    issue = make_issue(occurrence_count=1)
    store.upsert_issues([issue], SYNCED_AT)
    newer = issue.model_copy(
        update={"occurrence_count": 5, "last_seen_at": FIRST_SEEN + timedelta(hours=3)}
    )
    later_sync = SYNCED_AT + timedelta(hours=1)

    store.upsert_issues([newer], later_sync)

    assert fetch_all(store, "SELECT occurrence_count, last_seen_at, synced_at FROM issues") == [
        (5, FIRST_SEEN + timedelta(hours=3), later_sync)
    ]


def test_upsert_issues_rejects_naive_synced_at(store):
    with pytest.raises(ValueError, match="synced_at must have a time zone"):
        store.upsert_issues([make_issue()], datetime(2026, 10, 20, 12, 0))


def test_upsert_issues_with_no_issues_writes_nothing(store):
    assert store.upsert_issues([], SYNCED_AT) == 0
    assert count_rows(store, "issues") == 0


def test_failed_upsert_rolls_back_every_row_of_the_call(store, monkeypatch):
    monkeypatch.setattr(store_module, "ROWS_PER_INSERT", 2)
    broken = make_issue().model_copy(update={"application": None})
    issues = [make_issue(), make_issue(), make_issue(), broken]

    with pytest.raises(duckdb.Error):
        store.upsert_issues(issues, SYNCED_AT)

    assert count_rows(store, "issues") == 0


def test_insert_events_returns_number_of_new_events(store):
    issue_id = uuid4()
    events = [make_event(issue_id), make_event(issue_id)]

    assert store.insert_events(events) == 2
    assert count_rows(store, "events") == 2


def test_insert_events_ignores_events_already_stored(store):
    issue_id = uuid4()
    stored = make_event(issue_id)
    store.insert_events([stored])

    written = store.insert_events([stored, make_event(issue_id)])

    assert written == 1
    assert count_rows(store, "events") == 2


def test_insert_events_ignores_duplicates_within_one_call(store):
    event = make_event(uuid4())

    assert store.insert_events([event, event]) == 1


def test_insert_events_keeps_the_first_stored_version(store):
    event = make_event(uuid4(), message="first")
    store.insert_events([event])

    store.insert_events([event.model_copy(update={"message": "second"})])

    assert fetch_all(store, "SELECT message FROM events") == [("first",)]


def test_insert_events_handles_more_rows_than_one_statement(store):
    issue_id = uuid4()
    events = [make_event(issue_id) for _ in range(2 * ROWS_PER_INSERT + 1)]

    assert store.insert_events(events) == len(events)


def test_insert_events_rejects_event_without_issue_id(store):
    event = make_event(None)

    with pytest.raises(ValueError, match="has no issue_id"):
        store.insert_events([event])
    assert count_rows(store, "events") == 0


def test_timestamps_round_trip_as_the_same_instant_in_utc(store):
    occurred_at = datetime(2026, 10, 1, 10, 0, tzinfo=timezone(timedelta(hours=2)))
    store.insert_events([make_event(uuid4(), occurred_at=occurred_at)])

    [(stored,)] = fetch_all(store, "SELECT occurred_at FROM events")

    assert stored == occurred_at
    assert stored.utcoffset() == timedelta(0)
    assert stored.hour == 8


def test_context_is_stored_as_json_and_missing_context_as_null(store):
    issue_id = uuid4()
    with_context = make_event(issue_id, context={"userId": "u-1", "attempt": 2})
    without_context = make_event(issue_id, context=None)
    store.insert_events([with_context, without_context])

    rows = dict(fetch_all(store, "SELECT id, context FROM events"))

    assert json.loads(rows[with_context.id]) == {"userId": "u-1", "attempt": 2}
    assert rows[without_context.id] is None


def test_newest_received_at_returns_latest_time_of_that_issue(store):
    issue_id = uuid4()
    newest = FIRST_SEEN + timedelta(hours=2)
    store.insert_events(
        [
            make_event(issue_id, received_at=FIRST_SEEN),
            make_event(issue_id, received_at=newest),
            make_event(uuid4(), received_at=newest + timedelta(hours=1)),
        ]
    )

    assert store.newest_received_at(issue_id) == newest


def test_newest_received_at_is_none_for_issue_without_events(store):
    assert store.newest_received_at(UUID(int=0)) is None


def test_insert_event_failures_stores_each_event_once(store):
    event_id = uuid4()

    assert store.insert_event_failures({event_id: "checkout-db-timeout"}) == 1
    assert store.insert_event_failures({event_id: "checkout-db-timeout"}) == 0
    assert fetch_all(store, "SELECT * FROM sim_event_failures") == [
        (event_id, "checkout-db-timeout")
    ]


def test_has_event_tells_stored_events_from_unknown_ones(store):
    event = make_event(uuid4())
    store.insert_events([event])

    assert store.has_event(event.id) is True
    assert store.has_event(uuid4()) is False


def test_last_seen_by_issue_maps_every_stored_issue_to_its_last_seen_time(store):
    later = FIRST_SEEN + timedelta(days=1)
    first = make_issue()
    second = make_issue(last_seen_at=later)
    store.upsert_issues([first, second], SYNCED_AT)

    assert store.last_seen_by_issue() == {first.id: FIRST_SEEN, second.id: later}


def test_last_seen_by_issue_is_empty_without_issues(store):
    assert store.last_seen_by_issue() == {}


def stored_anomalies(store):
    return fetch_all(
        store,
        "SELECT detector, series_key, hour, count, expected, score FROM anomalies "
        "ORDER BY detector, hour",
    )


def test_replace_anomalies_stores_every_column(store):
    written = store.replace_anomalies("zscore", [make_anomaly()])

    assert written == 1
    assert stored_anomalies(store) == [
        ("zscore", ["checkout-service", "production"], FIRST_SEEN, 40, 5.5, 12.25)
    ]


def test_replace_anomalies_removes_earlier_rows_of_the_same_detector(store):
    later = FIRST_SEEN + timedelta(hours=1)
    store.replace_anomalies("zscore", [make_anomaly(), make_anomaly(hour=later)])

    written = store.replace_anomalies("zscore", [make_anomaly(hour=later, count=41)])

    assert written == 1
    assert [(row[2], row[3]) for row in stored_anomalies(store)] == [(later, 41)]


def test_replace_anomalies_keeps_rows_of_other_detectors(store):
    store.replace_anomalies("seasonal", [make_anomaly(detector="seasonal")])

    store.replace_anomalies("zscore", [make_anomaly()])
    store.replace_anomalies("zscore", [])

    assert [row[0] for row in stored_anomalies(store)] == ["seasonal"]


def test_replace_anomalies_rejects_rows_of_another_detector(store):
    with pytest.raises(ValueError, match="seasonal"):
        store.replace_anomalies("zscore", [make_anomaly(detector="seasonal")])


def test_replace_anomalies_rejects_the_same_series_and_hour_twice(store):
    with pytest.raises(ValueError, match="twice"):
        store.replace_anomalies("zscore", [make_anomaly(), make_anomaly(score=9.0)])


def test_same_hour_in_different_series_is_allowed(store):
    other_series = make_anomaly(series_key=("checkout-service", "staging"))

    assert store.replace_anomalies("zscore", [make_anomaly(), other_series]) == 2


def test_failed_replace_keeps_the_earlier_anomalies(store, monkeypatch):
    monkeypatch.setattr(store_module, "ROWS_PER_INSERT", 1)
    store.replace_anomalies("zscore", [make_anomaly()])
    later = FIRST_SEEN + timedelta(hours=1)
    broken = make_anomaly(hour=later + timedelta(hours=1)).model_copy(update={"count": None})

    with pytest.raises(duckdb.Error):
        store.replace_anomalies("zscore", [make_anomaly(hour=later), broken])

    assert [row[2] for row in stored_anomalies(store)] == [FIRST_SEEN]


def test_replace_anomalies_handles_more_rows_than_one_statement(store):
    anomalies = [
        make_anomaly(hour=FIRST_SEEN + timedelta(hours=index))
        for index in range(ROWS_PER_INSERT + 1)
    ]

    assert store.replace_anomalies("zscore", anomalies) == ROWS_PER_INSERT + 1
    assert count_rows(store, "anomalies") == ROWS_PER_INSERT + 1


def make_group(issue_ids, **changes):
    values = {"group_id": 1, "method": "tfidf", "threshold": 0.5, "issue_ids": tuple(issue_ids)}
    return RelatedGroup(**(values | changes))


def test_issues_returns_every_stored_issue_ordered_by_application_and_environment(store):
    staging = make_issue(environment="staging")
    catalog = make_issue(application="catalog-service")
    checkout = make_issue()
    store.upsert_issues([staging, catalog, checkout], SYNCED_AT)

    assert store.issues() == [catalog, checkout, staging]


def test_issues_is_empty_without_issues(store):
    assert store.issues() == []


def test_sample_events_keeps_the_newest_events_of_each_issue(store):
    first, second = make_issue(), make_issue()
    times = [FIRST_SEEN + timedelta(hours=hours) for hours in range(3)]
    first_events = [make_event(first.id, occurred_at=moment) for moment in times]
    second_event = make_event(second.id, context={"region": "eu"})
    store.insert_events([*first_events, second_event])

    samples = store.sample_events(2)

    assert samples == {first.id: first_events[:0:-1], second.id: [second_event]}


def test_sample_events_rejects_a_limit_below_one(store):
    with pytest.raises(ValueError, match="at least 1"):
        store.sample_events(0)


def test_issue_failure_ids_maps_each_issue_to_the_failures_of_its_events(store):
    first, second = make_issue(), make_issue()
    events = [make_event(first.id), make_event(first.id), make_event(second.id)]
    store.insert_events(events)
    store.insert_event_failures(
        {events[0].id: "db-refused", events[1].id: "db-timeout", events[2].id: "db-refused"}
    )

    assert store.issue_failure_ids() == {
        first.id: {"db-refused", "db-timeout"},
        second.id: {"db-refused"},
    }


def test_issue_failure_ids_leaves_out_issues_without_simulated_failures(store):
    store.insert_events([make_event(uuid4())])

    assert store.issue_failure_ids() == {}


def test_replace_related_groups_stores_one_row_per_issue(store):
    first = make_group(sorted([uuid4(), uuid4()]))
    second = make_group(sorted([uuid4(), uuid4(), uuid4()]), group_id=2)

    written = store.replace_related_groups("tfidf", [first, second], [])

    assert written == 5
    assert count_rows(store, "related_groups") == 5
    assert store.related_groups("tfidf") == [first, second]


def test_related_groups_round_trip_every_field(store):
    group = make_group(sorted([uuid4(), uuid4()]), group_id=7, threshold=0.35)
    store.replace_related_groups("tfidf", [group], [])

    assert store.related_groups("tfidf") == [group]


def test_replace_related_groups_removes_earlier_groups_of_the_same_method(store):
    store.replace_related_groups("tfidf", [make_group([uuid4(), uuid4()])], [])
    newer = make_group(sorted([uuid4(), uuid4()]), threshold=0.6)

    store.replace_related_groups("tfidf", [newer], [])

    assert store.related_groups("tfidf") == [newer]


def test_replace_related_groups_keeps_groups_of_other_methods(store):
    other = make_group(sorted([uuid4(), uuid4()]), method="embeddings")
    store.replace_related_groups("embeddings", [other], [])

    store.replace_related_groups("tfidf", [], [])

    assert store.related_groups("embeddings") == [other]
    assert store.related_groups("tfidf") == []


def test_replace_related_groups_rejects_groups_of_another_method(store):
    with pytest.raises(ValueError, match="embeddings"):
        store.replace_related_groups("tfidf", [make_group([uuid4()], method="embeddings")], [])


def test_replace_related_groups_rejects_an_issue_in_two_groups(store):
    shared = uuid4()
    groups = [make_group([shared, uuid4()]), make_group([shared, uuid4()], group_id=2)]

    with pytest.raises(ValueError, match="more than one"):
        store.replace_related_groups("tfidf", groups, [])


def make_similarity(issue_id, related_issue_id, similarity=0.5, method="tfidf"):
    return RelatedSimilarity(
        method=method, issue_id=issue_id, related_issue_id=related_issue_id, similarity=similarity
    )


def store_group_with_similarities(store, issues, similarities):
    group = make_group([issue.id for issue in issues])
    store.upsert_issues(issues, SYNCED_AT)
    store.replace_related_groups("tfidf", [group], similarities)
    return group


def test_replace_related_groups_stores_the_similarities(store):
    first, second = uuid4(), uuid4()
    similarities = [make_similarity(first, second, 0.4), make_similarity(second, first, 0.4)]

    store.replace_related_groups("tfidf", [make_group([first, second])], similarities)

    assert sorted(fetch_all(store, "SELECT * FROM related_similarities")) == sorted(
        [("tfidf", first, second, 0.4), ("tfidf", second, first, 0.4)]
    )


def test_replace_related_groups_removes_earlier_similarities_of_the_same_method(store):
    first, second = uuid4(), uuid4()
    store.replace_related_groups(
        "tfidf", [make_group([first, second])], [make_similarity(first, second)]
    )

    store.replace_related_groups("tfidf", [], [])

    assert count_rows(store, "related_similarities") == 0


def test_replace_related_groups_rejects_similarities_of_another_method(store):
    first, second = uuid4(), uuid4()
    similarity = make_similarity(first, second, method="embeddings")

    with pytest.raises(ValueError, match="embeddings"):
        store.replace_related_groups("tfidf", [make_group([first, second])], [similarity])


def test_replace_related_groups_rejects_a_similarity_between_two_groups(store):
    first, second = make_group([uuid4(), uuid4()]), make_group([uuid4(), uuid4()], group_id=2)
    similarity = make_similarity(first.issue_ids[0], second.issue_ids[0])

    with pytest.raises(ValueError, match="outside one related group"):
        store.replace_related_groups("tfidf", [first, second], [similarity])


def test_replace_related_groups_rejects_a_similarity_of_an_ungrouped_issue(store):
    group = make_group([uuid4(), uuid4()])

    with pytest.raises(ValueError, match="outside one related group"):
        store.replace_related_groups("tfidf", [group], [make_similarity(uuid4(), uuid4())])


def test_failed_similarity_write_keeps_the_earlier_groups(store, monkeypatch):
    earlier = make_group(sorted([uuid4(), uuid4()]))
    store.replace_related_groups("tfidf", [earlier], [])
    first, second = uuid4(), uuid4()
    broken = make_similarity(first, second).model_copy(update={"similarity": None})

    with pytest.raises(duckdb.Error):
        store.replace_related_groups("tfidf", [make_group([first, second])], [broken])

    assert store.related_groups("tfidf") == [earlier]


def test_missing_tables_is_empty_after_create_schema(store):
    assert store.missing_tables() == []


def test_missing_tables_lists_every_table_of_an_empty_database(tmp_path):
    with Store(tmp_path / "empty.duckdb") as empty:
        assert empty.missing_tables() == list(store_module.TABLE_NAMES)


def test_read_only_store_reads_but_cannot_write(tmp_path):
    path = tmp_path / "insights.duckdb"
    issue = make_issue()
    with Store(path) as writable:
        writable.create_schema()
        writable.upsert_issues([issue], SYNCED_AT)

    with Store(path, read_only=True) as read_only:
        assert read_only.issues() == [issue]
        with pytest.raises(duckdb.Error):
            read_only.upsert_issues([make_issue()], SYNCED_AT)


def test_issue_returns_the_stored_issue_or_none(store):
    issue = make_issue()
    store.upsert_issues([issue], SYNCED_AT)

    assert store.issue(issue.id) == issue
    assert store.issue(uuid4()) is None


def test_series_keys_lists_each_application_and_environment_once(store):
    store.upsert_issues([make_issue(), make_issue(), make_issue(environment="staging")], SYNCED_AT)

    assert store.series_keys() == [
        ("checkout-service", "production"),
        ("checkout-service", "staging"),
    ]


def test_anomalies_returns_every_anomaly_newest_first(store):
    older = make_anomaly()
    newer = make_anomaly(hour=FIRST_SEEN + timedelta(hours=1))
    store.replace_anomalies("zscore", [older, newer])

    assert store.anomalies() == [newer, older]


def test_anomalies_of_the_same_hour_are_ordered_by_score(store):
    low = make_anomaly(score=5.0)
    high = make_anomaly(series_key=("catalog-service", "production"), score=9.0)
    store.replace_anomalies("zscore", [low, high])

    assert store.anomalies() == [high, low]


def test_anomalies_filters_by_detector_series_and_period(store):
    hours = [FIRST_SEEN + timedelta(hours=offset) for offset in range(4)]
    zscore = [make_anomaly(hour=hour) for hour in hours]
    other_series = make_anomaly(series_key=("catalog-service", "production"), hour=hours[1])
    seasonal = make_anomaly(detector="seasonal", hour=hours[1])
    store.replace_anomalies("zscore", [*zscore, other_series])
    store.replace_anomalies("seasonal", [seasonal])

    found = store.anomalies(
        detector="zscore",
        series_key=("checkout-service", "production"),
        start=hours[1],
        end=hours[3],
    )

    assert found == [zscore[2], zscore[1]]


def test_anomalies_returns_at_most_limit_rows(store):
    anomalies = [make_anomaly(hour=FIRST_SEEN + timedelta(hours=offset)) for offset in range(5)]
    store.replace_anomalies("zscore", anomalies)

    assert store.anomalies(limit=2) == [anomalies[4], anomalies[3]]


def test_anomalies_rejects_a_limit_below_one(store):
    with pytest.raises(ValueError, match="at least 1"):
        store.anomalies(limit=0)


def test_related_group_returns_the_group_of_the_issue(store):
    group = make_group(sorted([uuid4(), uuid4()]), group_id=3, threshold=0.25)
    store.replace_related_groups("tfidf", [make_group([uuid4(), uuid4()]), group], [])

    assert store.related_group("tfidf", group.issue_ids[1]) == group


def test_related_group_is_none_for_an_ungrouped_issue_or_another_method(store):
    group = make_group([uuid4(), uuid4()])
    store.replace_related_groups("tfidf", [group], [])

    assert store.related_group("tfidf", uuid4()) is None
    assert store.related_group("embeddings", group.issue_ids[0]) is None


def test_related_issues_returns_the_other_members_most_similar_first(store):
    first, second, third = make_issue(), make_issue(), make_issue()
    similarities = [
        make_similarity(first.id, second.id, 0.3),
        make_similarity(first.id, third.id, 0.7),
        make_similarity(second.id, first.id, 0.3),
    ]
    store_group_with_similarities(store, [first, second, third], similarities)

    assert store.related_issues("tfidf", first.id) == [(third, 0.7), (second, 0.3)]
    assert store.related_issues("tfidf", third.id) == []
    assert store.related_issues("embeddings", first.id) == []
