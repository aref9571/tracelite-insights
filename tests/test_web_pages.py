import json
import re
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from insights.config import Settings
from insights.domain import Issue, IssueStatus
from insights.store import Store
from insights.web.app import SESSION_COOKIE, create_app

API_KEY = "test-key-" + "x" * 32
SESSION_SECRET = "session-secret-" + "s" * 32
CHART_URL = "https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.6.2/chart.umd.min.js"
CHART_INTEGRITY = "sha384-wFIO1nJgUOP2XDesMi2Xqyej8+jLnzOfBrJbdvz7Pp+UI88xOiL08fKFupi2KqR0"
PAGES = ["/", "/anomalies", f"/issues/{uuid4()}"]


def make_client(database_path, **settings):
    values = {
        "database_path": database_path,
        "api_key": API_KEY,
        "session_secret": SESSION_SECRET,
    } | settings
    app = create_app(Settings(_env_file=None, **values))
    return TestClient(app, raise_server_exceptions=False, follow_redirects=False)


def log_in(client, key=API_KEY):
    return client.post("/login", data={"api_key": key})


@pytest.fixture
def client(database):
    client = make_client(database)
    assert log_in(client).status_code == 303
    return client


@pytest.fixture
def demo_client(database):
    return make_client(database, api_key=None, allow_no_auth=True)


def stored(database, query, parameters=()):
    with Store(database, read_only=True) as store:
        return store.connection.execute(query, list(parameters)).fetchall()


def series_data(html):
    match = re.search(r'<script id="series-data" type="application/json">(.*?)</script>', html)
    return json.loads(match.group(1))


def grouped_issue(database):
    [(issue_id,)] = stored(
        database,
        "SELECT issue_id FROM related_groups WHERE method = 'tfidf' "
        "AND group_id IN (SELECT group_id FROM related_groups WHERE method = 'tfidf' "
        "GROUP BY group_id HAVING count(*) > 1) ORDER BY issue_id LIMIT 1",
    )
    return issue_id


@pytest.mark.parametrize("path", PAGES)
def test_pages_redirect_to_the_login_form_without_a_session(database, path):
    response = make_client(database).get(path)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_the_login_check_happens_before_the_database_is_opened(tmp_path):
    response = make_client(tmp_path / "missing.duckdb").get("/")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_the_login_form_has_a_labelled_password_field(database):
    response = make_client(database).get("/login")

    assert response.status_code == 200
    assert "<h1>Log in</h1>" in response.text
    assert '<label for="api-key">API key</label>' in response.text
    assert 'id="api-key" name="api_key" type="password"' in response.text
    assert "Log out" not in response.text


def test_the_right_key_opens_a_session(database):
    client = make_client(database)

    response = log_in(client)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    assert "httponly" in cookie.lower()
    assert "samesite=lax" in cookie.lower()
    assert API_KEY not in cookie
    assert client.get("/").status_code == 200


@pytest.mark.parametrize("key", ["", "wrong", API_KEY[:-1], API_KEY + "x"])
def test_a_wrong_key_is_refused_without_a_session(database, key):
    client = make_client(database)

    response = log_in(client, key)

    assert response.status_code == 401
    assert "The API key is not valid." in response.text
    assert "set-cookie" not in response.headers
    assert client.get("/").status_code == 303


def test_a_missing_key_field_is_refused(database):
    client = make_client(database)

    response = client.post("/login", data={})

    assert response.status_code == 401
    assert client.get("/").status_code == 303


def test_logging_out_ends_the_session(client):
    response = client.post("/logout")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert client.get("/").status_code == 303


def test_a_cookie_signed_with_another_secret_is_refused(database):
    other = make_client(database, session_secret="another-secret-" + "a" * 32)
    log_in(other)
    client = make_client(database)
    client.cookies.set(SESSION_COOKIE, other.cookies[SESSION_COOKIE])

    response = client.get("/")

    assert response.status_code == 303


def test_a_session_survives_a_restart_with_the_same_secret(database):
    first = make_client(database)
    log_in(first)
    second = make_client(database)
    second.cookies.set(SESSION_COOKIE, first.cookies[SESSION_COOKIE])

    assert second.get("/").status_code == 200


def test_without_a_session_secret_every_start_uses_a_new_one(database):
    first = make_client(database, session_secret=None)
    log_in(first)
    second = make_client(database, session_secret=None)
    second.cookies.set(SESSION_COOKIE, first.cookies[SESSION_COOKIE])

    assert first.get("/").status_code == 200
    assert second.get("/").status_code == 303


def test_the_api_key_header_does_not_open_the_pages(database):
    response = make_client(database).get("/", headers={"X-API-Key": API_KEY})

    assert response.status_code == 303


def test_a_page_session_does_not_open_the_api(client):
    assert client.get("/api/v1/anomalies").status_code == 401


@pytest.mark.parametrize("path", PAGES[:2])
def test_a_demo_without_auth_shows_the_pages_directly(demo_client, path):
    response = demo_client.get(path)

    assert response.status_code == 200
    assert "Log out" not in response.text


def test_a_demo_without_auth_skips_the_login_form(demo_client):
    for response in [demo_client.get("/login"), log_in(demo_client)]:
        assert response.status_code == 303
        assert response.headers["location"] == "/"


def test_overview_draws_every_series_for_the_last_seven_days(client, database):
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<h1>Overview</h1>" in response.text
    assert "<h2>Hourly errors, last 7 days</h2>" in response.text
    charts = series_data(response.text)
    series_keys = stored(
        database, "SELECT DISTINCT application, environment FROM issues ORDER BY ALL"
    )
    assert [(chart["application"], chart["environment"]) for chart in charts] == series_keys
    for chart in charts:
        assert len(chart["labels"]) == len(chart["counts"]) == 168
        assert chart["labels"][0] == "2026-10-13 00:00"
        assert chart["labels"][-1] == "2026-10-19 23:00"
        title = f"{chart['application']} / {chart['environment']}</h3>"
        assert title in response.text
        assert f'<canvas id="{chart["canvas_id"]}" role="img"' in response.text


def test_overview_counts_match_the_stored_events(client, database):
    [(total,)] = stored(
        database,
        "SELECT count(*) FROM events JOIN issues ON issues.id = events.issue_id "
        "WHERE occurred_at >= ? AND occurred_at < ?",
        [datetime(2026, 10, 13, tzinfo=UTC), datetime(2026, 10, 20, tzinfo=UTC)],
    )

    charts = series_data(client.get("/").text)

    assert sum(sum(chart["counts"]) for chart in charts) == total


def test_overview_marks_the_stored_anomalies_of_the_detector(client, database):
    stored_anomalies = stored(
        database,
        "SELECT series_key, hour, count FROM anomalies WHERE detector = 'zscore' "
        "AND hour >= ? ORDER BY hour",
        [datetime(2026, 10, 13, tzinfo=UTC)],
    )
    assert stored_anomalies

    charts = series_data(client.get("/").text)

    marked = []
    for chart in charts:
        for anomaly in chart["anomalies"]:
            assert chart["counts"][anomaly["index"]] == anomaly["count"]
            assert chart["labels"][anomaly["index"]] == anomaly["hour"]
            marked.append(([chart["application"], chart["environment"]], anomaly["count"]))
    assert sorted(marked) == sorted((list(key), count) for key, _, count in stored_anomalies)


def test_overview_shows_anomalies_with_a_shape_and_in_a_table(client):
    html = client.get("/").text

    assert "red triangles" in html
    assert 'pointStyle: "triangle"' in client.get("/static/dashboard.js").text
    assert '<th scope="col">Time</th>' in html
    assert '<span class="marker" aria-hidden="true">&#9650;</span>' in html


def test_overview_loads_a_pinned_chart_library_with_integrity(client):
    html = client.get("/").text

    assert f'<script src="{CHART_URL}" integrity="{CHART_INTEGRITY}"' in html
    assert 'crossorigin="anonymous"' in html
    assert '<script src="/static/dashboard.js"></script>' in html


def test_overview_with_another_detector_marks_only_its_anomalies(client):
    response = client.get("/", params={"detector": "seasonal"})

    assert response.status_code == 200
    assert '<option value="seasonal" selected>' in response.text
    assert all(chart["anomalies"] == [] for chart in series_data(response.text))


def test_overview_refuses_an_unknown_detector(client):
    assert client.get("/", params={"detector": "magic"}).status_code == 400


def test_overview_links_the_most_frequent_issues(client, database):
    rows = stored(
        database,
        "SELECT id, occurrence_count FROM issues ORDER BY occurrence_count DESC, id::VARCHAR",
    )

    html = client.get("/").text

    assert "<h2>Most frequent issues</h2>" in html
    links = re.findall(r'<a href="/issues/([0-9a-f-]+)">', html)
    assert links == [str(issue_id) for issue_id, _ in rows[:20]]


def test_overview_without_events_says_so(tmp_path):
    path = tmp_path / "empty.duckdb"
    with Store(path) as store:
        store.create_schema()
    client = make_client(path)
    log_in(client)

    response = client.get("/")

    assert response.status_code == 200
    assert "No events are stored yet." in response.text
    assert "No issues are stored yet." in response.text
    assert "series-data" not in response.text
    assert CHART_URL not in response.text


def test_anomalies_page_lists_the_newest_anomalies(client, database):
    rows = stored(
        database,
        "SELECT hour, count, detector FROM anomalies ORDER BY hour DESC, score DESC LIMIT 100",
    )

    response = client.get("/anomalies")

    assert response.status_code == 200
    assert "<h1>Recent anomalies</h1>" in response.text
    for header in ["Time", "Series", "Count", "Expected", "Score", "Detector"]:
        assert re.search(rf'<th scope="col"[^>]*>{header}</th>', response.text)
    body_rows = re.findall(r"<tr>\s*<td>", response.text)
    assert len(body_rows) == len(rows)
    newest_hour = rows[0][0].astimezone(UTC).strftime("%Y-%m-%d %H:%M")
    assert response.text.index(newest_hour) < response.text.index("</tbody>")


def test_anomalies_page_without_anomalies_says_so(tmp_path):
    path = tmp_path / "empty.duckdb"
    with Store(path) as store:
        store.create_schema()
    client = make_client(path)
    log_in(client)

    response = client.get("/anomalies")

    assert "No anomalies are stored yet." in response.text
    assert "<table>" not in response.text


def test_issue_page_shows_the_summary_and_related_issues(client, database):
    issue_id = grouped_issue(database)
    [(exception_type, application)] = stored(
        database, "SELECT exception_type, application FROM issues WHERE id = ?", [issue_id]
    )
    related = stored(
        database,
        "SELECT related_issue_id FROM related_similarities "
        "WHERE method = 'tfidf' AND issue_id = ? ORDER BY similarity DESC, related_issue_id",
        [issue_id],
    )

    response = client.get(f"/issues/{issue_id}")

    assert response.status_code == 200
    assert f"<h1>Issue {exception_type}</h1>" in response.text
    assert f"<dd>{application}</dd>" in response.text
    assert "<h2>Related issues (tfidf)</h2>" in response.text
    assert "similarity threshold 0.2" in response.text
    links = re.findall(r'<a href="/issues/([0-9a-f-]+)">', response.text)
    assert links == [str(row[0]) for row in related]


def test_issue_page_of_an_ungrouped_issue_says_so(client, database):
    [(issue_id,)] = stored(
        database,
        "SELECT id FROM issues WHERE id NOT IN (SELECT issue_id FROM related_groups) "
        "ORDER BY id LIMIT 1",
    )

    response = client.get(f"/issues/{issue_id}")

    assert response.status_code == 200
    assert "No related issues were found with the tfidf method." in response.text


def test_issue_page_with_a_method_that_was_not_run_says_so(client, database):
    response = client.get(f"/issues/{grouped_issue(database)}", params={"method": "embeddings"})

    assert response.status_code == 200
    assert "No related issues were found with the embeddings method." in response.text


@pytest.mark.parametrize("issue_id", [str(uuid4()), "not-a-uuid"])
def test_issue_page_of_an_unknown_issue_is_a_not_found_page(client, issue_id):
    response = client.get(f"/issues/{issue_id}")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "<h1>Issue not found</h1>" in response.text
    assert "not-a-uuid" not in response.text


def test_page_text_is_escaped(tmp_path):
    path = tmp_path / "escape.duckdb"
    moment = datetime(2026, 10, 1, tzinfo=UTC)
    issue = Issue(
        id=uuid4(),
        application="checkout-service",
        environment="production",
        fingerprint="f" * 64,
        exception_type="<script>alert(1)</script>",
        message="<b>bold</b>",
        status=IssueStatus.UNRESOLVED,
        occurrence_count=1,
        first_seen_at=moment,
        last_seen_at=moment,
    )
    with Store(path) as store:
        store.create_schema()
        store.upsert_issues([issue], moment)
    client = make_client(path)
    log_in(client)

    html = client.get(f"/issues/{issue.id}").text

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;b&gt;bold&lt;/b&gt;" in html


def test_a_missing_database_is_an_unavailable_page(tmp_path):
    client = make_client(tmp_path / "missing.duckdb")
    log_in(client)

    response = client.get("/")

    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/html")
    assert "The database is not available." in response.text


def test_static_files_are_served_without_a_session(database):
    client = make_client(database)

    script = client.get("/static/dashboard.js")
    style = client.get("/static/dashboard.css")

    assert script.status_code == style.status_code == 200
    assert "new Chart(" in script.text
    assert client.get("/static/missing.js").status_code == 404
