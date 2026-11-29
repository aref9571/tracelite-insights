from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from insights.cli import app as cli_app
from insights.config import Settings
from insights.domain import Issue, IssueStatus
from insights.store import Store
from insights.web.app import create_app
from insights.web.security import SecurityConfigurationError

API_KEY = "test-key-" + "x" * 32
SIMULATION_END = datetime(2026, 10, 20, tzinfo=UTC)
CHECKOUT = {"application": "checkout-service", "environment": "production"}
PROBLEM_TYPE = "application/problem+json"
UNAUTHORIZED = {
    "type": "about:blank",
    "title": "Unauthorized",
    "status": 401,
    "detail": "A valid API key is required in the X-API-Key header.",
    "instance": "/api/v1/anomalies",
}

runner = CliRunner()


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    folder = tmp_path_factory.mktemp("api")
    path = folder / "insights.duckdb"
    commands = [
        ["simulate", "--days", "14", "--end", "2026-10-20T00:00:00", "--out", str(folder / "sim")],
        ["load", str(folder / "sim"), "--database", str(path)],
        ["detect", "--threshold", "2.5", "--database", str(path)],
        ["related", "--database", str(path)],
    ]
    for command in commands:
        assert runner.invoke(cli_app, command).exit_code == 0
    return path


def make_client(database_path, **settings):
    values = {"database_path": database_path, "api_key": API_KEY} | settings
    return TestClient(create_app(Settings(_env_file=None, **values)), raise_server_exceptions=False)


@pytest.fixture
def client(database):
    return make_client(database)


def get(client, path, params=None, key=API_KEY):
    headers = {} if key is None else {"X-API-Key": key}
    return client.get(path, params=params, headers=headers)


def assert_invalid(response, errors):
    assert response.status_code == 400
    assert response.headers["content-type"] == PROBLEM_TYPE
    body = response.json()
    assert body["title"] == "Invalid request"
    assert body["detail"] == "The request contains invalid fields."
    assert body["errors"] == errors


def stored(database, query, parameters=()):
    with Store(database, read_only=True) as store:
        return store.connection.execute(query, list(parameters)).fetchall()


def test_a_request_without_a_key_is_refused_with_a_problem(client):
    response = get(client, "/api/v1/anomalies", key=None)

    assert response.status_code == 401
    assert response.headers["content-type"] == PROBLEM_TYPE
    assert response.headers["www-authenticate"] == 'ApiKey header="X-API-Key"'
    assert response.json() == UNAUTHORIZED


def test_a_request_with_a_wrong_key_gets_the_same_answer(client):
    response = get(client, "/api/v1/anomalies", key=API_KEY[:-1] + "y")

    assert response.status_code == 401
    assert response.json() == UNAUTHORIZED


def test_a_request_with_the_right_key_is_answered(client):
    assert get(client, "/api/v1/anomalies").status_code == 200


def test_the_key_is_checked_before_the_parameters(client):
    response = get(client, "/api/v1/anomalies", params={"limit": 0}, key="wrong")

    assert response.status_code == 401


@pytest.mark.parametrize("path", ["/health/live", "/health/ready"])
def test_health_endpoints_need_no_key(client, path):
    response = get(client, path, key=None)

    assert response.status_code == 200
    assert response.json() == {"status": "UP"}


def test_without_a_configured_key_a_demo_app_answers_without_a_key(database):
    demo = make_client(database, api_key=None, allow_no_auth=True)

    assert get(demo, "/api/v1/anomalies", key=None).status_code == 200


def test_the_app_refuses_to_start_without_a_key(database):
    with pytest.raises(SecurityConfigurationError):
        create_app(Settings(_env_file=None, database_path=database, api_key=None))


def test_series_returns_the_last_seven_days_of_hourly_counts_by_default(client, database):
    response = get(client, "/api/v1/series", params=CHECKOUT)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "application",
        "environment",
        "detector",
        "start",
        "end",
        "counts",
        "anomalies",
    }
    assert body["start"] == "2026-10-13T00:00:00Z"
    assert body["end"] == "2026-10-20T00:00:00Z"
    assert body["detector"] == "zscore"
    hours = [datetime.fromisoformat(point["hour"]) for point in body["counts"]]
    assert hours == [SIMULATION_END - timedelta(hours=168 - index) for index in range(168)]
    [(expected_total,)] = stored(
        database,
        "SELECT count(*) FROM events JOIN issues ON issues.id = events.issue_id "
        "WHERE application = ? AND environment = ? AND occurred_at >= ? AND occurred_at < ?",
        [*CHECKOUT.values(), SIMULATION_END - timedelta(days=7), SIMULATION_END],
    )
    assert sum(point["count"] for point in body["counts"]) == expected_total


def test_series_includes_the_anomalies_of_the_series_oldest_first(client, database):
    rows = stored(database, "SELECT series_key FROM anomalies ORDER BY hour LIMIT 1")
    application, environment = rows[0][0]
    params = {
        "application": application,
        "environment": environment,
        "from": "2026-10-06T00:00:00Z",
        "to": "2026-10-20T00:00:00Z",
    }

    body = get(client, "/api/v1/series", params=params).json()

    expected = stored(
        database,
        "SELECT hour, count FROM anomalies WHERE series_key = ? ORDER BY hour",
        [[application, environment]],
    )
    assert [
        (datetime.fromisoformat(item["hour"]), item["count"]) for item in body["anomalies"]
    ] == expected
    counts = {point["hour"]: point["count"] for point in body["counts"]}
    assert all(counts[item["hour"]] == item["count"] for item in body["anomalies"])


def test_series_with_only_from_covers_seven_days_from_there(client):
    params = CHECKOUT | {"from": "2026-10-08T00:00:00Z"}

    body = get(client, "/api/v1/series", params=params).json()

    assert (body["start"], body["end"]) == ("2026-10-08T00:00:00Z", "2026-10-15T00:00:00Z")
    assert len(body["counts"]) == 168


def test_series_with_only_to_covers_seven_days_before_it(client):
    params = CHECKOUT | {"to": "2026-10-10T00:00:00Z"}

    body = get(client, "/api/v1/series", params=params).json()

    assert (body["start"], body["end"]) == ("2026-10-03T00:00:00Z", "2026-10-10T00:00:00Z")


def test_series_converts_other_offsets_to_utc(client):
    params = CHECKOUT | {"from": "2026-10-15T02:00:00+02:00", "to": "2026-10-15T05:00:00+02:00"}

    body = get(client, "/api/v1/series", params=params).json()

    assert (body["start"], body["end"]) == ("2026-10-15T00:00:00Z", "2026-10-15T03:00:00Z")
    assert len(body["counts"]) == 3


def test_series_of_an_unknown_application_is_not_found(client):
    params = {"application": "billing-service", "environment": "production"}

    response = get(client, "/api/v1/series", params=params)

    assert response.status_code == 404
    assert response.headers["content-type"] == PROBLEM_TYPE
    assert response.json() == {
        "type": "about:blank",
        "title": "Series not found",
        "status": 404,
        "detail": "No series exists for this application and environment.",
        "instance": "/api/v1/series",
    }


def test_series_without_events_ends_at_the_current_hour(tmp_path):
    path = tmp_path / "issues-only.duckdb"
    moment = datetime(2026, 10, 1, tzinfo=UTC)
    issue = Issue(
        id=uuid4(),
        fingerprint="f" * 64,
        exception_type="java.lang.IllegalStateException",
        status=IssueStatus.UNRESOLVED,
        occurrence_count=0,
        first_seen_at=moment,
        last_seen_at=moment,
        **CHECKOUT,
    )
    with Store(path) as store:
        store.create_schema()
        store.upsert_issues([issue], moment)

    body = get(make_client(path), "/api/v1/series", params=CHECKOUT).json()

    end = datetime.fromisoformat(body["end"])
    now = datetime.now(UTC)
    assert now - timedelta(hours=1) < end <= now
    assert end.minute == end.second == 0
    assert {point["count"] for point in body["counts"]} == {0}


def test_series_needs_application_and_environment(client):
    response = get(client, "/api/v1/series")

    assert_invalid(
        response,
        [
            {"field": "application", "message": "Field required"},
            {"field": "environment", "message": "Field required"},
        ],
    )


def test_series_refuses_an_empty_application(client):
    response = get(client, "/api/v1/series", params=CHECKOUT | {"application": ""})

    assert response.status_code == 400
    assert [error["field"] for error in response.json()["errors"]] == ["application"]


@pytest.mark.parametrize(
    ("field", "value"),
    [("from", "2026-10-15T10:30:00Z"), ("to", "2026-10-15T10:00:00+05:30")],
)
def test_series_refuses_a_time_that_is_not_a_whole_hour(client, field, value):
    response = get(client, "/api/v1/series", params=CHECKOUT | {field: value})

    assert_invalid(response, [{"field": field, "message": "must be a whole hour"}])


def test_series_refuses_to_before_from(client):
    params = CHECKOUT | {"from": "2026-10-15T00:00:00Z", "to": "2026-10-15T00:00:00Z"}

    response = get(client, "/api/v1/series", params=params)

    assert_invalid(response, [{"field": "to", "message": "must be after from"}])


def test_series_refuses_a_period_longer_than_ninety_days(client):
    params = CHECKOUT | {"from": "2026-07-01T00:00:00Z", "to": "2026-10-01T00:00:00Z"}

    response = get(client, "/api/v1/series", params=params)

    assert_invalid(response, [{"field": "to", "message": "must be at most 90 days after from"}])


def test_series_refuses_a_time_without_offset(client):
    response = get(client, "/api/v1/series", params=CHECKOUT | {"from": "2026-10-15T00:00:00"})

    assert_invalid(response, [{"field": "from", "message": "Input should have timezone info"}])


def test_anomalies_are_listed_newest_first_with_every_field(client, database):
    body = get(client, "/api/v1/anomalies").json()

    expected = stored(
        database,
        "SELECT detector, series_key, hour, count, expected, score FROM anomalies "
        "ORDER BY hour DESC, score DESC",
    )
    assert body["limit"] == 100
    assert [
        (
            item["detector"],
            item["seriesKey"],
            datetime.fromisoformat(item["hour"]),
            item["count"],
            item["expected"],
            item["score"],
        )
        for item in body["items"]
    ] == expected


def test_anomalies_returns_at_most_limit_items(client):
    every = get(client, "/api/v1/anomalies").json()["items"]

    body = get(client, "/api/v1/anomalies", params={"limit": 3}).json()

    assert body["limit"] == 3
    assert body["items"] == every[:3]


def test_anomalies_accepts_the_largest_limit(client):
    assert get(client, "/api/v1/anomalies", params={"limit": 500}).status_code == 200


@pytest.mark.parametrize("limit", ["0", "501"])
def test_anomalies_refuses_a_limit_outside_one_to_five_hundred(client, limit):
    response = get(client, "/api/v1/anomalies", params={"limit": limit})

    assert response.status_code == 400
    [error] = response.json()["errors"]
    assert error["field"] == "limit"


def test_anomalies_reports_a_limit_that_is_not_a_number(client):
    response = get(client, "/api/v1/anomalies", params={"limit": "many"})

    assert_invalid(response, [{"field": "limit", "message": "has an invalid value"}])


def test_anomalies_filters_by_detector(client):
    zscore = get(client, "/api/v1/anomalies", params={"detector": "zscore"}).json()["items"]
    seasonal = get(client, "/api/v1/anomalies", params={"detector": "seasonal"}).json()["items"]

    assert zscore
    assert {item["detector"] for item in zscore} == {"zscore"}
    assert seasonal == []


def test_anomalies_filters_by_period(client):
    params = {"from": "2026-10-16T00:00:00Z", "to": "2026-10-18T00:00:00Z"}

    items = get(client, "/api/v1/anomalies", params=params).json()["items"]

    assert items
    assert all("2026-10-16" <= item["hour"] < "2026-10-18" for item in items)


def test_anomalies_refuses_an_unknown_detector(client):
    response = get(client, "/api/v1/anomalies", params={"detector": "magic"})

    assert_invalid(
        response,
        [{"field": "detector", "message": "Input should be 'zscore', 'seasonal' or 'isolation'"}],
    )


def test_anomalies_refuses_to_before_from(client):
    params = {"from": "2026-10-16T00:00:00Z", "to": "2026-10-15T00:00:00Z"}

    response = get(client, "/api/v1/anomalies", params=params)

    assert_invalid(response, [{"field": "to", "message": "must be after from"}])


def test_anomalies_lists_every_invalid_field_sorted_by_name(client):
    params = {"limit": "0", "detector": "magic", "from": "yesterday"}

    response = get(client, "/api/v1/anomalies", params=params)

    assert [error["field"] for error in response.json()["errors"]] == [
        "detector",
        "from",
        "limit",
    ]


def grouped_issue(database):
    [(group_id, issue_id)] = stored(
        database,
        "SELECT group_id, min(issue_id) FROM related_groups WHERE method = 'tfidf' "
        "GROUP BY group_id ORDER BY count(*) DESC, group_id LIMIT 1",
    )
    members = {
        row[0]
        for row in stored(
            database, "SELECT issue_id FROM related_groups WHERE group_id = ?", [group_id]
        )
    }
    return group_id, issue_id, members


def test_related_lists_the_other_issues_of_the_group_most_similar_first(client, database):
    group_id, issue_id, members = grouped_issue(database)

    response = get(client, f"/api/v1/issues/{issue_id}/related")

    assert response.status_code == 200
    body = response.json()
    assert (body["issueId"], body["method"]) == (str(issue_id), "tfidf")
    assert (body["groupId"], body["threshold"]) == (group_id, 0.2)
    items = body["items"]
    assert {item["id"] for item in items} == {str(member) for member in members - {issue_id}}
    similarities = [item["similarity"] for item in items]
    assert similarities == sorted(similarities, reverse=True)
    assert all(0.0 < similarity <= 1.0 for similarity in similarities)
    assert set(items[0]) == {
        "id",
        "application",
        "environment",
        "exceptionType",
        "message",
        "status",
        "similarity",
    }


def test_related_of_an_ungrouped_issue_is_empty(client, database):
    [(issue_id,)] = stored(
        database,
        "SELECT id FROM issues WHERE id NOT IN (SELECT issue_id FROM related_groups) "
        "ORDER BY id LIMIT 1",
    )

    body = get(client, f"/api/v1/issues/{issue_id}/related").json()

    assert body == {
        "issueId": str(issue_id),
        "method": "tfidf",
        "groupId": None,
        "threshold": None,
        "items": [],
    }


def test_related_with_a_method_that_was_not_run_is_empty(client, database):
    _, issue_id, _ = grouped_issue(database)

    body = get(client, f"/api/v1/issues/{issue_id}/related", params={"method": "embeddings"}).json()

    assert (body["method"], body["groupId"], body["items"]) == ("embeddings", None, [])


def test_related_of_an_unknown_issue_is_not_found(client):
    issue_id = uuid4()

    response = get(client, f"/api/v1/issues/{issue_id}/related")

    assert response.status_code == 404
    assert response.json() == {
        "type": "about:blank",
        "title": "Issue not found",
        "status": 404,
        "detail": "No issue exists with this ID.",
        "instance": f"/api/v1/issues/{issue_id}/related",
    }


def test_related_refuses_an_id_that_is_not_a_uuid_without_echoing_it(client):
    response = get(client, "/api/v1/issues/not-a-uuid/related")

    assert_invalid(response, [{"field": "issue_id", "message": "has an invalid value"}])
    assert "not-a-uuid" not in response.json()["errors"][0]["message"]


def test_an_unknown_path_is_a_not_found_problem(client):
    response = get(client, "/api/v1/unknown")

    assert response.status_code == 404
    assert response.headers["content-type"] == PROBLEM_TYPE
    assert response.json()["detail"] == "No resource exists at this path."


def test_a_wrong_method_is_a_problem_with_the_allowed_methods(client):
    response = client.post("/api/v1/anomalies", headers={"X-API-Key": API_KEY})

    assert response.status_code == 405
    assert response.headers["allow"] == "GET"
    assert response.json()["title"] == "Method Not Allowed"


def test_an_unexpected_error_is_a_problem_without_details(client, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(Store, "anomalies", broken)

    response = get(client, "/api/v1/anomalies")

    assert response.status_code == 500
    assert response.headers["content-type"] == PROBLEM_TYPE
    assert response.json() == {
        "type": "about:blank",
        "title": "Internal Server Error",
        "status": 500,
        "detail": "An unexpected error occurred.",
        "instance": "/api/v1/anomalies",
    }
    assert "secret" not in response.text
    assert "Traceback" not in response.text


@pytest.mark.parametrize("path", ["/health/ready", "/api/v1/anomalies"])
def test_a_missing_database_makes_the_service_unavailable(tmp_path, path):
    response = get(make_client(tmp_path / "missing.duckdb"), path)

    assert response.status_code == 503
    assert response.headers["content-type"] == PROBLEM_TYPE
    assert response.json()["detail"] == "The database is not available."


def test_a_database_without_tables_makes_the_service_unavailable(tmp_path):
    path = tmp_path / "empty.duckdb"
    Store(path).close()

    response = get(make_client(path), "/health/ready")

    assert response.status_code == 503
    assert "no data yet" in response.json()["detail"]


def test_a_database_that_cannot_be_opened_makes_the_service_unavailable(tmp_path):
    path = tmp_path / "busy.duckdb"
    with Store(path) as writer:
        writer.create_schema()
        response = get(make_client(path), "/health/ready")

    assert response.status_code == 503
    assert response.json()["detail"] == "The database is not available."
