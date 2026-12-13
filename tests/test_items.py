"""Item filters and bulk actions (nbackend docs/sdk-additions-3-2-2.md).

Routes are mocked; the server side (Data page parity, who may act, the cap,
delete's confirm) is pinned by nbackend
api/v1/sdk/tests/test_data_unit_filters.py.
"""

import json

import httpx
import pytest
from typer.testing import CliRunner

from unitlab import UnitlabClient, UnitlabError
from unitlab.cli import app
from unitlab.exceptions import PermissionDeniedError, ValidationError
from unitlab.resources import projects as projects_module
from unitlab.resources.projects import DataUnit, Project

runner = CliRunner()
PROJECT_ID = "33333333-3333-3333-3333-333333333333"
UNIT_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
UNIT_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
GROUP = "cccccccc-cccc-cccc-cccc-cccccccccccc"
USER_ID = "22222222-2222-2222-2222-222222222222"
UNITS_PATH = f"/api/sdk/projects/{PROJECT_ID}/data-units/"
ACTIONS_PATH = f"{UNITS_PATH}actions/"
DELETE_PATH = f"{UNITS_PATH}delete/"


def mocked(answer):
    """A client whose server answers ``answer(method, path, params, body)``.

    Returns the client and the list of requests it saw, each
    ``(method, path, query params, JSON body)``.
    """
    seen = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        call = (request.method, request.url.path, dict(request.url.params), body)
        seen.append(call)
        return answer(*call)

    client = UnitlabClient(api_key="key", api_url="http://testserver")
    client._api.client.close()
    client._api.client = httpx.Client(
        base_url="http://testserver", transport=httpx.MockTransport(handler)
    )
    return client, seen


def page(rows, *, marker=True):
    """A list page; ``marker`` = a 3.2.2 server (it reads the Data page filters)."""
    body = {"count": len(rows), "next": None, "previous": None, "results": rows}
    if marker:
        body["data_page_filters"] = True
    return httpx.Response(200, json=body)


def unit_row(unit_id, kind="datasource"):
    return {"id": unit_id, "kind": kind, "name": unit_id[:4], "data_type": "img"}


def project(client):
    return Project(PROJECT_ID, "Units", {"pk": PROJECT_ID}, client)


def acted(method, path, params, body):
    if path == ACTIONS_PATH:
        return httpx.Response(
            200,
            json={
                "action": body["action"],
                "units": len(body.get("ids") or [1]),
                "not_found": [],
            },
        )
    if path == UNITS_PATH:
        return page([unit_row(UNIT_A), unit_row(GROUP, "group")])
    raise AssertionError(path)


# --- data_units ------------------------------------------------------------


def test_data_units_sends_the_data_page_filters():
    client, seen = mocked(lambda *call: page([unit_row(UNIT_A)]))
    anchor = DataUnit._from_raw(client, PROJECT_ID, unit_row(UNIT_B))

    units = project(client).data_units(
        classes=[0, 3],
        properties="c0.p1.o2",
        tag="night",
        annotators=[USER_ID],
        issues="unsolved",
        invalid=True,
        unassigned=False,
        folder="/data/a/",
        similar_to=anchor,
        upload_session_id="s1",
        parent_file_id="f1",
        status="annotate",
    )

    assert [unit.id for unit in units] == [UNIT_A]
    assert seen[0][2] == {
        "classes": "0,3",
        "properties": "c0.p1.o2",
        "tag": "night",
        "annotators": USER_ID,
        "issues": "unsolved",
        "invalid": "true",
        "folder": "/data/a/",
        "similar_to": UNIT_B,
        "upload_session_id": "s1",
        "parent_file_id": "f1",
        "status": "annotate",
    }


def test_data_units_without_filters_sends_none():
    client, seen = mocked(lambda *call: page([]))
    assert project(client).data_units() == []
    assert seen[0][2] == {}


def test_member_emails_are_looked_up_once():
    def answer(method, path, params, body):
        if path == "/api/sdk/members/":
            return page(
                [{"id": USER_ID, "name": "Ann", "email": "annotator@example.com"}]
            )
        return page([])

    client, seen = mocked(answer)
    project(client).data_units(
        annotators=["Annotator@Example.com"], reviewers="annotator@example.com"
    )
    assert [call[1] for call in seen] == ["/api/sdk/members/", UNITS_PATH]
    assert seen[1][2] == {"annotators": USER_ID, "reviewers": USER_ID}

    with pytest.raises(ValueError, match="No member has the email"):
        project(client).data_units(annotators=["nobody@example.com"])
    assert seen[-1][1] == "/api/sdk/members/"


def test_an_exact_email_wins_and_two_case_twins_are_never_guessed():
    other = "44444444-4444-4444-4444-444444444444"

    def answer(method, path, params, body):
        if path == "/api/sdk/members/":
            return page(
                [
                    {"id": USER_ID, "name": "Ann", "email": "annotator@example.com"},
                    {"id": other, "name": "Ann too", "email": "Annotator@example.com"},
                ]
            )
        return page([])

    client, seen = mocked(answer)
    project(client).data_units(annotators=["Annotator@example.com"])
    assert seen[-1][2] == {"annotators": other}
    with pytest.raises(ValueError, match="Several members have the email"):
        project(client).data_units(annotators=["ANNOTATOR@example.com"])
    assert seen[-1][1] == "/api/sdk/members/"


def test_an_older_server_ignoring_the_filters_is_refused():
    # A server before 3.2.2 ignores the new filters and lists every unit.
    client, seen = mocked(lambda *call: page([unit_row(UNIT_A)], marker=False))
    with pytest.raises(UnitlabError) as exc:
        project(client).data_units(tag="night")
    assert exc.value.code == "item_filters_unsupported"
    assert "tag" in str(exc.value)
    # Only the older filters: answered as before, no marker needed.
    assert [unit.id for unit in project(client).data_units(status="annotate")] == [
        UNIT_A
    ]
    # A filter with several changes is listed first: refused before any change.
    with pytest.raises(UnitlabError) as exc:
        project(client).update_items({"archived": True}, priority=1, archive=False)
    assert exc.value.code == "item_filters_unsupported"
    assert all(call[0] == "GET" for call in seen)


def test_a_filter_the_server_cannot_read_raises():
    client, _seen = mocked(
        lambda *call: httpx.Response(400, json={"detail": "classes must be ..."})
    )
    with pytest.raises(ValidationError):
        project(client).data_units(classes=["car"])


# --- update_items ----------------------------------------------------------


def test_update_items_runs_one_action_per_change_archiving_last():
    client, seen = mocked(acted)
    unit = DataUnit._from_raw(client, PROJECT_ID, unit_row(UNIT_A))

    answer = project(client).update_items(
        [unit, GROUP, unit],
        archive=True,
        priority=4,
        folder="/data/a/",
        remove_tags="old",
        add_tags=["night", "urgent"],
    )

    assert [call[3]["action"] for call in seen] == [
        "add_tags",
        "remove_tags",
        "move",
        "priority",
        "archive",
    ]
    assert all(call[3]["ids"] == [UNIT_A, GROUP] for call in seen)
    assert seen[0][3]["tags"] == ["night", "urgent"]
    assert seen[1][3]["tags"] == ["old"]
    assert seen[2][3]["folder"] == "/data/a/"
    assert seen[3][3]["priority"] == 4
    assert list(answer) == ["add_tags", "remove_tags", "move", "priority", "archive"]
    assert answer["archive"]["units"] == 2


def test_archive_false_unarchives():
    client, seen = mocked(acted)
    answer = project(client).update_items([UNIT_A], archive=False)
    assert seen[0][3] == {"ids": [UNIT_A], "action": "unarchive"}
    assert list(answer) == ["unarchive"]


def test_a_filter_with_one_change_goes_to_the_server_as_is():
    client, seen = mocked(acted)
    project(client).update_items({"tag": "night", "invalid": True}, priority=1)
    assert len(seen) == 1
    assert seen[0][3] == {
        "filter": {"tag": "night", "invalid": "true"},
        "action": "priority",
        "priority": 1,
    }


def test_a_filter_with_several_changes_is_read_once():
    # remove_tags would take the units out of {"tag": "night"} before the
    # priority change: both act on the ids the list held at the start.
    client, seen = mocked(acted)
    project(client).update_items({"tag": "night"}, remove_tags=["night"], priority=1)
    assert seen[0][:3] == ("GET", UNITS_PATH, {"tag": "night", "limit": "1"})
    assert seen[1][:3] == ("GET", UNITS_PATH, {"tag": "night", "limit": "300"})
    assert [call[3]["ids"] for call in seen[2:]] == [[UNIT_A, GROUP]] * 2


def test_a_filter_over_the_cap_is_never_paged(monkeypatch):
    monkeypatch.setattr(projects_module, "ITEM_SELECTION_LIMIT", 1)
    client, seen = mocked(acted)
    with pytest.raises(ValueError, match="more than 1 data units"):
        project(client).update_items({"tag": "night"}, add_tags="x", archive=True)
    assert [call[2].get("limit") for call in seen] == ["1"]


@pytest.mark.parametrize(
    "units, changes, message",
    [
        ([UNIT_A], {}, "Nothing to change"),
        ([UNIT_A], {"priority": True}, "priority must be an integer"),
        ([UNIT_A], {"priority": "1"}, "priority must be an integer"),
        ([UNIT_A], {"archive": "yes"}, "archive must be True or False"),
        ([UNIT_A], {"add_tags": [""]}, "at least one tag"),
        ([UNIT_A], {"add_tags": []}, "at least one tag"),
        ([UNIT_A], {"folder": ""}, "folder must be"),
        (UNIT_A, {"priority": 1}, "Pass a list"),
        ([], {"priority": 1}, "at least one data unit"),
        (["not-an-id"], {"priority": 1}, "Not a data unit id"),
        ({"colour": "red"}, {"priority": 1}, "Unknown item filter: colour"),
        ({"colour": "red"}, {"priority": 1, "archive": True}, "Unknown item filter"),
    ],
)
def test_update_items_refuses_before_sending(units, changes, message):
    client, seen = mocked(acted)
    with pytest.raises(ValueError, match=message):
        project(client).update_items(units, **changes)
    assert seen == []


def test_more_ids_than_one_selection_holds_are_refused(monkeypatch):
    monkeypatch.setattr(projects_module, "ITEM_SELECTION_LIMIT", 1)
    client, seen = mocked(acted)
    with pytest.raises(ValueError, match="at most 1 data units"):
        project(client).update_items([UNIT_A, UNIT_B], priority=1)
    assert seen == []


def test_server_refusals_reach_the_caller():
    def answer(method, path, params, body):
        if body["action"] == "priority":
            return httpx.Response(
                403, json={"detail": "no Manage data", "code": "permission_denied"}
            )
        return httpx.Response(200, json={"units": 1})

    client, seen = mocked(answer)
    with pytest.raises(PermissionDeniedError):
        project(client).update_items([UNIT_A], add_tags="x", priority=1)
    # add_tags was applied before the refused change; archive never ran.
    assert [call[3]["action"] for call in seen] == ["add_tags", "priority"]

    client, _seen = mocked(
        lambda *call: httpx.Response(
            400, json={"detail": "Select up to 10,000", "code": "selection_too_large"}
        )
    )
    with pytest.raises(ValidationError) as exc:
        project(client).update_items({"classes": 0}, archive=True)
    assert exc.value.code == "selection_too_large"


# --- delete_items ----------------------------------------------------------


def test_delete_items_needs_confirm_and_sends_nothing_without_it():
    client, seen = mocked(acted)
    for confirm in (False, "yes", 1):
        with pytest.raises(ValueError, match="confirm=True"):
            project(client).delete_items([UNIT_A], confirm=confirm)
    with pytest.raises(ValueError, match="list of data units"):
        project(client).delete_items({"tag": "night"}, confirm=True)
    assert seen == []


def test_delete_items_sends_parts_and_sums_the_answers(monkeypatch):
    monkeypatch.setattr(projects_module, "ITEM_DELETE_BATCH_SIZE", 2)

    def answer(method, path, params, body):
        assert path == DELETE_PATH and body["confirm"] is True
        return httpx.Response(
            200,
            json={
                "units": len(body["ids"]),
                "deleted": 3,
                "remaining": 1,
                "failed": [{"id": body["ids"][0], "reason": "x"}],
                "not_found": [],
            },
        )

    client, seen = mocked(answer)
    totals = project(client).delete_items([UNIT_A, UNIT_B, GROUP], confirm=True)
    assert [call[3]["ids"] for call in seen] == [[UNIT_A, UNIT_B], [GROUP]]
    assert totals["units"] == 3
    assert totals["deleted"] == 6
    assert totals["remaining"] == 2
    assert [row["id"] for row in totals["failed"]] == [UNIT_A, GROUP]


def test_delete_items_repeats_a_request_until_nothing_but_failures_is_left():
    # The server stops after about 20 s; the same ids continue. Later answers
    # no longer find deleted units, so units/not_found come from the first.
    answers = iter(
        [
            {"units": 2, "deleted": 4, "remaining": 5, "failed": [], "not_found": []},
            {
                "units": 1,
                "deleted": 4,
                "remaining": 1,
                "failed": [],
                "not_found": [UNIT_A],
            },
            {
                "units": 1,
                "deleted": 0,
                "remaining": 1,
                "failed": [{"id": UNIT_B, "reason": "Not now."}],
                "not_found": [UNIT_A],
            },
        ]
    )
    client, seen = mocked(lambda *call: httpx.Response(200, json=next(answers)))
    totals = project(client).delete_items([UNIT_A, GROUP], confirm=True)
    assert len(seen) == 3
    assert all(call[3]["ids"] == [UNIT_A, GROUP] for call in seen)
    assert totals == {
        "units": 2,
        "deleted": 8,
        "remaining": 1,
        "failed": [{"id": UNIT_B, "reason": "Not now."}],
        "not_found": [],
    }


def test_delete_items_stops_when_a_request_makes_no_progress():
    stuck = {"units": 1, "deleted": 0, "remaining": 3, "failed": [], "not_found": []}
    client, seen = mocked(lambda *call: httpx.Response(200, json=stuck))
    assert project(client).delete_items([UNIT_A], confirm=True)["remaining"] == 3
    assert len(seen) == 1


# --- CLI -------------------------------------------------------------------


@pytest.fixture
def cli(monkeypatch):
    """The CLI against a mocked server; yields the requests it sent."""

    def answer(method, path, params, body):
        if path == f"/api/sdk/projects/{PROJECT_ID}/":
            return httpx.Response(200, json={"pk": PROJECT_ID, "name": "Units"})
        if path == DELETE_PATH:
            return httpx.Response(
                200,
                json={
                    "units": 1,
                    "deleted": 1,
                    "remaining": 0,
                    "failed": [],
                    "not_found": [],
                },
            )
        return acted(method, path, params, body)

    client, seen = mocked(answer)
    monkeypatch.setattr("unitlab.cli.get_client", lambda api_key: client)
    return seen


def test_cli_lists_items_with_the_data_page_filters(cli):
    result = runner.invoke(
        app,
        [
            "project", "items", "list", PROJECT_ID,
            "--class", "0", "--class", "3", "--tag", "night", "--invalid",
            "--folder", "/data/a/", "--json",
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert cli[-1][2] == {
        "classes": "0,3",
        "tag": "night",
        "invalid": "true",
        "folder": "/data/a/",
    }
    assert [row["id"] for row in json.loads(result.output)] == [UNIT_A, GROUP]


def test_cli_tags_moves_and_archives_by_ids_or_where(cli):
    tagged = runner.invoke(
        app,
        [
            "project", "items", "tag", PROJECT_ID, UNIT_A,
            "--add", "night", "--remove", "old",
        ],
    )  # fmt: skip
    assert tagged.exit_code == 0, tagged.output
    assert [call[3]["action"] for call in cli[-2:]] == ["add_tags", "remove_tags"]

    moved = runner.invoke(
        app,
        [
            "project", "items", "move", PROJECT_ID, "--folder", "/data/b/",
            "--where", "tag=night", "--where", "invalid=false",
        ],
    )  # fmt: skip
    assert moved.exit_code == 0, moved.output
    assert cli[-1][3] == {
        "filter": {"tag": "night"},
        "action": "move",
        "folder": "/data/b/",
    }

    restored = runner.invoke(
        app, ["project", "items", "archive", PROJECT_ID, UNIT_A, "--restore"]
    )
    assert restored.exit_code == 0, restored.output
    assert cli[-1][3]["action"] == "unarchive"


def test_cli_actions_need_ids_or_where_but_not_both(cli):
    for args in (
        ["project", "items", "archive", PROJECT_ID],
        ["project", "items", "archive", PROJECT_ID, UNIT_A, "--where", "tag=x"],
        ["project", "items", "archive", PROJECT_ID, "--where", "tag"],
        ["project", "items", "tag", PROJECT_ID, UNIT_A],
    ):
        result = runner.invoke(app, args)
        assert result.exit_code != 0, args
    assert all(call[1] != ACTIONS_PATH for call in cli)


def test_cli_delete_asks_first_unless_yes(cli):
    declined = runner.invoke(
        app, ["project", "items", "delete", PROJECT_ID, UNIT_A], input="n\n"
    )
    assert declined.exit_code != 0
    assert all(call[1] != DELETE_PATH for call in cli)

    deleted = runner.invoke(
        app, ["project", "items", "delete", PROJECT_ID, UNIT_A, "--yes"]
    )
    assert deleted.exit_code == 0, deleted.output
    assert cli[-1][3] == {"ids": [UNIT_A], "confirm": True}
    assert "deleted: 1" in deleted.output


def test_cli_project_help_lists_items():
    result = runner.invoke(app, ["project", "items", "--help"])
    assert result.exit_code == 0
    for command in ("list", "tag", "move", "archive", "delete"):
        assert command in result.stdout
