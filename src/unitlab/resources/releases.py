from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import _downloader
from .._waiter import wait_for_status
from ..exceptions import UnitlabError
from ..types import ProcessingStatus, _data_type_name
from ._base import Namespace, identifier
from .projects import _release_folders_page, _release_path

if TYPE_CHECKING:
    from unitlab.client import UnitlabClient


class ReleasesNamespace(Namespace):
    def list(self) -> list[Release]:
        rows = self._api.get("/api/sdk/releases/")
        return [Release._from_raw(self._client, row) for row in rows]

    def get(self, release_id: str) -> Release:
        raw = self._api.get(f"/api/sdk/releases/{release_id}/")
        return Release._from_raw(self._client, raw)

    def create(
        self,
        project,
        *,
        export_type: str = "UUEF",
        split_ratios: dict[str, int] | None = None,
        include_download_tokens: bool = False,
        upload_sessions=None,
        data_types=None,
        bundle_formats: dict[str, str] | None = None,
        license_id: str | None = None,
        completed_only: bool = False,
        cloud_storage=None,
        path: str | None = None,
        wait: bool = True,
        timeout: float = 7200,
    ) -> Release:
        """Create an annotation Release from a Project snapshot.

        The backend prepares a Release in the background and answers at once
        with a pending one. Waiting is the default so scripts that create and
        then download keep working unchanged; pass ``wait=False`` to get the
        pending Release back and call ``release.wait()`` later.

        A second create while one is still being prepared raises
        ``ConflictError`` (code ``release_in_progress``). It is deliberately not
        attached to the in-flight Release, whose format or splits may differ.

        Args:
            project: Project handle or ID.
            export_type: Primary annotation export format.
            split_ratios: Percentage assigned to each output split.
            include_download_tokens: Include persistent Unitlab item download tokens.
                The Unitlab token URL remains valid; a customer-cloud signed
                target URL returned by it is temporary.
            upload_sessions: Optional Batch Queue handles or IDs to include.
            data_types: Optional public data types to include. ``multimodal``
                includes every available concrete type.
            bundle_formats: Per-concrete-data-type formats for multimodal bundles.
            license_id: Optional Dataset license ID.
            completed_only: Only items whose current workflow status is
                Complete (a Data Group by its own status), with their latest
                labels. Raises ``UnitlabError`` (code
                ``completed_only_unsupported``) if the server does not know the
                option, instead of returning a Release of every item.
            cloud_storage: Write the Release's files into this connected
                cloud storage (``CloudStorage`` handle or ID; one holding items
                of the Project) instead of the default location, whose random
                parts change on every Release. The files land at a name a
                script can know in advance::

                    <path>/<release name>-v<version>/<format>-<split>.<ext>
                    e.g. exports/Traffic cams-v1.3/coco-train.json

                ``release.destination["url"]`` is the full folder URL. Nothing
                is ever overwritten: a target folder that already has files is
                refused (``ValidationError``, code ``destination_not_empty``).
                Before creating, the SDK asks the server's release-folders
                route: a server without it raises ``UnitlabError`` (code
                ``release_destination_unsupported``) and nothing is created.
            path: Folder inside ``cloud_storage`` (``""``, the default, is the
                connection's root). Relative, no ``..`` or empty parts, no
                backslash or control characters, at most 120 characters;
                otherwise ``ValueError`` and nothing is sent. Needs
                ``cloud_storage``. ``project.release_folders(storage)`` lists
                existing folders; a new one is created by the write.
            wait: Block until the Release is ready or has failed.
            timeout: Seconds to wait for preparation when ``wait`` is true.

        Returns:
            The created Release; ready when ``wait`` is true.

        Example::

            release = client.releases.create(project, export_type="COCO",
                                             cloud_storage=storage, path="exports")
            print(release.destination["url"])
        """
        if path is not None and cloud_storage is None:
            raise ValueError("path needs cloud_storage: it is a folder inside one.")
        # {"cloud_storage": "<id>", "path": "exports"}, the web dialog's shape.
        destination = None
        if cloud_storage is not None:
            destination = {
                "cloud_storage": identifier(cloud_storage),
                "path": _release_path(path or ""),
            }
        payload: dict[str, Any] = {
            "export_type": export_type,
            "split_ratios": split_ratios or {"train": 100},
            "include_download_tokens": include_download_tokens,
        }
        if upload_sessions is not None:
            payload["upload_sessions"] = [
                identifier(value) for value in upload_sessions
            ]
        if data_types is not None:
            normalized_types = [str(value).lower() for value in data_types]
            if "multimodal" not in normalized_types:
                payload["generic_types"] = [
                    "img" if value == "image" else value for value in normalized_types
                ]
        if bundle_formats is not None:
            if any(str(value).lower() == "multimodal" for value in bundle_formats):
                raise ValueError(
                    "bundle_formats must use concrete data types such as image, "
                    "medical, or text."
                )
            payload["bundle_formats"] = {
                (
                    "img"
                    if str(data_type).lower() == "image"
                    else str(data_type).lower()
                ): export_format
                for data_type, export_format in bundle_formats.items()
            }
        if license_id is not None:
            payload["license"] = identifier(license_id)
        if completed_only:
            # Sent only when asked, so every other request body stays as before.
            payload["completed_only"] = True
        if destination is not None:
            # Same: no destination, byte for byte the old request. An older
            # server drops the unknown field and writes to the default place,
            # and a Release cannot be cancelled, so ask the folders route
            # first (one entry, inside the target path: the listing the
            # server's own empty-folder check makes).
            payload["destination"] = destination
            _release_folders_page(
                self._api,
                identifier(project),
                cloud_storage,
                f"{destination['path']}/" if destination["path"] else "",
                page_size=1,
            )
        # The long request timeout stays: a backend that predates background
        # preparation still builds the whole Release inside this POST.
        raw = self._api.post(
            f"/api/sdk/projects/{identifier(project)}/releases/",
            json=payload,
            timeout=600.0,
        )
        release = Release._from_raw(self._client, raw)
        if completed_only and not release.completed_only:
            # An older server drops the unknown field and releases every item;
            # its answer then lacks the echo. Say so rather than hand that back.
            raise UnitlabError(
                "This Unitlab server does not support completed_only releases; "
                f"Release {release.id} was created with every labelled item.",
                code="completed_only_unsupported",
            )
        if destination is not None and not release.destination:
            # Second guard for mixed server versions (rolling or multi-Region
            # deploy): the probe hit a new server, the POST an old one.
            raise UnitlabError(
                "This Unitlab server ignored the destination; Release "
                f"{release.id} was created in the default location.",
                code="release_destination_unsupported",
            )
        return release.wait(timeout=timeout) if wait else release


@dataclass
class Release:
    id: str
    name: str
    version: str
    data_item_count: int
    raw: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)
    data_type: str = ""
    is_public: bool = False
    # "pending" | "exporting" | "ready" | "failed". None means the backend
    # predates background preparation, where every returned Release is ready.
    status: str | None = None
    progress: int | None = None
    status_error: str | None = None
    # True when the Release holds only items that were Complete.
    completed_only: bool = False
    # Where its files go when created with cloud_storage=, else None:
    # {"cloud_storage_id", "cloud_storage_name", "path", "folder", "url"},
    # url e.g. "s3://team-data/datasets/exports/Traffic cams-v1.3/". Echoed
    # only to the Release's own workspace.
    destination: dict[str, Any] | None = None
    # Its annotation format as created ("YOLOv8", "COCO", ...); "" when the
    # server does not say (older servers, releases from before it was
    # recorded). Decides download_files' layout.
    export_type: str = ""

    @classmethod
    def _from_raw(cls, client: UnitlabClient, raw: dict[str, Any]) -> Release:
        return cls(
            id=str(raw["pk"]),
            name=str(raw.get("name", "")),
            version=str(raw.get("version", "")),
            # number_of_data is null until the Release has been frozen.
            data_item_count=int(raw.get("number_of_data") or 0),
            raw=raw,
            _client=client,
            data_type=_data_type_name(raw.get("generic_type")),
            is_public=bool(raw.get("is_public", False)),
            status=raw.get("status"),
            progress=raw.get("progress"),
            status_error=raw.get("status_error"),
            completed_only=bool(raw.get("completed_only", False)),
            destination=raw.get("destination") or None,
            export_type=raw.get("export_type") or "",
        )

    def refresh(self) -> Release:
        """Re-read this Release from the API and update it in place."""
        # Copying every field keeps handles the caller already holds current,
        # including data_item_count, which is only known once frozen.
        vars(self).update(vars(self._client.releases.get(self.id)))
        return self

    def wait(
        self,
        *,
        timeout: float = 7200,
        on_progress: Callable[[ProcessingStatus], None] | None = None,
        show_progress: bool = True,
    ) -> Release:
        """Block until this Release is ready.

        Raises:
            UnitlabError: With code ``release_failed`` when preparation failed.
            ProcessingTimeoutError: When it is still running after ``timeout``.
        """
        # Only poll a Release the backend reported as unfinished: a backend
        # without background preparation sends no status and has no /status/
        # route, so polling it would turn a finished Release into a 404.
        if self.status in ("pending", "exporting"):
            wait_for_status(
                self._client._api,
                f"/api/sdk/releases/{self.id}/status/",
                resource_name=f"Release {self.id}",
                timeout=timeout,
                on_progress=on_progress,
                show_progress=show_progress,
            )
            self.refresh()
        # wait_for_status returns on failure too, so failure is judged here.
        if self.status == "failed":
            raise UnitlabError(
                f"Release {self.id} failed: {self.status_error or 'unknown error'}",
                code="release_failed",
            )
        return self

    def download(
        self,
        split: str | None = None,
        *,
        dest: str | Path | None = None,
    ) -> str:
        """Download annotations for one split or the combined Release.

        Args:
            split: Optional split name such as ``train`` or ``test``.
            dest: Destination directory; defaults to the current directory.

        Returns:
            Absolute path to the downloaded archive.
        """
        return _downloader.download_annotation(
            self._client._api,
            self.id,
            split,
            dest,
        )

    def download_files(self, dest: str | Path | None = None) -> str:
        """Download the source files represented by this Release.

        A YOLOv8/YOLOv5 Release lays out a folder ready for ``yolo train``:
        its labels (fetched unless ``dest`` already holds them) and every
        picture at ``<task>/images/<split>/<name>.<ext>`` next to its label
        (``_downloader.download_training_files``). Every other format writes
        the files flat, as listed.

        Args:
            dest: Destination directory; defaults to the Release ID.

        Returns:
            Path to the populated directory.
        """
        if self.export_type in _downloader.YOLO_EXPORT_TYPES:
            return _downloader.download_training_files(self._client._api, self.id, dest)
        return _downloader.download_files(self._client._api, self.id, dest)

    def retry(self) -> Release:
        """Put this failed Release back to work; it resumes, it does not restart.

        The frozen snapshot and every finished file are kept; only the missing
        files are built. Returns at once (status ``pending`` or ``exporting``);
        ``release.wait()`` follows it.

        Known server issue: the job resumes only about 3.5 minutes (210 s)
        after the retry, so ``wait()`` takes at least that long.

        Raises:
            ConflictError: Code ``release_not_failed`` when the Release has not
                failed; ``release_in_progress`` while its Project prepares
                another Release.
        """
        raw = self._client._api.post(f"/api/sdk/releases/{self.id}/retry/")
        vars(self).update(vars(Release._from_raw(self._client, raw)))
        return self

    def update(
        self, *, public: bool | None = None, license_id: str | None = None
    ) -> Release:
        """Make this Release public or private, and set its license.

        Both cover every finished version of the Release. Only what is given
        is sent.

        Args:
            public: ``True`` publishes it (needs a license), ``False`` makes it
                private (needs an active plan).
            license_id: Dataset license ID.

        Raises:
            ValueError: Neither is given; nothing is sent.
            ValidationError: Public without a license, with items from a
                connected cloud storage, or a Release written into your
                cloud storage (``cloud_storage=``), which is never public.
            ConflictError: Code ``release_not_ready`` while it is unfinished.
            SubscriptionError: Private needs an active plan.
        """
        payload: dict[str, Any] = {}
        if public is not None:
            payload["is_public"] = bool(public)
        if license_id is not None:
            payload["license"] = identifier(license_id)
        if not payload:
            raise ValueError("Give public, license_id or both.")
        raw = self._client._api.request(
            "PATCH", f"/api/sdk/releases/{self.id}/", json=payload
        )
        vars(self).update(vars(Release._from_raw(self._client, raw)))
        return self

    def delete(self, *, confirm: bool = False) -> None:
        """Delete this Release for good; an unfinished one is cancelled.

        Only this version goes; the Project, its items and their labels are
        not touched.

        Args:
            confirm: Must be ``True``: a deleted Release cannot be brought back.

        Raises:
            ValueError: Without ``confirm=True``; nothing is sent.
            ConflictError: Code ``release_busy`` while the server takes the
                Release's snapshot; try again in a moment.
            SubscriptionError: A finished Release needs an active plan.
        """
        if confirm is not True:
            raise ValueError("Deleting a Release cannot be undone: pass confirm=True.")
        self._client._api.request("DELETE", f"/api/sdk/releases/{self.id}/")
