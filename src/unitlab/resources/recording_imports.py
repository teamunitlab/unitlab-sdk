"""Recording imports: one robot recording (.mcap, .bag) as one Data Group."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .. import _uploader
from .._waiter import POLL_DELAYS
from ..exceptions import (
    AmbiguousUploadCompletionError,
    NetworkError,
    ProcessingTimeoutError,
    RequestTimeoutError,
    UnitlabError,
)
from ._base import identifier

if TYPE_CHECKING:
    from unitlab.client import UnitlabClient

EXTENSIONS = (".mcap", ".bag")
MOVING_STATUSES = ("scanning", "running")


@dataclass
class RecordingImport:
    """An import that runs on the server.

    ``status`` is ``scanning``, ``waiting`` (for :meth:`start`), ``running``,
    ``done``, ``failed`` or ``cancelled``. ``found`` lists the topics of the
    recording once it was scanned and ``defaults`` the settings it would be
    imported with. ``refused`` rows name a topic that was not imported and why.
    """

    id: str
    status: str
    phase: str
    file_name: str
    folder_id: str
    project_id: str | None
    progress: dict[str, int]
    found: dict[str, Any] | None
    defaults: dict[str, Any] | None
    counts: dict[str, int]
    refused: list[dict[str, Any]]
    notes: list[dict[str, Any]]
    group_id: str | None
    error: str
    raw: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)

    @classmethod
    def _from_raw(cls, client: UnitlabClient, raw: dict[str, Any]) -> RecordingImport:
        return cls(**cls._fields(raw), _client=client)

    @staticmethod
    def _fields(raw: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(raw["id"]),
            "status": str(raw.get("status", "")),
            "phase": str(raw.get("phase", "")),
            "file_name": str(raw.get("file_name", "")),
            "folder_id": str(raw.get("folder_id", "")),
            "project_id": raw.get("project_id"),
            "progress": raw.get("progress") or {},
            "found": raw.get("found"),
            "defaults": raw.get("defaults"),
            "counts": raw.get("counts") or {},
            "refused": raw.get("refused") or [],
            "notes": raw.get("notes") or [],
            "group_id": raw.get("group_id"),
            "error": str(raw.get("error") or ""),
            "raw": raw,
        }

    @property
    def is_finished(self) -> bool:
        return self.status in ("done", "failed", "cancelled")

    def _update(self, raw: dict[str, Any]) -> RecordingImport:
        for name, value in self._fields(raw).items():
            setattr(self, name, value)
        return self

    def _post(self, action: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._client._api.post(
            f"/api/sdk/recording-imports/{self.id}/{action}/", json=body or {}
        )

    def _read(self, timeout: float | None = None) -> RecordingImport:
        return self._update(
            self._client._api.get(
                f"/api/sdk/recording-imports/{self.id}/", timeout=timeout
            )
        )

    def refresh(self) -> RecordingImport:
        """Read the import again."""
        return self._read()

    def start(self, settings: Mapping[str, Any] | None = None) -> RecordingImport:
        """Import a recording that waits for its settings.

        A setting that is not given keeps its value of ``defaults``.
        """
        return self._update(self._post("start", {"settings": dict(settings or {})}))

    def cancel(self) -> RecordingImport:
        """Stop the import. What it made so far stays."""
        return self._update(self._post("cancel"))

    def again(self) -> RecordingImport:
        """A new import of the same recording; it waits for its settings."""
        return self._from_raw(self._client, self._post("again"))

    def wait(
        self,
        *,
        timeout: float = 3600,
        on_progress: Callable[[RecordingImport], None] | None = None,
    ) -> RecordingImport:
        """Wait until the import ends or waits for its settings.

        A failed or cancelled import is returned, not raised: read ``status``.

        Raises:
            ProcessingTimeoutError: It still runs after ``timeout`` seconds; it
                goes on on the server.
        """
        deadline = time.monotonic() + timeout
        attempt = lost = 0
        while self.status in MOVING_STATUSES:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                delay = POLL_DELAYS[min(attempt, len(POLL_DELAYS) - 1)]
                attempt += 1
                time.sleep(min(delay, remaining))
                remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProcessingTimeoutError(
                    f"Import {self.id} is still running after {timeout:g} seconds."
                )
            try:
                self._read(timeout=remaining)
                lost = 0
            except (NetworkError, RequestTimeoutError) as exc:
                # A NetworkError subclass is an answer (refused, not found).
                if isinstance(exc, NetworkError) and type(exc) is not NetworkError:
                    raise
                lost += 1
                if lost > 3:
                    raise
                continue
            if on_progress:
                on_progress(self)
        return self


def _fields(
    settings: Mapping[str, Any] | None,
    start: bool,
    folder: Mapping[str, str | None] | None,
) -> dict[str, Any]:
    if settings and not start:
        raise ValueError("start=False waits for the settings: do not pass them.")
    fields: dict[str, Any] = {"settings": dict(settings or {})} if start else {}
    if folder is None:
        return fields
    if bool(folder.get("folder")) == bool(folder.get("folder_id")):
        raise ValueError("Use folder or folder_id.")
    names = (("folder", "folder_name"), ("folder_id", "folder_id"), ("path", "path"))
    fields.update({key: folder[name] for name, key in names if folder.get(name)})
    return fields


def upload_recording(
    client: UnitlabClient,
    endpoint: str,
    source: str | Path,
    *,
    settings: Mapping[str, Any] | None,
    start: bool,
    folder: Mapping[str, str | None] | None = None,
) -> RecordingImport:
    """Send a recording to an upload route; its import starts when it arrived."""
    path = Path(source).expanduser()
    if path.suffix.lower() not in EXTENSIONS:
        raise ValueError(f"A recording is one of: {', '.join(EXTENSIONS)}.")
    if not path.is_file():
        raise FileNotFoundError(path)
    fields = _fields(settings, start, folder)

    async def send() -> dict[str, Any]:
        async with (
            client._api.async_client() as api_client,
            httpx.AsyncClient(timeout=600.0) as storage_client,
        ):
            return await _uploader._upload_tiled_file(
                api_client,
                storage_client,
                asyncio.Semaphore(_uploader.TILED_PART_CONCURRENCY),
                f"{endpoint}/recording-uploads",
                path,
                complete_fields=fields,
            )

    try:
        raw = _uploader.run_sync(send())
    except _uploader._FallbackToSimpleUploadError as exc:
        raise UnitlabError(
            f"Recording upload is not available on this server: {exc}",
            code="recording_unsupported",
        ) from exc
    except _uploader._TiledUploadRejectedError as exc:
        raise NetworkError(str(exc)) from exc
    except AmbiguousUploadCompletionError as exc:
        # A refusal of the server is an answer, not a lost one.
        refusal = exc.detail
        if isinstance(refusal, NetworkError) and type(refusal) is not NetworkError:
            raise refusal from None
        raise
    return RecordingImport._from_raw(client, raw)


def import_recording(
    client: UnitlabClient,
    endpoint: str,
    cloud_storage,
    key: str,
    *,
    settings: Mapping[str, Any] | None,
    start: bool,
    folder: Mapping[str, str | None] | None = None,
) -> RecordingImport:
    """Import a recording that lies in a connected cloud storage."""
    raw = client._api.post(
        f"{endpoint}/recording-imports/",
        json={
            "cloud_storage_id": str(identifier(cloud_storage)),
            "key": key,
            **_fields(settings, start, folder),
        },
    )
    return RecordingImport._from_raw(client, raw)
