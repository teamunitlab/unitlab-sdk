"""Members list and assign by email (nbackend docs/sdk-additions-3-2-2.md).

Routes are mocked; the server side is pinned by nbackend
api/v1/sdk/tests/test_members.py.
"""

import json

import httpx
import pytest
from typer.testing import CliRunner

from unitlab import Member, UnitlabClient
from unitlab.cli import app
from unitlab.exceptions import UnitlabError, ValidationError
from unitlab.resources.workflow import Workflow

runner = CliRunner()
TASK_ID = "11111111-1111-1111-1111-111111111111"
USER_ID = "22222222-2222-2222-2222-222222222222"
PROJECT_ID = "33333333-3333-3333-3333-333333333333"
ANN = {
    "id": USER_ID,
    "name": "Ann",
    "email": "annotator@example.com",
    "role": "Annotator",
    "can_annotate": True,
    "can_review": False,
    "invited": False,
    "is_you": False,
}
TASK = {"task": {"uuid": TASK_ID, "task_id": TASK_ID, "assigned_to_id": USER_ID}}


def mocked(answers):
    """A client answering from ``answers`` in order, and the requests it saw.

    Each seen entry is (method, path, query params, JSON body).
    """
    queue, seen = list(answers), []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, dict(request.url.params), body))
        return queue.pop(0)

    client = UnitlabClient(api_key="key", api_url="http://testserver")
    client._api.client.close()
    client._api.client = httpx.Client(
        base_url="http://testserver", transport=httpx.MockTransport(handler)
    )
    return client, seen


def page(rows, next_url=None):
    return httpx.Response(
        200,
        json={"count": len(rows), "next": next_url, "previous": None, "results": rows},
    )


def test_list_reads_every_page_into_members():
    client, seen = mocked(
        [
            page([ANN], "http://testserver/api/sdk/members/?limit=1&offset=1"),
            page([{**ANN, "id": "u2", "name": "Ben", "email": "reviewer@example.com"}]),
        ]
    )

    members = client.members.list()

    assert [call[:3] for call in seen] == [
        ("GET", "/api/sdk/members/", {}),
        ("GET", "/api/sdk/members/", {"limit": "1", "offset": "1"}),
    ]
    assert members[0] == Member(
        id=USER_ID,
        name="Ann",
        email="annotator@example.com",
        role="Annotator",
        can_annotate=True,
        can_review=False,
        invited=False,
        is_you=False,
        raw=ANN,
    )
    assert [member.email for member in members] == [
        "annotator@example.com",
        "reviewer@example.com",
    ]


def test_list_sends_only_the_filters_given():
    client, seen = mocked([page([])])

    client.members.list(search="ann", role="Annotator")

    assert seen[0][2] == {"search": "ann", "role": "Annotator"}


def test_assign_by_email_id_or_member():
    client, seen = mocked([httpx.Response(200, json=TASK) for _ in range(4)])
    task = client.get_workflow_task(TASK_ID)

    task.assign("Annotator@Example.com")
    task.assign(USER_ID)
    task.assign(Member._from_raw(ANN))

    assert [body for _, _, _, body in seen[1:]] == [
        {"email": "Annotator@Example.com"},
        {"user_id": USER_ID},
        {"user_id": USER_ID},
    ]


def test_assign_keeps_the_user_id_keyword():
    client, seen = mocked([httpx.Response(200, json=TASK) for _ in range(2)])
    task = client.get_workflow_task(TASK_ID)

    task.assign(user_id=USER_ID)

    assert seen[-1][3] == {"user_id": USER_ID}


@pytest.mark.parametrize(
    "kwargs", [{}, {"user": "annotator@example.com", "user_id": USER_ID}]
)
def test_assign_needs_exactly_one_member(kwargs):
    client, seen = mocked([httpx.Response(200, json=TASK)])
    task = client.get_workflow_task(TASK_ID)

    with pytest.raises(ValueError):
        task.assign(**kwargs)

    assert len(seen) == 1


def test_a_server_too_old_for_assign_by_email_says_so():
    # Such a server ignores "email" and asks for the id it requires.
    old_server = {"user_id": ["This field is required."]}
    client, _ = mocked(
        [
            httpx.Response(200, json=TASK),
            httpx.Response(400, json=old_server),
            httpx.Response(400, json=old_server),
            httpx.Response(400, json=old_server),
        ]
    )
    task = client.get_workflow_task(TASK_ID)

    for assign in (
        lambda: task.assign("annotator@example.com"),
        lambda: Workflow(client, PROJECT_ID).assign_tasks(
            [TASK_ID], "annotator@example.com"
        ),
    ):
        with pytest.raises(UnitlabError) as raised:
            assign()
        assert raised.value.code == "assign_by_email_unsupported"
        assert not isinstance(raised.value, ValidationError)
    # By id, the server's own refusal is passed on as it is.
    with pytest.raises(ValidationError):
        task.assign(USER_ID)


def test_an_unknown_email_is_a_validation_error_with_its_code():
    client, _ = mocked(
        [
            httpx.Response(200, json=TASK),
            httpx.Response(
                400,
                json={
                    "detail": (
                        "No current member of this workspace has the email x@y.z."
                    ),
                    "code": "unknown_member",
                },
            ),
        ]
    )

    with pytest.raises(ValidationError) as raised:
        client.get_workflow_task(TASK_ID).assign("x@y.z")

    assert raised.value.code == "unknown_member"
    assert "x@y.z" in str(raised.value)


def test_bulk_assign_by_email_and_by_user_id_as_before():
    answer = {"assigned_count": 1, "skipped_count": 0}
    client, seen = mocked([httpx.Response(200, json=answer) for _ in range(2)])
    workflow = Workflow(client, PROJECT_ID)

    assert workflow.assign_tasks([TASK_ID], "annotator@example.com") == answer
    workflow.assign_tasks([TASK_ID], user_id=USER_ID)

    assert [call[1] for call in seen] == [
        f"/api/sdk/projects/{PROJECT_ID}/workflow/tasks/assign/"
    ] * 2
    assert [body for _, _, _, body in seen] == [
        {"task_ids": [TASK_ID], "email": "annotator@example.com"},
        {"task_ids": [TASK_ID], "user_id": USER_ID},
    ]


@pytest.mark.parametrize(
    "kwargs", [{}, {"user": "annotator@example.com", "user_id": USER_ID}, {"user": " "}]
)
def test_bulk_assign_needs_exactly_one_member(kwargs):
    client, seen = mocked([])

    with pytest.raises(ValueError):
        Workflow(client, PROJECT_ID).assign_tasks([TASK_ID], **kwargs)

    assert seen == []


def test_cli_members_list(monkeypatch):
    client, seen = mocked([page([ANN])])
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)

    result = runner.invoke(
        app, ["members", "list", "--search", "ann", "--role", "Annotator", "--json"]
    )

    assert result.exit_code == 0, result.output
    assert seen[0][2] == {"search": "ann", "role": "Annotator"}
    assert json.loads(result.output)[0]["email"] == "annotator@example.com"


@pytest.mark.parametrize(
    ("arguments", "body"),
    [
        (["--user", "annotator@example.com"], {"email": "annotator@example.com"}),
        (["--user", USER_ID], {"user_id": USER_ID}),
        ([USER_ID], {"user_id": USER_ID}),
    ],
)
def test_cli_assign_takes_an_email_or_an_id(monkeypatch, arguments, body):
    client, seen = mocked([httpx.Response(200, json=TASK) for _ in range(2)])
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)

    result = runner.invoke(app, ["workflow", "assign", TASK_ID, *arguments])

    assert result.exit_code == 0, result.output
    assert seen[1][1:] == (f"/api/sdk/workflow-tasks/{TASK_ID}/assign/", {}, body)


@pytest.mark.parametrize(
    "arguments", [[], [USER_ID, "--user", "annotator@example.com"]]
)
def test_cli_assign_needs_exactly_one_member(monkeypatch, arguments):
    client, seen = mocked([])
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)

    result = runner.invoke(app, ["workflow", "assign", TASK_ID, *arguments])

    assert result.exit_code != 0
    assert seen == []


def test_cli_bulk_assign_by_email(monkeypatch):
    client, seen = mocked(
        [
            httpx.Response(200, json={"pk": PROJECT_ID, "name": "Cams"}),
            httpx.Response(200, json={"assigned_count": 1}),
        ]
    )
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)

    result = runner.invoke(
        app,
        [
            "workflow",
            "bulk-assign",
            PROJECT_ID,
            "--task",
            TASK_ID,
            "--user",
            "annotator@example.com",
        ],
    )

    assert result.exit_code == 0, result.output
    assert seen[-1][3] == {"task_ids": [TASK_ID], "email": "annotator@example.com"}
