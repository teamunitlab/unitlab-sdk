"""Release retry, delete and update (nbackend docs/sdk-additions-3-2-2.md).

Routes are mocked; the server side is pinned by nbackend
api/v1/sdk/tests/test_release_lifecycle.py.
"""

import json

import httpx
import pytest
from typer.testing import CliRunner

from unitlab import UnitlabClient
from unitlab.cli import app
from unitlab.exceptions import ConflictError

runner = CliRunner()
RELEASE_ID = "11111111-1111-1111-1111-111111111111"
ROUTE = f"/api/sdk/releases/{RELEASE_ID}/"
FAILED = {
    "pk": RELEASE_ID,
    "name": "Traffic cams",
    "version": "1.3",
    "status": "failed",
    "status_error": "Worker lost",
    "is_public": False,
}


def mocked(answers):
    """A client answering from ``answers`` in order, and the requests it saw.

    Each seen entry is (method, path, JSON body).
    """
    queue, seen = list(answers), []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        return queue.pop(0)

    client = UnitlabClient(api_key="key", api_url="http://testserver")
    client._api.client.close()
    client._api.client = httpx.Client(
        base_url="http://testserver", transport=httpx.MockTransport(handler)
    )
    return client, seen


def release_of(answers):
    client, seen = mocked([httpx.Response(200, json=FAILED), *answers])
    return client.releases.get(RELEASE_ID), seen


def test_retry_updates_the_handle_to_the_resumed_release():
    release, seen = release_of(
        [
            httpx.Response(
                202, json={**FAILED, "status": "exporting", "status_error": ""}
            )
        ]
    )

    assert release.retry() is release

    assert seen[-1] == ("POST", f"{ROUTE}retry/", None)
    assert (release.status, release.status_error) == ("exporting", "")


def test_retry_of_a_release_that_has_not_failed():
    release, _ = release_of(
        [
            httpx.Response(
                409,
                json={
                    "detail": "Only a failed release can be retried.",
                    "code": "release_not_failed",
                },
            )
        ]
    )

    with pytest.raises(ConflictError) as raised:
        release.retry()

    assert raised.value.code == "release_not_failed"


def test_delete_needs_confirm_and_then_sends_delete():
    release, seen = release_of([httpx.Response(204)])

    with pytest.raises(ValueError):
        release.delete()
    assert len(seen) == 1

    assert release.delete(confirm=True) is None
    assert seen[-1] == ("DELETE", ROUTE, None)


def test_update_sends_only_what_is_given():
    release, seen = release_of(
        [
            httpx.Response(200, json={**FAILED, "is_public": True}),
            httpx.Response(200, json={**FAILED, "is_public": True}),
        ]
    )

    assert release.update(public=True, license_id="lic-1") is release
    assert release.is_public is True
    release.update(license_id="lic-2")

    assert seen[1:] == [
        ("PATCH", ROUTE, {"is_public": True, "license": "lic-1"}),
        ("PATCH", ROUTE, {"license": "lic-2"}),
    ]


def test_update_with_nothing_sends_nothing():
    release, seen = release_of([])

    with pytest.raises(ValueError):
        release.update()

    assert len(seen) == 1


def test_cli_retry_and_wait(monkeypatch):
    ready = {**FAILED, "status": "ready", "status_error": ""}
    client, seen = mocked(
        [
            httpx.Response(200, json=FAILED),
            httpx.Response(202, json={**FAILED, "status": "exporting"}),
            httpx.Response(
                200,
                json={
                    "status": "completed",
                    "total": 100,
                    "completed": 100,
                    "processing": 0,
                    "failed": 0,
                },
            ),
            httpx.Response(200, json=ready),
        ]
    )
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)

    result = runner.invoke(app, ["release", "retry", RELEASE_ID, "--wait", "--json"])

    assert result.exit_code == 0, result.output
    assert seen[1][:2] == ("POST", f"{ROUTE}retry/")
    assert json.loads(result.output)["status"] == "ready"


def test_cli_delete_asks_first(monkeypatch):
    client, seen = mocked([httpx.Response(200, json=FAILED), httpx.Response(204)])
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)

    declined = runner.invoke(app, ["release", "delete", RELEASE_ID], input="n\n")
    assert declined.exit_code != 0
    assert seen == []

    result = runner.invoke(app, ["release", "delete", RELEASE_ID, "--yes"])
    assert result.exit_code == 0, result.output
    assert seen[-1] == ("DELETE", ROUTE, None)
    assert "Release deleted." in result.output
