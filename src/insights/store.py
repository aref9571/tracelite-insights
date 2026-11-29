import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Self
from uuid import UUID

import duckdb

from insights.domain import Anomaly, Event, Issue, RelatedGroup, RelatedSimilarity

ROWS_PER_INSERT = 500

CREATE_ISSUES_TABLE = (
    "CREATE TABLE IF NOT EXISTS issues ("
    "id UUID PRIMARY KEY, "
    "application VARCHAR NOT NULL, "
    "environment VARCHAR NOT NULL, "
    "fingerprint VARCHAR NOT NULL, "
    "exception_type VARCHAR NOT NULL, "
    "message VARCHAR, "
    "status VARCHAR NOT NULL, "
    "occurrence_count BIGINT NOT NULL, "
    "first_seen_at TIMESTAMPTZ NOT NULL, "
    "last_seen_at TIMESTAMPTZ NOT NULL, "
    "resolved_at TIMESTAMPTZ, "
    "synced_at TIMESTAMPTZ NOT NULL)"
)

CREATE_EVENTS_TABLE = (
    "CREATE TABLE IF NOT EXISTS events ("
    "id UUID PRIMARY KEY, "
    "issue_id UUID NOT NULL, "
    "exception_type VARCHAR NOT NULL, "
    "message VARCHAR, "
    "stack_trace VARCHAR, "
    "occurred_at TIMESTAMPTZ NOT NULL, "
    "received_at TIMESTAMPTZ NOT NULL, "
    "correlation_id VARCHAR, "
    "context JSON)"
)

CREATE_SIM_EVENT_FAILURES_TABLE = (
    "CREATE TABLE IF NOT EXISTS sim_event_failures ("
    "event_id UUID PRIMARY KEY, "
    "failure_id VARCHAR NOT NULL)"
)

CREATE_ANOMALIES_TABLE = (
    "CREATE TABLE IF NOT EXISTS anomalies ("
    "detector VARCHAR NOT NULL, "
    "series_key VARCHAR[] NOT NULL, "
    "hour TIMESTAMPTZ NOT NULL, "
    "count BIGINT NOT NULL, "
    "expected DOUBLE NOT NULL, "
    "score DOUBLE NOT NULL)"
)

CREATE_RELATED_GROUPS_TABLE = (
    "CREATE TABLE IF NOT EXISTS related_groups ("
    "group_id INTEGER NOT NULL, "
    "issue_id UUID NOT NULL, "
    "threshold DOUBLE NOT NULL, "
    "method VARCHAR NOT NULL, "
    "PRIMARY KEY (method, issue_id))"
)

CREATE_RELATED_SIMILARITIES_TABLE = (
    "CREATE TABLE IF NOT EXISTS related_similarities ("
    "method VARCHAR NOT NULL, "
    "issue_id UUID NOT NULL, "
    "related_issue_id UUID NOT NULL, "
    "similarity DOUBLE NOT NULL, "
    "PRIMARY KEY (method, issue_id, related_issue_id))"
)

TABLE_NAMES = (
    "issues",
    "events",
    "sim_event_failures",
    "anomalies",
    "related_groups",
    "related_similarities",
)

SCHEMA_STATEMENTS = (
    CREATE_ISSUES_TABLE,
    CREATE_EVENTS_TABLE,
    CREATE_SIM_EVENT_FAILURES_TABLE,
    CREATE_ANOMALIES_TABLE,
    CREATE_RELATED_GROUPS_TABLE,
    CREATE_RELATED_SIMILARITIES_TABLE,
    "CREATE INDEX IF NOT EXISTS events_issue_id_idx ON events (issue_id)",
    "CREATE INDEX IF NOT EXISTS events_occurred_at_idx ON events (occurred_at)",
)

ISSUE_COLUMNS = (
    "id",
    "application",
    "environment",
    "fingerprint",
    "exception_type",
    "message",
    "status",
    "occurrence_count",
    "first_seen_at",
    "last_seen_at",
    "resolved_at",
    "synced_at",
)

ISSUE_READ_COLUMNS = ISSUE_COLUMNS[:-1]

EVENT_COLUMNS = (
    "id",
    "issue_id",
    "exception_type",
    "message",
    "stack_trace",
    "occurred_at",
    "received_at",
    "correlation_id",
    "context",
)

SIM_EVENT_FAILURE_COLUMNS = ("event_id", "failure_id")

ANOMALY_COLUMNS = ("detector", "series_key", "hour", "count", "expected", "score")

RELATED_GROUP_COLUMNS = ("group_id", "issue_id", "threshold", "method")

RELATED_SIMILARITY_COLUMNS = ("method", "issue_id", "related_issue_id", "similarity")

SAMPLE_EVENTS_QUERY = (
    f"SELECT {', '.join(EVENT_COLUMNS)} FROM ("
    "SELECT *, row_number() OVER (PARTITION BY issue_id ORDER BY occurred_at DESC, id) AS rank "
    "FROM events) WHERE rank <= ? ORDER BY issue_id, rank"
)

ISSUE_UPSERT_ACTION = "ON CONFLICT (id) DO UPDATE SET " + ", ".join(
    f"{column} = excluded.{column}" for column in ISSUE_COLUMNS if column != "id"
)


class Store:
    def __init__(self, path: Path | str, read_only: bool = False) -> None:
        self.connection = duckdb.connect(str(path), read_only=read_only)
        self.connection.execute("SET TimeZone = 'UTC'")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def create_schema(self) -> None:
        for statement in SCHEMA_STATEMENTS:
            self.connection.execute(statement)

    def missing_tables(self) -> list[str]:
        rows = self.connection.execute("SELECT table_name FROM duckdb_tables()").fetchall()
        existing = {name for (name,) in rows}
        return [name for name in TABLE_NAMES if name not in existing]

    def upsert_issues(self, issues: Sequence[Issue], synced_at: datetime) -> int:
        if synced_at.tzinfo is None:
            raise ValueError("synced_at must have a time zone")
        rows = [issue_row(issue, synced_at) for issue in issues]
        return self.insert_rows("issues", ISSUE_COLUMNS, rows, ISSUE_UPSERT_ACTION)

    def insert_events(self, events: Sequence[Event]) -> int:
        rows = [event_row(event) for event in events]
        return self.insert_rows("events", EVENT_COLUMNS, rows, "ON CONFLICT DO NOTHING")

    def insert_event_failures(self, failure_ids: dict[UUID, str]) -> int:
        rows = [(event_id, failure_id) for event_id, failure_id in failure_ids.items()]
        return self.insert_rows(
            "sim_event_failures", SIM_EVENT_FAILURE_COLUMNS, rows, "ON CONFLICT DO NOTHING"
        )

    def replace_anomalies(self, detector: str, anomalies: Sequence[Anomaly]) -> int:
        check_anomalies(detector, anomalies)
        rows = [anomaly_row(anomaly) for anomaly in anomalies]
        return self.replace_rows("anomalies", "detector", detector, ANOMALY_COLUMNS, rows)

    def replace_related_groups(
        self,
        method: str,
        groups: Sequence[RelatedGroup],
        similarities: Sequence[RelatedSimilarity],
    ) -> int:
        check_related_groups(method, groups)
        check_related_similarities(method, groups, similarities)
        group_rows = [row for group in groups for row in related_group_rows(group)]
        similarity_rows = [related_similarity_row(similarity) for similarity in similarities]
        with self.transaction():
            written = self.delete_and_write(
                "related_groups", "method", method, RELATED_GROUP_COLUMNS, group_rows
            )
            self.delete_and_write(
                "related_similarities",
                "method",
                method,
                RELATED_SIMILARITY_COLUMNS,
                similarity_rows,
            )
        return written

    def issues(self) -> list[Issue]:
        rows = self.connection.execute(
            f"SELECT {', '.join(ISSUE_READ_COLUMNS)} FROM issues "
            "ORDER BY application, environment, id"
        ).fetchall()
        return [issue_from_row(row) for row in rows]

    def issue(self, issue_id: UUID) -> Issue | None:
        row = self.connection.execute(
            f"SELECT {', '.join(ISSUE_READ_COLUMNS)} FROM issues WHERE id = ?", [issue_id]
        ).fetchone()
        return None if row is None else issue_from_row(row)

    def series_keys(self) -> list[tuple[str, str]]:
        rows = self.connection.execute(
            "SELECT DISTINCT application, environment FROM issues ORDER BY application, environment"
        ).fetchall()
        return [tuple(row) for row in rows]

    def anomalies(
        self,
        detector: str | None = None,
        series_key: Sequence[str] | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[Anomaly]:
        filters = [
            ("detector = ?", detector),
            ("series_key = ?", None if series_key is None else list(series_key)),
            ("hour >= ?", start),
            ("hour < ?", end),
        ]
        conditions = [condition for condition, value in filters if value is not None]
        parameters = [value for _, value in filters if value is not None]
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = (
            f"SELECT {', '.join(ANOMALY_COLUMNS)} FROM anomalies{where} "
            "ORDER BY hour DESC, score DESC, detector, series_key"
        )
        if limit is not None:
            if limit < 1:
                raise ValueError("limit must be at least 1")
            sql += " LIMIT ?"
            parameters.append(limit)
        rows = self.connection.execute(sql, parameters).fetchall()
        return [Anomaly(**dict(zip(ANOMALY_COLUMNS, row, strict=True))) for row in rows]

    def related_group(self, method: str, issue_id: UUID) -> RelatedGroup | None:
        row = self.connection.execute(
            "SELECT group_id, threshold, list(issue_id ORDER BY issue_id) FROM related_groups "
            "WHERE method = ? AND group_id = ("
            "SELECT group_id FROM related_groups WHERE method = ? AND issue_id = ?) "
            "GROUP BY group_id, threshold",
            [method, method, issue_id],
        ).fetchone()
        if row is None:
            return None
        group_id, threshold, issue_ids = row
        return RelatedGroup(
            group_id=group_id, method=method, threshold=threshold, issue_ids=tuple(issue_ids)
        )

    def related_issues(self, method: str, issue_id: UUID) -> list[tuple[Issue, float]]:
        issue_columns = ", ".join(f"issues.{column}" for column in ISSUE_READ_COLUMNS)
        rows = self.connection.execute(
            f"SELECT {issue_columns}, related_similarities.similarity FROM related_similarities "
            "JOIN issues ON issues.id = related_similarities.related_issue_id "
            "WHERE related_similarities.method = ? AND related_similarities.issue_id = ? "
            "ORDER BY related_similarities.similarity DESC, issues.id",
            [method, issue_id],
        ).fetchall()
        return [(issue_from_row(row[:-1]), row[-1]) for row in rows]

    def sample_events(self, limit_per_issue: int) -> dict[UUID, list[Event]]:
        if limit_per_issue < 1:
            raise ValueError("limit_per_issue must be at least 1")
        rows = self.connection.execute(SAMPLE_EVENTS_QUERY, [limit_per_issue]).fetchall()
        samples: dict[UUID, list[Event]] = {}
        for row in rows:
            event = event_from_row(row)
            samples.setdefault(event.issue_id, []).append(event)
        return samples

    def issue_failure_ids(self) -> dict[UUID, set[str]]:
        rows = self.connection.execute(
            "SELECT DISTINCT events.issue_id, sim_event_failures.failure_id FROM events "
            "JOIN sim_event_failures ON sim_event_failures.event_id = events.id"
        ).fetchall()
        failure_ids: dict[UUID, set[str]] = {}
        for issue_id, failure_id in rows:
            failure_ids.setdefault(issue_id, set()).add(failure_id)
        return failure_ids

    def related_groups(self, method: str) -> list[RelatedGroup]:
        rows = self.connection.execute(
            "SELECT group_id, threshold, list(issue_id ORDER BY issue_id) FROM related_groups "
            "WHERE method = ? GROUP BY group_id, threshold ORDER BY group_id",
            [method],
        ).fetchall()
        return [
            RelatedGroup(
                group_id=group_id, method=method, threshold=threshold, issue_ids=tuple(issue_ids)
            )
            for group_id, threshold, issue_ids in rows
        ]

    def newest_received_at(self, issue_id: UUID) -> datetime | None:
        row = self.connection.execute(
            "SELECT max(received_at) FROM events WHERE issue_id = ?", [issue_id]
        ).fetchone()
        return row[0] if row else None

    def has_event(self, event_id: UUID) -> bool:
        row = self.connection.execute("SELECT 1 FROM events WHERE id = ?", [event_id]).fetchone()
        return row is not None

    def last_seen_by_issue(self) -> dict[UUID, datetime]:
        rows = self.connection.execute("SELECT id, last_seen_at FROM issues").fetchall()
        return dict(rows)

    def replace_rows(
        self,
        table: str,
        key_column: str,
        key: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
    ) -> int:
        with self.transaction():
            return self.delete_and_write(table, key_column, key, columns, rows)

    def delete_and_write(
        self,
        table: str,
        key_column: str,
        key: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
    ) -> int:
        self.connection.execute(f"DELETE FROM {table} WHERE {key_column} = ?", [key])
        return self.write_rows(table, columns, rows, "")

    def insert_rows(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        conflict_action: str,
    ) -> int:
        with self.transaction():
            return self.write_rows(table, columns, rows, conflict_action)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.connection.begin()
        try:
            yield
        except Exception:
            self.connection.rollback()
            raise
        self.connection.commit()

    def write_rows(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        conflict_action: str,
    ) -> int:
        written = 0
        for start in range(0, len(rows), ROWS_PER_INSERT):
            chunk = rows[start : start + ROWS_PER_INSERT]
            sql = insert_statement(table, columns, len(chunk), conflict_action)
            parameters = [value for row in chunk for value in row]
            written += self.connection.execute(sql, parameters).fetchone()[0]
        return written


def insert_statement(
    table: str, columns: Sequence[str], row_count: int, conflict_action: str
) -> str:
    placeholders = "(" + ", ".join("?" for _ in columns) + ")"
    values = ", ".join(placeholders for _ in range(row_count))
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES {values} {conflict_action}"


def issue_row(issue: Issue, synced_at: datetime) -> tuple[Any, ...]:
    return (
        issue.id,
        issue.application,
        issue.environment,
        issue.fingerprint,
        issue.exception_type,
        issue.message,
        issue.status.value,
        issue.occurrence_count,
        issue.first_seen_at,
        issue.last_seen_at,
        issue.resolved_at,
        synced_at,
    )


def event_row(event: Event) -> tuple[Any, ...]:
    if event.issue_id is None:
        raise ValueError(f"Event {event.id} has no issue_id and cannot be stored")
    return (
        event.id,
        event.issue_id,
        event.exception_type,
        event.message,
        event.stack_trace,
        event.occurred_at,
        event.received_at,
        event.correlation_id,
        None if event.context is None else json.dumps(event.context),
    )


def check_anomalies(detector: str, anomalies: Sequence[Anomaly]) -> None:
    other_detectors = {anomaly.detector for anomaly in anomalies} - {detector}
    if other_detectors:
        raise ValueError(f"Expected only {detector!r} anomalies, got {sorted(other_detectors)}")
    keys = [(anomaly.series_key, anomaly.hour) for anomaly in anomalies]
    if len(set(keys)) != len(keys):
        raise ValueError("An anomaly appears twice for the same series and hour")


def anomaly_row(anomaly: Anomaly) -> tuple[Any, ...]:
    return (
        anomaly.detector,
        list(anomaly.series_key),
        anomaly.hour,
        anomaly.count,
        anomaly.expected,
        anomaly.score,
    )


def issue_from_row(row: Sequence[Any]) -> Issue:
    return Issue(**dict(zip(ISSUE_READ_COLUMNS, row, strict=True)))


def event_from_row(row: Sequence[Any]) -> Event:
    values = dict(zip(EVENT_COLUMNS, row, strict=True))
    if values["context"] is not None:
        values["context"] = json.loads(values["context"])
    return Event(**values)


def check_related_groups(method: str, groups: Sequence[RelatedGroup]) -> None:
    other_methods = {group.method for group in groups} - {method}
    if other_methods:
        raise ValueError(f"Expected only {method!r} groups, got {sorted(other_methods)}")
    issue_ids = [issue_id for group in groups for issue_id in group.issue_ids]
    if len(set(issue_ids)) != len(issue_ids):
        raise ValueError("An issue appears in more than one related group")


def related_group_rows(group: RelatedGroup) -> list[tuple[Any, ...]]:
    return [
        (group.group_id, issue_id, group.threshold, group.method) for issue_id in group.issue_ids
    ]


def check_related_similarities(
    method: str, groups: Sequence[RelatedGroup], similarities: Sequence[RelatedSimilarity]
) -> None:
    other_methods = {similarity.method for similarity in similarities} - {method}
    if other_methods:
        raise ValueError(f"Expected only {method!r} similarities, got {sorted(other_methods)}")
    group_of = {issue_id: group.group_id for group in groups for issue_id in group.issue_ids}
    for similarity in similarities:
        first_group = group_of.get(similarity.issue_id)
        second_group = group_of.get(similarity.related_issue_id)
        if first_group is None or first_group != second_group:
            raise ValueError("A similarity links issues outside one related group")


def related_similarity_row(similarity: RelatedSimilarity) -> tuple[Any, ...]:
    return (
        similarity.method,
        similarity.issue_id,
        similarity.related_issue_id,
        similarity.similarity,
    )
