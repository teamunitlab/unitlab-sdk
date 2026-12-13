from __future__ import annotations

import asyncio
import csv
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import httpx
import tqdm

from ._http import _safe_path, error_text
from ._uploader import run_sync
from .exceptions import NetworkError, UnitlabError

DOWNLOAD_CONCURRENCY = 50


def download_annotation(
    api,
    release_id: str,
    split: str | None = None,
    dest: str | Path | None = None,
) -> str:
    payload = {"download_type": "annotation"}
    if split is not None:
        payload["split_type"] = split
    response = api.post(
        f"/api/sdk/releases/{release_id}/",
        json=payload,
        timeout=600.0,
    )
    file_url = response["file"]
    filename = os.path.basename(urlparse(file_url).path) or f"{release_id}.zip"
    destination = Path(dest) if dest is not None else Path()
    target = destination / filename
    partial = target.with_name(f"{target.name}.part")
    try:
        destination.mkdir(parents=True, exist_ok=True)
        with httpx.stream("GET", file_url, timeout=300.0) as stream:
            stream.raise_for_status()
            with partial.open("wb") as handle:
                for chunk in stream.iter_bytes():
                    handle.write(chunk)
        os.replace(partial, target)
    except (httpx.HTTPError, OSError) as exc:
        if partial.exists():
            partial.unlink()
        raise NetworkError(
            f"Failed to download release: {error_text(exc)}", exc
        ) from exc
    return str(target.resolve())


def download_files(api, release_id: str, dest: str | Path | None = None) -> str:
    response = api.post(
        f"/api/sdk/releases/{release_id}/",
        json={"download_type": "files"},
        timeout=600.0,
    )
    base_folder = str(Path(dest) if dest is not None else Path(release_id))
    os.makedirs(base_folder, exist_ok=True)
    pending = []
    for item in response:
        file_name = item["file_name"]
        file_path = _safe_path(base_folder, file_name)
        os.makedirs(os.path.dirname(file_path) or base_folder, exist_ok=True)
        if "content" in item:
            if not os.path.isfile(file_path):
                # Through a `.part` file like the media below: an existing file
                # is skipped on the next run, so a write cut short must never
                # appear under the final name.
                partial = f"{file_path}.part"
                with open(partial, "w", encoding="utf-8") as handle:
                    handle.write(item["content"])
                os.replace(partial, file_path)
        elif "source" in item and not os.path.isfile(file_path):
            pending.append((file_name, item["source"], file_path))
    _fetch(pending)
    return base_folder


def _fetch(pending) -> None:
    """Download ``(name, source URL, file path)`` items, DOWNLOAD_CONCURRENCY at a time.

    Each file goes through a ``.part`` file, so one cut short never appears
    under its final name. Raises NetworkError naming the failures after the
    others are done.
    """
    if not pending:
        return

    async def run() -> None:
        failures = []

        async def one(client, file_name, source, file_path):
            partial = f"{file_path}.part"
            try:
                async with client.stream("GET", source) as stream:
                    stream.raise_for_status()
                    with open(partial, "wb") as handle:
                        async for chunk in stream.aiter_bytes():
                            handle.write(chunk)
                os.replace(partial, file_path)
            except Exception as exc:
                if os.path.exists(partial):
                    os.remove(partial)
                failures.append((file_name, str(exc)))

        async def worker(client, queue, progress):
            for item in queue:
                await one(client, *item)
                progress.update(1)

        async with httpx.AsyncClient(timeout=600.0, follow_redirects=True) as client:
            with tqdm.tqdm(total=len(pending), ncols=80, disable=None) as progress:
                # A fixed set of workers share one iterator, so only
                # DOWNLOAD_CONCURRENCY tasks exist however many files are
                # pending (one task per file held 100k tasks for 100k files).
                queue = iter(pending)
                workers = min(DOWNLOAD_CONCURRENCY, len(pending))
                await asyncio.gather(
                    *(worker(client, queue, progress) for _ in range(workers))
                )
        if failures:
            summary = "; ".join(f"{name}: {error}" for name, error in failures[:5])
            raise NetworkError(
                f"Failed to download {len(failures)} of {len(pending)} files. {summary}"
            )

    run_sync(run())


# --- YOLO releases: download_files lays out an Ultralytics dataset ---
#
# Server side (nbackend docs/release-export-trainable-yolo.md): a YOLO export
# zip holds ``<task>/data.yaml``, ``<task>/labels/<split>/<stem>.txt`` and
# ``pictures-<split>.csv`` rows ``path,item,frame`` naming where each picture
# goes (``path`` relative to the dataset root, no extension); the Release's
# file list (``download_type: files``) names each entry's ``item`` and, for
# video and medical frames, ``frame``.
#
#   Release.download_files(dest)   YOLO release (``export_type``) ->
#     download_training_files      labels zip unpacked into dest unless dest
#                                  already holds pictures-*.csv, then
#     _place_pictures              one download per (item, frame), its other
#                                  places hard links (a copy where linking
#                                  fails)
#   any other format -> download_files (flat, as before)
#
# download_dataset is the same placement into ``<dest>/<zip name>/`` from an
# annotation download (one split or all); kept for callers of the 3.2.2 work.
YOLO_EXPORT_TYPES = ("YOLOv8", "YOLOv5")


def download_training_files(
    api, release_id: str, dest: str | Path | None = None
) -> str:
    """``download_files`` of a YOLO Release: a folder ready for ``yolo train``.

    The pictures' places come from the export's ``pictures-<split>.csv``,
    and pictures without their labels train nothing, so the labels are
    fetched too: when ``dest`` holds no ``pictures-*.csv`` yet, the
    all-splits annotation zip (labels only, small next to the pictures) is
    downloaded to a temporary folder and unpacked into ``dest``; otherwise
    the labels there are used as they are (a rerun, or a zip the caller
    unpacked into ``dest``). Then every picture goes to
    ``<task>/images/<split>/<stem>.<ext>`` (classify: its class folder;
    video/medical: one picture per labelled frame). Afterwards
    ``yolo train data=<dest>/detect/data.yaml`` finds everything.

    Returns:
        The dataset folder (``dest``, default the Release ID).

    Raises:
        UnitlabError: As ``_place_pictures``.
    """
    folder = Path(dest) if dest is not None else Path(release_id)
    if not any(folder.glob("pictures-*.csv")):
        with tempfile.TemporaryDirectory() as scratch:
            _unpack(Path(download_annotation(api, release_id, None, scratch)), folder)
    return _place_pictures(api, release_id, folder)


def download_dataset(
    api,
    release_id: str,
    split: str | None = None,
    dest: str | Path | None = None,
) -> str:
    """Download a YOLO release export and lay its pictures out next to its labels.

    Unpacks the annotation zip (``split`` or all) into
    ``<dest>/<zip name without .zip>/`` and places the pictures there
    (``_place_pictures``).

    Returns:
        The dataset folder.
    """
    archive = Path(download_annotation(api, release_id, split, dest))
    folder = archive.with_name(archive.name[: -len(archive.suffix)] or "dataset")
    _unpack(archive, folder)
    return _place_pictures(api, release_id, folder)


def _unpack(archive: Path, folder: Path) -> None:
    """Unpack ``archive`` into ``folder``; a member outside it raises ValueError."""
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            target = _safe_path(str(folder), info.filename)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as source, open(target, "wb") as handle:
                shutil.copyfileobj(source, handle)


def _place_pictures(api, release_id: str, folder: Path) -> str:
    """Put every picture ``folder``'s ``pictures-*.csv`` lists at ``<path><extension>``.

    Asks the Release's file list once; one download per (item, frame), the
    other places hard links (a copy where linking fails). Files already
    there are kept, so a rerun only fetches what is missing.

    Returns:
        ``folder``.

    Raises:
        UnitlabError: The folder lists no pictures (``code="no_pictures_listed"``:
            not a YOLO export of this layout), or listed pictures are missing
            from the Release's files (``code="pictures_missing"``; the rest
            are in place).
    """
    places = {}
    for listing in sorted(folder.glob("pictures-*.csv")):
        with listing.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                frame = int(row["frame"]) if row["frame"] else None
                places.setdefault((row["item"], frame), []).append(row["path"])
    if not places:
        raise UnitlabError(
            "This archive lists no pictures: only a YOLO export of a Release "
            "made on or after 2026-12-13 can be laid out with its pictures.",
            code="no_pictures_listed",
        )
    entries = api.post(
        f"/api/sdk/releases/{release_id}/",
        json={"download_type": "files"},
        timeout=600.0,
    )
    pending, links = [], []
    for entry in entries:
        paths = places.pop((entry.get("item"), entry.get("frame")), None)
        if not paths or "source" not in entry:
            continue
        extension = os.path.splitext(entry["file_name"])[1]
        first, *others = [_safe_path(str(folder), path + extension) for path in paths]
        for path in (first, *others):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        if not os.path.isfile(first):
            pending.append((entry["file_name"], entry["source"], first))
        links.extend((first, other) for other in others)
    _fetch(pending)
    for first, other in links:
        if os.path.isfile(other):
            continue
        try:
            os.link(first, other)
        except OSError:
            shutil.copyfile(first, other)
    if places:
        raise UnitlabError(
            f"{len(places)} pictures the export lists are not among the "
            f"Release's files; the other pictures are in {folder}.",
            code="pictures_missing",
        )
    return str(folder)
