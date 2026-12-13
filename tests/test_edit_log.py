"""Edit log: project.edit_log() paging and filters, `unitlab project edit-log`.

Contract: nbackend docs/statistics-edit-log.md ("SDK API", "SDK and CLI",
row shape under "Data"). Routes are mocked; the server is built from the
same spec.
"""

import csv
import io
import json
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

import unitlab
from unitlab import UnitlabClient
from unitlab.cli import app, main
from unitlab.exceptions import ValidationError
from unitlab.resources.projects import Project, ProjectClass

runner = CliRunner()
PROJECT_ID = "11111111-1111-1111-1111-111111111111"
EDIT_LOG = "/api/sdk/statistics/edit-log/"
# One save as the server answers it: 6 Cars deleted, 1 Person created, 2 Cars
# edited, plus 2 created objects without a class (in totals only).
ROW = {
    "id": 41,
    "at": "2026-12-10T14:03:27Z",
    "member": {"id": "m1", "name": "Ann Smith", "avatar": None},
    "source": "editor",
    "project_id": "p1",
    "item": {
        "id": "d1",
        "kind": "datasource",
        "name": "cam-04.jpg",
        "generic_type": "img",
        "thumbnail": None,
        "deleted": False,
    },
    "version": 7,
    "history_id": "h1",
    "stage": {"client_id": "annotate-1", "name": "Annotate", "type": "annotate"},
    "totals": {"created": 3, "edited": 2, "deleted": 6},
    "classes": [
        {
            "value": 0,
            "name": "Car",
            "color": "#e6194b",
            "created": 0,
            "edited": 2,
            "deleted": 6,
            "class_deleted": False,
        },
        {
            "value": 2,
            "name": "Person",
            "color": "#4363d8",
            "created": 1,
            "edited": 0,
            "deleted": 0,
            "class_deleted": False,
        },
    ],
}


def row(row_id, **extra):
    return {**ROW, "id": row_id, **extra}


def edit_log_client(routes):
    """A client whose answers come from ``routes[path]`` lists, in order.

    Returns (client, project, seen); ``seen`` holds (path, query params).
    """
    queues = {path: list(answers) for path, answers in routes.items()}
    seen = []

    def handler(request):
        seen.append((request.url.path, dict(request.url.params)))
        return queues[request.url.path].pop(0)

    client = UnitlabClient(api_key="key", api_url="http://testserver")
    client._api.client.close()
    client._api.client = httpx.Client(
        base_url="http://testserver", transport=httpx.MockTransport(handler)
    )
    return client, Project("p1", "Traffic cams", {"pk": "p1"}, client), seen


def page(rows, next_cursor=None):
    return httpx.Response(200, json={"results": rows, "next": next_cursor})


def test_edit_log_iterates_every_page_with_the_period_and_filters():
    client, project, seen = edit_log_client(
        {EDIT_LOG: [page([row(3), row(2)], "c2"), page([row(1)])]}
    )

    rows = project.edit_log(
        start="2026-12-01",
        end="2026-12-10",
        action="deleted",
        source="api_key",
    )

    assert seen == []  # pages are read as the caller iterates
    assert [item["id"] for item in rows] == [3, 2, 1]
    first = {
        "project_id": "p1",
        "from": "2026-12-01",
        "to": "2026-12-10",
        "action": "deleted",
        "sources": "api_key",
        "limit": "200",
    }
    assert seen == [(EDIT_LOG, first), (EDIT_LOG, {**first, "cursor": "c2"})]
    client.close()


def test_all_time_and_limit_stop_after_n_rows():
    client, project, seen = edit_log_client(
        {EDIT_LOG: [page([row(i) for i in range(200)], "c2"), page([row(9)], "c3")]}
    )

    rows = list(project.edit_log(all_time=True, limit=201))

    assert len(rows) == 201
    assert [params["limit"] for _path, params in seen] == ["200", "1"]
    assert seen[0][1]["all_time"] == "true"
    assert "from" not in seen[0][1]
    client.close()


def test_limit_smaller_than_a_page_makes_one_request():
    client, project, seen = edit_log_client({EDIT_LOG: [page([row(2)], "c2")]})

    assert [item["id"] for item in project.edit_log(limit=1)] == [2]
    assert len(seen) == 1
    assert seen[0][1]["limit"] == "1"
    client.close()


def test_a_class_name_goes_to_the_server_with_no_classes_read():
    # The server resolves it (any case, MCP's rule): reading the classes here
    # needed view_ontology on top of Statistics.
    client, project, seen = edit_log_client({EDIT_LOG: [page([])]})

    list(project.edit_log(class_name="person"))

    assert seen == [
        (EDIT_LOG, {"project_id": "p1", "class_name": "person", "limit": "200"})
    ]
    client.close()


def test_an_unknown_class_name_is_the_servers_validation_error():
    unknown = httpx.Response(
        400,
        json={
            "class_name": [
                "No class of this project is named 'Truck'. Its classes: Car, Person."
            ]
        },
    )
    client, project, seen = edit_log_client({EDIT_LOG: [unknown]})

    with pytest.raises(ValidationError, match="Its classes: Car, Person"):
        list(project.edit_log(class_name="Truck"))

    assert [path for path, _params in seen] == [EDIT_LOG]
    client.close()


def test_a_value_or_a_class_handle_is_sent_as_the_value():
    client, project, seen = edit_log_client({EDIT_LOG: [page([]), page([])]})

    list(project.edit_log(class_name=1))
    polygon = ProjectClass(value=1, name="Car", markup_type="polygon")
    list(project.edit_log(class_name=polygon))
    elsewhere = ProjectClass(value=1, name="Car", markup_type="bbox", _project_id="p2")
    with pytest.raises(ValueError, match="belongs to project p2"):
        project.edit_log(class_name=elsewhere)

    assert [params.get("class_value") for _path, params in seen] == ["1", "1"]
    assert all("class_name" not in params for _path, params in seen)
    client.close()


def test_a_member_email_goes_to_the_server_and_an_id_as_it_is():
    client, project, seen = edit_log_client({EDIT_LOG: [page([]), page([])]})

    list(project.edit_log(member="Annotator@example.com"))
    list(project.edit_log(member="m7"))

    # No People read: the server finds the member by email.
    assert seen == [
        (
            EDIT_LOG,
            {
                "project_id": "p1",
                "member_email": "Annotator@example.com",
                "limit": "200",
            },
        ),
        (EDIT_LOG, {"project_id": "p1", "member_ids": "m7", "limit": "200"}),
    ]
    client.close()


def test_an_unknown_email_is_the_servers_validation_error():
    unknown = httpx.Response(
        400,
        json={"member_email": ["No current member has the email nobody@example.com."]},
    )
    client, project, _seen = edit_log_client({EDIT_LOG: [unknown]})

    with pytest.raises(ValidationError, match=r"nobody@example\.com"):
        list(project.edit_log(member="nobody@example.com"))
    client.close()


def test_a_workspace_without_the_plan_gets_the_subscription_error():
    plan = {
        "detail": "Statistics are part of the Pro plan.",
        "code": "statistics_plan_required",
    }
    client, project, _seen = edit_log_client(
        {EDIT_LOG: [httpx.Response(403, json=plan)]}
    )

    with pytest.raises(unitlab.SubscriptionError, match="Pro plan") as error:
        list(project.edit_log())

    assert error.value.code == "statistics_plan_required"
    client.close()


def test_an_old_server_without_the_route_says_so():
    client, project, _seen = edit_log_client(
        {EDIT_LOG: [httpx.Response(404, text="<html>Not Found</html>")]}
    )

    with pytest.raises(unitlab.UnitlabError) as error:
        list(project.edit_log())

    assert error.value.code == "edit_log_unsupported"
    client.close()


# --- CLI ---


def edit_log_cli(monkeypatch, rows):
    """Stub the project the CLI reads; returns the edit_log kwargs it got."""
    calls = []

    def edit_log(**kwargs):
        calls.append(kwargs)
        return iter(rows)

    def classes():
        raise AssertionError("the CLI reads no classes for --class")

    project = SimpleNamespace(edit_log=edit_log, classes=classes)
    client = SimpleNamespace(projects=SimpleNamespace(get=lambda _pk: project))
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    return calls


GONE = row(
    40,
    at="2026-12-09T08:00:00Z",
    member=None,
    source="mcp",
    item={"id": "d9", "name": None, "deleted": True},
    stage=None,
    version=None,
    totals={"created": 0, "edited": 0, "deleted": 0},
    classes=[],
)


def test_cli_table_shows_time_member_file_stage_via_and_changes(monkeypatch):
    edit_log_cli(monkeypatch, [ROW, GONE])

    result = runner.invoke(app, ["project", "edit-log", PROJECT_ID])

    assert result.exit_code == 0, result.stdout
    header, first, second = result.stdout.splitlines()
    assert header.split() == [
        "time",
        "(UTC)",
        "member",
        "file",
        "stage",
        "via",
        "changes",
    ]
    assert first.startswith("2026-12-10 14:03  Ann Smith")
    assert "cam-04.jpg" in first
    assert "Annotate" in first
    assert first.endswith("Editor   Car -6, Person +1, unclassified +2, Car ~2")
    assert "Former member" in second
    assert "Deleted file" in second
    assert second.endswith("MCP      -")


def test_cli_passes_every_filter(monkeypatch):
    calls = edit_log_cli(monkeypatch, [])

    result = runner.invoke(
        app,
        [
            "project",
            "edit-log",
            PROJECT_ID,
            "--from",
            "2026-12-01",
            "--to",
            "2026-12-10",
            "--member",
            "annotator@example.com",
            "--action",
            "deleted",
            "--class",
            "Car",
            "--source",
            "api_key",
            "--limit",
            "20",
        ],
    )
    all_time = runner.invoke(app, ["project", "edit-log", PROJECT_ID, "--all-time"])

    assert (result.exit_code, all_time.exit_code) == (0, 0), result.output
    assert calls[0] == {
        "start": "2026-12-01",
        "end": "2026-12-10",
        "all_time": False,
        "member": "annotator@example.com",
        "action": "deleted",
        "class_name": "Car",
        "source": "api_key",
        "limit": 20,
    }
    assert calls[1]["all_time"] is True


def test_cli_class_goes_as_typed(monkeypatch):
    # The server reads digits as the class value (str.isdecimal: "²" is a
    # digit int() refuses, so it stays a name) and anything else as a name.
    calls = edit_log_cli(monkeypatch, [])

    for typed in ("2", "²", "car"):
        result = runner.invoke(
            app, ["project", "edit-log", PROJECT_ID, "--class", typed]
        )
        assert result.exit_code == 0, result.output

    assert [call["class_name"] for call in calls] == ["2", "²", "car"]


def test_cli_a_refused_first_page_is_one_error_line(monkeypatch, capsys):
    # The header waits for the first page: an unknown --member is main()'s
    # one "Error:" line on stderr, nothing on stdout.
    def refused():
        raise ValidationError("No current member has the email nobody@example.com.")
        yield

    calls = []

    def edit_log(**kwargs):
        calls.append(kwargs)
        return refused()

    project = SimpleNamespace(edit_log=edit_log)
    client = SimpleNamespace(projects=SimpleNamespace(get=lambda _pk: project))
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    for output in ([], ["--csv"], ["--json"]):
        argv = [
            "unitlab",
            "project",
            "edit-log",
            PROJECT_ID,
            "--member",
            "nobody@example.com",
        ]
        monkeypatch.setattr("sys.argv", [*argv, *output])

        with pytest.raises(SystemExit) as exited:
            main()

        assert exited.value.code == 1
        out, err = capsys.readouterr()
        assert out == ""
        assert err == "Error: No current member has the email nobody@example.com.\n"
    assert len(calls) == 3


def test_cli_csv_neutralises_formula_cells(monkeypatch):
    # As the server's CSV export (exports.safe_cell): names are user-written.
    edit_log_cli(
        monkeypatch,
        [
            row(
                42,
                member={"id": "m2", "name": "@admin", "avatar": None},
                item={"id": "d2", "name": '=HYPERLINK("http://x","y")'},
                classes=[{**ROW["classes"][0], "name": "-Car"}],
                totals={"created": 0, "edited": 2, "deleted": 6},
            )
        ],
    )

    result = runner.invoke(app, ["project", "edit-log", PROJECT_ID, "--csv"])

    assert result.exit_code == 0, result.output
    (line,) = list(csv.reader(io.StringIO(result.stdout)))[1:]
    assert line[1] == "'@admin"
    assert line[5] == '\'=HYPERLINK("http://x","y")'
    assert line[9] == "'-Car"
    assert line[10:] == ["0", "2", "6"]


def test_cli_csv_has_one_line_per_class_and_the_classless_remainder(monkeypatch):
    edit_log_cli(monkeypatch, [ROW, GONE])

    result = runner.invoke(app, ["project", "edit-log", PROJECT_ID, "--csv"])

    assert result.exit_code == 0, result.stdout
    lines = result.stdout.splitlines()
    assert lines[0] == (
        "occurred_at,member,source,project_id,item_id,item_name,version,stage,"
        "stage_type,class,created,edited,deleted"
    )
    save = "2026-12-10T14:03:27Z,Ann Smith,editor,p1,d1,cam-04.jpg,7,Annotate,annotate"
    assert lines[1:] == [
        f"{save},Car,0,2,6",
        f"{save},Person,1,0,0",
        f"{save},,2,0,0",
        "2026-12-09T08:00:00Z,Former member,mcp,p1,d9,Deleted file,,,,,0,0,0",
    ]


def test_cli_json_prints_the_rows_and_bad_options_exit_2(monkeypatch):
    edit_log_cli(monkeypatch, [ROW])

    as_json = runner.invoke(app, ["project", "edit-log", PROJECT_ID, "--json"])
    both = runner.invoke(app, ["project", "edit-log", PROJECT_ID, "--json", "--csv"])
    action = runner.invoke(
        app, ["project", "edit-log", PROJECT_ID, "--action", "moved"]
    )
    source = runner.invoke(app, ["project", "edit-log", PROJECT_ID, "--source", "web"])
    limit = runner.invoke(app, ["project", "edit-log", PROJECT_ID, "--limit", "0"])

    assert as_json.exit_code == 0
    assert json.loads(as_json.stdout) == [ROW]
    assert [both.exit_code, action.exit_code, source.exit_code, limit.exit_code] == [
        2,
        2,
        2,
        2,
    ]
    assert "edit-log" in runner.invoke(app, ["project", "--help"]).stdout
