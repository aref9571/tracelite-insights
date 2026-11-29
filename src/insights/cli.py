from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from uuid import UUID

import httpx
import numpy as np
import typer
import uvicorn

from insights import __version__
from insights.config import Settings, get_settings
from insights.detection.base import Detector, find_anomalies
from insights.detection.isolation import IsolationForestDetector
from insights.detection.seasonal import SeasonalRobust
from insights.detection.zscore import RollingZScore
from insights.domain import Issue
from insights.evaluation.dispersion import dispersion
from insights.evaluation.incidents import (
    Evaluation,
    GroundTruth,
    evaluate_detector,
    read_truth,
    threshold_sweep,
)
from insights.evaluation.pairs import (
    RELATED_F1_COLUMN,
    RELATED_SWEEP,
    RelatedEvaluation,
    best_related_row,
    issue_families,
    read_failure_families,
    related_rows,
    related_sweep,
    related_table,
)
from insights.evaluation.plots import (
    plot_precision_recall,
    plot_related_sweep,
    plot_series_with_alerts,
)
from insights.evaluation.report import (
    F1_COLUMN,
    ReportRow,
    best_row,
    format_summary,
    markdown_table,
    report_row,
    summarise,
)
from insights.loader import load_simulation
from insights.related import embeddings, tfidf
from insights.related.groups import group_similarities, issue_documents, related_groups
from insights.series import Series, event_period, hourly_counts
from insights.simulator.scenarios import MINIMUM_DAYS, default_catalogue
from insights.simulator.sender import (
    SENT_FILE,
    SenderError,
    TraceLiteSender,
    count_by_status,
    send_events,
)
from insights.simulator.traffic import simulate
from insights.simulator.truth import TRUTH_FILE, write_jsonl, write_simulation
from insights.store import Store
from insights.sync import sync
from insights.tracelite_client import TraceLiteClient, TraceLiteConnectionError, TraceLiteError
from insights.web.app import create_app
from insights.web.security import SecurityConfigurationError

app = typer.Typer(no_args_is_help=True)

DETECTORS: dict[str, Callable[[datetime], Detector]] = {
    "zscore": lambda start: RollingZScore(),
    "seasonal": lambda start: SeasonalRobust(),
    "isolation": IsolationForestDetector,
}
EVALUATION_END = datetime(2026, 10, 20)
SCORE_SWEEP = tuple(2.0 + 0.5 * step for step in range(13))
SWEEP_THRESHOLDS = {
    "zscore": SCORE_SWEEP,
    "seasonal": SCORE_SWEEP,
    "isolation": tuple(round(0.025 * step, 3) for step in range(13)),
}
CHOSEN_THRESHOLDS = {"zscore": 4.5, "seasonal": 4.5, "isolation": 0.225}
RELATED_METHODS = (tfidf.METHOD, embeddings.METHOD)
RELATED_THRESHOLDS = {tfidf.METHOD: 0.2, embeddings.METHOD: 0.6}
RELATED_PLOT_FILES = {
    tfidf.METHOD: "related-precision-recall.png",
    embeddings.METHOD: "related-precision-recall-embeddings.png",
}
SimilarityFunction = Callable[[Sequence[str]], np.ndarray]


@app.callback()
def main() -> None:
    pass


@app.command()
def version() -> None:
    typer.echo(__version__)


@app.command("simulate")
def simulate_command(
    seed: Annotated[int, typer.Option(help="Seed for all random choices.")] = 1,
    days: Annotated[
        int, typer.Option(min=MINIMUM_DAYS, help="Length of the simulated period in days.")
    ] = 28,
    out: Annotated[Path, typer.Option(help="Folder for the output files.")] = Path("data/sim-1"),
    end: Annotated[
        datetime | None,
        typer.Option(help="End of the simulated period in UTC. Defaults to the current hour."),
    ] = None,
    send: Annotated[
        bool, typer.Option("--send", help="Also send the events to a running TraceLite.")
    ] = False,
    tracelite_url: Annotated[
        str | None,
        typer.Option(help="TraceLite base URL. Defaults to INSIGHTS_TRACELITE_BASE_URL."),
    ] = None,
    max_rps: Annotated[
        int, typer.Option(min=1, help="Maximum requests per second when sending.")
    ] = 50,
) -> None:
    end_hour = start_of_hour(end.replace(tzinfo=UTC) if end else datetime.now(UTC))
    start = end_hour - timedelta(days=days)
    catalogue = default_catalogue(seed, start, end_hour)
    events = simulate(catalogue, start, end_hour, seed)
    write_simulation(out, catalogue, events, seed, start, end_hour)
    typer.echo(f"Wrote {len(events)} events and {len(catalogue.incidents)} incidents to {out}")
    if send:
        payloads = [event.payload() for event in events]
        send_to_tracelite(payloads, out, tracelite_url, max_rps)


@app.command("load")
def load_command(
    sim_dir: Annotated[Path, typer.Argument(help="Folder written by insights simulate.")],
    database: Annotated[
        Path | None,
        typer.Option(help="DuckDB database file. Defaults to INSIGHTS_DATABASE_PATH."),
    ] = None,
) -> None:
    database_path = database or get_settings().database_path
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with Store(database_path) as store:
        try:
            report = load_simulation(store, sim_dir, datetime.now(UTC))
        except (OSError, ValueError) as error:
            typer.echo(f"Error: cannot load {sim_dir}: {error}", err=True)
            raise typer.Exit(1) from error
    typer.echo(
        f"Loaded {report.events} events ({report.new_events} new) "
        f"in {report.issues} issues into {database_path}"
    )


@app.command("sync")
def sync_command(
    database: Annotated[
        Path | None,
        typer.Option(help="DuckDB database file. Defaults to INSIGHTS_DATABASE_PATH."),
    ] = None,
    tracelite_url: Annotated[
        str | None,
        typer.Option(help="TraceLite base URL. Defaults to INSIGHTS_TRACELITE_BASE_URL."),
    ] = None,
) -> None:
    settings = get_settings()
    if settings.tracelite_management_key is None:
        typer.echo("Error: INSIGHTS_TRACELITE_MANAGEMENT_KEY is not set", err=True)
        raise typer.Exit(1)
    base_url = tracelite_url or settings.tracelite_base_url
    database_path = database or settings.database_path
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with build_http_client(settings) as http_client, Store(database_path) as store:
        client = TraceLiteClient(base_url, settings.tracelite_management_key, http_client)
        try:
            report = sync(client, store, datetime.now(UTC))
        except (TraceLiteError, TraceLiteConnectionError) as error:
            typer.echo(f"Error: sync from {base_url} failed: {error}", err=True)
            raise typer.Exit(1) from error
    typer.echo(
        f"Synced {report.issues_seen} issues ({report.issues_read} read) and "
        f"{report.new_events} new events from {base_url} into {database_path} "
        f"in {report.duration_seconds:.1f} s"
    )


@app.command("detect")
def detect_command(
    detector: Annotated[
        str, typer.Option(help=f"Detector to run: {', '.join(DETECTORS)}.")
    ] = "zscore",
    threshold: Annotated[
        float, typer.Option(help="Score at or above which an hour is an anomaly.")
    ] = 4.0,
    database: Annotated[
        Path | None,
        typer.Option(help="DuckDB database file. Defaults to INSIGHTS_DATABASE_PATH."),
    ] = None,
) -> None:
    check_detector(detector)
    database_path = database or get_settings().database_path
    if not database_path.exists():
        typer.echo(f"Error: database {database_path} does not exist", err=True)
        raise typer.Exit(1)
    with Store(database_path) as store:
        store.create_schema()
        period = event_period(store)
        if period is None:
            typer.echo(f"No events in {database_path}; nothing to detect")
            return
        start, end = period
        series_list = hourly_counts(store, start, end)
        anomalies = find_anomalies(DETECTORS[detector](start), series_list, threshold)
        written = store.replace_anomalies(detector, anomalies)
    hours = (end - start) // timedelta(hours=1)
    typer.echo(
        f"Stored {written} {detector} anomalies at threshold {threshold:g} "
        f"from {len(series_list)} series of {hours} hours in {database_path}"
    )


@app.command("related")
def related_command(
    threshold: Annotated[
        float | None,
        typer.Option(
            min=0.0,
            max=1.0,
            help="Cosine similarity at or above which issues connect. "
            "Defaults to the tuned threshold of the method.",
        ),
    ] = None,
    method: Annotated[
        str, typer.Option(help=f"Similarity method: {', '.join(RELATED_METHODS)}.")
    ] = tfidf.METHOD,
    database: Annotated[
        Path | None,
        typer.Option(help="DuckDB database file. Defaults to INSIGHTS_DATABASE_PATH."),
    ] = None,
) -> None:
    check_related_method(method)
    if threshold is None:
        threshold = RELATED_THRESHOLDS[method]
    database_path = database or get_settings().database_path
    if not database_path.exists():
        typer.echo(f"Error: database {database_path} does not exist", err=True)
        raise typer.Exit(1)
    with Store(database_path) as store:
        store.create_schema()
        issues, documents = issue_documents(store)
        if not issues:
            typer.echo(f"No issues in {database_path}; nothing to compare")
            return
        similarity = similarity_function(method)(documents)
        groups = related_groups(issues, similarity, threshold, method)
        similarities = group_similarities(issues, similarity, groups)
        store.replace_related_groups(method, groups, similarities)
    grouped = sum(len(group.issue_ids) for group in groups)
    typer.echo(
        f"Stored {len(groups)} related groups with {grouped} of {len(issues)} issues "
        f"at threshold {threshold:g} in {database_path}"
    )


@app.command("evaluate")
def evaluate_command(
    seeds: Annotated[
        str, typer.Option(help="Comma-separated simulation seeds to evaluate on.")
    ] = "2,3,4,5",
    detector: Annotated[
        str, typer.Option(help=f"Detector to evaluate: {', '.join(DETECTORS)}.")
    ] = "zscore",
    threshold: Annotated[
        float, typer.Option(help="Score at or above which an hour is an anomaly.")
    ] = 4.0,
    days: Annotated[
        int, typer.Option(min=MINIMUM_DAYS, help="Length of each simulated period in days.")
    ] = 28,
    end: Annotated[
        datetime, typer.Option(help="End of each simulated period in UTC.")
    ] = EVALUATION_END,
    plots: Annotated[
        Path | None, typer.Option(help="Folder for the PNG plots; no plots are drawn without it.")
    ] = None,
    related: Annotated[
        bool, typer.Option("--related", help="Evaluate related-issue groups instead.")
    ] = False,
    method: Annotated[
        str, typer.Option(help=f"Similarity method for --related: {', '.join(RELATED_METHODS)}.")
    ] = tfidf.METHOD,
) -> None:
    check_detector(detector)
    check_related_method(method)
    try:
        seed_list = parse_seeds(seeds)
    except ValueError as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from error
    end_hour = start_of_hour(end.replace(tzinfo=UTC))
    if related:
        evaluate_related(seed_list, days, end_hour, plots, method)
        return
    simulations = [simulate_series(seed, days, end_hour) for seed in seed_list]
    evaluations = []
    for seed, (series_list, truth) in zip(seed_list, simulations, strict=True):
        evaluation = evaluate_detector(
            DETECTORS[detector](truth.start), series_list, truth, threshold
        )
        typer.echo(seed_summary(seed, evaluation))
        evaluations.append(evaluation)
    typer.echo("")
    typer.echo(markdown_table([report_row(detector, threshold, evaluations)]), nl=False)
    if plots is not None:
        write_plots(plots, detector, threshold, simulations)


@app.command("tune")
def tune_command(
    seeds: Annotated[
        str, typer.Option(help="Comma-separated simulation seeds to tune on.")
    ] = "1,6,7,8,9",
    detector: Annotated[
        str, typer.Option(help=f"Detector to tune: {', '.join(DETECTORS)}.")
    ] = "zscore",
    days: Annotated[
        int, typer.Option(min=MINIMUM_DAYS, help="Length of the simulated period in days.")
    ] = 28,
    end: Annotated[
        datetime, typer.Option(help="End of the simulated period in UTC.")
    ] = EVALUATION_END,
    related: Annotated[
        bool, typer.Option("--related", help="Tune the related-issue threshold instead.")
    ] = False,
    method: Annotated[
        str, typer.Option(help=f"Similarity method for --related: {', '.join(RELATED_METHODS)}.")
    ] = tfidf.METHOD,
) -> None:
    check_detector(detector)
    check_related_method(method)
    try:
        seed_list = parse_seeds(seeds)
    except ValueError as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from error
    end_hour = start_of_hour(end.replace(tzinfo=UTC))
    if related:
        tune_related(seed_list, days, end_hour, method)
        return
    simulations = [simulate_series(seed, days, end_hour) for seed in seed_list]
    rows = sweep_rows(detector, simulations)
    best = best_row(rows)
    typer.echo(markdown_table(rows), nl=False)
    typer.echo("")
    seed_text = ",".join(map(str, seed_list))
    typer.echo(
        f"Best mean F1 for {detector} on seeds {seed_text}: threshold {best.threshold:g} "
        f"(F1 {best.summaries[F1_COLUMN].mean:.2f})"
    )


@app.command("dispersion")
def dispersion_command(
    seeds: Annotated[
        str, typer.Option(help="Comma-separated simulation seeds to measure.")
    ] = "2,3,4,5",
    days: Annotated[
        int, typer.Option(min=MINIMUM_DAYS, help="Length of each simulated period in days.")
    ] = 28,
    end: Annotated[
        datetime, typer.Option(help="End of each simulated period in UTC.")
    ] = EVALUATION_END,
) -> None:
    try:
        seed_list = parse_seeds(seeds)
    except ValueError as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from error
    end_hour = start_of_hour(end.replace(tzinfo=UTC))
    measured: dict[tuple, list] = {}
    for seed in seed_list:
        series_list, truth = simulate_series(seed, days, end_hour)
        for series in series_list:
            measured.setdefault(series.key, []).append(dispersion(series, truth.incidents))
    typer.echo(dispersion_table(measured), nl=False)


@app.command("serve")
def serve_command(
    host: Annotated[str, typer.Option(help="Address to listen on.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(min=1, max=65535, help="Port to listen on.")] = 8000,
    database: Annotated[
        Path | None,
        typer.Option(help="DuckDB database file. Defaults to INSIGHTS_DATABASE_PATH."),
    ] = None,
) -> None:
    settings = get_settings()
    if database is not None:
        settings = settings.model_copy(update={"database_path": database})
    try:
        web_app = create_app(settings)
    except SecurityConfigurationError as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from error
    uvicorn.run(web_app, host=host, port=port)


def evaluate_related(
    seed_list: list[int], days: int, end_hour: datetime, plots: Path | None, method: str
) -> None:
    similarity = similarity_function(method)
    threshold = RELATED_THRESHOLDS[method]
    sweeps = []
    for seed in seed_list:
        sweep = simulate_related_sweep(seed, days, end_hour, similarity, method)
        typer.echo(related_seed_summary(seed, sweep, threshold))
        sweeps.append(sweep)
    rows = related_rows(sweeps)
    typer.echo("")
    typer.echo(related_table(rows), nl=False)
    if plots is not None:
        path = plots / RELATED_PLOT_FILES[method]
        plot_related_sweep(rows, threshold, path)
        typer.echo(f"Wrote {path}")


def tune_related(seed_list: list[int], days: int, end_hour: datetime, method: str) -> None:
    similarity = similarity_function(method)
    rows = related_rows(
        [simulate_related_sweep(seed, days, end_hour, similarity, method) for seed in seed_list]
    )
    best = best_related_row(rows)
    typer.echo(related_table(rows), nl=False)
    typer.echo("")
    seed_text = ",".join(map(str, seed_list))
    typer.echo(
        f"Best mean F1 for related issues on seeds {seed_text}: threshold {best.threshold:g} "
        f"(F1 {best.summaries[RELATED_F1_COLUMN].mean:.2f})"
    )


def related_seed_summary(seed: int, sweep: list[RelatedEvaluation], threshold: float) -> str:
    chosen = next(point for point in sweep if point.threshold == threshold)
    pairs = chosen.pairs
    related_count = pairs.true_positives + pairs.false_negatives
    return (
        f"Seed {seed} at threshold {threshold:g}: precision {pairs.precision:.2f}, "
        f"recall {pairs.recall:.2f}, F1 {pairs.f1:.2f}, "
        f"{pairs.true_positives} of {related_count} related pairs found, "
        f"{pairs.false_positives} wrong pairs in {chosen.groups} groups"
    )


def dispersion_table(measured: dict[tuple, list]) -> str:
    lines = [
        "| Series | Errors/hour outside incidents | Variance/mean, whole series "
        "| Variance/mean, same hour of the week |",
        "|:--|--:|--:|--:|",
    ]
    for key in sorted(measured):
        results = measured[key]
        cells = [
            format_summary(summarise([getattr(result, name) for result in results]))
            for name in ("mean_count", "whole_series_ratio", "same_hour_ratio")
        ]
        lines.append(f"| {' / '.join(key)} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def check_related_method(name: str) -> None:
    if name not in RELATED_METHODS:
        typer.echo(
            f"Error: unknown method {name!r}; choose one of: {', '.join(RELATED_METHODS)}",
            err=True,
        )
        raise typer.Exit(1)


def similarity_function(method: str) -> SimilarityFunction:
    if method == tfidf.METHOD:
        return tfidf.similarity_matrix
    try:
        model = embeddings.load_model()
    except embeddings.EmbeddingError as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from error
    return lambda documents: embeddings.similarity_matrix(documents, model)


def check_detector(name: str) -> None:
    if name not in DETECTORS:
        typer.echo(
            f"Error: unknown detector {name!r}; choose one of: {', '.join(DETECTORS)}",
            err=True,
        )
        raise typer.Exit(1)


def parse_seeds(text: str) -> list[int]:
    parts = [part.strip() for part in text.split(",")]
    if not all(part.isdigit() for part in parts):
        raise ValueError(f"seeds must be comma-separated whole numbers, got {text!r}")
    seeds = [int(part) for part in parts]
    if len(set(seeds)) != len(seeds):
        raise ValueError(f"seeds contain a seed twice: {text!r}")
    return seeds


def sweep_rows(
    detector: str, simulations: list[tuple[list[Series], GroundTruth]]
) -> list[ReportRow]:
    thresholds = SWEEP_THRESHOLDS[detector]
    evaluations = {threshold: [] for threshold in thresholds}
    for series_list, truth in simulations:
        sweep = threshold_sweep(DETECTORS[detector](truth.start), series_list, truth, thresholds)
        for point in sweep:
            evaluations[point.threshold].append(point.evaluation)
    return [report_row(detector, threshold, evaluations[threshold]) for threshold in evaluations]


def write_plots(
    folder: Path,
    detector: str,
    threshold: float,
    simulations: list[tuple[list[Series], GroundTruth]],
) -> None:
    series_list, truth = simulations[0]
    series = busiest_series(series_list, truth)
    alerts = DETECTORS[detector](truth.start).alerts(series.counts, threshold)
    series_path = folder / f"series-alerts-{detector}.png"
    plot_series_with_alerts(series, alerts, truth.incidents, series_path)
    sweeps = {name: sweep_rows(name, simulations) for name in DETECTORS}
    curve_path = folder / "precision-recall.png"
    plot_precision_recall(sweeps, CHOSEN_THRESHOLDS, curve_path)
    typer.echo(f"Wrote {series_path} and {curve_path}")


def busiest_series(series_list: list[Series], truth: GroundTruth) -> Series:
    def incident_count(series: Series) -> int:
        return sum(1 for incident in truth.incidents if incident.series_key == series.key)

    return max(series_list, key=incident_count)


def simulate_series(seed: int, days: int, end: datetime) -> tuple[list[Series], GroundTruth]:
    start = end - timedelta(days=days)
    catalogue = default_catalogue(seed, start, end)
    events = simulate(catalogue, start, end, seed)
    with TemporaryDirectory() as work_dir:
        sim_dir = Path(work_dir) / "sim"
        write_simulation(sim_dir, catalogue, events, seed, start, end)
        truth = read_truth(sim_dir / TRUTH_FILE)
        with Store(Path(work_dir) / "insights.duckdb") as store:
            load_simulation(store, sim_dir, datetime.now(UTC))
            series_list = hourly_counts(store, truth.start, truth.end)
    return series_list, truth


def simulate_related_sweep(
    seed: int, days: int, end: datetime, similarity: SimilarityFunction, method: str
) -> list[RelatedEvaluation]:
    issues, documents, families = simulate_issue_documents(seed, days, end)
    return related_sweep(issues, similarity(documents), families, RELATED_SWEEP, method)


def simulate_issue_documents(
    seed: int, days: int, end: datetime
) -> tuple[list[Issue], list[str], dict[UUID, set[str]]]:
    start = end - timedelta(days=days)
    catalogue = default_catalogue(seed, start, end)
    events = simulate(catalogue, start, end, seed)
    with TemporaryDirectory() as work_dir:
        sim_dir = Path(work_dir) / "sim"
        write_simulation(sim_dir, catalogue, events, seed, start, end)
        failure_families = read_failure_families(sim_dir / TRUTH_FILE)
        with Store(Path(work_dir) / "insights.duckdb") as store:
            load_simulation(store, sim_dir, datetime.now(UTC))
            issues, documents = issue_documents(store)
            issue_failures = store.issue_failure_ids()
    return issues, documents, issue_families(issue_failures, failure_families)


def seed_summary(seed: int, evaluation: Evaluation) -> str:
    hours = evaluation.hours
    incidents = evaluation.incidents
    return (
        f"Seed {seed}: precision {hours.precision:.2f}, recall {hours.recall:.2f}, "
        f"F1 {hours.f1:.2f}, {incidents.detected} of {incidents.incidents} incidents detected, "
        f"{incidents.false_alerts} false alerts in {incidents.monitored_hours} monitored hours"
    )


def send_to_tracelite(
    payloads: list[dict[str, str]], out: Path, tracelite_url: str | None, max_rps: int
) -> None:
    settings = get_settings()
    base_url = tracelite_url or settings.tracelite_base_url
    with build_http_client(settings) as client:
        sender = TraceLiteSender(base_url, settings.tracelite_ingestion_keys, client, max_rps)
        try:
            outcomes = send_events(sender, payloads, datetime.now(UTC))
        except SenderError as error:
            typer.echo(f"Error: {error}", err=True)
            raise typer.Exit(1) from error
    write_jsonl(out / SENT_FILE, (outcome.row() for outcome in outcomes))
    counts = count_by_status(outcomes)
    summary = ", ".join(f"{count} {status}" for status, count in counts.items())
    typer.echo(f"Sent to {base_url}: {summary}")


def build_http_client(settings: Settings) -> httpx.Client:
    return httpx.Client(timeout=settings.request_timeout_seconds)


def start_of_hour(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)
