import pytest
from typer.testing import CliRunner

from insights.cli import app as cli_app


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    folder = tmp_path_factory.mktemp("web")
    path = folder / "insights.duckdb"
    commands = [
        ["simulate", "--days", "14", "--end", "2026-10-20T00:00:00", "--out", str(folder / "sim")],
        ["load", str(folder / "sim"), "--database", str(path)],
        ["detect", "--threshold", "2.5", "--database", str(path)],
        ["related", "--database", str(path)],
    ]
    for command in commands:
        assert CliRunner().invoke(cli_app, command).exit_code == 0
    return path
