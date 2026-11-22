import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Self
from uuid import UUID

import duckdb

from insights.domain import Anomaly, Event, Issue, RelatedGroup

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

SCHEMA_STATEMENTS = (
    CREATE_ISSUES_TABLE,
    CREATE_EVENTS_TABLE,
    CREATE_SIM_EVENT_FAILURES_TABLE,
    CREATE_ANOMALIES_TABLE,
    CREATE_RELATED_GROUPS_TABLE,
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

SAMPLE_EVENTS_QUERY = (
    f"SELECT {', '.join(EVENT_COLUMNS)} FROM ("
    "SELECT *, row_number() OVER (PARTITION BY issue_id ORDER BY occurred_at DESC, id) AS rank "
    "FROM events) WHERE rank <= ? ORDER BY issue_id, rank"
)

ISSUE_UPSERT_ACTION = "ON CONFLICT (id) DO UPDATE SET " + ", ".join(
    f"{column} = excluded.{column}" for column in ISSUE_COLUMNS if column != "id"
)


class Store:
    def __init__(self, path: Path | str) -> None:
        self.connection = duckdb.connect(str(path))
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

    def replace_related_groups(self, method: str, groups: Sequence[RelatedGroup]) -> int:
        check_related_groups(method, groups)
        rows = [row for group in groups for row in related_group_rows(group)]
        return self.replace_rows("related_groups", "method", method, RELATED_GROUP_COLUMNS, rows)

    def issues(self) -> list[Issue]:
        columns = [column for column in ISSUE_COLUMNS if column != "synced_at"]
        rows = self.connection.execute(
            f"SELECT {', '.join(columns)} FROM issues ORDER BY application, environment, id"
        ).fetchall()
        return [Issue(**dict(zip(columns, row, strict=True))) for row in rows]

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
        self.connection.begin()
        try:
            self.connection.execute(f"DELETE FROM {table} WHERE {key_column} = ?", [key])
            written = self.write_rows(table, columns, rows, "")
        except Exception:
            self.connection.rollback()
            raise
        self.connection.commit()
        return written

    def insert_rows(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        conflict_action: str,
    ) -> int:
        self.connection.begin()
        try:
            written = self.write_rows(table, columns, rows, conflict_action)
        except Exception:
            self.connection.rollback()
            raise
        self.connection.commit()
        return written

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
