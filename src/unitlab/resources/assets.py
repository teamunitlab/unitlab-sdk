from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import _image_groups, _scene_uploader, _uploader
from .._waiter import wait_for_status
from ..exceptions import UnitlabError, ValidationError
from ..types import (
    AssetUploadResult,
    ImageGroupUploadResult,
    ProcessingStatus,
    _data_type_name,
)
from ._base import Namespace, identifier
from .manifest_imports import ManifestImport, post_manifest

if TYPE_CHECKING:
    from unitlab.client import UnitlabClient


class AssetsNamespace(Namespace):
    def upload(
        self,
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
        split_sensor_folders: bool = False,
    ) -> AssetUploadResult:
        """Upload local files into workspace Assets.

        Args:
            source: File or directory to upload.
            folder: Folder name to create or reuse.
            folder_id: Existing destination folder ID.
            path: Logical path created below the destination folder.
            tags: Tags applied to uploaded Assets.
            custom_metadata: User-owned JSON metadata applied to every upload.
            defer_timeseries_configuration: Keep the legacy deferred chart flow
                when ``generic_type="timeseries"`` is explicitly selected.
            generic_type: Explicit upload family, such as ``tabular`` for CSV
                row mode. Omitted CSV Assets remain family-neutral until they
                are attached to a project. ``pointcloud`` uploads lidar
                scenes: ``source`` is then a scene file (``.zip``, ``.pcd``,
                ``.bin``, ``.ply``) or a directory holding one or more scenes,
                and every scene becomes ONE Asset. Without it scene files are
                skipped.
            primary_column: Preferred row-mode CSV text column.
            split_sensor_folders: Lidar scenes only; see
                ``unitlab.detect_scenes``.

        Returns:
            Successful Assets and per-file failures without discarding partial
            success.
        """
        if generic_type == _scene_uploader.SCENE_TYPE:
            # A scene has its own routes and no fallback to the plain upload.
            result, resolved_folder_id, folder_name = (
                _scene_uploader.upload_asset_scenes(
                    self._api,
                    source,
                    folder=folder,
                    folder_id=folder_id,
                    path=path,
                    tags=tags,
                    custom_metadata=custom_metadata,
                    split_sensor_folders=split_sensor_folders,
                    show_progress=sys.stderr.isatty(),
                )
            )
        else:
            if split_sensor_folders:
                raise ValueError(
                    'split_sensor_folders applies only to generic_type="pointcloud".'
                )
            result, resolved_folder_id, folder_name = _uploader.upload_assets(
                self._api,
                source,
                folder=folder,
                folder_id=folder_id,
                path=path,
                tags=tags,
                custom_metadata=custom_metadata,
                defer_timeseries_configuration=defer_timeseries_configuration,
                generic_type=generic_type,
                primary_column=primary_column,
                show_progress=sys.stderr.isatty(),
            )
        return _asset_upload_result(
            self._client, result, resolved_folder_id, folder_name
        )

    def folders(self, *, parent=None) -> list[Folder]:
        params = {"parent_id": identifier(parent)} if parent is not None else None
        rows = self._all_pages("/api/sdk/data-assets/folders/", params=params)
        return [Folder._from_raw(self._client, row) for row in rows]

    def all_folders(self) -> list[Folder]:
        rows = self._all_pages(
            "/api/sdk/data-assets/folders/",
            params={"all": 1},
        )
        return [Folder._from_raw(self._client, row) for row in rows]

    def folder(self, folder_id: str) -> Folder:
        raw = self._api.get(f"/api/sdk/data-assets/folders/{folder_id}/")
        return Folder._from_raw(self._client, raw)

    def asset(self, asset_id: str) -> Asset:
        """An Asset handle by ID, for ``status()``, ``wait()`` and ``retry()``.

        Built from the Asset's status, the one route that answers for a single
        Asset; it carries the data type, which ``retry()`` needs to pick the
        route. Other fields (file name, tags) stay empty: list the folder for
        those.
        """
        raw = self._api.get(
            f"/api/sdk/data-assets/assets/{identifier(asset_id)}/status/"
        )
        return Asset._from_raw(
            self._client,
            {
                "pk": raw.get("asset_id") or identifier(asset_id),
                "generic_type": raw.get("generic_type"),
                "upload_status": raw.get("upload_status", ""),
            },
        )

    def create_folder(self, name: str, *, parent_id: str | None = None) -> Folder:
        payload: dict[str, Any] = {"name": name}
        if parent_id:
            payload["parent_id"] = identifier(parent_id)
        raw = self._api.post("/api/sdk/data-assets/folders/", json=payload)
        return Folder._from_raw(self._client, raw)

    def set_custom_metadata(
        self,
        asset,
        custom_metadata: dict[str, Any] | None,
    ) -> Asset:
        raw = self._api.request(
            "PATCH",
            f"/api/sdk/data-assets/assets/{identifier(asset)}/custom-metadata/",
            json={"custom_metadata": custom_metadata},
        )
        return Asset._from_raw(self._client, raw["asset"])

    def create_cloud_folder(
        self,
        name: str,
        cloud_storage,
        *,
        prefix: str = "",
    ) -> Folder:
        raw = self._api.post(
            "/api/sdk/data-assets/folders/",
            json={
                "name": name,
                "cloud_storage_id": identifier(cloud_storage),
                "prefix": prefix,
            },
        )
        return Folder._from_raw(self._client, raw)

    def preview_image_group(
        self, assets: list, *, name: str | None = None
    ) -> dict[str, Any]:
        """What ``create_image_group`` would make of ``assets`` (nothing is written).

        Returns:
            The server's plan: the pages in order, the group name, and the
            ``skipped`` pictures with their reason; a selection the server
            refuses raises ``ValidationError`` with its reason.
        """
        return self._api.post(
            "/api/sdk/data-assets/image-groups/preview/",
            json=_image_group_body(assets, name=name),
        )

    def create_image_group(
        self,
        assets: list,
        *,
        name: str | None = None,
        folder=None,
    ) -> dict[str, Any]:
        """Make one image group of library pictures: one item, paged like a PDF.

        The pages point at the pictures\' stored files (nothing is copied and
        no quota is used) and are ordered by file name. A group is fixed once
        made; the same pictures give back the group that already has them.

        Args:
            assets: Asset handles or IDs of completed library images.
            name: The group\'s name; the server picks one when omitted.
            folder: Folder (handle or ID) the group is filed in.

        Returns:
            ``{group: {id, name, page_count}, created, skipped}``; ``created``
            is false when an identical group already existed.
        """
        return self._api.post(
            "/api/sdk/data-assets/image-groups/",
            json=_image_group_body(assets, name=name, folder=folder),
        )

    def upload_image_groups(
        self,
        source: str | Path,
        *,
        rule: str = "folder",
        pattern: str | None = None,
        name: str | None = None,
        folder: str | None = None,
        folder_id: str | None = None,
        tags: list[str] | None = None,
        custom_metadata: dict[str, Any] | None = None,
    ) -> ImageGroupUploadResult:
        """Upload pictures and make image groups of them (the web\'s "Upload as
        image group").

        Every file of ``source`` is uploaded as by ``upload()``; the pictures
        are then grouped: by folder (``rule="folder"``), by a file-name regular
        expression whose ``group`` named group names the group
        (``rule="pattern"``), or all in one group named ``name``
        (``rule="all"``). Each picture uses one image unit of quota, as any
        upload; the groups themselves are free.

        Args:
            source: Picture file or directory.
            rule: ``folder``, ``pattern`` or ``all``.
            pattern: The regular expression of ``rule="pattern"``.
            name: The group name of ``rule="all"``, and of the pictures directly
                in a single file\'s ``source``.
            folder: Folder name to create or reuse for the upload.
            folder_id: Existing destination folder ID.
            tags: Tags applied to the uploaded pictures.
            custom_metadata: JSON metadata applied to every uploaded file.

        Returns:
            The upload and the groups made, refused or still waiting for their
            pictures to finish processing.
        """
        source_path = Path(source).expanduser()
        groups, files = _planned_groups(source_path, rule, pattern, name)
        result, resolved_folder_id, folder_name = _uploader.upload_assets(
            self._api,
            source_path,
            folder=folder,
            folder_id=folder_id,
            tags=tags,
            custom_metadata=custom_metadata,
            show_progress=sys.stderr.isatty(),
        )
        upload = _asset_upload_result(
            self._client, result, resolved_folder_id, folder_name
        )
        return _finish_image_groups(
            self._api,
            "/api/sdk/data-assets/image-groups/batch/",
            {"folder_id": resolved_folder_id},
            upload,
            result,
            groups,
            files,
        )

    def preview_image_sequence(
        self, assets: list, *, name: str | None = None, fps: float | None = None
    ) -> dict[str, Any]:
        """What ``create_image_sequence`` would make of ``assets`` (writes nothing)."""
        return self._api.post(
            "/api/sdk/data-assets/image-sequences/preview/",
            json=_image_group_body(assets, name=name, fps=fps),
        )

    def create_image_sequence(
        self,
        assets: list,
        *,
        name: str | None = None,
        fps: float | None = None,
        folder=None,
    ) -> dict[str, Any]:
        """Make one image sequence of library pictures: one item, annotated as a video.

        Each picture is one frame, ordered by file name. The frames point at the
        pictures' stored files (nothing is copied and no quota is used). Every
        picture must have the same size; make an image group of pictures of
        different sizes. A sequence is fixed once made.

        Args:
            assets: Asset handles or IDs of completed library images.
            name: The sequence's name; the server picks one when omitted.
            fps: Frames per second; the server uses 30 when omitted.
            folder: Folder (handle or ID) the sequence is filed in.

        Returns:
            ``{group: {id, name, page_count}, created, skipped}``, where
            ``group`` is the sequence and ``page_count`` its frame count;
            ``created`` is false when an identical sequence already existed.
        """
        return self._api.post(
            "/api/sdk/data-assets/image-sequences/",
            json=_image_group_body(assets, name=name, folder=folder, fps=fps),
        )

    def create_image_sequence_from_group(
        self, group, *, name: str | None = None, fps: float | None = None
    ) -> dict[str, Any]:
        """Make an image sequence of an image group's pictures, in its page order.

        The group and its annotations stay as they are.

        Args:
            group: The image group's library item (handle or ID).
            name: The sequence's name; the group's name when omitted.
            fps: Frames per second; the server uses 30 when omitted.

        Returns:
            The answer of ``create_image_sequence``.
        """
        body: dict[str, Any] = {}
        if name:
            body["name"] = name
        if fps is not None:
            body["fps"] = fps
        return self._api.post(
            f"/api/sdk/data-assets/image-groups/{identifier(group)}/sequence/",
            json=body,
        )

    def upload_image_sequences(
        self,
        source: str | Path,
        *,
        rule: str = "folder",
        pattern: str | None = None,
        name: str | None = None,
        fps: float | None = None,
        folder: str | None = None,
        folder_id: str | None = None,
        tags: list[str] | None = None,
        custom_metadata: dict[str, Any] | None = None,
    ) -> ImageGroupUploadResult:
        """Upload pictures and make image sequences of them.

        Works as ``upload_image_groups`` (same rules and quota), at ``fps``
        frames per second. A sequence is made only when all of its pictures were
        uploaded; one with a failed picture is listed in ``refused``.
        """
        source_path = Path(source).expanduser()
        groups, files = _planned_groups(source_path, rule, pattern, name)
        result, resolved_folder_id, folder_name = _uploader.upload_assets(
            self._api,
            source_path,
            folder=folder,
            folder_id=folder_id,
            tags=tags,
            custom_metadata=custom_metadata,
            show_progress=sys.stderr.isatty(),
        )
        upload = _asset_upload_result(
            self._client, result, resolved_folder_id, folder_name
        )
        return _finish_image_sequences(
            self._api,
            "/api/sdk/data-assets/image-sequences/batch/",
            {"folder_id": resolved_folder_id},
            fps,
            upload,
            result,
            groups,
            files,
        )

    def preview_manifest(
        self,
        manifest: str | Path | Mapping[str, Any],
        *,
        folder,
        cloud_storage=None,
        sequence_fps: float | None = None,
    ) -> dict[str, Any]:
        """What ``import_manifest`` would import, read from the list alone."""
        return post_manifest(
            self._client,
            f"/api/sdk/data-assets/folders/{identifier(folder)}/manifest-imports/preview/",
            manifest,
            cloud_storage=cloud_storage,
            sequence_fps=sequence_fps,
        )

    def import_manifest(
        self,
        manifest: str | Path | Mapping[str, Any],
        *,
        folder,
        cloud_storage=None,
        sequence_fps: float | None = None,
    ) -> ManifestImport:
        """Import image groups, image sequences and files named by links in a list.

        Links into ``cloud_storage`` are registered in place; other https links
        are downloaded into Unitlab and count toward the plan. A group with a
        missing or unusable picture is refused, the rest of the list goes on.
        Importing the same list again makes no second copy.

        Args:
            manifest: A JSON or CSV file, or the JSON as a dict.
            folder: Library folder handle or ID the files go into.
            cloud_storage: The connection the bucket links belong to.
            sequence_fps: Frame rate of sequences the list gives none (30 when
                omitted).

        Returns:
            The import, still running on the server; ``wait()`` waits for it.
        """
        raw = post_manifest(
            self._client,
            f"/api/sdk/data-assets/folders/{identifier(folder)}/manifest-imports/",
            manifest,
            cloud_storage=cloud_storage,
            sequence_fps=sequence_fps,
        )
        return ManifestImport._from_raw(self._client, raw)

    def get_manifest_import(self, import_id: str) -> ManifestImport:
        """An import started earlier, of a project or a folder."""
        raw = self._api.get(f"/api/sdk/manifest-imports/{identifier(import_id)}/")
        return ManifestImport._from_raw(self._client, raw)


def _asset_upload_result(
    client: UnitlabClient, result, folder_id: str, folder_name: str
) -> AssetUploadResult:
    assets = [
        Asset._from_raw(client, response["asset"])
        for response in result.responses
        if response.get("asset")
    ]
    return AssetUploadResult(
        folder_id=folder_id,
        folder_name=folder_name,
        uploaded=result.uploaded,
        failed=result.failed,
        assets=assets,
        raw=result.responses,
    )


def _image_group_body(
    assets: list, *, name=None, folder=None, fps=None
) -> dict[str, Any]:
    body: dict[str, Any] = {"asset_ids": [identifier(asset) for asset in assets]}
    if name:
        body["name"] = name
    if folder is not None:
        body["folder_id"] = identifier(folder)
    if fps is not None:
        body["fps"] = fps
    return body


def _planned_groups(
    source: Path, rule: str, pattern: str | None, name: str | None
) -> tuple[list[_image_groups.PlannedGroup], list[Path]]:
    """The groups of ``source``\'s pictures, checked before anything is sent."""
    if rule not in _image_groups.RULES:
        raise ValueError(f"rule must be one of {', '.join(_image_groups.RULES)}.")
    if rule == "pattern":
        _image_groups.compile_pattern(pattern)
    pictures = [
        path
        for path in _uploader.collect_files(source)
        if _image_groups.is_picture(path)
    ]
    if len(pictures) < _image_groups.MIN_PAGES:
        raise ValueError(
            f"An image group needs at least {_image_groups.MIN_PAGES} pictures; "
            f"{source} has {len(pictures)}."
        )
    groups, _ = _image_groups.plan_groups(
        pictures, source, rule=rule, pattern=pattern, name=name
    )
    return groups, pictures


def _finish_image_groups(
    api,
    endpoint: str,
    extra: dict[str, Any],
    upload: AssetUploadResult,
    result,
    groups: list[_image_groups.PlannedGroup],
    pictures: list[Path],
) -> ImageGroupUploadResult:
    """Ask the server for the groups of the pictures that were uploaded."""
    asset_ids = {
        path: str(response["asset"]["pk"])
        for path, response in zip(result.paths, result.responses, strict=True)
        if response.get("asset")
    }
    sent = [
        (group, row)
        for group, row in zip(
            groups, _image_groups.batch_body(groups, asset_ids), strict=True
        )
        if row["asset_ids"]
    ]
    grouped = {path for group in groups for path in group.paths}
    if not sent:
        return ImageGroupUploadResult(
            upload=upload,
            ungrouped=[
                path for path in pictures if path in asset_ids and path not in grouped
            ],
        )
    raw = api.post(endpoint, json={**extra, "groups": [row for _, row in sent]})
    refused = list(raw.get("refused") or [])
    # A group the server refused holds nothing: its pictures stay plain images.
    grouped -= _refused_paths([group for group, _ in sent], refused)
    return ImageGroupUploadResult(
        upload=upload,
        created=list(raw.get("created") or []),
        existing=list(raw.get("existing") or []),
        refused=refused,
        waiting_count=int(raw.get("waiting_count") or 0),
        ungrouped=[
            path for path in pictures if path in asset_ids and path not in grouped
        ],
        attach=raw.get("attach"),
        raw=raw,
    )


def _refused_paths(
    sent: list[_image_groups.PlannedGroup], refused: list[dict[str, Any]]
) -> set[Path]:
    """The pictures of the groups among ``sent`` that ``refused`` rows name.

    A row's ``index`` is its group's place in the request. A server from
    before ``index`` names the group only, which finds it when one group has
    that name.
    """
    by_name: dict[str, list[_image_groups.PlannedGroup]] = {}
    for group in sent:
        by_name.setdefault(group.name, []).append(group)
    paths: set[Path] = set()
    for row in refused:
        index = row.get("index")
        if isinstance(index, int) and not isinstance(index, bool):
            found = sent[index : index + 1] if index >= 0 else []
        else:
            found = by_name.get(str(row.get("name") or ""), [])
        if len(found) == 1:
            paths.update(found[0].paths)
    return paths


def _finish_image_sequences(
    api,
    endpoint: str,
    extra: dict[str, Any],
    fps: float | None,
    upload: AssetUploadResult,
    result,
    groups: list[_image_groups.PlannedGroup],
    pictures: list[Path],
) -> ImageGroupUploadResult:
    """``_finish_image_groups`` for sequences: a missing frame refuses its sequence.

    A group can lose a page; a sequence without one of its frames would play
    wrong and could not be corrected later, since its frames are fixed.
    """
    uploaded = {
        path
        for path, response in zip(result.paths, result.responses, strict=True)
        if response.get("asset")
    }
    whole, refused = [], []
    for group in groups:
        missing = [path.name for path in group.paths if path not in uploaded]
        if not missing:
            whole.append(group)
            continue
        refused.append(
            {
                "name": group.name,
                "page_count": len(group.paths) - len(missing),
                "code": "incomplete_upload",
                "reason": "Not all images of the sequence were uploaded.",
                "files": missing,
            }
        )
    if fps is not None:
        extra = {**extra, "fps": fps}
    answer = _finish_image_groups(api, endpoint, extra, upload, result, whole, pictures)
    answer.refused = [*refused, *answer.refused]
    return answer


@dataclass
class Folder:
    id: str
    name: str
    parent_id: str | None
    cloud_storage_id: str | None
    prefix: str
    raw: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)
    created: str = ""
    asset_count: int = 0

    @classmethod
    def _from_raw(cls, client: UnitlabClient, raw: dict[str, Any]) -> Folder:
        return cls(
            id=str(raw["pk"]),
            name=str(raw.get("name", "")),
            parent_id=str(raw["parent_id"]) if raw.get("parent_id") else None,
            cloud_storage_id=(
                str(raw["cloud_storage_id"]) if raw.get("cloud_storage_id") else None
            ),
            prefix=str(raw.get("prefix", "")),
            raw=raw,
            _client=client,
            created=str(raw.get("created", "")),
            asset_count=int(raw.get("asset_count", 0)),
        )

    def children(self) -> list[Folder]:
        return self._client.assets.folders(parent=self)

    def list_items(self) -> list[Asset]:
        rows = self._client.assets._all_pages(
            f"/api/sdk/data-assets/folders/{self.id}/items/"
        )
        return [Asset._from_raw(self._client, row) for row in rows]

    def create_subfolder(self, name: str) -> Folder:
        return self._client.assets.create_folder(name, parent_id=self.id)

    def sync_cloud(self) -> dict[str, Any]:
        """Re-sync one bucket level of this cloud folder (the bucket is only read).

        Returns:
            The server's counts, passed through as sent: ``registered`` (new
            files), ``folders`` (new sub-folders), ``skipped``,
            ``skipped_in_trash`` (files and sub-folders in library Trash: they
            are not added again, restore them instead) and ``missing`` (this
            folder's files the bucket no longer lists; they stay in the library
            but are left out of dataset drafts, new versions and attach until a
            later sync lists them again). ``busy: True`` with zero counts means
            another sync of this folder is running.
        """
        return self._client._api.post(
            f"/api/sdk/data-assets/folders/{self.id}/sync-cloud/"
        )

    def preview_image_groups(
        self,
        rule: str = "folder",
        *,
        pattern: str | None = None,
        recursive: bool = True,
    ) -> dict[str, Any]:
        """The image groups ``create_image_groups`` would make (nothing is written)."""
        return self._client._api.post(
            f"/api/sdk/data-assets/folders/{self.id}/image-groups/preview/",
            json=_folder_rule_body(rule, pattern, recursive),
        )

    def create_image_groups(
        self,
        rule: str = "folder",
        *,
        pattern: str | None = None,
        recursive: bool = True,
    ) -> dict[str, Any]:
        """Make image groups of this folder\'s pictures.

        Args:
            rule: ``folder`` (each folder\'s pictures are one group, named after
                it), ``pattern`` (a file-name regular expression whose
                ``group`` named group names the group) or ``all`` (every
                picture in one group).
            pattern: The regular expression of ``rule="pattern"``.
            recursive: Include the pictures of sub-folders.

        Returns:
            ``{created: [{id, name, page_count}], existing_count, not_grouped,
            skipped_files}``.
        """
        return self._client._api.post(
            f"/api/sdk/data-assets/folders/{self.id}/image-groups/",
            json=_folder_rule_body(rule, pattern, recursive),
        )

    def preview_image_sequences(
        self,
        rule: str = "folder",
        *,
        pattern: str | None = None,
        recursive: bool = True,
        fps: float | None = None,
    ) -> dict[str, Any]:
        """What ``create_image_sequences`` would make (nothing is written)."""
        body = _folder_rule_body(rule, pattern, recursive)
        if fps is not None:
            body["fps"] = fps
        return self._client._api.post(
            f"/api/sdk/data-assets/folders/{self.id}/image-sequences/preview/",
            json=body,
        )

    def create_image_sequences(
        self,
        rule: str = "folder",
        *,
        pattern: str | None = None,
        recursive: bool = True,
        fps: float | None = None,
    ) -> dict[str, Any]:
        """Make image sequences of this folder's pictures.

        The rules are those of ``create_image_groups``. Pictures of one sequence
        must have the same size.

        Args:
            rule: ``folder``, ``pattern`` or ``all``.
            pattern: The regular expression of ``rule="pattern"``.
            recursive: Include the pictures of sub-folders.
            fps: Frames per second; the server uses 30 when omitted.

        Returns:
            The answer of ``create_image_groups``, for sequences.
        """
        body = _folder_rule_body(rule, pattern, recursive)
        if fps is not None:
            body["fps"] = fps
        return self._client._api.post(
            f"/api/sdk/data-assets/folders/{self.id}/image-sequences/",
            json=body,
        )

    def suggest_grouping(self) -> dict[str, Any]:
        return self._client._api.get(
            f"/api/sdk/data-assets/folders/{self.id}/auto-grouping/suggest/"
        )

    def estimate_grouping(self, config: dict[str, Any]) -> dict[str, Any]:
        return self._client._api.post(
            f"/api/sdk/data-assets/folders/{self.id}/auto-grouping/estimate/",
            json=config,
        )

    def auto_group(self, config: dict[str, Any] | None = None) -> GroupingResult:
        """Create Data Groups from folder filenames.

        Args:
            config: Explicit grouping configuration. When omitted, the server's
                suggested configuration is used.

        Returns:
            Counts and the folder containing the created groups.

        Raises:
            ValidationError: If no confident suggestion exists, the configuration
                is invalid, or no valid groups match.
        """
        if config is None:
            suggestion = self.suggest_grouping()
            if not suggestion.get("suggested"):
                raise ValidationError(
                    "No confident grouping pattern was found. Pass a config or "
                    "build one with tiles_from_template()."
                )
            config = {
                key: value
                for key, value in suggestion.items()
                if key
                in {
                    "grouping_keys",
                    "group_name_template",
                    "tiles",
                    "minimum_matched_tiles",
                    "required_tiles",
                    "incomplete_group_handling",
                    "layout_type",
                    "layout",
                    "recursive",
                }
            }
        raw = self._client._api.post(
            f"/api/sdk/data-assets/folders/{self.id}/auto-groups/",
            json=config,
        )
        if not raw.get("valid", True):
            errors = raw.get("errors") or ["Invalid grouping configuration."]
            raise ValidationError("; ".join(str(error) for error in errors))
        if int(raw.get("estimated_valid_groups", 0)) == 0:
            reasons = [
                str(item.get("reason"))
                for item in raw.get("skipped", [])[:3]
                if isinstance(item, dict) and item.get("reason")
            ]
            suffix = f" Top reasons: {', '.join(reasons)}" if reasons else ""
            raise ValidationError(f"No valid Data Groups were found.{suffix}")
        return GroupingResult._from_raw(self._client, raw)


def _folder_rule_body(rule: str, pattern: str | None, recursive: bool) -> dict:
    body: dict[str, Any] = {"rule": rule, "recursive": recursive}
    if pattern:
        body["pattern"] = pattern
    return body


@dataclass
class Asset:
    """A library file.

    ``file_name`` is the stored name, the one releases use (for a file uploaded
    to a project it is a generated name such as ``a91f...3c.jpg``).
    ``uploaded_name`` is the name shown in the web app (``cat.jpg``); for a file
    uploaded to the library both are the same.
    """

    id: str
    file_name: str
    data_type: str
    folder_id: str | None
    raw: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)
    file_size: int | None = None
    tags: list[str] = field(default_factory=list)
    custom_metadata: dict[str, Any] | None = None
    created: str = ""
    upload_status: str = ""
    # Servers older than 2026-10-28 do not send it: it then equals file_name.
    uploaded_name: str = ""

    @classmethod
    def _from_raw(cls, client: UnitlabClient, raw: dict[str, Any]) -> Asset:
        file_name = str(raw.get("file_name", ""))
        return cls(
            id=str(raw["pk"]),
            file_name=file_name,
            uploaded_name=str(raw.get("uploaded_name") or file_name),
            data_type=_data_type_name(raw.get("generic_type")),
            folder_id=str(raw["folder_id"]) if raw.get("folder_id") else None,
            raw=raw,
            _client=client,
            file_size=int(raw["file_size"]) if raw.get("file_size") else None,
            tags=[str(tag) for tag in raw.get("tags") or []],
            custom_metadata=(
                dict(raw["custom_metadata"])
                if isinstance(raw.get("custom_metadata"), dict)
                else None
            ),
            created=str(raw.get("created", "")),
            upload_status=str(raw.get("upload_status", "")),
        )

    def status(self) -> ProcessingStatus:
        raw = self._client._api.get(f"/api/sdk/data-assets/assets/{self.id}/status/")
        self.upload_status = str(raw.get("upload_status", self.upload_status))
        return ProcessingStatus._from_raw(raw)

    def wait(
        self,
        *,
        timeout: float = 25200,
        on_progress: Callable[[ProcessingStatus], None] | None = None,
        show_progress: bool = True,
    ) -> ProcessingStatus:
        status = wait_for_status(
            self._client._api,
            f"/api/sdk/data-assets/assets/{self.id}/status/",
            resource_name=f"Asset {self.id}",
            timeout=timeout,
            on_progress=on_progress,
            show_progress=show_progress,
        )
        self.upload_status = str(
            status.raw.get("upload_status", status.status or self.upload_status)
        )
        return status

    def retry(self) -> dict[str, Any]:
        # A lidar scene is processed by its own pipeline and has its own
        # retry route; the tiled one refuses it.
        route = (
            "pointcloud-retry"
            if self.data_type == _scene_uploader.SCENE_TYPE
            else "tiled-retry"
        )
        raw = self._client._api.post(f"/api/sdk/data-assets/assets/{self.id}/{route}/")
        self.upload_status = str(raw.get("status", "processing"))
        return raw

    def configure_timeseries(
        self,
        *,
        x_column: str,
        channels: list[str],
    ) -> dict[str, Any]:
        raw = self._client._api.post(
            f"/api/sdk/data-assets/assets/{self.id}/timeseries-configuration/",
            json={"x_column": x_column, "channels": channels},
        )
        self.upload_status = str(raw.get("upload_status", self.upload_status))
        return raw

    def update_custom_metadata(
        self,
        custom_metadata: dict[str, Any] | None,
    ) -> Asset:
        updated = self._client.assets.set_custom_metadata(self, custom_metadata)
        self.custom_metadata = updated.custom_metadata
        self.raw = updated.raw
        return self


@dataclass
class GroupingResult:
    created_count: int
    grouped_folder_id: str | None
    raw: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)

    @classmethod
    def _from_raw(
        cls,
        client: UnitlabClient,
        raw: dict[str, Any],
    ) -> GroupingResult:
        return cls(
            created_count=int(raw.get("created_count", 0)),
            grouped_folder_id=(
                str(raw["grouped_folder_id"]) if raw.get("grouped_folder_id") else None
            ),
            raw=raw,
            _client=client,
        )

    def grouped_folder(self) -> Folder:
        if not self.grouped_folder_id:
            raise UnitlabError("No grouped folder was created.")
        return self._client.assets.folder(self.grouped_folder_id)
