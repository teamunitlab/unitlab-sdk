import asyncio
from contextlib import contextmanager

import httpx
import pytest

from unitlab import NetworkError
from unitlab._downloader import download_annotation, download_files


class BrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"partial"
        raise httpx.ReadError("connection lost")


def test_annotation_download_uses_destination_and_long_manifest_timeout(
    monkeypatch,
    tmp_path,
):
    posts = []
    streams = []
    file_url = "https://files.test/release-train.zip?signature=temporary"

    class Api:
        @staticmethod
        def post(*args, **kwargs):
            posts.append((args, kwargs))
            return {"file": file_url}

    response = httpx.Response(
        200,
        content=b"archive",
        request=httpx.Request("GET", file_url),
    )

    @contextmanager
    def stream(*args, **kwargs):
        streams.append((args, kwargs))
        yield response

    monkeypatch.setattr(
        "unitlab._downloader.httpx.stream",
        stream,
    )
    destination = tmp_path / "annotations"

    result = download_annotation(Api(), "release-1", "train", destination)

    final = destination / "release-train.zip"
    assert result == str(final.resolve())
    assert final.read_bytes() == b"archive"
    assert not (destination / "release-train.zip.part").exists()
    assert streams == [(("GET", file_url), {"timeout": 300.0})]
    assert posts == [
        (
            ("/api/sdk/releases/release-1/",),
            {
                "json": {
                    "download_type": "annotation",
                    "split_type": "train",
                },
                "timeout": 600.0,
            },
        )
    ]


def test_failed_download_does_not_leave_a_file_that_next_run_skips(
    monkeypatch,
    tmp_path,
):
    posts = []

    class Api:
        @staticmethod
        def post(*args, **kwargs):
            posts.append((args, kwargs))
            return [
                {
                    "file_name": "images/scan.png",
                    "source": "https://files.test/scan.png",
                }
            ]

    real_async_client = httpx.AsyncClient
    broken = True

    def handler(request):
        nonlocal broken
        if broken:
            broken = False
            return httpx.Response(200, stream=BrokenStream(), request=request)
        return httpx.Response(200, content=b"complete", request=request)

    def async_client(**kwargs):
        return real_async_client(
            transport=httpx.MockTransport(handler),
            **kwargs,
        )

    monkeypatch.setattr("unitlab._downloader.httpx.AsyncClient", async_client)
    destination = tmp_path / "release"

    with pytest.raises(NetworkError, match="Failed to download 1 of 1 files"):
        download_files(Api(), "release-1", destination)

    final = destination / "images" / "scan.png"
    partial = destination / "images" / "scan.png.part"
    assert not final.exists()
    assert not partial.exists()

    download_files(Api(), "release-1", destination)
    assert final.read_bytes() == b"complete"
    assert all(kwargs["timeout"] == 600.0 for _args, kwargs in posts)


def test_download_files_works_inside_a_running_event_loop(monkeypatch, tmp_path):
    class Api:
        @staticmethod
        def post(*_args, **_kwargs):
            return [
                {
                    "file_name": "scan.png",
                    "source": "https://files.test/scan.png",
                }
            ]

    real_async_client = httpx.AsyncClient

    def async_client(**kwargs):
        return real_async_client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    content=b"complete",
                    request=request,
                )
            ),
            **kwargs,
        )

    monkeypatch.setattr("unitlab._downloader.httpx.AsyncClient", async_client)
    destination = tmp_path / "release"

    async def run():
        return download_files(Api(), "release-1", destination)

    assert asyncio.run(run()) == str(destination)
    assert (destination / "scan.png").read_bytes() == b"complete"


def test_download_files_preserves_server_group_and_collision_paths(tmp_path):
    class Api:
        @staticmethod
        def post(*_args, **_kwargs):
            return [
                {
                    "file_name": "group-1/front/scan.txt",
                    "content": "front",
                },
                {
                    "file_name": "row-a/duplicate.txt",
                    "content": "a",
                },
                {
                    "file_name": "row-b/duplicate.txt",
                    "content": "b",
                },
            ]

    destination = tmp_path / "release"

    download_files(Api(), "release-1", destination)

    assert (destination / "group-1" / "front" / "scan.txt").read_text() == "front"
    assert (destination / "row-a" / "duplicate.txt").read_text() == "a"
    assert (destination / "row-b" / "duplicate.txt").read_text() == "b"


def _yolo_zip(files):
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def _dataset_api(archive, entries, posts):
    """A server answering the annotation zip's URL, then the Release's file list."""

    class Api:
        @staticmethod
        def post(_path, json, timeout):
            posts.append(json)
            if json["download_type"] == "annotation":
                return {"file": "https://files.test/YOLOv8-r1_all.zip?sig=1"}
            return entries

    return Api()


def _serve(monkeypatch, archive, pictures):
    """Fake the zip download (httpx.stream) and the picture downloads (AsyncClient)."""
    requested = []

    @contextmanager
    def stream(_method, url, **_kwargs):
        yield httpx.Response(200, content=archive, request=httpx.Request("GET", url))

    real_async_client = httpx.AsyncClient

    def handler(request):
        requested.append(str(request.url))
        return httpx.Response(200, content=pictures[str(request.url)], request=request)

    monkeypatch.setattr("unitlab._downloader.httpx.stream", stream)
    monkeypatch.setattr(
        "unitlab._downloader.httpx.AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(handler), **kwargs
        ),
    )
    return requested


def test_download_dataset_puts_pictures_next_to_their_labels(monkeypatch, tmp_path):
    from unitlab._downloader import download_dataset

    archive = _yolo_zip(
        {
            "manifest.yaml": "layout: ultralytics\n",
            "detect/data.yaml": "names: [cat]\ntrain: images/train\nval: images/val\n",
            "detect/labels/train/cat.txt": "0 0.5 0.5 0.2 0.2\n",
            "segment/labels/train/cat.txt": "0 0.1 0.1 0.3 0.1 0.2 0.3\n",
            "detect/labels/val/clip_3.txt": "0 0.5 0.5 0.2 0.2\n",
            "pictures-train.csv": "path,item,frame\n"
            "detect/images/train/cat,i1,\nsegment/images/train/cat,i1,\n",
            "pictures-val.csv": "path,item,frame\ndetect/images/val/clip_3,i2,3\n",
        }
    )
    entries = [
        {"file_name": "abc.jpg", "source": "https://files.test/abc.jpg", "item": "i1"},
        {
            "file_name": "clip.mp4/2.png",
            "source": "https://files.test/2.png",
            "item": "i2",
            "frame": 2,
        },
        {
            "file_name": "clip.mp4/3.png",
            "source": "https://files.test/3.png",
            "item": "i2",
            "frame": 3,
        },
        {
            "file_name": "other.jpg",
            "source": "https://files.test/other.jpg",
            "item": "i9",
        },
    ]
    posts = []
    requested = _serve(
        monkeypatch,
        archive,
        {"https://files.test/abc.jpg": b"cat", "https://files.test/3.png": b"frame 3"},
    )

    folder = download_dataset(
        _dataset_api(archive, entries, posts), "r1", dest=tmp_path
    )

    root = tmp_path / "YOLOv8-r1_all"
    assert folder == str(root)
    assert (root / "detect" / "images" / "train" / "cat.jpg").read_bytes() == b"cat"
    # The same picture in a second task folder: linked, downloaded once.
    assert (root / "segment" / "images" / "train" / "cat.jpg").read_bytes() == b"cat"
    assert (
        root / "detect" / "images" / "val" / "clip_3.png"
    ).read_bytes() == b"frame 3"
    assert (root / "detect" / "labels" / "train" / "cat.txt").exists()
    assert sorted(requested) == [
        "https://files.test/3.png",
        "https://files.test/abc.jpg",
    ]
    assert [post["download_type"] for post in posts] == ["annotation", "files"]

    # A rerun keeps what is there and downloads nothing.
    requested.clear()
    download_dataset(_dataset_api(archive, entries, posts), "r1", dest=tmp_path)
    assert requested == []


def test_download_dataset_refuses_an_archive_without_a_picture_list(
    monkeypatch, tmp_path
):
    from unitlab import UnitlabError
    from unitlab._downloader import download_dataset

    archive = _yolo_zip({"train/manifest.yaml": "format: YOLOv8\n"})
    _serve(monkeypatch, archive, {})

    with pytest.raises(UnitlabError) as raised:
        download_dataset(_dataset_api(archive, [], []), "r1", dest=tmp_path)
    assert raised.value.code == "no_pictures_listed"


def test_download_dataset_names_pictures_missing_from_the_file_list(
    monkeypatch, tmp_path
):
    from unitlab import UnitlabError
    from unitlab._downloader import download_dataset

    archive = _yolo_zip(
        {
            "detect/labels/train/a.txt": "0 0.5 0.5 0.2 0.2\n",
            "pictures-train.csv": "path,item,frame\n"
            "detect/images/train/a,i1,\ndetect/images/train/b,i2,\n",
        }
    )
    entries = [
        {"file_name": "a.jpg", "source": "https://files.test/a.jpg", "item": "i1"}
    ]
    _serve(monkeypatch, archive, {"https://files.test/a.jpg": b"a"})

    with pytest.raises(UnitlabError) as raised:
        download_dataset(_dataset_api(archive, entries, []), "r1", dest=tmp_path)

    assert raised.value.code == "pictures_missing"
    assert (
        tmp_path / "YOLOv8-r1_all" / "detect" / "images" / "train" / "a.jpg"
    ).exists()


def test_download_dataset_refuses_paths_outside_the_folder(monkeypatch, tmp_path):
    from unitlab._downloader import download_dataset

    archive = _yolo_zip({"pictures-train.csv": "path,item,frame\n../../escape,i1,\n"})
    entries = [
        {"file_name": "a.jpg", "source": "https://files.test/a.jpg", "item": "i1"}
    ]
    _serve(monkeypatch, archive, {"https://files.test/a.jpg": b"a"})

    with pytest.raises(ValueError, match="Path traversal"):
        download_dataset(_dataset_api(archive, entries, []), "r1", dest=tmp_path)


def test_yolo_download_files_lays_out_the_labels_and_pictures_in_dest(
    monkeypatch, tmp_path
):
    from unitlab._downloader import download_training_files

    archive = _yolo_zip(
        {
            "detect/data.yaml": "names: [cat]\ntrain: images/train\n",
            "detect/labels/train/cat.txt": "0 0.5 0.5 0.2 0.2\n",
            "pictures-train.csv": "path,item,frame\n"
            "detect/images/train/cat,i1,\nclassify/train/pets/cat,i1,\n",
        }
    )
    entries = [
        {"file_name": "abc.jpg", "source": "https://files.test/abc.jpg", "item": "i1"}
    ]
    posts = []
    requested = _serve(monkeypatch, archive, {"https://files.test/abc.jpg": b"cat"})
    dest = tmp_path / "data"

    folder = download_training_files(_dataset_api(archive, entries, posts), "r1", dest)

    assert folder == str(dest)
    assert (dest / "detect" / "data.yaml").exists()
    assert (dest / "detect" / "images" / "train" / "cat.jpg").read_bytes() == b"cat"
    # A classify place is the picture's class folder.
    assert (dest / "classify" / "train" / "pets" / "cat.jpg").read_bytes() == b"cat"
    # The labels zip went to a temporary folder, not into the dataset.
    assert not list(dest.glob("*.zip"))
    assert [post["download_type"] for post in posts] == ["annotation", "files"]
    assert requested == ["https://files.test/abc.jpg"]

    # Labels already in dest: used as they are, only the file list is asked.
    posts.clear()
    (dest / "detect" / "images" / "train" / "cat.jpg").unlink()
    download_training_files(_dataset_api(archive, entries, posts), "r1", dest)
    assert [post["download_type"] for post in posts] == ["files"]
    assert (dest / "detect" / "images" / "train" / "cat.jpg").exists()


def test_release_download_files_lays_out_yolo_only(monkeypatch):
    from types import SimpleNamespace

    from unitlab.resources.releases import Release

    calls = []
    monkeypatch.setattr(
        "unitlab._downloader.download_training_files",
        lambda api, release_id, dest: calls.append(("yolo", dest)) or "yolo",
    )
    monkeypatch.setattr(
        "unitlab._downloader.download_files",
        lambda api, release_id, dest: calls.append(("flat", dest)) or "flat",
    )
    client = SimpleNamespace(_api=object())

    for export_type in ("YOLOv8", "YOLOv5", "COCO", None):
        raw = {"pk": "r1", "export_type": export_type}
        Release._from_raw(client, raw).download_files(dest="d")

    assert calls == [("yolo", "d"), ("yolo", "d"), ("flat", "d"), ("flat", "d")]
