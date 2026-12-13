"""Statistics: client.statistics.* query parameters and errors, `unitlab statistics`.

Contract: nbackend api/v1/sdk/statistics_views.py (routes and their
parameters) and statistics/query.parse_query (period, scope, filters);
docs/sdk-additions-3-2-2.md "Statistics". Routes are mocked.
"""

import csv
import io
import json
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

import unitlab
from unitlab import UnitlabClient
from unitlab.cli import app, main
from unitlab.resources.projects import Project

runner = CliRunner()
STATS = "/api/sdk/statistics/"
PROJECT_ID = "11111111-1111-1111-1111-111111111111"
OTHER_ID = "22222222-2222-2222-2222-222222222222"
PLAN = {
    "detail": "Statistics are part of the Pro plan.",
    "code": "statistics_plan_required",
}


def stats_client(answer=None):
    """A client answering every request with ``answer``; returns (client, seen)."""
    seen = []

    def handler(request):
        seen.append((request.url.path, dict(request.url.params)))
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer or {"ok": True})

    client = UnitlabClient(api_key="key", api_url="http://testserver")
    client._api.client.close()
    client._api.client = httpx.Client(
        base_url="http://testserver", transport=httpx.MockTransport(handler)
    )
    return client, seen


def test_catalog_reads_the_catalog_route():
    client, seen = stats_client({"metrics": [{"key": "submissions"}]})

    assert client.statistics.catalog() == {"metrics": [{"key": "submissions"}]}
    assert seen == [(STATS + "catalog/", {})]
    client.close()


def test_overview_sends_the_period_projects_and_filters_as_the_server_names_them():
    client, seen = stats_client()
    project = Project("p2", "Cams", {"pk": "p2"}, client)

    client.statistics.overview(
        "p1",
        start=date(2026, 12, 1),
        end="2026-12-10T08:00:00",
        compare=True,
        tz="Asia/Tashkent",
        member_ids=["m1", "m2"],
        include_deleted=False,
        sources=None,
    )
    client.statistics.overview([project, "p3"], scope="own")
    client.statistics.overview()

    assert seen == [
        (
            STATS + "overview/",
            {
                "project_ids": "p1",
                "from": "2026-12-01",
                "to": "2026-12-10",
                "compare": "true",
                "tz": "Asia/Tashkent",
                "member_ids": "m1,m2",
                "include_deleted": "false",
            },
        ),
        (STATS + "overview/", {"project_ids": "p2,p3", "scope": "own"}),
        (STATS + "overview/", {}),
    ]
    client.close()


def test_trend_people_projects_and_me_use_their_routes_and_parameters():
    client, seen = stats_client()

    client.statistics.trend(
        all_time=True, keys=["submissions", "approvals"], granularity="week"
    )
    client.statistics.trend(keys="submissions")
    client.statistics.people(
        "p1", sort="approvals", direction="asc", offset=200, limit=200
    )
    client.statistics.projects(start="2026-11-01", end="2026-11-30", limit=10)
    client.statistics.me("p1", start="2026-12-01", end="2026-12-10")

    assert seen == [
        (
            STATS + "trend/",
            {
                "all_time": "true",
                "keys": "submissions,approvals",
                "granularity": "week",
            },
        ),
        (STATS + "trend/", {"keys": "submissions"}),
        (
            STATS + "people/",
            {
                "project_ids": "p1",
                "sort": "approvals",
                "direction": "asc",
                "offset": "200",
                "limit": "200",
            },
        ),
        (
            STATS + "projects/",
            {"from": "2026-11-01", "to": "2026-11-30", "limit": "10"},
        ),
        (
            STATS + "me/",
            {"project_ids": "p1", "from": "2026-12-01", "to": "2026-12-10"},
        ),
    ]
    client.close()


def test_an_unknown_filter_is_refused_before_any_request():
    # The server ignores unknown parameters: a typo would read unfiltered numbers.
    client, seen = stats_client()

    with pytest.raises(TypeError, match="project_id"):
        client.statistics.people(project_id="p1")

    assert seen == []
    client.close()


@pytest.mark.parametrize("method", ["overview", "trend", "people", "projects", "me"])
def test_a_workspace_without_the_plan_gets_the_subscription_error(method):
    client, _seen = stats_client(httpx.Response(403, json=PLAN))

    with pytest.raises(unitlab.SubscriptionError, match="Pro plan") as error:
        getattr(client.statistics, method)()

    assert error.value.code == "statistics_plan_required"
    client.close()


def test_team_numbers_without_the_permission_are_permission_denied():
    refused = {
        "detail": "Team statistics need the view_team_statistics permission.",
        "code": "permission_denied",
    }
    client, _seen = stats_client(httpx.Response(403, json=refused))

    with pytest.raises(unitlab.PermissionDeniedError, match="view_team_statistics"):
        client.statistics.people()
    client.close()


# --- CLI ---

ENVELOPE = {
    "as_of": "2026-12-13T10:00:00Z",
    "tz": "UTC",
    "scope": "team",
    "period": {"from": "2026-12-01", "to": "2026-12-10", "granularity": "day"},
}
OVERVIEW = {
    **ENVELOPE,
    "metrics": {
        "items_completed": {"value": 42, "unit": "count"},
        "active_time": {"value": 3600, "unit": "seconds"},
        "first_pass_rate": {"value": None, "unit": "percent"},
    },
    "previous": {"items_completed": {"value": 30, "unit": "count"}},
}


def stats_cli(monkeypatch, **answers):
    """Stub client.statistics; returns the (method, kwargs) calls it got."""
    calls = []

    def method(name):
        def read(**kwargs):
            calls.append((name, kwargs))
            answer = answers[name]
            return answer(**kwargs) if callable(answer) else answer

        return read

    statistics = SimpleNamespace(**{name: method(name) for name in answers})
    client = SimpleNamespace(statistics=statistics)
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    return calls


def test_cli_overview_passes_the_period_and_prints_metrics_with_the_period_before(
    monkeypatch,
):
    calls = stats_cli(monkeypatch, overview=OVERVIEW)

    result = runner.invoke(
        app,
        [
            "statistics",
            "overview",
            "--project",
            PROJECT_ID,
            "--project",
            OTHER_ID,
            "--from",
            "2026-12-01",
            "--to",
            "2026-12-10",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls == [
        (
            "overview",
            {
                "project": [PROJECT_ID, OTHER_ID],
                "start": "2026-12-01",
                "end": "2026-12-10",
                "all_time": False,
                "compare": True,
            },
        )
    ]
    period, header, *rows = result.stdout.splitlines()
    assert period == "2026-12-01 to 2026-12-10, UTC"
    assert header.split() == ["metric", "value", "unit", "previous"]
    assert rows[0].split() == ["items_completed", "42", "30"]
    assert rows[1].split() == ["active_time", "3600", "seconds"]
    assert rows[2].split() == ["first_pass_rate", "-", "percent"]


def test_cli_me_with_all_time_and_csv(monkeypatch):
    calls = stats_cli(monkeypatch, me=OVERVIEW)

    result = runner.invoke(app, ["statistics", "me", "--all-time", "--csv"])

    assert result.exit_code == 0, result.output
    assert calls == [
        ("me", {"project": None, "start": None, "end": None, "all_time": True})
    ]
    assert list(csv.reader(io.StringIO(result.stdout))) == [
        ["metric", "value", "unit", "previous"],
        ["items_completed", "42", "count", "30"],
        ["active_time", "3600", "seconds", ""],
        ["first_pass_rate", "", "percent", ""],
    ]


def test_cli_people_reads_every_page_and_csv_neutralises_formula_cells(monkeypatch):
    members = [
        {"member_id": f"m{n}", "name": f"Member {n}", "submissions": n}
        for n in range(250)
    ]
    members[0]["name"] = '=HYPERLINK("http://x","y")'
    members[1]["email"] = "@ann"

    def people(offset, limit, **_query):
        rows = members[offset : offset + limit]
        return {**ENVELOPE, "count": 250, "offset": offset, "results": rows}

    calls = stats_cli(monkeypatch, people=people)

    result = runner.invoke(app, ["statistics", "people", "--csv"])

    assert result.exit_code == 0, result.output
    assert [(call[1]["offset"], call[1]["limit"]) for call in calls] == [
        (0, 200),
        (200, 200),
    ]
    lines = list(csv.reader(io.StringIO(result.stdout)))
    assert lines[0] == ["member_id", "name", "submissions", "email"]
    assert len(lines) == 251
    assert lines[1][1] == '\'=HYPERLINK("http://x","y")'
    assert lines[2][3] == "'@ann"


def test_cli_projects_table_and_json_hold_every_row(monkeypatch):
    rows = [
        {"project_id": "p1", "name": "Traffic cams", "items_completed": 12},
        {"project_id": "p2", "name": "Drone", "backlog": 3},
    ]
    answer = {**ENVELOPE, "count": 2, "offset": 0, "limit": 200, "results": rows}
    stats_cli(monkeypatch, projects=answer)

    table = runner.invoke(app, ["statistics", "projects"])
    as_json = runner.invoke(app, ["statistics", "projects", "--json"])

    assert (table.exit_code, as_json.exit_code) == (0, 0), table.output
    _period, header, first, second = table.stdout.splitlines()
    assert header.split()[:3] == ["name", "items_completed", "progress"]
    assert first.split()[:4] == ["Traffic", "cams", "12", "-"]
    assert second.split()[:2] == ["Drone", "-"]
    assert json.loads(as_json.stdout)["results"] == rows


def test_cli_trend_prints_one_line_per_bucket(monkeypatch):
    answer = {
        **ENVELOPE,
        "buckets": ["2026-12-01", "2026-12-02"],
        "series": {"submissions": [3, 5], "approvals": [1, 0]},
    }
    stats_cli(monkeypatch, trend=answer)

    result = runner.invoke(app, ["statistics", "trend", "--csv"])

    assert result.exit_code == 0, result.output
    assert list(csv.reader(io.StringIO(result.stdout))) == [
        ["bucket", "submissions", "approvals"],
        ["2026-12-01", "3", "1"],
        ["2026-12-02", "5", "0"],
    ]


def test_cli_json_and_csv_together_are_refused(monkeypatch):
    calls = stats_cli(monkeypatch, overview=OVERVIEW)

    result = runner.invoke(app, ["statistics", "overview", "--json", "--csv"])

    assert result.exit_code != 0
    assert calls == []


def test_cli_plan_error_is_one_error_line(monkeypatch, capsys):
    def refused(**_kwargs):
        raise unitlab.SubscriptionError(
            "Statistics are part of the Pro plan.", code="statistics_plan_required"
        )

    stats_cli(monkeypatch, people=refused)
    monkeypatch.setattr("sys.argv", ["unitlab", "statistics", "people"])

    with pytest.raises(SystemExit) as exited:
        main()

    assert exited.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "Error: Statistics are part of the Pro plan.\n"
