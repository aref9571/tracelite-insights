from collections.abc import Iterator
from datetime import datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from insights.domain import Anomaly, Issue
from insights.series import Series, event_period, hourly_counts
from insights.store import Store
from insights.web.api import DetectorName, RelatedMethod, connect_read_only
from insights.web.problems import ProblemError
from insights.web.security import keys_match

OVERVIEW_DAYS = 7
RECENT_ANOMALY_LIMIT = 100
TOP_ISSUE_LIMIT = 20
SESSION_FLAG = "authenticated"
WRONG_KEY_MESSAGE = "The API key is not valid."
WEB_FOLDER = Path(__file__).parent

templates = Jinja2Templates(directory=WEB_FOLDER / "templates")


class LoginRequiredError(Exception):
    pass


class PageError(Exception):
    def __init__(self, status: int, title: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.title = title
        self.detail = detail


def format_hour(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M")


templates.env.filters["hour"] = format_hour


def auth_enabled(request: Request) -> bool:
    return request.app.state.settings.api_key is not None


def require_login(request: Request) -> None:
    if auth_enabled(request) and request.session.get(SESSION_FLAG) is not True:
        raise LoginRequiredError


def open_page_store(request: Request) -> Iterator[Store]:
    try:
        store = connect_read_only(request.app.state.settings.database_path)
    except ProblemError as error:
        raise PageError(error.status, error.title, error.detail) from error
    try:
        yield store
    finally:
        store.close()


PageStore = Annotated[Store, Depends(open_page_store)]

router = APIRouter(dependencies=[Depends(require_login)], default_response_class=HTMLResponse)
login_router = APIRouter(default_response_class=HTMLResponse)


def render(
    request: Request, template: str, status: int = HTTPStatus.OK, **context: object
) -> HTMLResponse:
    context["auth_enabled"] = auth_enabled(request)
    return templates.TemplateResponse(request, template, context, status_code=status)


@router.get("/")
def overview(
    request: Request, store: PageStore, detector: DetectorName = DetectorName.ZSCORE
) -> HTMLResponse:
    period = event_period(store)
    charts = [] if period is None else overview_charts(store, period, detector)
    return render(
        request,
        "overview.html",
        detector=detector.value,
        detectors=[item.value for item in DetectorName],
        days=OVERVIEW_DAYS,
        charts=charts,
        issues=top_issues(store.issues()),
    )


@router.get("/anomalies")
def anomalies_page(request: Request, store: PageStore) -> HTMLResponse:
    return render(
        request,
        "anomalies.html",
        limit=RECENT_ANOMALY_LIMIT,
        anomalies=store.anomalies(limit=RECENT_ANOMALY_LIMIT),
    )


@router.get("/issues/{issue_id}")
def issue_page(
    request: Request,
    issue_id: str,
    store: PageStore,
    method: RelatedMethod = RelatedMethod.TFIDF,
) -> HTMLResponse:
    issue = find_issue(store, issue_id)
    group = store.related_group(method.value, issue.id)
    return render(
        request,
        "issue.html",
        issue=issue,
        method=method.value,
        group=group,
        related=store.related_issues(method.value, issue.id),
    )


@login_router.get("/login")
def login_form(request: Request) -> Response:
    if not auth_enabled(request):
        return RedirectResponse("/", status_code=HTTPStatus.SEE_OTHER)
    return render(request, "login.html", error=None)


@login_router.post("/login")
def login(request: Request, api_key: Annotated[str, Form()] = "") -> Response:
    expected = request.app.state.settings.api_key
    if expected is None:
        return RedirectResponse("/", status_code=HTTPStatus.SEE_OTHER)
    if not keys_match(api_key, expected.get_secret_value()):
        return render(request, "login.html", HTTPStatus.UNAUTHORIZED, error=WRONG_KEY_MESSAGE)
    request.session.clear()
    request.session[SESSION_FLAG] = True
    return RedirectResponse("/", status_code=HTTPStatus.SEE_OTHER)


@login_router.post("/logout")
def logout(request: Request) -> Response:
    request.session.clear()
    return RedirectResponse("/login", status_code=HTTPStatus.SEE_OTHER)


def handle_login_required(request: Request, error: LoginRequiredError) -> Response:
    return RedirectResponse("/login", status_code=HTTPStatus.SEE_OTHER)


def handle_page_error(request: Request, error: PageError) -> HTMLResponse:
    return render(request, "error.html", error.status, title=error.title, detail=error.detail)


def find_issue(store: Store, issue_id: str) -> Issue:
    try:
        issue = store.issue(UUID(issue_id))
    except ValueError:
        issue = None
    if issue is None:
        raise PageError(HTTPStatus.NOT_FOUND, "Issue not found", "No issue exists with this ID.")
    return issue


def overview_charts(
    store: Store, period: tuple[datetime, datetime], detector: DetectorName
) -> list[dict[str, object]]:
    first_hour, end = period
    start = max(first_hour, end - timedelta(days=OVERVIEW_DAYS))
    anomalies = store.anomalies(detector=detector.value, start=start, end=end)
    return [
        series_chart(position, series, anomalies)
        for position, series in enumerate(hourly_counts(store, start, end))
    ]


def series_chart(position: int, series: Series, anomalies: list[Anomaly]) -> dict[str, object]:
    hour_index = {hour: index for index, hour in enumerate(series.hours)}
    series_anomalies = sorted(
        (anomaly for anomaly in anomalies if tuple(anomaly.series_key) == series.key),
        key=lambda anomaly: anomaly.hour,
    )
    application, environment = series.key
    return {
        "canvas_id": f"series-chart-{position}",
        "application": application,
        "environment": environment,
        "labels": [format_hour(hour) for hour in series.hours],
        "counts": [int(count) for count in series.counts],
        "anomalies": [
            {
                "index": hour_index[anomaly.hour],
                "hour": format_hour(anomaly.hour),
                "count": anomaly.count,
                "expected": anomaly.expected,
                "score": anomaly.score,
            }
            for anomaly in series_anomalies
        ],
    }


def top_issues(issues: list[Issue]) -> list[Issue]:
    ordered = sorted(issues, key=lambda issue: (-issue.occurrence_count, str(issue.id)))
    return ordered[:TOP_ISSUE_LIMIT]
