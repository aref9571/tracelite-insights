# TraceLite Insights

TraceLite Insights is a companion service for the [TraceLite](https://github.com/aref9571/tracelite) error-monitoring platform. Its goal is to pull error data from TraceLite's API into an analytics store, detect abnormal error spikes with statistical models, find related issues that TraceLite's fingerprinting keeps apart, and measure how well both work against labelled, simulated incidents.

## Status

In development.

| Part | Status |
|:--|:--|
| Configuration, domain types and command-line tool | Done |
| Simulator for labelled TraceLite error traffic with known incidents | Done |
| DuckDB store and offline import of simulated data | Done |
| Import of issues and events from a running TraceLite | Done |
| Spike detection | In progress |
| Related-issue analysis | In progress |
| Evaluation against simulated incidents | In progress |
| REST API | Done |
| Dashboard | Done |
| Container image, Compose demo and CI smoke test | Done |

## Requirements

- Python 3.12 or newer
- Git

## Development setup

Create a virtual environment and install the package with its development tools:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Check that the command-line tool is installed:

```bash
insights version
```

Run the checks:

```bash
ruff format --check .
ruff check .
pytest
```

## Configuration

Settings are read from environment variables with the prefix `INSIGHTS_`, or from a `.env` file in the working directory. Copy `.env.example` to `.env` and replace the `<set-me>` placeholders. Never commit `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `INSIGHTS_TRACELITE_BASE_URL` | `http://localhost:8080` | Base URL of the TraceLite server |
| `INSIGHTS_TRACELITE_MANAGEMENT_KEY` | none | TraceLite management key for reading issues and events |
| `INSIGHTS_TRACELITE_INGESTION_KEYS` | `{}` | JSON object mapping each application name to its TraceLite ingestion key |
| `INSIGHTS_DATABASE_PATH` | `data/insights.duckdb` | Path of the DuckDB database file |
| `INSIGHTS_API_KEY` | none | Key that protects the Insights REST API, at least 32 characters |
| `INSIGHTS_ALLOW_NO_AUTH` | `false` | Set to `true` to run the REST API and the dashboard without a key for a local demo; ignored when `INSIGHTS_API_KEY` is set |
| `INSIGHTS_SESSION_SECRET` | random at each start | Secret that signs the dashboard login cookie, at least 32 characters; without it every restart logs everyone out |
| `INSIGHTS_REQUEST_TIMEOUT_SECONDS` | `10` | Timeout for requests to TraceLite, greater than zero |

## Simulated data

The simulator produces realistic, labelled TraceLite error traffic for tests and evaluation. It needs no running TraceLite:

```bash
insights simulate --seed 1 --days 28 --out data/sim-1/
```

| Option | Default | Meaning |
|---|---|---|
| `--seed` | `1` | Seed for all random choices; the same seed and period give the same files |
| `--days` | `28` | Length of the simulated period, at least 4 days |
| `--end` | current hour | End of the period in UTC, for example `2026-10-20T00:00:00`; rounded down to the hour |
| `--out` | `data/sim-1` | Output folder |

It writes three files:

- `events.jsonl`: one event per line, in the JSON format of TraceLite's `POST /api/v1/events`, sorted by `occurredAt`.
- `event_failures.jsonl`: the failure type behind each event, by its line index in `events.jsonl`.
- `truth.json`: the failure families (several failure types with one root cause) and the incidents (time windows with a raised error rate).

Event counts per hour follow a Poisson distribution whose rate has a daily cycle (peak at 14:00 UTC, 40% at night) and a weekly cycle (60% at weekends). Failure and family ids appear only in `event_failures.jsonl` and `truth.json`, never in the events, so the analysis cannot see the answers.

## Loading simulated data into DuckDB

`insights load` imports a simulation folder into the DuckDB database without a running TraceLite:

```bash
insights load data/sim-1/
```

| Option | Default | Meaning |
|---|---|---|
| `--database` | `INSIGHTS_DATABASE_PATH` | DuckDB database file; created with its folder if it does not exist |

The loader groups events into issues the way TraceLite does: one issue per application, environment and fingerprint, where the fingerprint is a SHA-256 hash of the exception type and the `class.method` names of the stack frames (see TraceLite's ADR 0002). Issue and event ids are UUIDs derived from that content, so loading the same folder again adds nothing. Without TraceLite there is no receive time, so `received_at` is the event's `occurredAt`.

The database has six tables:

- `issues`: one row per issue, with its occurrence count and first and last seen times.
- `events`: one row per event, linked to its issue by `issue_id`.
- `sim_event_failures`: the failure type behind each simulated event, used only for evaluation.
- `anomalies`: the hours flagged by `insights detect`.
- `related_groups`: the groups of related issues found by `insights related`.
- `related_similarities`: the similarity of every pair of issues in the same related group.

## Sending simulated events to TraceLite

With `--send`, the simulator also posts every event to a running TraceLite through `POST /api/v1/events`. Each event is sent with the ingestion key of its application from `INSIGHTS_TRACELITE_INGESTION_KEYS`:

```bash
insights simulate --seed 1 --days 28 --out data/sim-1/ --send --tracelite-url http://localhost:8080
```

| Option | Default | Meaning |
|---|---|---|
| `--send` | off | Send the events after writing the files |
| `--tracelite-url` | `INSIGHTS_TRACELITE_BASE_URL` | Base URL of the TraceLite server |
| `--max-rps` | `50` | Maximum requests per second |

TraceLite accepts `occurredAt` only up to 30 days in the past and 5 minutes in the future, so all events are shifted by the same amount until the newest one lies one minute before the current time. Events that would still be older than 29 days are skipped. The gaps between events, and therefore the daily and weekly cycles and the incidents, stay the same.

The result of every event is written to `sent.jsonl` in the output folder, by its line index in `events.jsonl`:

| Status | When |
|---|---|
| `sent` | TraceLite answered `201`; the row holds the returned `issue_id` |
| `rejected` | TraceLite answered `400` or `413`; the row holds the problem title |
| `failed` | Any other answer, including `503` after five tries (waiting 0.5, 1, 2 and 4 seconds between them) |
| `skipped` | The shifted event would be older than 29 days |

Every row also holds the shifted `occurred_at`. A `401` or `403` answer, a missing ingestion key, or a server that cannot be reached after five tries stops the run with an error message; keys are never printed.

## Syncing from a running TraceLite

`insights sync` reads issues and events from TraceLite's management API into the same DuckDB tables. It needs `INSIGHTS_TRACELITE_MANAGEMENT_KEY`:

```bash
insights sync
```

Each run reads only issues that changed since the last run, and only their new events. [docs/development.md](docs/development.md) explains how to run TraceLite locally, send simulated events to it and sync them.

## Detecting error spikes

`insights detect` builds one series of hourly error counts per application and environment, over all hours from the first to the last stored event, and stores every hour it flags as an anomaly:

```bash
insights detect --detector zscore --threshold 4
```

| Option | Default | Meaning |
|---|---|---|
| `--detector` | `zscore` | Detector to run: `zscore`, `seasonal` or `isolation` |
| `--threshold` | `4` | Score at or above which an hour is flagged; the `isolation` scores are about 0 to 0.26, so use a value such as `0.225` there |
| `--database` | `INSIGHTS_DATABASE_PATH` | DuckDB database file; it must already exist |

Each run replaces the earlier anomalies of the same detector. Rows of other detectors are kept.

The `zscore` detector compares each hour with the 168 hours (one week) before it. The score is `(count - mean) / max(std, 1)`, where the mean and standard deviation come from those previous hours only, so a spike does not raise its own baseline. The floor of 1 keeps quiet series with an almost constant count from producing huge scores. An hour is flagged only if its score reaches the threshold and it has at least 3 errors. The first 168 hours of a series have no score.

The `seasonal` detector compares each hour with the same hour of the week in the 3 weeks before it, together with the hour before and the hour after in each of those weeks (9 values). The expected count is the median of these values and the spread is their median absolute deviation (MAD) × 1.4826, but at least `sqrt(expected)` and at least 1. The score is `(count - expected) / spread`. Median and MAD are hardly moved by one unusual value in an earlier week, and comparing Monday 14:00 with earlier Mondays at 14:00 follows the daily and weekly pattern. The first 3 weeks and 1 hour of a series have no score.

The `isolation` detector is an isolation forest from scikit-learn. For every hour it builds six features: the count, the count minus the median of the same hour of the day and day type in the training window, the ratio to the mean of the previous 24 hours, the hour of the day as sine and cosine, and a weekend flag. It fits 100 trees with a fixed random state on the first 14 days of each series and scores the later hours with `-decision_function`, so a higher score means a more unusual hour. The first 14 days have no score. An hour is flagged only if its score reaches the threshold and its count is above the expected count.

## Finding related issues

`insights related` looks for issues that probably share a root cause although TraceLite keeps them apart, for example one database outage that surfaces as `PSQLException` in one place and as `SQLTransientConnectionException` in another:

```bash
insights related --threshold 0.2
```

| Option | Default | Meaning |
|---|---|---|
| `--threshold` | `0.2` for `tfidf`, `0.6` for `embeddings` | Cosine similarity from 0 to 1 at or above which two issues are connected |
| `--method` | `tfidf` | `tfidf`, or `embeddings` (needs the optional extra, see below) |
| `--database` | `INSIGHTS_DATABASE_PATH` | DuckDB database file; it must already exist |

Each issue becomes one normalised text: the words of its exception type, its messages with ids, numbers, hosts and durations replaced by tokens such as `<num>` and `<host>`, and the `Class.method` names of its application stack frames, taken from its 10 newest events. A TF-IDF vectoriser over single words and word pairs turns the texts into vectors, and the cosine similarity of two vectors says how much wording two issues share. Issues of the same application and environment whose similarity reaches the threshold are connected, and connected issues form a group, also through chains of issues. Each run replaces the earlier groups of the same method in the `related_groups` table, and the similarity of every pair of issues inside a group in `related_similarities`; issues without a similar partner are not stored.

The `embeddings` method replaces the TF-IDF vectors with sentence embeddings from the model `all-MiniLM-L6-v2`. It is optional, because it needs PyTorch and a model download of about 90 MB, and it is not used in CI:

```bash
pip install -e ".[embeddings]"
insights related --method embeddings
```

Without the extra, the command stops and prints this install command. On the simulated data both methods reach about the same F1 (see [docs/evaluation.md](docs/evaluation.md)), so `tfidf` stays the default; the reasoning is in [docs/decisions/0001-related-issue-method.md](docs/decisions/0001-related-issue-method.md). `insights evaluate --related` and `insights tune --related` also take `--method`; with `--plots` the embedding plot is written to `related-precision-recall-embeddings.png`.

## Evaluating detectors

`insights evaluate` measures a detector against the incidents of the simulator. For each seed it simulates 28 days, loads them into a temporary DuckDB database, runs the detector and compares the flagged hours with `truth.json`:

```bash
insights evaluate --seeds 2,3,4,5 --detector zscore --threshold 4
```

| Option | Default | Meaning |
|---|---|---|
| `--seeds` | `2,3,4,5` | Comma-separated simulation seeds |
| `--detector` | `zscore` | Detector to evaluate: `zscore`, `seasonal` or `isolation` |
| `--threshold` | `4` | Score at or above which an hour is flagged; the `isolation` scores are about 0 to 0.26, so use a value such as `0.225` there |
| `--days` | `28` | Length of each simulated period, at least 4 days |
| `--end` | `2026-10-20T00:00:00` | End of each simulated period in UTC; fixed so that the results can be reproduced |
| `--plots` | none | Folder for the PNG plots; without it no plot is drawn |

It prints one line per seed and a Markdown table with the mean ± standard deviation over the seeds of precision, recall and F1 per hour, incident recall, false alerts per week and median detection delay. [docs/evaluation.md](docs/evaluation.md) defines the metrics and records the results.

With `--plots docs/img`, `insights evaluate` also writes two PNG files: `series-alerts-<detector>.png` shows the hourly errors of the series with the most incidents of the first seed, with the incident windows shaded and the flagged hours marked, and `precision-recall.png` shows the precision and recall of every threshold of the three detectors, with the chosen thresholds circled.

`insights tune` chooses a threshold on seeds that are not used for reporting. It simulates each seed, evaluates the detector at the thresholds 2, 2.5, ..., 8 (0, 0.025, ..., 0.3 for `isolation`), prints a table with the mean ± standard deviation over the seeds for each threshold and names the threshold with the best mean hour-level F1:

```bash
insights tune --seeds 1,6,7,8,9 --detector seasonal --days 56
```

`--seeds` defaults to `1,6,7,8,9`; `--detector`, `--days` and `--end` have the same meaning and defaults as in `insights evaluate`. When several thresholds share the best F1, the lowest one is chosen.

`insights evaluate --related` measures the related-issue groups instead of a detector. For each seed it simulates the period, builds the groups at every threshold from 0.1 to 0.9 in steps of 0.05 and compares them with the failure families in `truth.json`, pair by pair. It prints one line per seed at the chosen threshold and a table with the mean ± standard deviation of pairwise precision, recall and F1, the number of groups and the number of predicted pairs per threshold. `--seeds`, `--days`, `--end` and `--plots` work as above (`--plots` writes `related-precision-recall.png`); `--detector` and `--threshold` are not used. `insights tune --related` prints the same table for the tuning seeds and names the threshold with the best mean F1:

```bash
insights tune --related --seeds 1,6,7,8,9
insights evaluate --related --seeds 2,3,4,5 --plots docs/img
```

`insights dispersion` measures how far the simulated hourly counts are from a Poisson distribution, as the ratio of variance to mean for the whole series and for the same hour of the week:

```bash
insights dispersion --seeds 2,3,4,5 --days 56
```

`--seeds`, `--days` and `--end` have the same meaning and defaults as in `insights evaluate`. [docs/statistics.md](docs/statistics.md) explains the statistics behind the detectors and the metrics.

## REST API

`insights serve` starts a JSON API over the stored results:

```bash
export INSIGHTS_API_KEY="<a random key of at least 32 characters>"
insights serve --host 127.0.0.1 --port 8000
```

| Option | Default | Meaning |
|---|---|---|
| `--host` | `127.0.0.1` | Address to listen on |
| `--port` | `8000` | Port to listen on |
| `--database` | `INSIGHTS_DATABASE_PATH` | DuckDB database file |

The service refuses to start without `INSIGHTS_API_KEY`, or with a key shorter than 32 characters. For a local demo only, `INSIGHTS_ALLOW_NO_AUTH=true` starts it without a key and logs a warning. Every `/api/v1` request needs the key in the `X-API-Key` header:

```bash
curl -H "X-API-Key: $INSIGHTS_API_KEY" \
  "http://127.0.0.1:8000/api/v1/anomalies?detector=zscore&limit=20"
```

| Method and path | Parameters | Response |
|---|---|---|
| `GET /api/v1/series` | `application`, `environment` (required); `from`, `to` (whole hours with an offset, at most 90 days apart; default the last 7 days of data); `detector` (default `zscore`) | Hourly error counts of one series and the anomalies of the detector in that period |
| `GET /api/v1/anomalies` | `detector`, `from`, `to` (all optional); `limit` from 1 to 500 (default 100) | Anomalies, newest first |
| `GET /api/v1/issues/{id}/related` | `method` (default `tfidf`) | The other issues of the issue's related group with their similarity, most similar first; an empty list when the issue has no group |
| `GET /health/live` | none | `{"status": "UP"}` while the process runs |
| `GET /health/ready` | none | `{"status": "UP"}` when the database can be opened and has its tables, otherwise `503` |

The health endpoints need no key. JSON fields use camelCase. Every error is an RFC 9457 problem detail (`application/problem+json`) with `type`, `title`, `status`, `detail` and `instance`, in the same style as TraceLite:

```json
{
  "type": "about:blank",
  "title": "Invalid request",
  "status": 400,
  "detail": "The request contains invalid fields.",
  "instance": "/api/v1/anomalies",
  "errors": [
    { "field": "limit", "message": "Input should be less than or equal to 500" }
  ]
}
```

A missing or wrong key gives `401` with a `WWW-Authenticate: ApiKey header="X-API-Key"` header, an unknown issue or series `404`, a missing or empty database `503`, and an unexpected failure `500` with the detail "An unexpected error occurred." Responses never contain stack traces or the rejected values. The API opens the database read-only for each request, so `insights detect` and `insights related` can update it between requests. The interactive OpenAPI page is at `/docs`.

## Dashboard

`insights serve` also serves a small dashboard at `http://127.0.0.1:8000/`. The pages are rendered on the server; only the charts use JavaScript ([Chart.js](https://www.chartjs.org/) 4.6.2 from cdnjs, pinned with a subresource integrity hash).

| Page | Content |
|---|---|
| `/` | For every application and environment, a line chart of hourly errors over the last 7 days of data with the anomalies of one detector (default `zscore`) marked as red triangles, a table of those anomalies, and the 20 most frequent issues |
| `/anomalies` | The 100 newest anomalies of all detectors: time, series, count, expected count, score and detector |
| `/issues/{id}` | Summary of one issue and its related issues with their similarity (`?method=tfidf` or `embeddings`) |

When `INSIGHTS_API_KEY` is set, the dashboard asks for the same key on a login form at `/login`. After a correct key the server stores a signed session cookie (`HttpOnly`, `SameSite=Lax`, valid for 8 hours); the cookie holds only a logged-in flag, never the key. "Log out" ends the session. Set `INSIGHTS_SESSION_SECRET` to keep sessions valid across restarts. In a local demo with `INSIGHTS_ALLOW_NO_AUTH=true` and no key, the pages open without a login. The session cookie does not open the REST API; API clients always send the `X-API-Key` header. Outside a local machine, run the service behind HTTPS so that the key and the cookie are not sent in clear text.

## Running with Docker

The image installs the package into a virtual environment in a multi-stage build, runs as a non-root user, checks `/health/live` as its health check and starts `insights serve` on port 8000.

The Compose file runs an offline demo. A one-shot `seed` service simulates 28 days of errors, loads them, runs spike detection and related-issue grouping into a named volume; the `insights` service then serves the API and dashboard from that volume. The seed step is skipped when the volume already holds a database.

```bash
cp .env.example .env
```

Set `INSIGHTS_API_KEY` and `INSIGHTS_SESSION_SECRET` in `.env` to random values of at least 32 characters, for example with `openssl rand -hex 32`. Then start the demo:

```bash
docker compose up --build --detach --wait insights
```

The service listens on `http://127.0.0.1:8000` (set `INSIGHTS_PORT` in the shell to use another port). Stop it with `docker compose down`, or with `docker compose down --volumes` to delete the demo data as well.

The CI workflow lints the Dockerfile with hadolint and the workflow with actionlint, builds the image, starts the Compose demo and checks that `/api/v1/anomalies` answers `200` with at least one anomaly when the key is sent, and `401` without it.
