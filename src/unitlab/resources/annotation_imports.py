from __future__ import annotations

import json
import re
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ..exceptions import AnnotationImportError, ValidationError
from ._base import Namespace, identifier

if TYPE_CHECKING:
    from unitlab.client import UnitlabClient

# The server's cap (nbackend annotation_import_service.MAX_FILE_BYTES): a batch
# stores its parsed rows as one jsonb value, which PostgreSQL caps at ~256 MiB,
# and parsed rows take 2.2-2.8x the file. Checked here so a larger file fails
# before its upload instead of with the server's 400 after it.
MAX_FILE_BYTES = 80 * 1024 * 1024
# Preview and commit re-check every row and item on the server; live runs on
# large files took over a minute, past the client's 60 s default.
SERVER_WORK_TIMEOUT = 300


def checked_file(name: str, value: str | Path) -> Path:
    """The local file ``create`` would send as ``name``, or ``ValueError``.

    GeoJSON exports keep their own extension, YOLO labels come as a .zip;
    frame maps are .json. Also run by ``Project.upload(labels=...)`` before
    any media is sent, so a wrong label file fails before the upload. The
    80 MiB cap is checked again on the open stream in ``create``.
    """
    path = Path(value)
    suffixes = (
        (".json", ".geojson", ".zip") if name == "annotation_file" else (".json",)
    )
    if not path.is_file() or path.suffix.lower() not in suffixes:
        kinds = "JSON file or a YOLO .zip" if len(suffixes) > 1 else "JSON file"
        raise ValueError(f"{name} must be a {kinds}: {path}")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"{name} must be 80 MiB or smaller.")
    return path


# --- Pinning a label file to the files of one upload ---
#
# ``Project.upload(labels=...)`` previews the label file, then pins each of
# its media to the item this upload just made, as the web's Upload does
# (frontend use-annotation-import.ts ``matchUploadedMedia``): without a pin
# the server matches by name across the whole project, so an older item of
# the same name could take the new labels, or make the name ambiguous.
# A media whose file FAILED to upload is pinned to ``NO_ITEM``: the server
# answers an explicit choice outside the project as ``missing`` with no name
# fallback (nbackend annotation_import_service._resolve_media), so the
# default commit skips and lists it instead of labelling an older namesake.
NO_ITEM = "00000000-0000-0000-0000-000000000000"
_PICTURE_EXTENSION = re.compile(r"\.(jpe?g|png|webp|bmp|tiff?)$", re.IGNORECASE)


def _fold_extension(name: str) -> str:
    """A picture extension in lower case, as the server compares names."""
    return _PICTURE_EXTENSION.sub(lambda match: match.group(0).lower(), name)


def _shared_folders(a: str, b: str) -> int:
    """Trailing folders two paths share, ``images``/``labels`` left out."""

    def folders(path: str) -> list[str]:
        parts = path.split("/")[:-1]
        return [part for part in parts if part and part not in ("images", "labels")]

    x, y = folders(a), folders(b)
    count = 0
    while count < min(len(x), len(y)) and x[-1 - count] == y[-1 - count]:
        count += 1
    return count


def pinned_media(
    preview: dict[str, Any], uploaded: list[tuple[str, str | None]]
) -> dict[str, str]:
    """``media_mapping`` pinning the preview's media to this upload's files.

    ``uploaded`` is ``(path, item id)`` per file of the upload, the path
    relative to the uploaded folder's parent (``"dataset/images/a.jpg"``, as
    a browser names a picked folder's files) and the id None for a file that
    failed. The web's rule: a media's reference and aliases (a YOLO stem's
    picture names), ``\\`` -> ``/``, ``./`` dropped, picture extensions in
    lower case, equal to a file's path or id; else a path ending in
    ``/<name>``; several matches are narrowed by a YOLO file's folders.
    One match pins its id (``NO_ITEM`` for a failed file); several left with
    a failed file among them pin ``NO_ITEM`` too (never a guess at an older
    item); several uploaded ones stay unpinned (the server says ambiguous).
    Returns ``{media key: item id}``, e.g. ``{"m0": "<uuid>", "m1": NO_ITEM}``.
    """
    files = [(_fold_extension(path), item) for path, item in uploaded]
    mapping = {}
    for media in preview.get("media") or []:
        names = {
            _fold_extension(name.replace("\\", "/").removeprefix("./"))
            for name in [media.get("reference") or "", *(media.get("aliases") or [])]
            if name
        }
        matches = [f for f in files if f[0] in names or (f[1] or "") in names]
        if not matches:
            # A folder's own name may lead the path, never replace a subfolder.
            matches = [f for f in files if any(f[0].endswith(f"/{n}") for n in names)]
        if len(matches) > 1 and media.get("file"):
            shared = [_shared_folders(media["file"], path) for path, _ in matches]
            top = max(shared)
            if top and shared.count(top) == 1:
                matches = [matches[shared.index(top)]]
        if len(matches) == 1:
            mapping[media["key"]] = matches[0][1] or NO_ITEM
        elif any(item is None for _, item in matches):
            mapping[media["key"]] = NO_ITEM
    return mapping


def _skipped_media(preview: dict[str, Any]) -> set[str]:
    """Keys of the media a commit without ``allow_partial`` skips.

    The server's rule (nbackend ``annotation_import_schedule.skipped_media``):
    ``missing`` or ``ambiguous`` media, unless that is every media of the file.
    """
    media = preview.get("media") or []
    keys = {
        row["key"] for row in media if row.get("status") in ("missing", "ambiguous")
    }
    return set() if len(keys) == len(media) else keys


def _check_benchmark_preview(
    options: dict[str, Any], preview: dict[str, Any], batch_id: str
) -> None:
    """Refuse a benchmark import the server previewed as an ordinary one.

    A server without benchmark imports ignores the unknown ``benchmark``
    option and would commit the labels onto the items themselves. A server
    that has them always answers with a top-level ``benchmark`` block, so its
    absence means the option was dropped. The preview writes nothing, so
    refusing here (and again before ``commit``) leaves nothing behind.
    """
    if options.get("benchmark") and "benchmark" not in preview:
        raise AnnotationImportError(
            "This Unitlab server does not support benchmark imports yet; "
            "nothing was imported.",
            code="benchmark_unsupported",
            batch_id=batch_id,
        )


class AnnotationImports(Namespace):
    """Preview and commit labels for media already linked to a Project."""

    def __init__(self, client: UnitlabClient, project_id: str):
        super().__init__(client)
        self.project_id = project_id

    @property
    def _endpoint(self) -> str:
        return f"/api/sdk/projects/{self.project_id}/annotation-imports/"

    def sources(self) -> list[dict[str, Any]]:
        return self._api.get(f"{self._endpoint}sources/")["sources"]

    def media(self, search: str = "") -> list[dict[str, Any]]:
        """Find up to 50 candidates for explicit media mappings."""
        return self._api.get(f"{self._endpoint}media/", params={"search": search})[
            "media"
        ]

    def create(
        self,
        annotation_file: str | Path | None = None,
        *,
        source_name: str | None = None,
        source_id: str | None = None,
        frame_mapping_file: str | Path | None = None,
        cloud_storage=None,
        annotation_key: str | None = None,
        frame_mapping_key: str | None = None,
        track_profile: Literal["none", "attributes.track_id"] = "none",
        options: dict[str, Any] | None = None,
        benchmark: bool = False,
        approve_keys: bool = False,
    ) -> AnnotationImport:
        """Upload COCO, Unitlab export, native JSON or YOLO zip; return a label preview.

        Supply a local ``annotation_file`` or a saved ``cloud_storage`` handle/ID
        and ``annotation_key``. Files are limited to 80 MiB each. Media must
        already belong to this project; use ``UploadBatch.wait()`` after upload.
        A ``.zip`` is read as YOLO labels of pictures: one ``<picture name>.txt``
        per picture (matched by name, any extension) plus ``data.yaml`` or
        ``classes.txt`` with the class names; the server scales its 0-1
        coordinates by each matched picture's size.
        Pose zips (``kpt_shape`` in the YAML) give skeletons, oriented boxes
        4-corner polygons; a zip of pictures in class folders without
        ``.txt`` files adds each folder name as a Data-page tag.

        Exactly one prediction namespace, ``source_name`` or ``source_id``, is
        required. Reuse it for subsequent predictions from the same model.
        ``options`` accepts media/class/object/review mappings and ``stable_ids``
        (false by default). Enable stable IDs only if the exporter preserves them.
        COCO video requires an explicit frame mapping file or storage key.

        ``benchmark=True`` writes the labels into each matched item's hidden
        benchmark answer key instead of the item: the item and its own labels
        are untouched, an existing key is replaced, and Data Group panels fill
        the group's key. ``approve_keys=True`` (only with ``benchmark=True``)
        approves each non-empty key when the import commits; a key the server
        refuses stays a draft and is listed in the report. Media must already be
        in the project: upload, then ``UploadBatch.wait()``. Both are sent as
        ``options`` keys; a ``True`` keyword overrides the same key in
        ``options``, and ``refresh(options=...)`` keeps them. A server
        without benchmark imports raises ``AnnotationImportError``
        (``code="benchmark_unsupported"``) here, before anything is written.
        """
        local = annotation_file is not None
        cloud = cloud_storage is not None and bool(annotation_key)
        if local == cloud or (
            not cloud
            and any(
                value is not None
                for value in (cloud_storage, annotation_key, frame_mapping_key)
            )
        ):
            raise ValueError(
                "Supply a local JSON file or a cloud storage and JSON key."
            )
        if bool(source_name) == bool(source_id):
            raise ValueError("Supply exactly one of source_name or source_id.")
        if frame_mapping_file is not None and frame_mapping_key is not None:
            raise ValueError("Supply one frame mapping file or storage key.")
        if track_profile not in ("none", "attributes.track_id"):
            raise ValueError("Unknown track_profile.")

        import_options = deepcopy(options or {})
        # Only True is written, so imports without the flags send the same
        # options as before and a default False never clears a caller's key.
        if benchmark:
            import_options["benchmark"] = True
        if approve_keys:
            import_options["approve_keys"] = True
        # The server answers 400 for this; refuse before uploading the file.
        if import_options.get("approve_keys") and not import_options.get("benchmark"):
            raise ValueError("approve_keys requires benchmark=True.")
        data: dict[str, Any] = {
            "track_profile": track_profile,
            "options": import_options,
        }
        if source_id:
            data["source_id"] = identifier(source_id)
        else:
            data["source_name"] = source_name
        if cloud:
            data.update(
                cloud_storage_id=identifier(cloud_storage),
                annotation_key=annotation_key,
            )
        if frame_mapping_key is not None:
            data["frame_mapping_key"] = frame_mapping_key

        with ExitStack() as stack:
            files = {}
            for name, value in (
                ("annotation_file", annotation_file),
                ("frame_mapping_file", frame_mapping_file),
            ):
                if value is None:
                    continue
                path = checked_file(name, value)
                stream = stack.enter_context(path.open("rb"))
                stream.seek(0, 2)
                if stream.tell() > MAX_FILE_BYTES:
                    raise ValueError(f"{name} must be 80 MiB or smaller.")
                stream.seek(0)
                content_type = (
                    "application/zip"
                    if path.suffix.lower() == ".zip"
                    else "application/json"
                )
                files[name] = (path.name, stream, content_type)
            if files:
                data["options"] = json.dumps(import_options, allow_nan=False)
                raw = self._api.post(
                    self._endpoint,
                    data=data,
                    files=files,
                    timeout=SERVER_WORK_TIMEOUT,
                )
            else:
                raw = self._api.post(
                    self._endpoint, json=data, timeout=SERVER_WORK_TIMEOUT
                )

        _check_benchmark_preview(import_options, raw, str(raw["batch_id"]))
        return AnnotationImport(
            id=str(raw["batch_id"]),
            project_id=self.project_id,
            source_id=str(raw["source_id"]),
            preview=raw,
            _client=self._client,
            _options=import_options,
        )


@dataclass
class AnnotationImport:
    id: str
    project_id: str
    source_id: str
    preview: dict[str, Any] = field(repr=False)
    _client: UnitlabClient = field(repr=False, compare=False)
    _options: dict[str, Any] = field(repr=False)

    @property
    def _endpoint(self) -> str:
        return f"/api/sdk/projects/{self.project_id}/annotation-imports/{self.id}/"

    def refresh(self, *, options: dict[str, Any] | None = None) -> AnnotationImport:
        """Re-preview after media processing or mapping changes.

        Omit ``options`` to preserve them; supply a dict to replace them entirely.
        Examine the new preview before committing it. Committed batches cannot
        be refreshed; create another batch with the same source for reimports.
        A benchmark batch keeps ``benchmark`` and, unless ``options`` names it,
        ``approve_keys``; ``"benchmark": False`` raises ``ValueError``. A
        benchmark preview without its ``benchmark`` block raises
        ``AnnotationImportError`` and ``commit()`` refuses the batch.
        """
        value = deepcopy(self._options if options is None else options)
        # Replacing options must not turn a benchmark batch into an ordinary
        # one: its commit would write the labels onto the live items.
        if self._options.get("benchmark"):
            if "benchmark" in value and not value["benchmark"]:
                raise ValueError(
                    "A benchmark import stays a benchmark import; "
                    "start a new one instead."
                )
            value["benchmark"] = True
            if "approve_keys" not in value and self._options.get("approve_keys"):
                value["approve_keys"] = True
        preview = self._client._api.post(f"{self._endpoint}preview/", json=value)
        self.preview = preview
        self._options = value
        # After storing it, so commit() refuses this batch too.
        _check_benchmark_preview(value, preview, self.id)
        return self

    def commit(
        self,
        *,
        decisions: dict[str, Literal["keep", "incoming", "skip"]] | None = None,
        allow_partial: bool | None = None,
        timeout: float = SERVER_WORK_TIMEOUT,
    ) -> dict[str, Any]:
        """Save this preview as labels; approval remains a separate review step.

        Conflicts and human deletions default to ``keep``. By default
        (``allow_partial`` left out) files the labels name that the project
        lacks, or that several of its items match, are skipped with their rows
        and the rest is imported, as the web's Upload does; unless that is every
        file. Any other blocked record or file issue (a bad line) rejects the
        entire commit. ``allow_partial=True`` skips those too;
        ``allow_partial=False`` rejects the commit on any blocked record,
        unmatched files included (the behaviour before SDK 3.2.2). A stale
        preview raises ConflictError without refreshing or overwriting human
        work. Repeating a
        successful commit returns its original report without duplicating labels,
        so after a timeout or a dropped connection call ``commit`` again with
        the same arguments. ``timeout`` is in seconds (the server checks every
        item again first, which can take over a minute). The report's
        ``skipped_media`` lists the files no single item took (``reference``,
        ``file``, ``status`` missing / ambiguous / invalid, ``reason``),
        ``skipped_media_count`` counts them and ``skipped_media_notice`` says
        how many were skipped and why, in the web's words. A benchmark import's
        report also has ``benchmarks``: ``created``, ``replaced`` and
        ``approved`` counts, ``not_approved`` (``name``, ``reason``) and
        ``items`` (``reference``, ``gold_label_id``, ``datasource_id``,
        ``group_id``).

        Raises:
            AnnotationImportError: Blocked records or file issues that
                ``allow_partial`` does not skip; ``rows`` and ``issues`` list
                them from this preview, and nothing was written. Also raised, with
                ``code="benchmark_unsupported"``, when ``benchmark`` was
                requested and the server previewed an ordinary import.
            ConflictError: ``code="annotation_import_changed"``, nothing
                imported. Either a newer preview of this batch exists (commit
                its token), or something the labels depend on changed after
                this preview: labels saved on one of its items, an item moved
                to another stage or into a Data Group, a class it uses
                deleted, renamed or changed, a media file replaced, deleted or
                not readable from storage, the Live ontology replaced, another
                label file of the same source imported onto the same items.
                ``changes`` lists them. Assigning, claiming, releasing or
                prioritising tasks and class hotkeys or colours do not.
                Call ``refresh()``, review ``preview``, then ``commit()``.
        """
        _check_benchmark_preview(self._options, self.preview, self.id)
        body: dict[str, Any] = {
            "token": self.preview["token"],
            "decisions": decisions or {},
        }
        # Left out, the server applies the web's rule (nbackend
        # annotation_import_schedule.partial_by_default); a server from before
        # it reads a missing flag as False, so older servers stay strict.
        if allow_partial is not None:
            body["allow_partial"] = allow_partial
        try:
            return self._client._api.post(
                f"{self._endpoint}commit/", json=body, timeout=timeout
            )
        except ValidationError as exc:
            # The token matched, so the server judged exactly this preview:
            # name its blocked rows instead of the server's one-line refusal.
            # By default rows of skipped files did not stop it: leave them out.
            skipped = _skipped_media(self.preview) if allow_partial is None else set()
            rows = [
                row
                for row in self.preview.get("annotations") or []
                if row.get("status") == "blocked"
                and row.get("media_key") not in skipped
            ]
            issues = self.preview.get("issues") or []
            if not (rows or issues):
                raise
            raise AnnotationImportError(
                f"{exc.message} Pass allow_partial=True to skip them.",
                exc,
                rows=rows,
                issues=issues,
                batch_id=self.id,
            ) from exc
