from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx
import tqdm

from ._http import _extract_error_message, error_text, raise_for_response
from .exceptions import (
    AmbiguousUploadCompletionError,
    NetworkError,
    SubscriptionError,
)
from .types import UploadFailure, UploadResult

UPLOAD_CONCURRENCY = 20
RETRY_COUNT = 3
RETRY_DELAY_SECONDS = 5
TILED_PART_CONCURRENCY = 3
TILED_PART_MAX_ATTEMPTS = 3
TILED_PART_RETRY_DELAY_SECONDS = 2
TILED_MULTIPART_MIN_TIFF_BYTES = 8 * 1024 * 1024
# Video, medical, audio and PDF files above DIRECT_UPLOAD_MIN_BYTES go straight
# to storage through the same multipart endpoints as tiled files. The form POST
# accepts them only up to DIRECT_FAMILY_SIMPLE_UPLOAD_MAX_BYTES: Unitlab's
# production API sits behind a proxy that rejects larger request bodies, so the
# route is chosen by size up front, never by trying the POST first. 64 MiB is
# one multipart part and leaves room under that cap for the form's overhead.
DIRECT_UPLOAD_GENERIC_TYPES = {"video", "medical", "audio", "document"}
DIRECT_UPLOAD_MIN_BYTES = 64 * 1024 * 1024
DIRECT_FAMILY_SIMPLE_UPLOAD_MAX_BYTES = 100 * 1024 * 1024
# Direct form uploads (3.2.1): a server that stores uploads in the Region that
# serves them (`upload-info.direct_uploads`) takes files the form POST would
# carry as a multipart upload into that Region's bucket; its `complete` then
# runs the unchanged form code on the stored object. One initiate signs at
# most this many files (the server's DIRECT_FORM_INITIATE_MAX_FILES).
_DIRECT_INITIATE_BATCH = 50
AMBIGUOUS_TIFF_EXTENSIONS = {"tif", "tiff"}
GEOSPATIAL_TILED_EXTENSIONS = {
    "jp2",
    "cog",
    "geotiff",
    "gtif",
    "gtiff",
    "img",
    "ntf",
    "nitf",
}
# BIF and AVS require the backend's OpenSlide 4.0.1+ image contract.
PATHOLOGY_TILED_EXTENSIONS = {
    "svs",
    "avs",
    "ndpi",
    "scn",
    "bif",
    "svslide",
    "tf2",
    "tf8",
    "btf",
}
TILED_EXTENSIONS = (
    AMBIGUOUS_TIFF_EXTENSIONS | GEOSPATIAL_TILED_EXTENSIONS | PATHOLOGY_TILED_EXTENSIONS
)

EXTENSIONS_BY_GENERIC_TYPE: dict[str, set[str]] = {
    "img": {"jpg", "png", "jpeg", "webp", "gif", "bmp", "ico", "svg"},
    "text": {"txt"},
    "html": {"html", "htm"},
    "video": {"mp4", "avi", "mov", "webm", "mkv", "m4v", "wmv", "flv"},
    "audio": {"mp3", "wav", "ogg", "aac", "flac", "m4a"},
    "medical": {"dcm", "nii", "nii.gz", "nrrd"},
    "document": {"pdf"},
    "timeseries": {"csv"},
    "geospatial": AMBIGUOUS_TIFF_EXTENSIONS | GEOSPATIAL_TILED_EXTENSIONS,
    "pathology": PATHOLOGY_TILED_EXTENSIONS,
}


# Data types only a declaration selects: a `.json` or `.jsonl` file is a
# conversation file only when the caller says so, so these never take part in
# detection. `.jsonl` holds one OpenAI-style chat (`{"messages": [...]}`) per line.
DECLARED_ONLY_EXTENSIONS: dict[str, set[str]] = {"conversation": {"json", "jsonl"}}


def extension_for_filename(filename: str) -> str:
    name = filename.lower()
    if name.endswith(".nii.gz"):
        return "nii.gz"
    return name.rsplit(".", 1)[-1] if "." in name else ""


def detect_generic_type(filename: str) -> str | None:
    extension = extension_for_filename(filename)
    if extension in AMBIGUOUS_TIFF_EXTENSIONS:
        return None
    for generic_type, extensions in EXTENSIONS_BY_GENERIC_TYPE.items():
        if extension in extensions:
            return generic_type
    return None


def known_extensions() -> set[str]:
    return {value for values in EXTENSIONS_BY_GENERIC_TYPE.values() for value in values}


def _has_dicom_marker(path: Path) -> bool:
    """Return True for a DICOM file: the format puts ``DICM`` at byte 128."""
    try:
        with path.open("rb") as handle:
            handle.seek(128)
            return handle.read(4) == b"DICM"
    except OSError:
        return False


def detect_file_generic_type(path: Path) -> str | None:
    """Return a file's data type from its name, or from its content for DICOM.

    DICOM files are commonly named without a usable extension (``IM00001``, or
    a UID whose last dotted part only looks like one), so the name cannot
    identify them; the ``DICM`` marker can. Only a file whose extension no data
    type lists is opened, and only four bytes of it are read.
    """
    detected = detect_generic_type(path.name)
    if detected is not None:
        return detected
    if extension_for_filename(path.name) in known_extensions():
        # An ambiguous TIFF: the server classifies it from its content.
        return None
    return "medical" if _has_dicom_marker(path) else None


def _declared_type(path: Path, generic_type: str | None) -> str | None:
    """Return the data type to state when a direct upload is initiated, if any.

    The caller's own ``generic_type`` wins. Otherwise only a DICOM file found
    by its marker is declared: the server cannot tell from such a name, and at
    ``initiate`` it has no bytes to look at. The form upload gets no such
    field: the server checks the marker itself there, and its form accepts a
    declared type only for the data types a caller really chooses (CSV
    readings, tiled imagery).
    """
    if generic_type is not None:
        return generic_type
    if detect_generic_type(path.name) is None and (
        detect_file_generic_type(path) == "medical"
    ):
        return "medical"
    return None


def _declared_fields(path: Path, generic_type: str | None) -> dict[str, Any] | None:
    """Return the ``initiate`` fields that state this file's data type, if any."""
    declared = _declared_type(path, generic_type)
    return {"generic_type": declared} if declared else None


def collect_files(source: str | Path, accepted: set[str] | None = None) -> list[Path]:
    source_path = Path(source).expanduser()
    if source_path.is_file():
        candidates = [source_path]
    elif source_path.is_dir():
        candidates = sorted(path for path in source_path.rglob("*") if path.is_file())
    else:
        raise ValueError(f"Source {source_path} does not exist")
    allowed = accepted if accepted is not None else known_extensions()
    return [
        path
        for path in candidates
        if extension_for_filename(path.name) in allowed
        # A DICOM file without a usable extension, where medical is accepted.
        or ("dcm" in allowed and detect_file_generic_type(path) == "medical")
    ]


def run_sync(coroutine):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, coroutine).result()


async def _post_file(
    client: httpx.AsyncClient,
    endpoint: str,
    path: Path,
    *,
    data: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        with path.open("rb") as handle:
            response = await client.post(
                endpoint,
                files={"file": (path.name, handle)},
                data=data,
            )
        if response.status_code in (401, 403):
            raise_for_response(response)
        if response.status_code >= 400:
            return None, _extract_error_message(response)
        raise_for_response(response)
        return response.json(), None
    except SubscriptionError:
        raise
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        return None, error_text(exc)
    except ValueError:
        return None, "Unexpected response format"


class _FallbackToSimpleUploadError(Exception):
    pass


class _TiledUploadRejectedError(Exception):
    pass


class _FilePartStream(httpx.AsyncByteStream):
    def __init__(self, path: Path, start: int, size: int):
        self.path = path
        self.start = start
        self.size = size

    async def __aiter__(self):
        remaining = self.size
        with self.path.open("rb") as handle:
            handle.seek(self.start)
            while remaining:
                chunk = handle.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise OSError(f"Unexpected end of file: {self.path}")
                remaining -= len(chunk)
                yield chunk


def _response_json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise NetworkError("Unexpected response format", exc) from exc
    if not isinstance(payload, dict):
        raise NetworkError("Unexpected response format")
    return payload


def _can_fallback_from_initiate(response: httpx.Response) -> bool:
    if response.status_code == 404:
        return True
    return not response.is_success and (
        "direct_upload_unavailable" in _extract_error_message(response)
    )


def _should_use_tiled_multipart(path: Path) -> bool:
    extension = extension_for_filename(path.name)
    if extension not in TILED_EXTENSIONS:
        return False
    return extension not in AMBIGUOUS_TIFF_EXTENSIONS or (
        path.stat().st_size > TILED_MULTIPART_MIN_TIFF_BYTES
    )


def _should_use_direct_upload(
    path: Path, generic_type: str | None, *, images: bool = False
) -> bool:
    """Return True when the file goes through the tiled multipart routes.

    ``images``: the server takes form-path files direct, so pictures above
    the threshold take the multipart routes too, as the web uploader does
    (the server's tiled initiate accepts ``img``). Off, they keep the form
    POST exactly as before 3.2.1.
    """
    return (
        generic_type in DIRECT_UPLOAD_GENERIC_TYPES
        or (images and generic_type == "img")
    ) and path.stat().st_size > DIRECT_UPLOAD_MIN_BYTES


def _goes_direct(path: Path, generic_type: str | None, *, images: bool) -> bool:
    """Return True for a file the form POST would carry and initiate accepts.

    Tiled and large direct-family files keep their multipart routes; an empty
    file or one above the form POST's 100 MiB is refused at initiate, so it
    keeps the POST, which gives the real error.
    """
    return (
        not _should_use_direct_upload(path, generic_type, images=images)
        and not _should_use_tiled_multipart(path)
        and 0 < path.stat().st_size <= DIRECT_FAMILY_SIMPLE_UPLOAD_MAX_BYTES
    )


def _checked_parts(initiated: dict[str, Any], file_size: int) -> tuple[int, list]:
    """Return an initiate answer's part size and its part URLs in order.

    Raises KeyError/TypeError/ValueError when the answer cannot cover the file.
    """
    part_size = int(initiated["part_size"])
    part_urls = list(initiated["part_urls"])
    if part_size < 1 or not part_urls:
        raise ValueError("missing multipart fields")
    part_urls.sort(key=lambda part: int(part["part_number"]))
    if [int(part["part_number"]) for part in part_urls] != list(
        range(1, len(part_urls) + 1)
    ):
        raise ValueError("invalid multipart part numbers")
    if len(part_urls) != max(1, (file_size + part_size - 1) // part_size) or any(
        not part.get("url") for part in part_urls
    ):
        raise ValueError("invalid multipart part URLs")
    return part_size, part_urls


async def _put_tiled_part(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    path: Path,
    *,
    url: str,
    start: int,
    size: int,
    get_url: Callable[[str | None], Awaitable[str]] | None = None,
    headers: dict[str, str] | None = None,
) -> str:
    # `headers`: what a direct form upload's single-PUT URL signs (the
    # object's Content-Type and Cache-Control, and `If-None-Match: *`: it
    # stores only a missing object, a repeat answers 412), sent verbatim;
    # storage refuses the PUT without them. Multipart part URLs list none.
    # No retry where sending the bytes again cannot pass, so the caller's
    # fallback runs at once: a 412, and a 403 on a URL nobody renews (no
    # `get_url`; tiled parts get a fresh URL through it).
    last_error: Exception | None = None
    rejected_url = None
    for attempt in range(TILED_PART_MAX_ATTEMPTS):
        try:
            async with semaphore:
                if get_url is not None:
                    url = await get_url(rejected_url)
                response = await client.put(
                    url,
                    content=_FilePartStream(path, start, size),
                    headers={"Content-Length": str(size), **(headers or {})},
                )
                rejected_url = url if response.status_code == 403 else None
            response.raise_for_status()
            etag = response.headers.get("etag")
            if not etag:
                raise NetworkError("Part upload returned no ETag.")
            return etag.strip('"')
        except (httpx.HTTPError, OSError, NetworkError) as exc:
            last_error = exc
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 412 or (status == 403 and get_url is None):
                break
            if attempt + 1 < TILED_PART_MAX_ATTEMPTS:
                await asyncio.sleep(TILED_PART_RETRY_DELAY_SECONDS * (attempt + 1))
    raise NetworkError(
        f"Multipart part upload failed: {error_text(last_error)}", last_error
    )


async def _abort_tiled_upload(
    client: httpx.AsyncClient,
    endpoint: str,
    upload_token: str,
) -> None:
    with suppress(httpx.HTTPError, httpx.TimeoutException):
        await client.post(f"{endpoint}/abort/", json={"upload_token": upload_token})


async def _upload_tiled_file(
    api_client: httpx.AsyncClient,
    storage_client: httpx.AsyncClient,
    part_semaphore: asyncio.Semaphore,
    endpoint: str,
    path: Path,
    *,
    session_id: str | None = None,
    complete_fields: dict[str, Any] | None = None,
    initiate_fields: dict[str, Any] | None = None,
    fall_back_on_rejected_initiate: bool = False,
) -> dict[str, Any]:
    file_size = path.stat().st_size
    initiate = {
        "file_name": path.name,
        "file_size": file_size,
        **(initiate_fields or {}),
    }
    if session_id:
        initiate["session_id"] = session_id
    try:
        response = await api_client.post(f"{endpoint}/initiate/", json=initiate)
    except (httpx.HTTPError, httpx.TimeoutException) as exc:
        raise _TiledUploadRejectedError(error_text(exc)) from exc
    if _can_fallback_from_initiate(response):
        raise _FallbackToSimpleUploadError(_extract_error_message(response))
    if response.status_code in (401, 403):
        raise_for_response(response)
    if response.status_code >= 400:
        if fall_back_on_rejected_initiate:
            # A server that predates direct upload for this family refuses the
            # initiate; the form POST still accepts a file this size there.
            raise _FallbackToSimpleUploadError(_extract_error_message(response))
        raise _TiledUploadRejectedError(_extract_error_message(response))
    initiated = _response_json(response)
    upload_token = str(initiated.get("upload_token") or "")
    try:
        if not upload_token:
            raise ValueError("missing multipart fields")
        part_size, part_urls = _checked_parts(initiated, file_size)
        loop = asyncio.get_running_loop()
        expires_in = float(initiated.get("expires_in", 43200))
        renew_at = loop.time() + expires_in * 0.75
        renewal_lock = asyncio.Lock()
        urls = {int(part["part_number"]): str(part["url"]) for part in part_urls}

        async def get_url(number: int, rejected_url: str | None = None) -> str:
            nonlocal upload_token, renew_at
            async with renewal_lock:
                if loop.time() >= renew_at or (
                    rejected_url is not None and urls[number] == rejected_url
                ):
                    try:
                        response = await api_client.post(
                            f"{endpoint}/refresh/",
                            json={
                                "upload_token": upload_token,
                                "part_numbers": list(urls),
                            },
                        )
                        response.raise_for_status()
                        fresh = _response_json(response)
                        new_urls = {
                            int(part["part_number"]): str(part["url"])
                            for part in fresh["part_urls"]
                        }
                        if new_urls.keys() != urls.keys() or not fresh["upload_token"]:
                            raise ValueError("missing refreshed multipart fields")
                        urls.update(new_urls)
                        upload_token = str(fresh["upload_token"])
                        renew_at = loop.time() + float(fresh["expires_in"]) * 0.75
                    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                        raise NetworkError("Multipart URL renewal failed", exc) from exc
                return urls[number]

        async def keep_upload_active():
            # A single slow PUT can outlive the token. Renew independently of
            # part completion; transient failures retry at the next interval.
            event = asyncio.Event()
            while True:
                try:
                    await asyncio.wait_for(
                        event.wait(), timeout=max(1, min(3600, expires_in / 4))
                    )
                except asyncio.TimeoutError:
                    with suppress(NetworkError):
                        await get_url(1)

        renewal_task = asyncio.create_task(keep_upload_active())
        part_tasks = [
            asyncio.create_task(
                _put_tiled_part(
                    storage_client,
                    part_semaphore,
                    path,
                    url=str(part["url"]),
                    get_url=lambda rejected, number=int(part["part_number"]): get_url(
                        number, rejected
                    ),
                    start=(int(part["part_number"]) - 1) * part_size,
                    size=min(
                        part_size,
                        file_size - (int(part["part_number"]) - 1) * part_size,
                    ),
                )
            )
            for part in part_urls
        ]
        try:
            parts = await asyncio.gather(*part_tasks)
            await get_url(1)
        except Exception:
            for task in part_tasks:
                task.cancel()
            await asyncio.gather(*part_tasks, return_exceptions=True)
            raise
        finally:
            renewal_task.cancel()
            with suppress(asyncio.CancelledError):
                await renewal_task
    except (KeyError, TypeError, ValueError, NetworkError) as exc:
        if upload_token:
            await _abort_tiled_upload(api_client, endpoint, upload_token)
        if isinstance(exc, NetworkError):
            raise
        raise NetworkError(
            f"Invalid multipart initiation response: {exc}", exc
        ) from exc

    completion = {
        "upload_token": upload_token,
        "parts": [
            {"part_number": int(part["part_number"]), "etag": etag}
            for part, etag in zip(part_urls, parts, strict=True)
        ],
        **(complete_fields or {}),
    }
    try:
        response = await api_client.post(f"{endpoint}/complete/", json=completion)
        raise_for_response(response)
        return _response_json(response)
    except Exception as exc:
        raise AmbiguousUploadCompletionError(
            "The upload finished but its confirmation was lost. Check the data "
            "list before re-uploading; the file may already be processing.",
            exc,
        ) from exc


# --- Direct form uploads ---
#
# Chain per run: _direct_tickets() asks `<base>/direct-uploads/initiate/` for a
# ticket per form-path file (_goes_direct), up to _DIRECT_INITIATE_BATCH per
# request -> _upload_file() hands a file with a ticket to _send_direct(), which
# PUTs its parts to the presigned URLs and posts `complete` with the fields the
# form POST would have carried. Every way out keeps the 3.2.0 result:
#   - initiate 404 / `direct_upload_unavailable` -> None: the run stops asking
#     and uses the form POST (the server predates the routes or has them off);
#   - any other initiate failure -> that batch uses the form POST;
#   - a part that will not PUT after its retries (at once on a 412 or 403)
#     -> that file's form POST, into the main Region (it is <= 100 MiB, which
#     the POST accepts). Nothing is aborted: the server's bucket lifecycle
#     reaps an open multipart upload; a single PUT's object, if one was
#     stored, is not reaped (it stays unused, never completed).
# A one-part file asks for a single PUT (`single_put`): one URL, living 1 h,
# whose part entry lists headers the PUT sends verbatim (Content-Type,
# Cache-Control, `If-None-Match: *`).
# `complete` is idempotent per ticket on the server (it answers the first item
# and charges once), so a lost answer is asked again instead of being reported.


async def _initiate_direct(
    api: httpx.AsyncClient, base: str, files: list[Path]
) -> list[dict[str, Any]] | None:
    """Ask the server for one direct upload per file, in the files' order.

    ``base`` is the route prefix (``/api/sdk/projects/<id>`` or
    ``/api/sdk/data-assets``). Returns None when the server refuses direct
    uploads (404 or ``direct_upload_unavailable``); raises the SDK's errors
    for 401/403 like the form POST; raises _FallbackToSimpleUploadError for
    anything else, so the caller sends those files by form POST.
    """
    try:
        response = await api.post(
            f"{base}/direct-uploads/initiate/",
            json={
                "files": [
                    {"file_name": path.name, "file_size": path.stat().st_size}
                    for path in files
                ],
                # A one-part file may then get one PUT URL with `headers`
                # to send (no multipart upload to start or complete).
                "single_put": True,
            },
        )
    except httpx.TransportError as exc:
        raise _FallbackToSimpleUploadError(error_text(exc)) from exc
    if _can_fallback_from_initiate(response):
        return None
    if response.status_code in (401, 403):
        raise_for_response(response)
    if not response.is_success:
        raise _FallbackToSimpleUploadError(_extract_error_message(response))
    try:
        uploads = response.json()["uploads"]
        if not isinstance(uploads, list) or len(uploads) != len(files):
            raise ValueError("one upload per file expected")
    except (KeyError, TypeError, ValueError) as exc:
        raise _FallbackToSimpleUploadError(
            f"Unexpected initiate answer: {exc}"
        ) from exc
    return uploads


async def _direct_tickets(
    api: httpx.AsyncClient, base: str, files: list[Path]
) -> dict[Path, dict[str, Any]] | None:
    """Return a direct upload ticket per file, or None once the server refuses.

    A batch whose initiate failed otherwise gets no tickets: its files keep the
    form POST.
    """
    tickets: dict[Path, dict[str, Any]] = {}
    for start in range(0, len(files), _DIRECT_INITIATE_BATCH):
        batch = files[start : start + _DIRECT_INITIATE_BATCH]
        try:
            uploads = await _initiate_direct(api, base, batch)
        except _FallbackToSimpleUploadError:
            continue
        if uploads is None:
            return None
        tickets.update(zip(batch, uploads, strict=True))
    return tickets


async def _send_direct(
    api: httpx.AsyncClient,
    base: str,
    ticket: dict[str, Any],
    path: Path,
    fields: dict[str, Any],
    *,
    storage: httpx.AsyncClient,
) -> dict[str, Any]:
    """PUT a file to its ticket's part URLs, then complete it with ``fields``.

    ``storage`` is a client without the API key: S3 refuses a presigned
    request that carries a second signature. ``fields`` are the form POST's
    own fields (list values repeat the field, as the POST sends them); the
    complete is multipart/form-data like the POST, plus ``upload_token`` and
    ``parts`` (JSON ``[{part_number, etag}]``). Returns the POST's answer.

    Raises _FallbackToSimpleUploadError when the ticket is unusable or a part
    will not upload (the caller then POSTs the file), _TiledUploadRejectedError
    with the server's message when ``complete`` refuses the file.
    """
    file_size = path.stat().st_size
    try:
        upload_token = str(ticket["upload_token"] or "")
        if not upload_token:
            raise ValueError("missing multipart fields")
        part_size, part_urls = _checked_parts(ticket, file_size)
    except (KeyError, TypeError, ValueError) as exc:
        raise _FallbackToSimpleUploadError(
            f"Unexpected initiate answer: {exc}"
        ) from exc
    numbers = [int(part["part_number"]) for part in part_urls]
    # A form-path file is at most two parts; they go up side by side.
    semaphore = asyncio.Semaphore(len(part_urls))
    results = await asyncio.gather(
        *(
            _put_tiled_part(
                storage,
                semaphore,
                path,
                url=str(part["url"]),
                start=(number - 1) * part_size,
                size=min(part_size, file_size - (number - 1) * part_size),
                headers=part.get("headers"),
            )
            for number, part in zip(numbers, part_urls, strict=True)
        ),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, NetworkError):
            raise _FallbackToSimpleUploadError(str(result)) from result
        if isinstance(result, BaseException):
            raise result
    form = {
        **fields,
        "upload_token": upload_token,
        "parts": json.dumps(
            [
                {"part_number": number, "etag": etag}
                for number, etag in zip(numbers, results, strict=True)
            ]
        ),
    }
    # `(None, value)` parts: httpx sends `data=` alone url-encoded, and the
    # route takes the POST's multipart/form-data.
    parts = [
        (name, (None, str(value)))
        for name, values in form.items()
        for value in (values if isinstance(values, list) else [values])
    ]
    last_error = ""
    for attempt in range(RETRY_COUNT + 1):
        if attempt:
            await asyncio.sleep(RETRY_DELAY_SECONDS)
        try:
            response = await api.post(f"{base}/direct-uploads/complete/", files=parts)
        except httpx.TransportError as exc:
            last_error = error_text(exc)
            continue
        if response.status_code < 500:
            break
        last_error = _extract_error_message(response)
    else:
        raise _TiledUploadRejectedError(last_error)
    if response.status_code in (401, 403):
        raise_for_response(response)
    if response.status_code >= 400:
        raise _TiledUploadRejectedError(_extract_error_message(response))
    try:
        return _response_json(response)
    except NetworkError as exc:
        raise _TiledUploadRejectedError(str(exc)) from exc


async def _upload_file(
    api_client: httpx.AsyncClient,
    storage_client: httpx.AsyncClient,
    part_semaphore: asyncio.Semaphore,
    path: Path,
    *,
    simple_endpoint: str,
    simple_data: dict[str, Any],
    tiled_endpoint: str,
    session_id: str | None = None,
    complete_fields: dict[str, Any] | None = None,
    generic_type: str | None = None,
    initiate_fields: dict[str, Any] | None = None,
    direct_base: str | None = None,
    direct_ticket: dict[str, Any] | None = None,
    large_images: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Upload one file by the route its type, size and the server choose.

    ``direct_ticket`` (from _direct_tickets, with its ``direct_base``) sends a
    form-path file direct; the file was routed when the ticket was asked for.
    ``large_images``: the server takes uploads direct, so pictures above
    DIRECT_UPLOAD_MIN_BYTES use the multipart routes (_should_use_direct_upload).
    """
    if direct_ticket is not None and direct_base is not None:
        try:
            return (
                await _send_direct(
                    api_client,
                    direct_base,
                    direct_ticket,
                    path,
                    simple_data,
                    storage=storage_client,
                ),
                None,
            )
        except _FallbackToSimpleUploadError:
            pass
        except _TiledUploadRejectedError as exc:
            return None, str(exc)
        return await _post_file(api_client, simple_endpoint, path, data=simple_data)
    direct = _should_use_direct_upload(path, generic_type, images=large_images)
    if direct or _should_use_tiled_multipart(path):
        try:
            payload = await _upload_tiled_file(
                api_client,
                storage_client,
                part_semaphore,
                tiled_endpoint,
                path,
                session_id=session_id,
                complete_fields=complete_fields,
                initiate_fields=initiate_fields if direct else None,
                # Only while the form POST could still take the file; above
                # that the initiate refusal is the answer to report.
                fall_back_on_rejected_initiate=direct
                and path.stat().st_size <= DIRECT_FAMILY_SIMPLE_UPLOAD_MAX_BYTES,
            )
            if direct:
                # Callers that treat form-POSTed files specially (medical
                # series finalize) need to know this one took the other road.
                payload["direct_upload"] = True
            return payload, None
        except _FallbackToSimpleUploadError:
            pass
        except _TiledUploadRejectedError as exc:
            return None, str(exc)
        except NetworkError as exc:
            # A part that would not upload fails THIS file, like a transport
            # error on the form POST these families used before; the rest of
            # the batch goes on and the caller still gets its UploadResult.
            # Subclasses are answers that must stop the batch (an ambiguous
            # completion, a plan or permission refusal) and keep propagating,
            # as does everything for tiled files, whose behaviour is unchanged.
            if not direct or type(exc) is not NetworkError:
                raise
            return None, str(exc)
    return await _post_file(
        api_client,
        simple_endpoint,
        path,
        data=simple_data,
    )


async def _gather_uploads(tasks):
    """Let every started file settle before surfacing an uncertain completion."""
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            raise result
    return results


async def _finalize_medical_upload(client, endpoint: str, batch_queue_id: str) -> None:
    last_error = "Medical finalization failed."
    for attempt in range(RETRY_COUNT + 1):
        try:
            response = await client.post(endpoint)
            if response.status_code >= 500:
                last_error = _extract_error_message(response)
                if attempt < RETRY_COUNT:
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                    continue
                break
            raise_for_response(response)
            return
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            last_error = error_text(exc)
            if attempt < RETRY_COUNT:
                await asyncio.sleep(RETRY_DELAY_SECONDS)
                continue
            break
    raise NetworkError(
        f"Medical finalization failed for Batch Queue {batch_queue_id}: {last_error}"
    )


def _project_files(
    source: str | Path,
    upload_info: dict[str, Any],
    generic_type: str | None = None,
) -> tuple[list[Path], list[UploadFailure]]:
    accepted = {
        str(value).lower().lstrip(".")
        for value in upload_info.get("accepted_formats", [])
    } or known_extensions()
    if generic_type in DECLARED_ONLY_EXTENSIONS:
        # The declaration applies to every file sent, so only its own
        # extensions are collected from the source.
        accepted = set(DECLARED_ONLY_EXTENSIONS[generic_type])
    files = collect_files(source, accepted)
    max_sizes = {
        str(key): None if value is None else int(value)
        for key, value in (upload_info.get("max_file_sizes") or {}).items()
    }
    # `max_file_sizes` holds what a form POST accepts. A server with direct
    # upload for video/medical/audio/PDF also reports the higher ceiling such a
    # file may reach that way; a server without it reports nothing here, and
    # the POST ceiling keeps applying.
    direct_max_sizes = {
        str(key): int(value)
        for key, value in (upload_info.get("direct_max_file_sizes") or {}).items()
    }
    project_type = upload_info.get("generic_type")
    fallback = upload_info.get("max_file_size")
    result = []
    failures = []
    for path in files:
        file_generic_type = (
            generic_type or detect_file_generic_type(path) or project_type
        )
        max_size = max_sizes.get(file_generic_type)
        if file_generic_type not in max_sizes and project_type and fallback is not None:
            max_size = int(fallback)
        if file_generic_type in direct_max_sizes and _should_use_direct_upload(
            path, file_generic_type
        ):
            max_size = direct_max_sizes[file_generic_type]
        if max_size is None or path.stat().st_size <= max_size:
            result.append(path)
        else:
            failures.append(
                UploadFailure(
                    path,
                    f"File is {path.stat().st_size} bytes; "
                    f"maximum is {max_size} bytes.",
                )
            )
    return result, failures


async def _upload_project_async(
    api,
    project_id: str,
    files: list[Path],
    *,
    session_id: str,
    fps: float,
    generic_type: str | None,
    primary_column: str | None,
    batch_size: int,
    show_progress: bool,
    max_concurrent_uploads: int = UPLOAD_CONCURRENCY,
    direct_uploads: bool = False,
) -> UploadResult:
    failures: list[UploadFailure] = []
    responses: list[dict[str, Any]] = []
    successful_medical = False
    batch_error: Exception | None = None
    # Set while the server takes form-path files direct (`upload-info`
    # advertised it and no initiate has refused); a refusal ends it for the run.
    direct_base = f"/api/sdk/projects/{project_id}" if direct_uploads else None
    # Files in flight at once; a slow server (one local web process) answers
    # each upload in seconds, so fewer at a time avoids long queues.
    chunk_size = max(1, min(max_concurrent_uploads, batch_size))
    progress = tqdm.tqdm(total=len(files), ncols=80, disable=not show_progress)
    try:
        part_semaphore = asyncio.Semaphore(TILED_PART_CONCURRENCY)
        async with (
            api.async_client() as client,
            httpx.AsyncClient(timeout=600.0) as storage_client,
        ):
            for start in range(0, len(files), chunk_size):
                chunk = files[start : start + chunk_size]
                tasks = []
                generic_types = [
                    generic_type or detect_file_generic_type(path) for path in chunk
                ]
                tickets: dict[Path, dict[str, Any]] | None = {}
                if direct_base is not None:
                    try:
                        tickets = await _direct_tickets(
                            client,
                            direct_base,
                            [
                                path
                                for path, file_type in zip(
                                    chunk, generic_types, strict=True
                                )
                                if _goes_direct(path, file_type, images=True)
                            ],
                        )
                    except Exception as exc:
                        # A 401/403 at initiate stops the run like one from an
                        # upload: earlier chunks' DICOM series still finalize.
                        batch_error = exc
                        break
                    if tickets is None:
                        direct_base, tickets = None, {}
                for path, file_generic_type in zip(chunk, generic_types, strict=True):
                    declared_type = _declared_type(path, generic_type)
                    fields = {"session_id": session_id}
                    if file_generic_type == "video":
                        fields["fps"] = str(fps)
                    if generic_type is not None:
                        fields["generic_type"] = generic_type
                    if primary_column is not None:
                        fields["primary_column"] = primary_column
                    initiate_fields: dict[str, Any] = {}
                    if file_generic_type == "video":
                        initiate_fields["fps"] = fps
                    if declared_type is not None:
                        initiate_fields["generic_type"] = declared_type
                    tasks.append(
                        _upload_file(
                            client,
                            storage_client,
                            part_semaphore,
                            path,
                            simple_endpoint=(
                                f"/api/sdk/projects/{project_id}/upload-data/"
                            ),
                            simple_data=fields,
                            tiled_endpoint=(
                                f"/api/sdk/projects/{project_id}/tiled-uploads"
                            ),
                            session_id=session_id,
                            generic_type=file_generic_type,
                            initiate_fields=initiate_fields,
                            direct_base=direct_base,
                            direct_ticket=tickets.get(path),
                            large_images=direct_base is not None,
                        )
                    )
                results = await asyncio.gather(*tasks, return_exceptions=True)
                # `file_type`, not `generic_type`: reusing the parameter's name
                # here overwrote the caller's declared family with the last
                # file's detected one, so every later chunk was routed (and
                # declared to the server) as that stale family.
                for path, file_type, result in zip(
                    chunk, generic_types, results, strict=True
                ):
                    progress.update(1)
                    if isinstance(result, Exception):
                        batch_error = batch_error or result
                        continue
                    payload, error = result
                    if error:
                        failures.append(UploadFailure(path, error))
                        continue
                    payload = payload or {}
                    if not payload.get("datasource_id"):
                        failures.append(
                            UploadFailure(
                                path,
                                str(
                                    payload.get("message")
                                    or "Unexpected response: missing datasource_id"
                                ),
                            )
                        )
                        continue
                    responses.append(payload)
                    # Finalize groups the series files a form POST stored. A
                    # direct upload is already a whole volume with no session
                    # rows, and finalizing a batch of only those fails with
                    # "No files found".
                    if file_type == "medical" and not payload.get("direct_upload"):
                        successful_medical = True
                if batch_error:
                    break
            if successful_medical:
                await _finalize_medical_upload(
                    client,
                    f"/api/sdk/projects/{project_id}/medical-upload-sessions/"
                    f"{session_id}/finalize/",
                    session_id,
                )
            if batch_error:
                raise batch_error
    finally:
        progress.close()
    result = UploadResult(
        total=len(files),
        uploaded=len(files) - len(failures),
        failed=failures,
        responses=responses,
    )
    if result.uploaded == 0:
        result.raise_on_failure()
    return result


def upload_project(
    api,
    project_id: str,
    source: str | Path,
    *,
    fps: float = 1.0,
    generic_type: str | None = None,
    primary_column: str | None = None,
    batch_size: int = 100,
    show_progress: bool = True,
    max_concurrent_uploads: int = UPLOAD_CONCURRENCY,
) -> tuple[UploadResult, str]:
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if max_concurrent_uploads < 1:
        raise ValueError("max_concurrent_uploads must be at least 1")
    upload_info = api.get(f"/api/sdk/projects/{project_id}/upload-info/")
    files, preflight_failures = _project_files(source, upload_info, generic_type)
    if not files and not preflight_failures:
        accepted = (
            sorted(DECLARED_ONLY_EXTENSIONS[generic_type])
            if generic_type in DECLARED_ONLY_EXTENSIONS
            else upload_info.get("accepted_formats") or sorted(known_extensions())
        )
        raise ValueError(
            "No uploadable files found. Accepted extensions: "
            + ", ".join(sorted(str(value) for value in accepted))
        )
    if not files:
        UploadResult(
            total=len(preflight_failures),
            uploaded=0,
            failed=preflight_failures,
        ).raise_on_failure()
    session_id = str(uuid.uuid4())
    result = run_sync(
        _upload_project_async(
            api,
            project_id,
            files,
            session_id=session_id,
            fps=fps,
            generic_type=generic_type,
            primary_column=primary_column,
            batch_size=batch_size,
            show_progress=show_progress,
            max_concurrent_uploads=max_concurrent_uploads,
            direct_uploads=bool(upload_info.get("direct_uploads")),
        )
    )
    result.total += len(preflight_failures)
    result.failed = preflight_failures + result.failed
    return result, session_id


def _asset_form_data(
    *,
    folder: str | None,
    folder_id: str | None,
    path: str | None,
    tags: list[str] | None,
    custom_metadata: dict[str, Any] | None,
    defer_timeseries_configuration: bool,
    generic_type: str | None,
    primary_column: str | None,
) -> dict[str, str | list[str]]:
    fields: dict[str, str | list[str]] = {}
    if folder:
        fields["folder_name"] = folder
    if folder_id:
        fields["folder_id"] = folder_id
    if path:
        fields["path"] = path
    if tags:
        fields["tags"] = tags
    if custom_metadata is not None:
        fields["custom_metadata"] = json.dumps(
            custom_metadata,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    if defer_timeseries_configuration:
        fields["defer_timeseries_configuration"] = "true"
    if generic_type is not None:
        fields["generic_type"] = generic_type
    if primary_column is not None:
        fields["primary_column"] = primary_column
    return fields


def _asset_complete_data(
    *,
    folder: str | None,
    folder_id: str | None,
    path: str | None,
    tags: list[str] | None,
    custom_metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        key: value
        for key, value in {
            "folder_name": folder,
            "folder_id": folder_id,
            "path": path,
            "tags": tags,
            "custom_metadata": custom_metadata,
        }.items()
        if value is not None
    }


def _asset_response_error(
    payload: Any, expected_folder_id: str | None = None
) -> str | None:
    if not isinstance(payload, dict):
        return "Unexpected response format"
    folder_id = payload.get("folder_id")
    if not folder_id:
        return "Unexpected response: missing folder_id"
    if expected_folder_id and str(folder_id) != expected_folder_id:
        return "Unexpected response: wrong folder_id"
    if not isinstance(payload.get("asset"), dict):
        return "Unexpected response: missing asset"
    return None


async def _upload_assets_async(
    api,
    files: list[Path],
    *,
    folder: str | None,
    folder_id: str | None,
    path: str | None,
    tags: list[str] | None,
    custom_metadata: dict[str, Any] | None,
    defer_timeseries_configuration: bool,
    generic_type: str | None,
    primary_column: str | None,
    show_progress: bool,
) -> tuple[UploadResult, str, str]:
    failures: list[UploadFailure] = []
    responses: list[dict[str, Any]] = []
    resolved_folder_id = folder_id
    resolved_folder_name = folder or ""
    progress = tqdm.tqdm(total=len(files), ncols=80, disable=not show_progress)
    direct_base = "/api/sdk/data-assets"
    # The library has no upload-info, so the server's answers to the first
    # file tell whether it takes uploads direct: every response lists what it
    # accepts in X-Server-Accepts (`direct-uploads` with STORAGE_DIRECT_UPLOADS).
    # The first file itself goes as in 3.2.0, so a server without direct
    # uploads gets exactly 3.2.0's requests. A later initiate refusal turns
    # direct off for the rest of the run.
    accepts: set[str] = set()
    direct = False

    async def read_accepts(response: httpx.Response) -> None:
        header = response.headers.get("X-Server-Accepts", "")
        accepts.update(value.strip() for value in header.split(","))

    async def direct_tickets(paths: list[Path]) -> dict[Path, dict[str, Any]]:
        nonlocal direct
        if not direct:
            return {}
        tickets = await _direct_tickets(
            client,
            direct_base,
            [
                path
                for path in paths
                if _goes_direct(
                    path, generic_type or detect_file_generic_type(path), images=True
                )
            ],
        )
        if tickets is None:
            direct = False
            return {}
        return tickets

    try:
        part_semaphore = asyncio.Semaphore(TILED_PART_CONCURRENCY)
        async with (
            api.async_client() as client,
            httpx.AsyncClient(timeout=600.0) as storage_client,
        ):
            remaining = list(files)
            # Files go alone until the folder is known (with `folder`), and the
            # first one alone in any case: its answers say whether to go direct.
            client.event_hooks["response"].append(read_accepts)
            first_sent = False
            while remaining and not (resolved_folder_id and first_sent):
                first = remaining.pop(0)
                first_sent = True
                payload, error = await _upload_file(
                    client,
                    storage_client,
                    part_semaphore,
                    first,
                    simple_endpoint="/api/sdk/data-assets/upload/",
                    simple_data=_asset_form_data(
                        folder=folder,
                        folder_id=resolved_folder_id,
                        path=path,
                        tags=tags,
                        custom_metadata=custom_metadata,
                        defer_timeseries_configuration=defer_timeseries_configuration,
                        generic_type=generic_type,
                        primary_column=primary_column,
                    ),
                    tiled_endpoint="/api/sdk/data-assets/tiled-uploads",
                    complete_fields=_asset_complete_data(
                        folder=folder,
                        folder_id=resolved_folder_id,
                        path=path,
                        tags=tags,
                        custom_metadata=custom_metadata,
                    ),
                    generic_type=generic_type or detect_file_generic_type(first),
                    initiate_fields=_declared_fields(first, generic_type),
                )
                progress.update(1)
                if error:
                    failures.append(UploadFailure(first, error))
                    continue
                payload = payload or {}
                response_error = _asset_response_error(payload, resolved_folder_id)
                if response_error:
                    failures.append(UploadFailure(first, response_error))
                    continue
                responses.append(payload)
                resolved_folder_id = str(payload["folder_id"])
                # 3.2.0 never sent a folder_id run's first file alone, so its
                # result kept `folder or ""`; keep that answer.
                if not folder_id:
                    resolved_folder_name = str(payload.get("folder_name", folder or ""))
            client.event_hooks["response"].remove(read_accepts)
            direct = "direct-uploads" in accepts

            for start in range(0, len(remaining), UPLOAD_CONCURRENCY):
                chunk = remaining[start : start + UPLOAD_CONCURRENCY]
                tasks = []
                tickets = await direct_tickets(chunk)
                for file_path in chunk:
                    tasks.append(
                        _upload_file(
                            client,
                            storage_client,
                            part_semaphore,
                            file_path,
                            simple_endpoint="/api/sdk/data-assets/upload/",
                            simple_data=_asset_form_data(
                                folder=None,
                                folder_id=resolved_folder_id,
                                path=path,
                                tags=tags,
                                custom_metadata=custom_metadata,
                                defer_timeseries_configuration=defer_timeseries_configuration,
                                generic_type=generic_type,
                                primary_column=primary_column,
                            ),
                            tiled_endpoint="/api/sdk/data-assets/tiled-uploads",
                            complete_fields=_asset_complete_data(
                                folder=None,
                                folder_id=resolved_folder_id,
                                path=path,
                                tags=tags,
                                custom_metadata=custom_metadata,
                            ),
                            generic_type=(
                                generic_type or detect_file_generic_type(file_path)
                            ),
                            initiate_fields=_declared_fields(file_path, generic_type),
                            direct_base=direct_base,
                            direct_ticket=tickets.get(file_path),
                            large_images=direct,
                        )
                    )
                for file_path, (payload, error) in zip(
                    chunk, await _gather_uploads(tasks), strict=True
                ):
                    progress.update(1)
                    if error:
                        failures.append(UploadFailure(file_path, error))
                    else:
                        payload = payload or {}
                        response_error = _asset_response_error(
                            payload, resolved_folder_id
                        )
                        if response_error:
                            failures.append(UploadFailure(file_path, response_error))
                        else:
                            responses.append(payload)
    finally:
        progress.close()
    result = UploadResult(
        total=len(files),
        uploaded=len(responses),
        failed=failures,
        responses=responses,
    )
    if result.uploaded == 0:
        result.raise_on_failure()
    return result, str(resolved_folder_id), resolved_folder_name


def upload_assets(
    api,
    source: str | Path,
    *,
    folder: str | None = None,
    folder_id: str | None = None,
    path: str | None = None,
    tags: list[str] | None = None,
    custom_metadata: dict[str, Any] | None = None,
    defer_timeseries_configuration: bool = False,
    generic_type: str | None = None,
    primary_column: str | None = None,
    show_progress: bool = True,
) -> tuple[UploadResult, str, str]:
    if folder and folder_id:
        raise ValueError("Use folder or folder_id, not both.")
    files = collect_files(source)
    if not files:
        raise ValueError("No supported files found in the source.")
    if not folder and not folder_id:
        folder = "Untitled upload"
    return run_sync(
        _upload_assets_async(
            api,
            files,
            folder=folder,
            folder_id=folder_id,
            path=path,
            tags=tags,
            custom_metadata=custom_metadata,
            defer_timeseries_configuration=defer_timeseries_configuration,
            generic_type=generic_type,
            primary_column=primary_column,
            show_progress=show_progress,
        )
    )
