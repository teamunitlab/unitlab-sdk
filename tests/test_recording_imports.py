"""Robot recordings: upload, stored files, waiting, settings."""

import json

import httpx
import pytest
from test_tiled_uploads import configured_client

from unitlab import ProcessingTimeoutError, RecordingImport, ValidationError
from unitlab.exceptions import AmbiguousUploadCompletionError, NetworkError
from unitlab.resources import recording_imports

IMPORT = "0f6bb1f4-3a57-4c0d-8a4e-7b3f1f3a5a10"


def answer(status="running", **fields):
    return {"id": IMPORT, "status": status, "file_name": "run.mcap", **fields}


class Server:
    """Answers by path; keeps every JSON body it was sent."""

    def __init__(self, **answers):
        self.answers, self.bodies, self.parts = answers, {}, []

    def __call__(self, request):
        path = request.url.path
        if request.method == "PUT":
            self.parts.append(request.content)
            return httpx.Response(200, headers={"ETag": '"e1"'})
        name = path.rstrip("/").rsplit("/", 1)[-1]
        if request.content:
            self.bodies[path] = json.loads(request.content)
        found = self.answers.get(name) or self.answers["other"]
        if isinstance(found, list):
            found = found.pop(0) if len(found) > 1 else found[0]
        return (
            found
            if isinstance(found, httpx.Response)
            else httpx.Response(200, json=found)
        )


INITIATED = {
    "upload_token": "T",
    "import_id": IMPORT,
    "part_size": 1024,
    "part_urls": [{"part_number": 1, "url": "http://bucket/part"}],
    "expires_in": 60,
}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(recording_imports.time, "sleep", lambda _: None)


@pytest.fixture
def recording(tmp_path):
    path = tmp_path / "run.mcap"
    path.write_bytes(b"recording")
    return path


def test_an_upload_starts_with_the_defaults(recording, monkeypatch):
    server = Server(initiate=INITIATED, complete=answer("scanning"))
    client = configured_client(server, monkeypatch)
    job = client.assets.upload_recording(recording, folder="Drives")
    assert (job.id, job.status) == (IMPORT, "scanning")
    assert server.parts == [b"recording"]
    base = "/api/sdk/data-assets/recording-uploads"
    assert server.bodies[f"{base}/initiate/"]["file_name"] == "run.mcap"
    sent = server.bodies[f"{base}/complete/"]
    assert (sent["settings"], sent["folder_name"]) == ({}, "Drives")
    client.close()


def test_start_false_sends_no_settings(recording, monkeypatch):
    server = Server(initiate=INITIATED, complete=answer("scanning"))
    client = configured_client(server, monkeypatch)
    client.assets.upload_recording(recording, folder="Drives", start=False)
    sent = server.bodies["/api/sdk/data-assets/recording-uploads/complete/"]
    assert "settings" not in sent
    with pytest.raises(ValueError, match="start=False"):
        client.assets.upload_recording(
            recording, folder="Drives", start=False, settings={"step": 2}
        )
    client.close()


def test_what_is_no_recording_is_refused_before_sending(tmp_path, recording):
    server = Server()
    client = configured_client(server)
    other = tmp_path / "run.hdf5"
    other.write_bytes(b"x")
    with pytest.raises(ValueError, match="A recording is one of"):
        client.assets.upload_recording(other, folder="Drives")
    with pytest.raises(FileNotFoundError):
        client.assets.upload_recording(tmp_path / "none.bag", folder="Drives")
    with pytest.raises(ValueError, match="folder or folder_id"):
        client.assets.upload_recording(recording)
    assert not server.bodies
    client.close()


def test_a_refusal_at_the_end_is_the_servers_own(recording, monkeypatch):
    refused = httpx.Response(
        400, json={"detail": "Enter a folder name.", "code": "folder_required"}
    )
    server = Server(initiate=INITIATED, complete=refused)
    client = configured_client(server, monkeypatch)
    with pytest.raises(ValidationError, match="Enter a folder name"):
        client.assets.upload_recording(recording, folder="Drives")
    client.close()


def test_a_stored_recording_is_imported_by_its_key():
    server = Server(other=answer("scanning"))
    client = configured_client(server)
    client.assets.import_recording("cloud", "runs/a.bag", folder_id="F")
    assert server.bodies["/api/sdk/data-assets/recording-imports/"] == {
        "cloud_storage_id": "cloud",
        "key": "runs/a.bag",
        "settings": {},
        "folder_id": "F",
    }
    client.close()


def test_wait_stops_where_somebody_has_to_choose():
    waiting = answer("waiting", defaults={"step": 2})
    server = Server(
        other=[answer("scanning"), answer("scanning"), waiting], start=answer()
    )
    client = configured_client(server)
    seen = []
    job = client.assets.recording_import(IMPORT).wait(
        on_progress=lambda one: seen.append(one.status)
    )
    assert isinstance(job, RecordingImport)
    assert (job.status, job.defaults, job.is_finished) == (
        "waiting",
        {"step": 2},
        False,
    )
    assert seen == ["scanning", "waiting"]
    job.start({"gps": ""})
    path = f"/api/sdk/recording-imports/{IMPORT}/start/"
    assert server.bodies[path] == {"settings": {"gps": ""}}
    assert job.status == "running"
    client.close()


def test_a_failed_import_is_returned_and_a_slow_one_raises():
    server = Server(other=[answer(), answer("failed", error="Damaged.")])
    client = configured_client(server)
    job = client.assets.recording_import(IMPORT).wait()
    assert (job.is_finished, job.error) == (True, "Damaged.")
    job.status = "running"
    with pytest.raises(ProcessingTimeoutError):
        job.wait(timeout=0)
    client.close()


def test_a_dataset_is_sent_file_by_file(tmp_path, monkeypatch):
    root = tmp_path / "pusht"
    for path in ("meta/info.json", "data/a.parquet", "data/.cache/x", "README.md"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(path)
    sent = ["meta/info.json", "data/a.parquet"]
    server = Server(
        initiate={"upload_token": "T", "url_batch": 1},
        urls=[
            {"urls": [{"path": path, "url": f"http://bucket/{path}"}]} for path in sent
        ],
        complete=answer(),
    )
    client = configured_client(server, monkeypatch)
    job = client.assets.upload_lerobot_dataset(
        root, folder="Robots", settings={"episodes": [0, 9]}
    )
    assert job.id == IMPORT
    assert [part.decode() for part in server.parts] == sent
    base = "/api/sdk/data-assets/recording-folder-uploads"
    assert server.bodies[f"{base}/initiate/"] == {
        "name": "pusht",
        "file_count": 2,
        "total_size": sum(map(len, sent)),
    }
    assert server.bodies[f"{base}/complete/"] == {
        "upload_token": "T",
        "settings": {"episodes": [0, 9]},
        "folder_name": "Robots",
    }
    client.close()


def send_dataset(tmp_path, monkeypatch, **answers):
    """``(server, client, send)`` of a dataset of one file."""
    root = tmp_path / "pusht"
    (root / "meta").mkdir(parents=True)
    (root / "meta/info.json").write_text("{}")
    urls = {"urls": [{"path": "meta/info.json", "url": "http://bucket/info"}]}
    server = Server(
        **{
            "initiate": {"upload_token": "T", "url_batch": 1},
            "urls": urls,
            "abort": httpx.Response(204),
            **answers,
        }
    )
    client = configured_client(server, monkeypatch)
    return (
        server,
        client,
        lambda: client.assets.upload_lerobot_dataset(root, folder="R"),
    )


def test_only_the_files_of_the_dataset_are_sent(tmp_path, monkeypatch):
    (tmp_path / "secret").write_text("secret")
    server, client, send = send_dataset(
        tmp_path,
        monkeypatch,
        urls={"urls": [{"path": "../secret", "url": "http://bucket/x"}]},
    )
    with pytest.raises(NetworkError, match=r"No upload URL for meta/info\.json"):
        send()
    assert server.parts == []
    client.close()


@pytest.mark.parametrize(
    "lost", [httpx.Response(502, text="bad gateway"), httpx.Response(202, text="<p>")]
)
def test_a_lost_confirmation_of_a_dataset_is_ambiguous(tmp_path, monkeypatch, lost):
    server, client, send = send_dataset(tmp_path, monkeypatch, complete=lost)
    with pytest.raises(AmbiguousUploadCompletionError):
        send()
    assert not any("abort" in path for path in server.bodies)
    client.close()


def test_a_refused_dataset_leaves_no_files_behind(tmp_path, monkeypatch):
    refused = httpx.Response(400, json={"detail": "The folder was deleted."})
    server, client, send = send_dataset(tmp_path, monkeypatch, complete=refused)
    with pytest.raises(ValidationError, match="deleted"):
        send()
    base = "/api/sdk/data-assets/recording-folder-uploads"
    assert server.bodies[f"{base}/abort/"] == {"upload_token": "T"}
    client.close()


def test_a_folder_that_is_no_dataset_is_refused_before_sending(tmp_path):
    client = configured_client(Server())
    with pytest.raises(ValueError, match=r"meta/info\.json"):
        client.assets.upload_lerobot_dataset(tmp_path, folder="Robots")
    client.close()
