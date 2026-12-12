from __future__ import annotations

import sys
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from .. import _scene_uploader, _uploader
from .._http import error_text
from .._waiter import wait_for_processing
from ..exceptions import NetworkError, UnitlabError
from ..types import (
    AttachPreview,
    AttachResult,
    ProcessingStatus,
    UploadFailure,
    _data_type_name,
)
from ._base import Namespace, identifier

if TYPE_CHECKING:
    from unitlab.client import UnitlabClient

    from .annotation_imports import AnnotationImports
    from .workflow import Workflow

# The server marks at most 100 items per request (the web's set-gold cap).
BENCHMARK_BATCH_SIZE = 100


def _benchmark_route_missing(exc: NetworkError) -> bool:
    """Whether a marking error means the server has no benchmarks/ route.

    405 always does. A 404 does only without a JSON body: Django answers an
    unrouted URL with an HTML page, while the route's own 404 (a project the
    key cannot see) is JSON and keeps its NotFoundError.
    """
    response = getattr(exc.detail, "response", None)
    if response is None:
        return False
    if response.status_code == 405:
        return True
    return response.status_code == 404 and "json" not in response.headers.get(
        "content-type", ""
    )


class ProjectsNamespace(Namespace):
    def list(self) -> list[Project]:
        rows = self._api.get("/api/sdk/projects/")
        return [Project._from_raw(self._client, row) for row in rows]

    def get(self, project_id: str) -> Project:
        row = self._api.get(f"/api/sdk/projects/{project_id}/")
        return Project._from_raw(self._client, row)

    def create(self, name: str, *, ontology_hash: str | None = None) -> Project:
        payload = {"name": name}
        if ontology_hash is not None:
            payload["ontology_hash"] = identifier(ontology_hash)
        row = self._api.post("/api/sdk/projects/", json=payload)
        return Project._from_raw(self._client, row)


@dataclass
class DataUnit:
    id: str
    project_id: str
    kind: str
    name: str
    data_type: str
    raw: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)
    status: str = "new"
    priority: int = 0
    created_at: str = ""
    datasource_id: str | None = None
    group_id: str | None = None
    batch_queue_id: str | None = None
    folder_path: str = ""
    file_size: int | None = None
    thumbnail_url: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    items: list[dict[str, Any]] = field(default_factory=list)
    data_types: list[str] = field(default_factory=list)
    workflow_task_id: str | None = None
    stage_id: str | None = None
    assigned_to_id: str | None = None

    @classmethod
    def _from_raw(
        cls,
        client: UnitlabClient,
        project_id: str,
        raw: dict[str, Any],
    ) -> DataUnit:
        return cls(
            id=str(raw["id"]),
            project_id=project_id,
            kind=str(raw.get("kind", "datasource")),
            name=str(raw.get("name", "")),
            data_type=_data_type_name(raw.get("data_type")),
            raw=raw,
            _client=client,
            status=str(raw.get("status", "new")),
            priority=int(raw.get("priority") or 0),
            created_at=str(raw.get("created_at", "")),
            datasource_id=(
                str(raw["datasource_id"]) if raw.get("datasource_id") else None
            ),
            group_id=str(raw["group_id"]) if raw.get("group_id") else None,
            batch_queue_id=(
                str(raw["batch_queue_id"]) if raw.get("batch_queue_id") else None
            ),
            folder_path=str(raw.get("folder_path", "")),
            file_size=raw.get("file_size"),
            thumbnail_url=(
                str(raw["thumbnail_url"]) if raw.get("thumbnail_url") else None
            ),
            metadata=dict(raw.get("metadata") or {}),
            items=list(raw.get("items") or []),
            data_types=[
                _data_type_name(value) for value in raw.get("data_types") or []
            ],
            workflow_task_id=(
                str(raw["workflow_task_id"]) if raw.get("workflow_task_id") else None
            ),
            stage_id=str(raw["stage_id"]) if raw.get("stage_id") else None,
            assigned_to_id=(
                str(raw["assigned_to_id"]) if raw.get("assigned_to_id") else None
            ),
        )


@dataclass
class AttachedSource:
    id: str
    project_id: str
    name: str
    raw: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)
    folder_id: str | None = None
    dataset_id: str | None = None
    dataset_version: int | None = None

    @classmethod
    def _from_raw(
        cls,
        client: UnitlabClient,
        project_id: str,
        raw: dict[str, Any],
    ) -> AttachedSource:
        return cls(
            id=str(raw["source_link_id"]),
            project_id=project_id,
            name=str(raw.get("name", "")),
            raw=raw,
            _client=client,
            folder_id=(
                str(raw["source_folder_id"]) if raw.get("source_folder_id") else None
            ),
            dataset_id=(
                str(raw["source_dataset_id"]) if raw.get("source_dataset_id") else None
            ),
            dataset_version=raw.get("source_dataset_version_number"),
        )

    def detach_preview(self) -> dict[str, Any]:
        return self._client._api.get(
            f"/api/sdk/projects/{self.project_id}/attached-sources/"
            f"{self.id}/detach-preview/"
        )

    def detach(self) -> dict[str, Any]:
        return self._client._api.post(
            f"/api/sdk/projects/{self.project_id}/attached-sources/{self.id}/detach/"
        )


@dataclass
class Project:
    id: str
    name: str
    raw: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)
    created: str = ""
    creator: str | None = None
    description: str = ""
    data_item_count: int = 0
    ontology_hash: str | None = None

    @property
    def annotation_imports(self) -> AnnotationImports:
        from .annotation_imports import AnnotationImports

        return AnnotationImports(self._client, self.id)

    @property
    def workflow(self) -> Workflow:
        from .workflow import Workflow

        return Workflow(self._client, self.id)

    @classmethod
    def _from_raw(cls, client: UnitlabClient, raw: dict[str, Any]) -> Project:
        return cls(
            id=str(raw["pk"]),
            name=str(raw.get("name", "")),
            raw=raw,
            _client=client,
            created=str(raw.get("created", "")),
            creator=str(raw["creator"]) if raw.get("creator") else None,
            description=str(raw.get("description", "")),
            data_item_count=int(raw.get("number_of_data", 0)),
            ontology_hash=(
                str(raw["ontology_hash"]) if raw.get("ontology_hash") else None
            ),
        )

    def update(
        self,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> Project:
        payload = {
            key: value
            for key, value in {"name": name, "description": description}.items()
            if value is not None
        }
        if not payload:
            return self
        raw = self._client._api.request(
            "PATCH",
            f"/api/sdk/projects/{self.id}/",
            json=payload,
        )
        vars(self).update(vars(Project._from_raw(self._client, raw)))
        return self

    def delete(self) -> None:
        self._client._api.request("DELETE", f"/api/sdk/projects/{self.id}/")

    def data_units(
        self,
        *,
        search: str | None = None,
        data_type: str | None = None,
        status: str | None = None,
        batch_queue: str | None = None,
        kind: str | None = None,
    ) -> list[DataUnit]:
        """List loose files and Data Groups as Project work units.

        Args:
            search: Case-insensitive name search.
            data_type: Concrete data type such as ``image`` or ``video``.
            status: Current Workflow status.
            batch_queue: Restrict results to one Batch Queue ID.
            kind: Restrict results to ``datasource`` or ``group``.

        Returns:
            Matching work units without duplicating group members as loose files.
        """
        params = {
            key: value
            for key, value in {
                "search": search,
                "data_type": data_type,
                "status": status,
                "batch_queue": identifier(batch_queue) if batch_queue else None,
                "kind": kind,
            }.items()
            if value is not None
        }
        rows = self._client.projects._all_pages(
            f"/api/sdk/projects/{self.id}/data-units/",
            params=params,
        )
        return [DataUnit._from_raw(self._client, self.id, row) for row in rows]

    def upload(
        self,
        source: str | Path,
        *,
        fps: float = 1.0,
        generic_type: str | None = None,
        primary_column: str | None = None,
        batch_size: int = 100,
        split_sensor_folders: bool = False,
        max_concurrent_uploads: int = _uploader.UPLOAD_CONCURRENCY,
        benchmark: bool = False,
    ) -> UploadBatch:
        """Upload local files into this Project.

        Args:
            source: File or directory to upload.
            fps: Frame rate used for uploaded video.
            generic_type: Explicit upload family, such as ``tabular`` for CSV
                row mode. Omitted CSV uploads remain pending until configured
                in the target project. ``pointcloud`` uploads lidar scenes:
                ``source`` is then a scene file (``.zip``, ``.pcd``, ``.bin``,
                ``.ply``) or a directory holding one or more scenes, and every
                scene becomes ONE item. Without it scene files are skipped.
                ``unitlab.detect_scenes(source)`` shows what would be sent.
                ``conversation`` uploads ``.json`` and ``.jsonl`` files of LLM
                chat conversations (conversation v2 objects or OpenAI-style
                ``{"messages": [...]}`` chats; only those files of
                ``source``); each conversation in a file becomes one item once
                the server has read it: ``UploadBatch.wait()``, then
                ``BatchQueue.data()`` gives a failed file's ``error``.
            primary_column: Preferred row-mode CSV text column.
            batch_size: Files scheduled per local upload batch.
            split_sensor_folders: Lidar scenes only. Read sensor folders that
                share file names as one scene each instead of one scene with
                several sensors (see ``unitlab.detect_scenes``).
            max_concurrent_uploads: Files sent at the same time (default 20).
                Lower it for a slow or local server; a file whose request
                times out is reported in ``failed``.
            benchmark: Make every uploaded item (lidar scenes too) a benchmark
                with ``mark_benchmarks`` once the upload ends; items still
                processing are marked when they finish. Failed files are not
                marked. The counts are in ``UploadBatch.benchmarks``. A
                marking error never raises here (the files are uploaded):
                ``benchmarks["error"]`` then holds its message and
                ``benchmarks["unmarked_ids"]`` the items to pass to
                ``mark_benchmarks`` again. DICOM series are marked by the IDs
                their files were uploaded with; the server resolves them.

        Returns:
            Local upload results and the server-side Batch Queue ID. Server
            processing may still be running. Declared ``tabular`` uploads are
            accepted asynchronously and their datasource IDs are returned
            immediately; so are ``conversation`` files, whose ID is the
            file's first conversation. For lidar scenes every count is in
            scenes.
        """
        if generic_type == _scene_uploader.SCENE_TYPE:
            # A scene has its own routes and no fallback to the plain upload;
            # fps, primary_column and batch_size do not apply to it.
            result, session_id = _scene_uploader.upload_project_scenes(
                self._client._api,
                self.id,
                source,
                split_sensor_folders=split_sensor_folders,
                show_progress=sys.stderr.isatty(),
            )
        else:
            if split_sensor_folders:
                raise ValueError(
                    'split_sensor_folders applies only to generic_type="pointcloud".'
                )
            result, session_id = _uploader.upload_project(
                self._client._api,
                self.id,
                source,
                fps=fps,
                generic_type=generic_type,
                primary_column=primary_column,
                batch_size=batch_size,
                show_progress=sys.stderr.isatty(),
                max_concurrent_uploads=max_concurrent_uploads,
            )
        batch = UploadBatch(
            project_id=self.id,
            batch_queue_id=session_id,
            total=result.total,
            uploaded=result.uploaded,
            failed=result.failed,
            data_item_ids=[
                str(response["datasource_id"])
                for response in result.responses
                if response.get("datasource_id")
            ],
            raw=result.responses,
            _client=self._client,
        )
        if benchmark and batch.data_item_ids:
            # Never raise here: the files are uploaded, and losing the batch
            # (its IDs, failures and the counts already marked) would leave
            # the caller nothing to retry with. Marking is idempotent.
            counts, unmarked, error = self._mark_batches(
                batch.data_item_ids, when_ready=True
            )
            batch.benchmarks = {
                **counts,
                "error": error_text(error) if error else None,
                "unmarked_ids": unmarked,
            }
        return batch

    def mark_benchmarks(
        self, datasource_ids: Iterable[str], *, when_ready: bool = True
    ) -> dict[str, Any]:
        """Make items of this Project benchmarks (hidden answer keys).

        Each item gets a draft key that starts from its current labels (none
        for a fresh upload); the item itself is unchanged. Add the key's
        labels with ``annotation_imports.create(..., benchmark=True)`` or draw
        them in the web editor. A key stays a draft until it is approved;
        marking never approves. Marking is idempotent: an item that already
        has a benchmark counts as ``existing``, so after an error call again.

        Args:
            datasource_ids: Item IDs, such as ``UploadBatch.data_item_ids``.
                Sent 100 per request.
            when_ready: Mark items that are still processing as soon as they
                finish (counted in ``deferred``) instead of skipping them as
                ``not_ready``.

        Returns:
            ``created``, ``existing`` and ``deferred`` counts and
            ``skipped_by_reason`` (reason: count), summed over all requests.

        Raises:
            ValueError: No IDs or one that is not a UUID; nothing was sent.
            UnitlabError: The first failing request's error; the requests
                before it were applied. ``code="benchmarks_unsupported"`` when
                the server has no benchmark route.
        """
        if isinstance(datasource_ids, str):
            raise ValueError("Pass a list of item IDs.")
        ids: list[str] = []
        for value in datasource_ids:
            try:
                ids.append(str(UUID(identifier(value))))
            except ValueError:
                raise ValueError(f"Not an item ID: {value!r}") from None
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise ValueError("Select at least one item.")
        counts, _unmarked, error = self._mark_batches(ids, when_ready=when_ready)
        if error is not None:
            raise error
        return counts

    def _mark_batches(
        self, ids: list[str], *, when_ready: bool
    ) -> tuple[dict[str, Any], list[str], Exception | None]:
        """POST ``ids`` 100 at a time, stopping at the first failing request.

        Returns the counts summed over the requests that succeeded, the IDs
        from the failing request on, and its error (None when all succeeded),
        so ``upload`` keeps its batch and ``mark_benchmarks`` raises.
        """
        totals = {"created": 0, "existing": 0, "deferred": 0}
        skipped: Counter[str] = Counter()
        for start in range(0, len(ids), BENCHMARK_BATCH_SIZE):
            try:
                raw = self._client._api.post(
                    f"/api/sdk/projects/{self.id}/benchmarks/",
                    json={
                        "datasource_ids": ids[start : start + BENCHMARK_BATCH_SIZE],
                        "when_ready": when_ready,
                    },
                )
                for key in totals:
                    totals[key] += int(raw.get(key) or 0)
                skipped.update(raw.get("skipped_by_reason") or {})
            except Exception as exc:
                error: Exception = exc
                if isinstance(exc, NetworkError) and _benchmark_route_missing(exc):
                    error = UnitlabError(
                        "This Unitlab server cannot mark benchmarks yet.",
                        exc,
                        "benchmarks_unsupported",
                    )
                    error.__cause__ = exc
                return (
                    {**totals, "skipped_by_reason": dict(skipped)},
                    ids[start:],
                    error,
                )
        return {**totals, "skipped_by_reason": dict(skipped)}, [], None

    def import_cloud(
        self,
        cloud_storage,
        paths: Iterable[str],
        *,
        fps: float | None = None,
        generic_type: str | None = None,
    ) -> UploadBatch:
        """Import cloud files or folders into this Project.

        Args:
            cloud_storage: Cloud storage handle or ID.
            paths: Provider paths to import.
            fps: Frame rate required when imported data contains video.
            generic_type: ``tabular`` or ``timeseries`` reads the selection's
                CSV files that way; ``conversation`` imports its ``.json``
                and ``.jsonl`` files as LLM chat conversations. Other files
                are detected as before.

        Returns:
            A Batch Queue handle for the server-side import.

        Raises:
            ValueError: If no paths are supplied.
        """
        path_list = [str(path) for path in paths]
        if not path_list:
            raise ValueError("Select at least one cloud path.")
        payload: dict[str, Any] = {"server_files": path_list}
        if fps is not None:
            payload["fps"] = fps
        if generic_type is not None:
            payload["generic_type"] = generic_type
        storage_id = identifier(cloud_storage)
        raw = self._client._api.post(
            f"/api/sdk/projects/{self.id}/cloud-storages/{storage_id}/import/",
            json=payload,
        )
        batch = UploadBatch(
            project_id=self.id,
            batch_queue_id=str(raw["upload_session_id"]),
            total=int(raw.get("file_count", 0)),
            uploaded=int(raw.get("file_count", 0)),
            failed=[],
            data_item_ids=[],
            raw=[raw],
            _client=self._client,
        )
        return batch

    def attach_preview(
        self,
        *,
        folder_ids: Iterable[str] | None = None,
        dataset_ids: Iterable[str] | None = None,
        dataset_versions: Iterable[dict[str, Any]] | None = None,
        fps: float | None = None,
        publish_unpublished: bool = False,
    ) -> AttachPreview:
        """Validate an attachment selection without modifying the Project.

        Args:
            folder_ids: Workspace folders to attach.
            dataset_ids: Datasets whose latest published versions are attached.
            dataset_versions: Exact ``dataset_id`` and ``version_number`` pairs.
            fps: Frame rate required when selected data contains video.
            publish_unpublished: Count datasets without a published version as
                if ``attach()`` published them as v1 (their videos then count
                for ``requires_fps``). The preview itself never publishes.

        Returns:
            Resolved counts and validation requirements. ``unpublished_datasets``
            lists selected datasets that have no published version yet;
            ``skipped_files`` counts the files the attach will leave out.
        """
        payload = self._attach_payload(
            folder_ids=folder_ids,
            dataset_ids=dataset_ids,
            dataset_versions=dataset_versions,
            fps=fps,
            publish_unpublished=publish_unpublished,
        )
        raw = self._client._api.post(
            f"/api/sdk/projects/{self.id}/attach-data/preview/",
            json=payload,
        )
        return AttachPreview._from_raw(raw)

    def attach(
        self,
        *,
        folder_ids: Iterable[str] | None = None,
        dataset_ids: Iterable[str] | None = None,
        dataset_versions: Iterable[dict[str, Any]] | None = None,
        fps: float | None = None,
        publish_unpublished: bool = False,
    ) -> AttachResult:
        """Attach published workspace data to this Project.

        Args:
            folder_ids: Workspace folders to attach.
            dataset_ids: Datasets whose latest published versions are attached.
            dataset_versions: Exact ``dataset_id`` and ``version_number`` pairs.
            fps: Frame rate required when selected data contains video.
            publish_unpublished: Publish each dataset of ``dataset_ids`` that
                has no published version as v1 and attach it. Off by default:
                such datasets are left out and listed in ``skipped_datasets``.

        Returns:
            Created IDs, attachment counts, and an optional Batch Queue ID.
            ``skipped_datasets`` names datasets that were not attached and
            ``published_datasets`` those published as v1 by this call.
            Files in library Trash, and cloud files the last sync of their
            folder did not find in the bucket, are left out (published
            versions keep them) and counted in ``skipped_files``.

        Raises:
            ValidationError: Nothing is left to attach (every selected dataset
                has no published version and ``publish_unpublished`` is off);
                the message names the datasets.
            ConflictError: Another attach into this Project is still running
                (the server runs one at a time so no file is attached twice).
                Nothing was attached: retry once it has finished.
        """
        payload = self._attach_payload(
            folder_ids=folder_ids,
            dataset_ids=dataset_ids,
            dataset_versions=dataset_versions,
            fps=fps,
            publish_unpublished=publish_unpublished,
        )
        raw = self._client._api.post(
            f"/api/sdk/projects/{self.id}/attach-data/commit/",
            json=payload,
        )
        return AttachResult._from_raw(raw)

    def attached_sources(self) -> list[AttachedSource]:
        rows = self._client._api.get(f"/api/sdk/projects/{self.id}/attached-sources/")
        return [AttachedSource._from_raw(self._client, self.id, row) for row in rows]

    def detach_source(self, source, *, preview: bool = False) -> dict[str, Any]:
        """Preview or detach one attached source from this Project.

        Args:
            source: Attached source handle or ID.
            preview: Return impact counts without detaching.

        Returns:
            Preview counts or the completed detach result.

        Note:
            Detaching preserves the source data and other Projects.
        """
        source_id = identifier(source)
        suffix = "detach-preview/" if preview else "detach/"
        endpoint = f"/api/sdk/projects/{self.id}/attached-sources/{source_id}/{suffix}"
        if preview:
            return self._client._api.get(endpoint)
        return self._client._api.post(endpoint)

    def _attach_payload(
        self,
        *,
        folder_ids,
        dataset_ids,
        dataset_versions,
        fps,
        publish_unpublished=False,
    ) -> dict[str, Any]:
        payload = {
            "folder_ids": [identifier(value) for value in folder_ids or []],
            "dataset_ids": [identifier(value) for value in dataset_ids or []],
            "dataset_versions": list(dataset_versions or []),
        }
        if not any(payload.values()):
            raise ValueError("Select at least one folder or dataset.")
        if fps is not None:
            payload["fps"] = fps
        if publish_unpublished:
            # Sent only when asked, so older servers see the same request.
            payload["publish_unpublished"] = True
        return payload

    def batch_queues(self) -> list[BatchQueue]:
        rows = self._client.projects._all_pages(
            f"/api/sdk/projects/{self.id}/upload-sessions/"
        )
        return [BatchQueue._from_raw(self._client, self.id, row) for row in rows]

    def batch_queue(self, batch_queue_id: str) -> BatchQueue:
        row = self._client._api.get(
            f"/api/sdk/projects/{self.id}/upload-sessions/{batch_queue_id}/"
        )
        return BatchQueue._from_raw(self._client, self.id, row)

    def scene_status(self, item_id: str) -> ProcessingStatus:
        """Processing status of one lidar scene of this Project.

        Works for a failed scene too, which ``data_units()`` does not list:
        take ``item_id`` from the upload result (``data_item_ids``) or from the
        Batch Queue's ``data()``. ``error`` says why processing failed and
        ``frame_count`` is set once it ended.
        """
        return ProcessingStatus._from_raw(
            self._client._api.get(
                f"/api/sdk/projects/{self.id}/pointcloud-scenes/"
                f"{identifier(item_id)}/status/"
            )
        )

    def retry_scene(self, item_id: str) -> dict[str, Any]:
        """Process a failed lidar scene again.

        Returns the server's reply: ``status`` is ``processing`` when the
        scene was queued, ``completed`` when a finished scene with the same
        content was adopted and nothing had to run.
        """
        return self._client._api.post(
            f"/api/sdk/projects/{self.id}/pointcloud-scenes/"
            f"{identifier(item_id)}/retry/"
        )


@dataclass
class UploadBatch:
    project_id: str
    batch_queue_id: str | None
    total: int
    uploaded: int
    failed: list[UploadFailure]
    data_item_ids: list[str]
    raw: list[dict[str, Any]] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)
    # ``upload(benchmark=True)``: the ``mark_benchmarks`` counts plus
    # ``error`` (None, or why marking stopped) and ``unmarked_ids``.
    benchmarks: dict[str, Any] | None = None

    def status(self) -> ProcessingStatus:
        if not self.batch_queue_id:
            raise ValueError("This upload has no Batch Queue id.")
        raw = self._client._api.get(
            f"/api/sdk/projects/{self.project_id}/upload-sessions/"
            f"{self.batch_queue_id}/status/"
        )
        return ProcessingStatus._from_raw(raw)

    def wait(
        self,
        *,
        timeout: float = 1800,
        on_progress: Callable[[ProcessingStatus], None] | None = None,
        show_progress: bool = True,
    ) -> ProcessingStatus:
        """Wait for this upload's server-side Batch Queue.

        Args:
            timeout: Maximum seconds to wait.
            on_progress: Callback invoked after each status poll.
            show_progress: Show terminal progress when stderr is interactive.

        Returns:
            The terminal processing status.

        Raises:
            ProcessingTimeoutError: If processing exceeds ``timeout``.
        """
        if not self.batch_queue_id:
            raise ValueError("This upload has no Batch Queue id.")
        return wait_for_processing(
            self._client._api,
            self.project_id,
            self.batch_queue_id,
            timeout=timeout,
            on_progress=on_progress,
            show_progress=show_progress,
        )


@dataclass
class BatchQueue:
    id: str
    project_id: str
    name: str
    created: str
    item_count: int
    data_type_counts: dict[str, int]
    raw: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)
    state: str | None = None
    completed: int | None = None
    processing: int | None = None
    failed: int | None = None

    @classmethod
    def _from_raw(
        cls,
        client: UnitlabClient,
        project_id: str,
        raw: dict[str, Any],
    ) -> BatchQueue:
        return cls(
            id=str(raw["pk"]),
            project_id=project_id,
            name=str(raw.get("name", "")),
            created=str(raw.get("created", "")),
            item_count=int(raw.get("item_count", 0)),
            data_type_counts={
                _data_type_name(key): int(value)
                for key, value in raw.get("data_type_counts", {}).items()
            },
            raw=raw,
            _client=client,
            state=str(raw["status"]) if raw.get("status") else None,
            completed=int(raw["completed"]) if "completed" in raw else None,
            processing=int(raw["processing"]) if "processing" in raw else None,
            failed=int(raw["failed"]) if "failed" in raw else None,
        )

    def refresh(self) -> BatchQueue:
        raw = self._client._api.get(
            f"/api/sdk/projects/{self.project_id}/upload-sessions/{self.id}/"
        )
        vars(self).update(
            vars(BatchQueue._from_raw(self._client, self.project_id, raw))
        )
        return self

    def status(self) -> ProcessingStatus:
        raw = self._client._api.get(
            f"/api/sdk/projects/{self.project_id}/upload-sessions/{self.id}/status/"
        )
        return ProcessingStatus._from_raw(raw)

    def data(self) -> list[dict[str, Any]]:
        """List normalized files associated with this Batch Queue.

        Returns:
            Dictionaries containing ``id``, ``file_name``, ``data_type``, and
            upload ``status``, plus ``error`` for a file the server could not
            read (a conversation file, for example).
        """
        rows = self._client.projects._all_pages(
            f"/api/sdk/projects/{self.project_id}/upload-sessions/{self.id}/data/"
        )
        return [
            {
                "id": str(row.get("datasource_id", "")),
                "file_name": str(row.get("file_name", "")),
                "data_type": _data_type_name(row.get("generic_type")),
                "status": str(row.get("upload_status", "")),
                **({"error": str(row["error"])} if row.get("error") else {}),
            }
            for row in rows
        ]

    def wait(
        self,
        *,
        timeout: float = 1800,
        on_progress: Callable[[ProcessingStatus], None] | None = None,
        show_progress: bool = False,
    ) -> ProcessingStatus:
        """Wait until this Batch Queue reaches a terminal state.

        Args:
            timeout: Maximum seconds to wait.
            on_progress: Callback invoked after each status poll.
            show_progress: Show terminal progress when stderr is interactive.

        Returns:
            The terminal processing status.

        Raises:
            ProcessingTimeoutError: If processing exceeds ``timeout``.
        """
        return wait_for_processing(
            self._client._api,
            self.project_id,
            self.id,
            timeout=timeout,
            on_progress=on_progress,
            show_progress=show_progress,
        )
