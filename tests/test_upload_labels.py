"""Upload with labels in one step, and `unitlab project import-labels`.

Contract: docs/sdk-additions-3-2-2.md "Upload with labels"; the import's
own rules are nbackend .claude/rules/sdk-imports.md (default commit skips
missing/ambiguous files and lists them, allow_partial=False is strict).
The uploader is stubbed and routes are mocked.
"""

import json
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from unitlab import (
    AnnotationImportError,
    LabelsNotImportedError,
    UnitlabClient,
    ValidationError,
)
from unitlab.cli import app, main
from unitlab.resources.annotation_imports import NO_ITEM, pinned_media
from unitlab.resources.projects import Project
from unitlab.types import UploadFailure, UploadResult

runner = CliRunner()
PROJECT_ID = "11111111-1111-1111-1111-111111111111"
IMPORTS = "/api/sdk/projects/p1/annotation-imports/"
STATUS = "/api/sdk/projects/p1/upload-sessions/queue-1/status/"
# The second preview, with the label file's media pinned to this upload's items.
PINNED = IMPORTS + "b1/preview/"
PREVIEW = {
    "batch_id": "b1",
    "source_id": "s1",
    "token": "reviewed-token",
    "counts": {"create": 3},
    "media": [
        {"key": "a.jpg", "reference": "a.jpg", "status": "matched"},
        {"key": "b.jpg", "reference": "b.jpg", "status": "matched"},
        {"key": "gone.jpg", "reference": "gone.jpg", "status": "missing"},
    ],
    "annotations": [],
    "issues": [],
}
NOTICE = "coco.json: 1 file had no item in the project and was skipped: gone.jpg."
REPORT = {
    "batch_id": "b1",
    "created": 3,
    "skipped_media": [
        {"reference": "gone.jpg", "file": "gone.jpg", "status": "missing"}
    ],
    "skipped_media_count": 1,
    "skipped_media_notice": NOTICE,
}


@pytest.fixture
def labels(tmp_path):
    path = tmp_path / "coco.json"
    path.write_text(json.dumps({"images": [], "annotations": [], "categories": []}))
    return path


def stub_upload(monkeypatch, folder, ok, failed=(), queue="queue-1"):
    """Stub the uploader: ``ok`` = [(file name, item id)] uploaded from
    ``folder``, ``failed`` = file names refused; returns its calls."""
    calls = []

    def upload_project(*args, **kwargs):
        calls.append(args)
        result = UploadResult(
            total=len(ok) + len(failed),
            uploaded=len(ok),
            failed=[UploadFailure(folder / name, "refused") for name in failed],
            responses=[{"datasource_id": item} for _name, item in ok],
            paths=[folder / name for name, _item in ok],
        )
        return result, queue

    monkeypatch.setattr(
        "unitlab.resources.projects._uploader.upload_project", upload_project
    )
    return calls


@pytest.fixture
def uploaded(monkeypatch, tmp_path):
    """Two files, a.jpg and b.jpg, in Batch Queue queue-1; returns its calls."""
    return stub_upload(monkeypatch, tmp_path, [("a.jpg", "d1"), ("b.jpg", "d2")])


@pytest.fixture
def server():
    """A project whose routes answer from ``answers[path]``; ``seen`` = requests."""
    clients = []

    def make(answers):
        seen = []

        def handler(request):
            seen.append(request)
            answer = answers[request.url.path]
            return (
                answer
                if isinstance(answer, httpx.Response)
                else httpx.Response(200, json=answer)
            )

        client = UnitlabClient(api_key="key", api_url="http://testserver")
        client._api.client.close()
        client._api.client = httpx.Client(
            base_url="http://testserver", transport=httpx.MockTransport(handler)
        )
        clients.append(client)
        return Project("p1", "Project", {"pk": "p1"}, client), seen

    yield make
    for client in clients:
        client.close()


PROCESSED = {"status": "completed", "total": 2, "completed": 2, "processing": 0}


def source_name(request):
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
        + request.content
    )
    for part in message.iter_parts():
        if part.get_param("name", header="content-disposition") == "source_name":
            return part.get_payload(decode=True).decode()
    return None


def test_upload_with_labels_waits_previews_and_commits_in_one_call(
    server, uploaded, labels, tmp_path
):
    project, seen = server(
        {
            STATUS: PROCESSED,
            IMPORTS: PREVIEW,
            PINNED: PREVIEW,
            IMPORTS + "b1/commit/": REPORT,
        }
    )

    batch = project.upload(tmp_path, labels=labels)

    assert len(uploaded) == 1
    assert [request.url.path for request in seen] == [
        STATUS,
        IMPORTS,
        PINNED,
        IMPORTS + "b1/commit/",
    ]
    # The web Upload panel's source, so a browser import of the file is the same.
    assert source_name(seen[1]) == "File uploads"
    # Pinned to this upload's items; gone.jpg is no file of it, left to the server.
    assert json.loads(seen[2].content) == {
        "media_mapping": {"a.jpg": "d1", "b.jpg": "d2"}
    }
    # allow_partial left out: the server's default skips and lists unmatched files.
    assert json.loads(seen[3].content) == {"token": "reviewed-token", "decisions": {}}
    assert (batch.uploaded, batch.total, batch.data_item_ids) == (2, 2, ["d1", "d2"])
    assert batch.processed.completed == 2
    assert batch.labels.preview["counts"] == {"create": 3}
    assert batch.labels_report["skipped_media_notice"] == NOTICE
    assert batch.labels_report["skipped_media"][0]["reference"] == "gone.jpg"


def test_labels_allow_partial_false_is_sent_as_strict(
    server, uploaded, labels, tmp_path
):
    project, seen = server(
        {
            STATUS: PROCESSED,
            IMPORTS: PREVIEW,
            PINNED: PREVIEW,
            IMPORTS + "b1/commit/": REPORT,
        }
    )

    project.upload(tmp_path, labels=labels, labels_allow_partial=False)

    assert json.loads(seen[-1].content)["allow_partial"] is False


def test_labels_preview_only_commits_nothing(server, uploaded, labels, tmp_path):
    project, seen = server({STATUS: PROCESSED, IMPORTS: PREVIEW, PINNED: PREVIEW})

    batch = project.upload(tmp_path, labels=labels, labels_preview_only=True)

    assert [request.url.path for request in seen] == [STATUS, IMPORTS, PINNED]
    assert batch.labels_report is None
    assert batch.labels.preview["media"][2]["status"] == "missing"


def test_labels_refused_after_the_upload_keep_the_uploaded_batch(
    server, uploaded, labels, tmp_path
):
    blocked = {
        **PREVIEW,
        "annotations": [
            {"key": "r1", "external_key": "7", "status": "blocked", "reason": "Bad"}
        ],
    }
    refusal = {"detail": ["Resolve blocked records or explicitly choose to skip them."]}
    project, _seen = server(
        {
            STATUS: PROCESSED,
            IMPORTS: blocked,
            PINNED: blocked,
            IMPORTS + "b1/commit/": httpx.Response(400, json=refusal),
        }
    )

    with pytest.raises(LabelsNotImportedError) as error:
        project.upload(tmp_path, labels=labels)

    refused = error.value
    assert isinstance(refused, AnnotationImportError)
    assert refused.code == "labels_not_imported"
    assert refused.message.startswith(
        "Uploaded 2 of 2 files (Batch Queue queue-1), but the labels were not "
        "imported: "
    )
    assert isinstance(refused.detail, AnnotationImportError)
    assert refused.__cause__ is refused.detail
    assert [row["key"] for row in refused.rows] == ["r1"]
    assert refused.batch_id == "b1"
    assert refused.upload.data_item_ids == ["d1", "d2"]
    assert refused.upload.labels.id == "b1"
    assert refused.upload.labels_report is None


def test_a_label_file_refused_at_preview_names_the_upload(
    server, uploaded, labels, tmp_path
):
    bad = {"detail": "The file is not COCO, UUEF or GeoJSON."}
    project, _seen = server({STATUS: PROCESSED, IMPORTS: httpx.Response(400, json=bad)})

    with pytest.raises(LabelsNotImportedError, match="not COCO") as error:
        project.upload(tmp_path, labels=labels)

    assert isinstance(error.value.detail, ValidationError)
    assert error.value.upload.labels is None
    assert error.value.upload.processed.processing == 0


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"wait": False}, "wait=True"),
        ({"benchmark": True}, "benchmark=True"),
        ({"generic_type": "pointcloud"}, "lidar"),
    ],
)
def test_impossible_label_requests_send_nothing(
    server, uploaded, labels, tmp_path, extra, message
):
    project, seen = server({})

    with pytest.raises(ValueError, match=message):
        project.upload(tmp_path, labels=labels, **extra)

    assert (uploaded, seen) == ([], [])


def test_a_wrong_label_file_fails_before_the_upload(server, uploaded, tmp_path):
    project, seen = server({})
    (tmp_path / "labels.txt").write_text("0 0.5 0.5 0.1 0.1")

    with pytest.raises(ValueError, match="annotation_file must be"):
        project.upload(tmp_path, labels=tmp_path / "labels.txt")

    assert (uploaded, seen) == ([], [])


def test_wait_without_labels_only_waits(server, uploaded, tmp_path):
    project, seen = server({STATUS: PROCESSED})

    plain = project.upload(tmp_path)
    waited = project.upload(tmp_path, wait=True)

    assert plain.processed is None
    assert waited.processed.completed == 2
    assert [request.url.path for request in seen] == [STATUS]


# --- Pinning to this upload's items (the web's matchUploadedMedia) ---


class MediaServer:
    """The import's media rule, reduced from nbackend
    annotation_import_service._resolve_media: an explicit ``media_mapping``
    choice is that item when the project has it, else ``missing`` (no name
    fallback); without one, every project item of the name matches, so two
    are ``ambiguous``. ``items`` = {item id: file name} of the project; the
    commit labels each matched item and lists the rest in ``skipped_media``.
    """

    def __init__(self, items, references):
        self.items, self.references = items, references
        self.mappings, self.committed = [], None

    def preview(self, mapping):
        self.mappings.append(mapping)
        media = []
        for index, reference in enumerate(self.references):
            choice = mapping.get(f"m{index}")
            if choice:
                found = [choice] if choice in self.items else []
            else:
                found = [item for item, name in self.items.items() if name == reference]
            status = (
                "matched" if len(found) == 1 else "ambiguous" if found else "missing"
            )
            media.append(
                {
                    "key": f"m{index}",
                    "reference": reference,
                    "status": status,
                    "datasource_id": found[0] if status == "matched" else None,
                }
            )
        self.last = {**PREVIEW, "token": f"t{len(self.mappings)}", "media": media}
        return self.last

    def handler(self, request):
        path, body = request.url.path, request.content
        if path == STATUS:
            return httpx.Response(200, json=PROCESSED)
        if path == IMPORTS:
            return httpx.Response(201, json=self.preview({}))
        if path == PINNED:
            return httpx.Response(
                200, json=self.preview(json.loads(body)["media_mapping"])
            )
        if path == IMPORTS + "b1/commit/":
            assert json.loads(body)["token"] == self.last["token"]
            media = self.last["media"]
            self.committed = {
                "labelled": [m["datasource_id"] for m in media if m["datasource_id"]],
                "skipped_media": [
                    {"reference": m["reference"], "status": m["status"]}
                    for m in media
                    if m["status"] != "matched"
                ],
            }
            return httpx.Response(200, json=self.committed)
        raise AssertionError(path)


def media_project(handler):
    client = UnitlabClient(api_key="key", api_url="http://testserver")
    client._api.client.close()
    client._api.client = httpx.Client(
        base_url="http://testserver", transport=httpx.MockTransport(handler)
    )
    return Project("p1", "Project", {"pk": "p1"}, client)


def test_labels_of_a_failed_file_never_land_on_an_older_item_of_its_name(
    monkeypatch, labels, tmp_path
):
    # The project has a labelled 0001.jpg; this upload's 0001.jpg failed.
    fake = MediaServer(
        {"old-1": "0001.jpg", "new-2": "0002.jpg"}, ["0001.jpg", "0002.jpg"]
    )
    stub_upload(monkeypatch, tmp_path, [("0002.jpg", "new-2")], failed=["0001.jpg"])

    batch = media_project(fake.handler).upload(tmp_path, labels=labels)

    assert fake.mappings[1] == {"m0": NO_ITEM, "m1": "new-2"}
    assert batch.labels_report["labelled"] == ["new-2"]
    assert batch.labels_report["skipped_media"] == [
        {"reference": "0001.jpg", "status": "missing"}
    ]
    batch.labels._client.close()


def test_a_re_upload_of_a_name_takes_its_labels_instead_of_being_ambiguous(
    monkeypatch, labels, tmp_path
):
    fake = MediaServer({"old-1": "0001.jpg", "new-1": "0001.jpg"}, ["0001.jpg"])
    stub_upload(monkeypatch, tmp_path, [("0001.jpg", "new-1")])

    batch = media_project(fake.handler).upload(tmp_path, labels=labels)

    # Unpinned, the name matched both; pinned, only this upload's file.
    assert fake.mappings == [{}, {"m0": "new-1"}]
    assert batch.labels_report == {"labelled": ["new-1"], "skipped_media": []}
    batch.labels._client.close()


@pytest.mark.parametrize(
    ("media", "files", "pin"),
    [
        # A picked folder's own name leads the path; extension case is folded.
        ({"reference": "img/a.JPG"}, [("ds/img/a.jpg", "d1")], "d1"),
        # A referenced subfolder is never dropped.
        ({"reference": "val/a.jpg"}, [("ds/train/a.jpg", "d1")], None),
        # A YOLO stem matches through its aliases; folders pick one of two.
        (
            {"reference": "88", "aliases": ["88.png"], "file": "labels/6/88.txt"},
            [("ds/1/88.png", "d1"), ("ds/6/88.png", "d6")],
            "d6",
        ),
        # Two uploaded files of one name stay unpinned (the server says ambiguous).
        ({"reference": "a.jpg"}, [("ds/x/a.jpg", "d1"), ("ds/y/a.jpg", "d2")], None),
        # ... unless one of them failed: never a guess at an older item.
        ({"reference": "a.jpg"}, [("ds/x/a.jpg", "d1"), ("ds/y/a.jpg", None)], NO_ITEM),
        # Windows separators and "./" as the web reads them.
        ({"reference": ".\\img\\a.jpg"}, [("ds/img/a.jpg", "d1")], "d1"),
    ],
)
def test_pinning_follows_the_webs_rule(media, files, pin):
    mapping = pinned_media({"media": [{"key": "m0", **media}]}, files)

    assert mapping.get("m0") == pin


def test_a_batch_without_a_queue_keeps_the_upload_in_the_error(
    monkeypatch, server, labels, tmp_path
):
    # batch.wait() refuses a batch with no Batch Queue id (a ValueError).
    stub_upload(monkeypatch, tmp_path, [("a.jpg", "d1")], queue=None)
    project, seen = server({})

    with pytest.raises(LabelsNotImportedError, match="no Batch Queue id") as error:
        project.upload(tmp_path, labels=labels)

    assert isinstance(error.value.detail, ValueError)
    assert error.value.upload.data_item_ids == ["d1"]
    assert seen == []


# --- CLI ---


def import_cli(monkeypatch, *, report=REPORT, upload=None):
    """Stub the project the CLI reads; returns the calls it got."""
    calls = []

    def commit(**kwargs):
        calls.append(("commit", kwargs))
        return report

    def create(file, **kwargs):
        calls.append(("create", file.name, kwargs))
        return SimpleNamespace(preview=PREVIEW, commit=commit)

    def run_upload(source, **kwargs):
        calls.append(("upload", kwargs))
        return upload(**kwargs)

    project = SimpleNamespace(
        annotation_imports=SimpleNamespace(create=create), upload=run_upload
    )
    client = SimpleNamespace(projects=SimpleNamespace(get=lambda _pk: project))
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    return calls


def test_cli_import_labels_commits_and_shows_the_skipped_notice(monkeypatch, labels):
    calls = import_cli(monkeypatch)

    result = runner.invoke(app, ["project", "import-labels", PROJECT_ID, str(labels)])
    strict = runner.invoke(
        app, ["project", "import-labels", PROJECT_ID, str(labels), "--strict"]
    )

    assert (result.exit_code, strict.exit_code) == (0, 0), result.output
    assert calls[0] == ("create", "coco.json", {"source_name": "File uploads"})
    assert calls[1] == ("commit", {"allow_partial": None})
    assert calls[3] == ("commit", {"allow_partial": False})
    assert result.stdout.splitlines() == ["Labels imported: 3 created", NOTICE]


def test_cli_import_labels_preview_only(monkeypatch, labels):
    calls = import_cli(monkeypatch)

    result = runner.invoke(
        app,
        ["project", "import-labels", PROJECT_ID, str(labels), "--preview-only"],
    )

    assert result.exit_code == 0, result.output
    assert [call[0] for call in calls] == ["create"]
    assert result.stdout.splitlines() == [
        "Labels: 3 create",
        "Files: 2 matched, 1 missing",
        "Nothing imported (--preview-only).",
    ]


def test_cli_upload_with_labels(monkeypatch, labels, tmp_path):
    def upload(**_kwargs):
        return SimpleNamespace(
            uploaded=2,
            total=2,
            failed=[],
            batch_queue_id="queue-1",
            benchmarks=None,
            labels_report=REPORT,
        )

    calls = import_cli(monkeypatch, upload=upload)
    argv = ["project", "upload", PROJECT_ID, "--source", str(tmp_path)]

    result = runner.invoke(app, [*argv, "--labels", str(labels)])
    as_json = runner.invoke(app, [*argv, "--labels", str(labels), "--json"])
    plain = runner.invoke(app, argv)

    assert (result.exit_code, as_json.exit_code, plain.exit_code) == (0, 0, 0)
    assert calls[0] == ("upload", {"fps": 1.0, "labels": labels})
    assert "labels" not in calls[2][1]
    assert result.stdout.splitlines() == [
        "Uploaded 2 of 2 files",
        "Labels imported: 3 created",
        NOTICE,
    ]
    assert json.loads(as_json.stdout)["labels"]["skipped_media_count"] == 1


def test_cli_upload_labels_refused_says_the_files_were_uploaded(
    monkeypatch, labels, tmp_path, capsys
):
    def upload(**_kwargs):
        raise LabelsNotImportedError(
            "Uploaded 2 of 2 files (Batch Queue queue-1), but the labels were "
            "not imported: The file is not COCO.",
            ValidationError("The file is not COCO."),
            upload=None,
        )

    import_cli(monkeypatch, upload=upload)
    monkeypatch.setattr(
        "sys.argv",
        [
            "unitlab",
            "project",
            "upload",
            PROJECT_ID,
            "--source",
            str(tmp_path),
            "--labels",
            str(labels),
        ],
    )

    with pytest.raises(SystemExit) as exited:
        main()

    assert exited.value.code == 1
    _out, err = capsys.readouterr()
    assert err.startswith("Error: Uploaded 2 of 2 files (Batch Queue queue-1), but")
