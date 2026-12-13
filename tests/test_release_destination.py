"""Release destination: create into a chosen cloud folder, list folders, CLI.

Contract: nbackend docs/release-destination.md ("SDK", "CLI", path rules and
edge cases). Routes are mocked; the server is built from the same spec.
"""

import json
import sys
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

import unitlab
from unitlab import UnitlabClient
from unitlab.cli import app, main
from unitlab.resources.cloud import CloudStorage
from unitlab.resources.projects import Project

runner = CliRunner()
PROJECT_ID = "11111111-1111-1111-1111-111111111111"
STORAGE_ID = "22222222-2222-2222-2222-222222222222"
CREATE = ("POST", "/api/sdk/projects/p1/releases/")
FOLDERS = ("GET", "/api/sdk/projects/p1/release-folders/")
DESTINATION = {
    "cloud_storage_id": "s1",
    "cloud_storage_name": "Team data",
    "path": "exports",
    "folder": "Traffic cams-v1.3",
    "url": "s3://team-data/datasets/exports/Traffic cams-v1.3/",
}
PENDING = {
    "pk": "r1",
    "name": "Traffic cams",
    "version": "1.3",
    "status": "pending",
    "progress": 0,
}


def destination_client(answers):
    """A client answering from ``answers`` in order; returns (client, project, seen).

    ``seen`` holds (method, path, query params, JSON body) per request, so a
    test pins the call order and what each request carried.
    """
    queue = list(answers)
    seen = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, dict(request.url.params), body))
        return queue.pop(0)

    client = UnitlabClient(api_key="key", api_url="http://testserver")
    client._api.client.close()
    client._api.client = httpx.Client(
        base_url="http://testserver", transport=httpx.MockTransport(handler)
    )
    return client, Project("p1", "Traffic cams", {"pk": "p1"}, client), seen


def folders(names, next_token=None):
    return httpx.Response(200, json={"folders": names, "next": next_token})


def test_create_probes_the_folders_route_then_sends_the_destination():
    client, project, seen = destination_client(
        [folders([]), httpx.Response(202, json={**PENDING, "destination": DESTINATION})]
    )
    storage = CloudStorage("s1", "Team data", "s3", "team-data", {}, client)

    release = client.releases.create(
        project, export_type="COCO", cloud_storage=storage, path="exports//", wait=False
    )

    assert [call[:2] for call in seen] == [FOLDERS, CREATE]
    # The probe lists one entry inside the target path, as the server's own
    # empty-folder check does.
    assert seen[0][2] == {"cloud_storage": "s1", "prefix": "exports/", "page_size": "1"}
    assert seen[1][3]["destination"] == {"cloud_storage": "s1", "path": "exports"}
    assert release.destination == DESTINATION
    client.close()


def test_create_without_a_destination_sends_the_old_request():
    client, project, seen = destination_client([httpx.Response(202, json=PENDING)])

    release = client.releases.create(project, wait=False)

    assert [call[:2] for call in seen] == [CREATE]
    assert "destination" not in seen[0][3]
    assert release.destination is None
    client.close()


def test_create_into_the_root_sends_an_empty_path():
    client, project, seen = destination_client(
        [
            folders(["exports"]),
            httpx.Response(202, json={**PENDING, "destination": DESTINATION}),
        ]
    )

    client.releases.create(project, cloud_storage="s1", path="//", wait=False)

    assert seen[0][2] == {"cloud_storage": "s1", "prefix": "", "page_size": "1"}
    assert seen[1][3]["destination"] == {"cloud_storage": "s1", "path": ""}
    client.close()


@pytest.mark.parametrize(
    "path",
    [
        "/exports",
        "a//b",
        "../x",
        "a/../b",
        "a/./b",
        "a\\b",
        "exports\x00",
        "tab\there",
        "x" * 121,
        5,
    ],
)
def test_a_path_the_server_refuses_raises_before_any_request(path):
    client, project, seen = destination_client([])

    with pytest.raises(ValueError, match="path"):
        client.releases.create(project, cloud_storage="s1", path=path)

    assert seen == []
    client.close()


def test_a_path_of_120_characters_is_allowed():
    client, project, seen = destination_client(
        [folders([]), httpx.Response(202, json={**PENDING, "destination": DESTINATION})]
    )

    client.releases.create(project, cloud_storage="s1", path="x" * 120, wait=False)

    assert seen[1][3]["destination"]["path"] == "x" * 120
    client.close()


def test_path_without_cloud_storage_raises_before_any_request():
    client, project, seen = destination_client([])

    with pytest.raises(ValueError, match="cloud_storage"):
        client.releases.create(project, path="exports")

    assert seen == []
    client.close()


@pytest.mark.parametrize("status_code", [404, 405])
def test_an_old_server_without_the_route_creates_nothing(status_code):
    client, project, seen = destination_client(
        [httpx.Response(status_code, text="<html>Not Found</html>")]
    )

    with pytest.raises(unitlab.UnitlabError, match="nothing was created") as error:
        client.releases.create(project, cloud_storage="s1", path="exports")

    assert error.value.code == "release_destination_unsupported"
    assert [call[:2] for call in seen] == [FOLDERS]
    client.close()


def test_a_json_404_from_the_probe_stays_not_found_and_creates_nothing():
    client, project, seen = destination_client(
        [httpx.Response(404, json={"detail": "Cloud storage not found."})]
    )

    with pytest.raises(unitlab.NotFoundError):
        client.releases.create(project, cloud_storage="s1")

    assert [call[:2] for call in seen] == [FOLDERS]
    client.close()


def test_a_server_that_drops_the_destination_is_named_with_the_release_id():
    client, project, _seen = destination_client(
        [folders([]), httpx.Response(202, json=PENDING)]
    )

    with pytest.raises(unitlab.UnitlabError, match="Release r1") as error:
        client.releases.create(project, cloud_storage="s1", path="exports")

    assert error.value.code == "release_destination_unsupported"
    client.close()


def test_destination_not_empty_reaches_the_caller_with_its_message():
    refusal = {
        "detail": "s3://team-data/datasets/exports/Traffic cams-v1.3/ already has "
        "files; choose another folder.",
        "code": "destination_not_empty",
    }
    client, project, _seen = destination_client(
        [folders([]), httpx.Response(400, json=refusal)]
    )

    with pytest.raises(unitlab.ValidationError, match="already has files") as error:
        client.releases.create(project, cloud_storage="s1", path="exports")

    assert error.value.code == "destination_not_empty"
    client.close()


def test_release_folders_follows_every_page_and_adds_the_trailing_slash():
    client, project, seen = destination_client(
        [folders(["exports/coco", "exports/yolo"], "t2"), folders(["exports/raw"])]
    )

    names = list(project.release_folders("s1", prefix="exports"))

    assert names == ["exports/coco", "exports/yolo", "exports/raw"]
    assert [call[2] for call in seen] == [
        {"cloud_storage": "s1", "prefix": "exports/"},
        {"cloud_storage": "s1", "prefix": "exports/", "next_token": "t2"},
    ]
    client.close()


def test_release_folders_checks_the_prefix_when_called():
    client, project, seen = destination_client([])

    with pytest.raises(ValueError):
        project.release_folders("s1", prefix="../up")

    assert seen == []
    client.close()


# --- CLI ---


def release_cli(monkeypatch, *, folders_answer=()):
    """Stub client for the release commands; returns the calls it saw."""
    calls = []

    def create(project, **kwargs):
        calls.append(("create", project, kwargs))
        return unitlab.Release._from_raw(None, {**PENDING, "destination": DESTINATION})

    def release_folders(storage, prefix=""):
        calls.append(("folders", storage, prefix))
        return iter(folders_answer)

    project = SimpleNamespace(release_folders=release_folders)
    client = SimpleNamespace(
        projects=SimpleNamespace(get=lambda _project_id: project),
        releases=SimpleNamespace(create=create),
    )
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    return calls


def test_cli_create_passes_the_destination_and_prints_the_target_url(monkeypatch):
    calls = release_cli(monkeypatch)
    command = ["release", "create", PROJECT_ID, "--format", "COCO"]

    result = runner.invoke(
        app, [*command, "--cloud-storage", STORAGE_ID, "--path", "exports"]
    )
    plain = runner.invoke(app, command)

    assert result.exit_code == 0, result.stdout
    assert calls[0][2]["cloud_storage"] == STORAGE_ID
    assert calls[0][2]["path"] == "exports"
    assert result.stdout.splitlines()[-1] == f"destination_url: {DESTINATION['url']}"
    assert plain.exit_code == 0
    assert (calls[1][2]["cloud_storage"], calls[1][2]["path"]) == (None, None)
    assert "destination_url" not in plain.stdout


def test_cli_create_json_carries_the_destination(monkeypatch):
    release_cli(monkeypatch)

    result = runner.invoke(
        app,
        ["release", "create", PROJECT_ID, "--cloud-storage", STORAGE_ID, "--json"],
    )

    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["destination"] == DESTINATION


def test_cli_path_without_cloud_storage_exits_2_and_sends_nothing(monkeypatch):
    calls = release_cli(monkeypatch)

    result = runner.invoke(app, ["release", "create", PROJECT_ID, "--path", "x"])

    assert result.exit_code == 2
    assert "--cloud-storage" in result.output
    assert calls == []


def test_cli_release_folders_lists_names_or_json(monkeypatch):
    calls = release_cli(monkeypatch, folders_answer=["coco", "raw"])
    command = ["release", "folders", PROJECT_ID, "--cloud-storage", STORAGE_ID]

    plain = runner.invoke(app, [*command, "--prefix", "exports/"])
    as_json = runner.invoke(app, [*command, "--json"])
    missing_storage = runner.invoke(app, ["release", "folders", PROJECT_ID])

    assert plain.exit_code == 0, plain.stdout
    assert plain.stdout.splitlines() == ["coco", "raw"]
    assert as_json.exit_code == 0
    assert json.loads(as_json.stdout) == ["coco", "raw"]
    assert calls == [("folders", STORAGE_ID, "exports/"), ("folders", STORAGE_ID, "")]
    assert missing_storage.exit_code == 2
    assert "folders" in runner.invoke(app, ["release", "--help"]).stdout


def test_cli_prints_the_servers_refusal_as_one_clear_line(monkeypatch, capsys):
    refusal = {
        "detail": "s3://team-data/exports/Traffic cams-v1.3/ already has files; "
        "choose another folder.",
        "code": "destination_not_empty",
    }
    client, project, _seen = destination_client(
        [folders([]), httpx.Response(400, json=refusal)]
    )
    client.projects.get = lambda _project_id: project
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    monkeypatch.setattr(
        sys,
        "argv",
        ["unitlab", "release", "create", PROJECT_ID, "--cloud-storage", STORAGE_ID],
    )

    with pytest.raises(SystemExit) as exited:
        main()

    assert exited.value.code == 1
    assert capsys.readouterr().err == f"Error: {refusal['detail']}\n"
    client.close()
