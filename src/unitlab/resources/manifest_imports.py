"""List imports: groups, sequences and files named by links in a JSON/CSV file."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .._waiter import POLL_DELAYS
from ..exceptions import NetworkError, ProcessingTimeoutError, RequestTimeoutError
from ._base import identifier

if TYPE_CHECKING:
    from unitlab.client import UnitlabClient

OPEN_STATUSES = ("pending", "running")


@dataclass
class ManifestImport:
    """An import that runs on the server.

    ``status`` is ``pending``, ``running``, ``done``, ``failed`` or
    ``cancelled``. ``counts`` holds what was made or was already there
    (``image_groups_created``, ``files_existing``, ...). ``refused`` rows name a
    row of the list and why it was not imported; an answer carries the first of
    them, ``all_refused()`` reads every one.
    """

    id: str
    status: str
    phase: str
    folder_id: str
    project_id: str | None
    link_count: int
    progress: dict[str, int]
    counts: dict[str, int]
    skipped: dict[str, int]
    refused_count: int
    refused: list[dict[str, Any]]
    error: str
    raw: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)

    @classmethod
    def _from_raw(cls, client: UnitlabClient, raw: dict[str, Any]) -> ManifestImport:
        return cls(**cls._fields(raw), _client=client)

    @staticmethod
    def _fields(raw: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(raw["id"]),
            "status": str(raw.get("status", "")),
            "phase": str(raw.get("phase", "")),
            "folder_id": str(raw.get("folder_id", "")),
            "project_id": raw.get("project_id"),
            "link_count": int(raw.get("link_count") or 0),
            "progress": raw.get("progress") or {},
            "counts": raw.get("counts") or {},
            "skipped": raw.get("skipped") or {},
            "refused_count": int(raw.get("refused_count") or 0),
            "refused": raw.get("refused") or [],
            "error": str(raw.get("error") or ""),
            "raw": raw,
        }

    @property
    def is_finished(self) -> bool:
        return self.status not in OPEN_STATUSES

    def _update(self, raw: dict[str, Any]) -> ManifestImport:
        for name, value in self._fields(raw).items():
            setattr(self, name, value)
        return self

    def refresh(self) -> ManifestImport:
        """Read the import again."""
        return self._read()

    def _read(self, timeout: float | None = None) -> ManifestImport:
        return self._update(
            self._client._api.get(
                f"/api/sdk/manifest-imports/{self.id}/", timeout=timeout
            )
        )

    def cancel(self) -> ManifestImport:
        """Stop the import. What it made so far stays."""
        return self._update(
            self._client._api.post(f"/api/sdk/manifest-imports/{self.id}/cancel/")
        )

    def all_refused(self) -> list[dict[str, Any]]:
        """Every row that was not imported, with its reason."""
        raw = self._client._api.get(
            f"/api/sdk/manifest-imports/{self.id}/", params={"full": 1}
        )
        return raw.get("refused") or []

    def wait(
        self,
        *,
        timeout: float = 3600,
        on_progress: Callable[[ManifestImport], None] | None = None,
    ) -> ManifestImport:
        """Wait until the import ends, also when it failed or was cancelled.

        Raises:
            ProcessingTimeoutError: It still runs after ``timeout`` seconds; it
                goes on on the server.
        """
        deadline = time.monotonic() + timeout
        attempt = lost = 0
        while not self.is_finished:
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
                # The read ends at the deadline too, as the sleep before it.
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


def post_manifest(
    client: UnitlabClient,
    endpoint: str,
    manifest: str | Path | Mapping[str, Any],
    *,
    cloud_storage=None,
    sequence_fps: float | None = None,
    video_fps: float | None = None,
) -> dict[str, Any]:
    """Send a list (a JSON/CSV file, or the JSON as a dict) to an import route."""
    if isinstance(manifest, Mapping):
        name, content = "import.json", json.dumps(manifest).encode()
    else:
        path = Path(manifest).expanduser()
        name, content = path.name, path.read_bytes()
    data: dict[str, str] = {}
    if cloud_storage is not None:
        data["cloud_storage_id"] = str(identifier(cloud_storage))
    if sequence_fps is not None:
        data["sequence_fps"] = str(sequence_fps)
    if video_fps is not None:
        data["video_fps"] = str(video_fps)
    return client._api.post(endpoint, data=data, files={"file": (name, content)})
