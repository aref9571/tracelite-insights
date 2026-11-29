from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from http import HTTPStatus
from pathlib import Path
from typing import Annotated
from uuid import UUID

import duckdb
from fastapi import APIRouter, Depends, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from insights.detection.isolation import IsolationForestDetector
from insights.detection.seasonal import SeasonalRobust
from insights.detection.zscore import RollingZScore
from insights.domain import Anomaly, IssueStatus
from insights.related import embeddings, tfidf
from insights.series import event_period, hourly_counts, is_whole_hour
from insights.store import Store
from insights.web.problems import ProblemError, invalid_field

DEFAULT_SERIES_DAYS = 7
MAX_SERIES_DAYS = 90
DEFAULT_ANOMALY_LIMIT = 100
MAX_ANOMALY_LIMIT = 500
MAX_NAME_LENGTH = 200
UNAVAILABLE_TITLE = "Service Unavailable"


class DetectorName(StrEnum):
    ZSCORE = RollingZScore.name
    SEASONAL = SeasonalRobust.name
    ISOLATION = IsolationForestDetector.name


class RelatedMethod(StrEnum):
    TFIDF = tfidf.METHOD
    EMBEDDINGS = embeddings.METHOD


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class HourCount(ApiModel):
    hour: datetime
    count: int


class AnomalyItem(ApiModel):
    detector: str
    series_key: list[str]
    hour: datetime
    count: int
    expected: float
    score: float

    @classmethod
    def from_anomaly(cls, anomaly: Anomaly) -> "AnomalyItem":
        return cls.model_validate(anomaly.model_dump())


class SeriesResponse(ApiModel):
    application: str
    environment: str
    detector: str
    start: datetime
    end: datetime
    counts: list[HourCount]
    anomalies: list[AnomalyItem]


class AnomalyList(ApiModel):
    limit: int
    items: list[AnomalyItem]


class RelatedIssue(ApiModel):
    id: UUID
    application: str
    environment: str
    exception_type: str
    message: str | None
    status: IssueStatus
    similarity: float


class RelatedIssues(ApiModel):
    issue_id: UUID
    method: str
    group_id: int | None
    threshold: float | None
    items: list[RelatedIssue]


class HealthStatus(ApiModel):
    status: str


router = APIRouter(prefix="/api/v1")
health_router = APIRouter(prefix="/health")


def connect_read_only(path: Path) -> Store:
    if not path.exists():
        raise ProblemError(
            HTTPStatus.SERVICE_UNAVAILABLE, UNAVAILABLE_TITLE, "The database is not available."
        )
    try:
        store = Store(path, read_only=True)
    except duckdb.Error as error:
        raise ProblemError(
            HTTPStatus.SERVICE_UNAVAILABLE, UNAVAILABLE_TITLE, "The database is not available."
        ) from error
    if store.missing_tables():
        store.close()
        raise ProblemError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            UNAVAILABLE_TITLE,
            "The database has no data yet. Run insights load or insights sync first.",
        )
    return store


def open_store(request: Request) -> Iterator[Store]:
    store = connect_read_only(request.app.state.settings.database_path)
    try:
        yield store
    finally:
        store.close()


StoreDependency = Annotated[Store, Depends(open_store)]
NameQuery = Query(min_length=1, max_length=MAX_NAME_LENGTH)


@router.get("/series", response_model=SeriesResponse)
def get_series(
    store: StoreDependency,
    application: Annotated[str, NameQuery],
    environment: Annotated[str, NameQuery],
    start: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    end: Annotated[AwareDatetime | None, Query(alias="to")] = None,
    detector: DetectorName = DetectorName.ZSCORE,
) -> SeriesResponse:
    start, end = series_period(store, as_utc(start, "from"), as_utc(end, "to"))
    series_key = (application, environment)
    if series_key not in store.series_keys():
        raise ProblemError(
            HTTPStatus.NOT_FOUND,
            "Series not found",
            "No series exists for this application and environment.",
        )
    series = next(item for item in hourly_counts(store, start, end) if item.key == series_key)
    anomalies = store.anomalies(
        detector=detector.value, series_key=series_key, start=start, end=end
    )
    return SeriesResponse(
        application=application,
        environment=environment,
        detector=detector.value,
        start=start,
        end=end,
        counts=[
            HourCount(hour=hour, count=int(count))
            for hour, count in zip(series.hours, series.counts, strict=True)
        ],
        anomalies=[AnomalyItem.from_anomaly(anomaly) for anomaly in reversed(anomalies)],
    )


@router.get("/anomalies", response_model=AnomalyList)
def list_anomalies(
    store: StoreDependency,
    detector: DetectorName | None = None,
    start: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    end: Annotated[AwareDatetime | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_ANOMALY_LIMIT)] = DEFAULT_ANOMALY_LIMIT,
) -> AnomalyList:
    if start is not None and end is not None and start >= end:
        raise invalid_field("to", "must be after from")
    anomalies = store.anomalies(
        detector=None if detector is None else detector.value, start=start, end=end, limit=limit
    )
    return AnomalyList(limit=limit, items=[AnomalyItem.from_anomaly(item) for item in anomalies])


@router.get("/issues/{issue_id}/related", response_model=RelatedIssues)
def get_related_issues(
    issue_id: UUID, store: StoreDependency, method: RelatedMethod = RelatedMethod.TFIDF
) -> RelatedIssues:
    if store.issue(issue_id) is None:
        raise ProblemError(HTTPStatus.NOT_FOUND, "Issue not found", "No issue exists with this ID.")
    group = store.related_group(method.value, issue_id)
    related = store.related_issues(method.value, issue_id)
    return RelatedIssues(
        issue_id=issue_id,
        method=method.value,
        group_id=None if group is None else group.group_id,
        threshold=None if group is None else group.threshold,
        items=[
            RelatedIssue(
                id=issue.id,
                application=issue.application,
                environment=issue.environment,
                exception_type=issue.exception_type,
                message=issue.message,
                status=issue.status,
                similarity=similarity,
            )
            for issue, similarity in related
        ],
    )


@health_router.get("/live", response_model=HealthStatus)
def live() -> HealthStatus:
    return HealthStatus(status="UP")


@health_router.get("/ready", response_model=HealthStatus)
def ready(request: Request) -> HealthStatus:
    connect_read_only(request.app.state.settings.database_path).close()
    return HealthStatus(status="UP")


def as_utc(moment: datetime | None, field: str) -> datetime | None:
    if moment is None:
        return None
    moment = moment.astimezone(UTC)
    if not is_whole_hour(moment):
        raise invalid_field(field, "must be a whole hour")
    return moment


def series_period(
    store: Store, start: datetime | None, end: datetime | None
) -> tuple[datetime, datetime]:
    default_length = timedelta(days=DEFAULT_SERIES_DAYS)
    if start is None and end is None:
        end = default_series_end(store)
    if start is None:
        start = end - default_length
    if end is None:
        end = start + default_length
    if start >= end:
        raise invalid_field("to", "must be after from")
    if end - start > timedelta(days=MAX_SERIES_DAYS):
        raise invalid_field("to", f"must be at most {MAX_SERIES_DAYS} days after from")
    return start, end


def default_series_end(store: Store) -> datetime:
    period = event_period(store)
    if period is None:
        return datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    return period[1]
