"""List imports: what is sent, the handle, waiting. Routes are mocked."""

import json

import httpx
import pytest

from unitlab import ManifestImport, UnitlabClient
from unitlab.exceptions import NotFoundError, ProcessingTimeoutError
from unitlab.resources import manifest_imports

FOLDER_ID = "33333333-3333-3333-3333-333333333333"
STORAGE_ID = "44444444-4444-4444-4444-444444444444"
LIST = {"images": [{"objectUrl": "s3://bucket/a.jpg"}]}


def job(status="running", **fields):
    return httpx.Response(
        200,
        json={
            "id": "job",
            "status": status,
            "folder_id": FOLDER_ID,
            "project_id": None,
            "refused": [{"row": 1}],
            "refused_count": 1,
            **fields,
        },
    )


@pytest.fixture
def mocked(monkeypatch):
    monkeypatch.setattr(manifest_imports.time, "sleep", lambda seconds: None)

    def build(*answers):
        queue, seen = list(answers), []

        def handler(request):
            seen.append(request)
            return queue.pop(0)

        client = UnitlabClient(api_key="key", api_url="http://testserver")
        client._api.client.close()
        client._api.client = httpx.Client(
            base_url="http://testserver", transport=httpx.MockTransport(handler)
        )
        return client, seen

    return build


def test_a_dict_is_sent_as_a_json_file_with_its_options(mocked):
    client, seen = mocked(job("pending"))

    answer = client.assets.import_manifest(
        LIST, folder=FOLDER_ID, cloud_storage=STORAGE_ID, sequence_fps=10
    )

    body = seen[0].content.decode()
    assert (
        seen[0].url.path
        == f"/api/sdk/data-assets/folders/{FOLDER_ID}/manifest-imports/"
    )
    assert 'filename="import.json"' in body
    assert json.dumps(LIST) in body
    assert STORAGE_ID in body
    assert 'name="sequence_fps"' in body
    assert isinstance(answer, ManifestImport)
    assert not answer.is_finished


def test_a_csv_file_keeps_its_name(mocked, tmp_path):
    client, seen = mocked(httpx.Response(200, json={"link_count": 1}))
    path = tmp_path / "list.csv"
    path.write_text("ObjectUrl\na.jpg\n")

    answer = client.assets.preview_manifest(path, folder=FOLDER_ID)

    assert seen[0].url.path.endswith("/manifest-imports/preview/")
    assert 'filename="list.csv"' in seen[0].content.decode()
    assert answer == {"link_count": 1}


def test_wait_reads_until_the_end_and_outlives_a_server_error(mocked):
    client, seen = mocked(
        job(), job(), httpx.Response(502), job("done", counts={"files_created": 1})
    )

    done = client.assets.get_manifest_import("job").wait()

    assert (done.status, done.counts, len(seen)) == ("done", {"files_created": 1}, 4)


def test_wait_ends_on_an_answer_and_at_its_deadline(mocked):
    client, _ = mocked(job(), httpx.Response(404, json={"detail": "Not found."}))
    with pytest.raises(NotFoundError):
        client.assets.get_manifest_import("job").wait()

    client, _ = mocked(job())
    with pytest.raises(ProcessingTimeoutError):
        client.assets.get_manifest_import("job").wait(timeout=0)


def test_wait_gives_each_read_only_the_time_left(mocked, monkeypatch):
    client, _ = mocked(job(), job("done"))
    running = client.assets.get_manifest_import("job")
    now, asked = [100.0], []
    monkeypatch.setattr(manifest_imports.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        manifest_imports.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + 1)
    )
    read = client._api.get

    def get(endpoint, **options):
        asked.append(options.get("timeout"))
        return read(endpoint, **options)

    monkeypatch.setattr(client._api, "get", get)

    assert running.wait(timeout=5).status == "done"
    assert asked == [4.0]

    client, seen = mocked(job())
    running = client.assets.get_manifest_import("job")
    monkeypatch.setattr(
        manifest_imports.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + 9)
    )
    with pytest.raises(ProcessingTimeoutError):
        running.wait(timeout=5)
    assert len(seen) == 1


def test_cancel_and_every_refused_row(mocked):
    client, seen = mocked(
        job(), job("cancelled"), job(refused=[{"row": 1}, {"row": 2}])
    )
    running = client.assets.get_manifest_import("job")

    assert running.cancel().status == "cancelled"
    assert len(running.all_refused()) == 2
    assert seen[1].url.path == "/api/sdk/manifest-imports/job/cancel/"
    assert seen[2].url.params["full"] == "1"
