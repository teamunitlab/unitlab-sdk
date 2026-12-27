from __future__ import annotations

import sys
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from .. import _scene_uploader, _uploader
from .._http import error_text
from .._waiter import wait_for_processing
from ..exceptions import LabelsNotImportedError, NetworkError, UnitlabError
from ..types import (
    AttachPreview,
    AttachResult,
    ImageGroupUploadResult,
    ProcessingStatus,
    UploadFailure,
    _data_type_name,
)
from ._base import Namespace, identifier
from .assets import (
    _asset_upload_result,
    _finish_image_groups,
    _finish_image_sequences,
    _planned_groups,
)
from .manifest_imports import ManifestImport, post_manifest

if TYPE_CHECKING:
    from unitlab.client import UnitlabClient

    from .annotation_imports import AnnotationImport, AnnotationImports
    from .workflow import Workflow

# The server marks at most 100 items per request (the web's set-gold cap).
BENCHMARK_BATCH_SIZE = 100
# The import source of ``upload(labels=...)`` and the CLI's ``project
# import-labels``: the web Upload panel's (frontend use-annotation-import.ts,
# MCP import_summary.LABEL_SOURCE_NAME), so a file imported here and the
# same file imported in the browser are one import, not two.
LABEL_SOURCE_NAME = "File uploads"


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


# --- Release destination (nbackend docs/release-destination.md) ---
#
# A Release can be written into a folder of a connected cloud storage:
#   <connection prefix>/<path>/<release name>-v<version>/<format>-<split>.<ext>
# The server is authoritative for the path; _release_path mirrors its rules
# so a bad path fails before any request (nothing probed, nothing created).
# _release_folders_page is the one call of the folders route, shared by
# Project.release_folders (listing) and ReleasesNamespace.create (old-server
# probe before the POST, because an old server drops the unknown field and
# would write the Release to the default place).
RELEASE_PATH_MAX_LENGTH = 120


def _release_path(path: Any) -> str:
    """A release folder checked as the server checks it, trailing "/"s removed.

    Mirrors nbackend ``release/destination.clean_path``. ``""`` (or only
    slashes) is the connection's root, its own prefix. Otherwise a relative
    path: no leading "/", no backslash, no empty, "." or ".." part, no
    control characters, at most 120 characters. ``"exports/"`` ->
    ``"exports"``.

    Raises:
        ValueError: The server would refuse the path; nothing was sent.
    """
    if not isinstance(path, str):
        raise ValueError(f"path must be a string, not {path!r}.")
    path = path.rstrip("/")
    if not path:
        return ""
    if len(path) > RELEASE_PATH_MAX_LENGTH:
        raise ValueError(
            f"path must be at most {RELEASE_PATH_MAX_LENGTH} characters, "
            f"not {len(path)}."
        )
    if (
        path.startswith("/")
        or "\\" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or any(unicodedata.category(char) == "Cc" for char in path)
    ):
        raise ValueError(
            f"path {path!r} must be a relative folder such as 'exports/coco': "
            "no leading '/', no backslash, no empty, '.' or '..' part, "
            "no control characters."
        )
    return path


def _release_folders_page(
    api,
    project_id: str,
    cloud_storage,
    prefix: str,
    *,
    next_token: str | None = None,
    page_size: int | None = None,
) -> dict[str, Any]:
    """One page of ``GET /api/sdk/projects/<pk>/release-folders/``.

    Answers ``{"folders": ["exports", "raw"], "next": token | None}``: the
    folders directly under ``prefix``, never file names. A server without the
    route (Django's HTML 404, or 405) raises ``UnitlabError`` with code
    ``release_destination_unsupported``; the route's own JSON 404 (a project
    or storage the key cannot see) stays ``NotFoundError``.
    """
    params: dict[str, Any] = {
        "cloud_storage": identifier(cloud_storage),
        "prefix": prefix,
    }
    if next_token:
        params["next_token"] = next_token
    if page_size:
        params["page_size"] = page_size
    try:
        return api.get(
            f"/api/sdk/projects/{project_id}/release-folders/", params=params
        )
    except NetworkError as exc:
        if not _benchmark_route_missing(exc):
            raise
        raise UnitlabError(
            "This Unitlab server cannot write a Release into a chosen cloud "
            "storage folder yet; nothing was created.",
            exc,
            "release_destination_unsupported",
        ) from exc


# Edit log rows come in pages of at most this many (the server's own cap).
EDIT_LOG_PAGE_SIZE = 200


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


# --- Item filters and bulk actions (nbackend docs/sdk-additions-3-2-2.md) ---
#
# data_units() filters are the web Data page's: the server runs the page's
# own filter code as the API key's creator, so a script lists what that
# member's Data page lists (Data Groups as one unit each). update_items()
# and delete_items() take the same units, or those filters as a selection.
#
#   _item_filters()   data_units() keywords -> query params / a {"filter"}
#   _unit_ids()       DataUnits or ids -> checked, de-duplicated id strings
# The server caps one selection at ITEM_SELECTION_LIMIT units (400
# selection_too_large) and one delete request at ITEM_DELETE_BATCH_SIZE.
ITEM_SELECTION_LIMIT = 10_000
ITEM_DELETE_BATCH_SIZE = 100
_LIST_FILTERS = ("classes", "properties", "annotators", "reviewers")
_MEMBER_FILTERS = ("annotators", "reviewers")
_FLAG_FILTERS = ("invalid", "unassigned", "archived")
_ID_FILTERS = ("similar_to", "upload_session_id", "parent_file_id", "batch_queue")
_TEXT_FILTERS = ("search", "data_type", "status", "kind", "tag", "issues", "folder")
ITEM_FILTERS = (
    *_TEXT_FILTERS,
    *_LIST_FILTERS,
    *_FLAG_FILTERS,
    *_ID_FILTERS,
)
# Filters a server older than 3.2.2 ignores, answering EVERY unit: the list
# then lacks its ``data_page_filters`` marker and data_units() refuses it.
_OLD_FILTERS = ("search", "data_type", "status", "kind", "batch_queue")


def _check_item_filters(params: Mapping[str, str]) -> Callable[[Any], None]:
    """The first-page check of a ``data-units/`` list sent ``params``.

    Raises ``UnitlabError`` (code ``item_filters_unsupported``) when a newer
    filter was sent and the answer lacks the marker: an older server ignored
    it and listed every unit, which an update or delete must never act on.
    """

    def check(payload: Any) -> None:
        newer = sorted(set(params) - set(_OLD_FILTERS) - {"limit", "offset"})
        if newer and not (
            isinstance(payload, dict) and payload.get("data_page_filters")
        ):
            raise UnitlabError(
                "This Unitlab server does not filter data units by "
                f"{', '.join(newer)}; nothing was changed.",
                code="item_filters_unsupported",
            )

    return check


def _member_ids(values: list[Any], members: Callable[[], list[Any]]) -> list[str]:
    """Member ids for ``values`` (ids, ``Member`` objects or emails).

    An email is looked up in ``members()`` (the workspace's members, read
    once per call by ``_item_filters``): the exact address first, else the
    one member whose address differs only in case. Two members differing only
    in case and neither exact is an error, never a guess.
    """
    ids = []
    for value in values:
        value = identifier(value)
        if "@" in value:
            exact = [row.id for row in members() if row.email == value]
            folded = [
                row.id for row in members() if row.email.casefold() == value.casefold()
            ]
            if exact:
                value = exact[0]
            elif len(folded) == 1:
                value = folded[0]
            elif folded:
                raise ValueError(
                    f"Several members have the email {value} in other letter "
                    "cases; pass the exact email or the member id."
                )
            else:
                raise ValueError(f"No member has the email {value}.")
        ids.append(value)
    return ids


def _item_filters(client: UnitlabClient, filters: Mapping[str, Any]) -> dict[str, str]:
    """``data_units()`` keyword filters as the server's parameters.

    Lists go as one comma-separated value (``classes=0,3``), flags as
    ``"true"`` (False and None are left out), ids and objects with an ``id``
    as their id. ``annotators``/``reviewers`` take member ids, ``Member``
    objects or emails (``_member_ids``).

    Raises:
        ValueError: An unknown filter name, or a member email no member (or
            more than one, in other letter cases) has.
    """
    unknown = sorted(set(filters) - set(ITEM_FILTERS))
    if unknown:
        raise ValueError(f"Unknown item filter: {', '.join(unknown)}.")
    params: dict[str, str] = {}
    read: list[Any] = []

    def members() -> list[Any]:
        if not read:
            read.append(client.members.list())
        return read[0]

    for name, value in filters.items():
        if value is None or value is False:
            continue
        if name in _LIST_FILTERS:
            values = [value] if isinstance(value, (str, int)) else list(value)
            if name in _MEMBER_FILTERS:
                values = _member_ids(values, members)
            if values:
                params[name] = ",".join(str(item) for item in values)
        elif name in _FLAG_FILTERS:
            params[name] = "true"
        elif name in _ID_FILTERS:
            params[name] = identifier(value)
        else:
            params[name] = str(value)
    return params


def _unit_ids(units: Iterable[Any]) -> list[str]:
    """Data unit ids of ``units`` (``DataUnit`` objects or id strings).

    Raises:
        ValueError: A single string, an empty list or a value that is not a
            UUID; nothing was sent.
    """
    if isinstance(units, (str, Mapping)):
        raise ValueError("Pass a list of data units or their ids.")
    ids: list[str] = []
    for unit in units:
        try:
            ids.append(str(UUID(identifier(unit))))
        except ValueError:
            raise ValueError(f"Not a data unit id: {unit!r}") from None
    ids = list(dict.fromkeys(ids))
    if not ids:
        raise ValueError("Select at least one data unit.")
    return ids


def _tag_names(value: Any, name: str) -> list[str]:
    if isinstance(value, str):
        value = [value]
    tags = [str(tag).strip() for tag in value]
    if not tags or not all(tags):
        raise ValueError(f"{name} must name at least one tag, none of them empty.")
    return tags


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


@dataclass(frozen=True)
class ProjectClass:
    """One class of a Project with its hotkey, from ``Project.classes()``.

    ``value`` is the annotation-facing class number, unique in the Project;
    names repeat across markup types ("Car" can be a bbox and a polygon
    class), so the server takes only values and the SDK resolves names.
    ``markup_type`` is the backend's canonical name (``bbox``, ``polygon``,
    ``mask``, ...), not the ontology ``Shape`` names. ``hotkey`` is the key
    that picks the class in the annotation editor, in the server's canonical
    form (``"3"``, ``"b"``, ``"shift+b"``, ``"mod+alt+x"``; ``mod`` = Ctrl or
    Cmd), or None. ``raw`` keeps the server row, including fields newer
    servers add.

    Frozen (a snapshot of the server row) so it can be a key of the mapping
    ``set_class_hotkeys`` takes; ``raw`` stays out of equality and hash.
    """

    value: int
    name: str
    markup_type: str
    color: str = ""
    hotkey: str | None = None
    # The Project the row was read from. Values are unique only inside one
    # Project, so set_class_hotkeys() refuses a class read from another one
    # (its value would name a different class here). "" = built by hand.
    # Internal (leading underscore): the CLI leaves it out of --json rows.
    _project_id: str = field(default="", repr=False)
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def _from_raw(cls, raw: dict[str, Any], project_id: str = "") -> ProjectClass:
        return cls(
            value=int(raw["value"]),
            name=str(raw.get("name", "")),
            markup_type=str(raw.get("markup_type", "")),
            color=str(raw.get("color") or ""),
            # A server from before web parity sends digits as ints.
            hotkey=None if raw.get("hotkey") is None else str(raw["hotkey"]),
            _project_id=project_id,
            raw=raw,
        )


class ProjectClassList(list[ProjectClass]):
    """The class list ``set_class_hotkeys`` returns, with the server's ``swapped``.

    A plain list of ``ProjectClass`` (every class after the change) plus
    ``swapped``, as the PATCH answered it: each class outside the request
    whose key a swap changed, ``{"class": 0, "from": "1", "to": "3"}`` (class
    0 gave key 1 away and took the old key 3 of the class that took it; ``to``
    None = it has no key now), then each editor tool key the request's
    ``tool_hotkeys`` changed, ``{"tool": "boundingBox", "from": None, "to":
    "3"}`` (None = the tool's default). Only active classes are listed. The
    CLI's swap lines read it, so they stay exact when someone else changed
    keys since the CLI's own GET.
    """

    def __init__(self, classes=(), swapped=()):
        super().__init__(classes)
        self.swapped: list[dict[str, Any]] = list(swapped)


def _pick_class(
    classes: list[ProjectClass],
    *,
    value: int | None = None,
    name: str | None = None,
    markup_type: str | None = None,
) -> ProjectClass:
    """The only class matching every given filter, else ValueError.

    The error lists each candidate's value and markup type, which is what a
    caller passes next (``value=`` or ``markup_type=``) to pick one. Shared by
    ``Project.get_class`` and the CLI's ``project set-hotkey``.
    """
    matches = [
        project_class
        for project_class in classes
        if (value is None or project_class.value == value)
        and (name is None or project_class.name == name)
        and (markup_type is None or project_class.markup_type == markup_type)
    ]
    if len(matches) == 1:
        return matches[0]
    filters = {"value": value, "name": name, "markup_type": markup_type}
    wanted = ", ".join(
        f"{key}={given!r}" for key, given in filters.items() if given is not None
    )
    if not matches:
        raise ValueError(f"No class of this Project matches {wanted or 'nothing'}.")
    candidates = "; ".join(
        f"value {match.value} ({match.markup_type})" for match in matches
    )
    raise ValueError(
        f"{len(matches)} classes match {wanted or 'no filter'}: {candidates}. "
        "Pick one by value or markup type."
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
        classes: Iterable[int] | int | None = None,
        properties: Iterable[str] | str | None = None,
        tag: str | None = None,
        annotators: Iterable[Any] | str | None = None,
        reviewers: Iterable[Any] | str | None = None,
        issues: str | None = None,
        invalid: bool = False,
        unassigned: bool = False,
        archived: bool = False,
        folder: str | None = None,
        similar_to: Any = None,
        upload_session_id: str | None = None,
        parent_file_id: str | None = None,
    ) -> list[DataUnit]:
        """List loose files and Data Groups as Project work units.

        The filters below ``kind`` are the web Data page's, answered as the
        API key's creator sees the page: a key made by an annotator lists
        the items their workflow stages give them. A Data Group is one unit
        and matches when one of its files does. Filters combine; several
        values of one filter widen it.

        Args:
            search: Case-insensitive name search.
            data_type: Concrete data type such as ``image`` or ``video``.
            status: Current Workflow status.
            batch_queue: Restrict results to one Batch Queue ID.
            kind: Restrict results to ``datasource`` or ``group``.
            classes: Class values (ontology ``value``); items labelled with any.
            properties: Selected options, ``c<class>.p<property>.o<option>``
                or ``ip<property>.o<option>`` (item property); any of them.
            tag: One tag name.
            annotators: Members (ids, ``Member`` objects or emails) holding
                the item's annotating task, or who finished it.
            reviewers: The same for review.
            issues: ``"unsolved"`` or ``"solved"``: items with such an issue.
            invalid: Only items whose latest save has validation errors.
            unassigned: Only items whose task has no assignee.
            archived: Only archived items (otherwise they are left out). Under
                ``invalid``, ``unassigned`` and ``archived`` a Data Group
                matches when one of its files has the flag.
            folder: A folder such as ``"/outdoor/"``: its own items, and its
                sub-folders' too once another Data page filter is given.
            similar_to: An image or video item (or its id): items that look
                like it, nearest first.
            upload_session_id: The same as ``batch_queue``.
            parent_file_id: The rows of one tabular or text file.

        Returns:
            Matching work units without duplicating group members as loose files.

        Raises:
            ValueError: An unknown member email; nothing was sent.
            ValidationError: The server could not read a filter value.
            UnitlabError: Code ``item_filters_unsupported``: a filter below
                ``kind`` was given and the server is older than 3.2.2 (it
                would list every unit).
        """
        filters = {
            "search": search,
            "data_type": data_type,
            "status": status,
            "batch_queue": batch_queue,
            "kind": kind,
            "classes": classes,
            "properties": properties,
            "tag": tag,
            "annotators": annotators,
            "reviewers": reviewers,
            "issues": issues,
            "invalid": invalid,
            "unassigned": unassigned,
            "archived": archived,
            "folder": folder,
            "similar_to": similar_to,
            "upload_session_id": upload_session_id,
            "parent_file_id": parent_file_id,
        }
        params = _item_filters(self._client, filters)
        rows = self._client.projects._all_pages(
            f"/api/sdk/projects/{self.id}/data-units/",
            params=params,
            check=_check_item_filters(params),
        )
        return [DataUnit._from_raw(self._client, self.id, row) for row in rows]

    def update_items(
        self,
        units: Iterable[Any] | Mapping[str, Any],
        *,
        add_tags: Iterable[str] | str | None = None,
        remove_tags: Iterable[str] | str | None = None,
        folder: str | None = None,
        priority: int | None = None,
        archive: bool | None = None,
    ) -> dict[str, Any]:
        """Change many data units at once, as the Data page's action bar does.

        Runs as the API key's creator: their role must hold Manage data, and
        only units their Data page lists are changed (others come back in
        ``not_found``). A Data Group is changed as a whole.

        Args:
            units: ``DataUnit`` objects or ids (at most 10,000), or a dict of
                ``data_units()`` filters, e.g. ``{"tag": "night"}``: the units
                that call would list. With several changes the filter is read
                once, so every change acts on the same units.
            add_tags: Tag names to add (missing tags are created).
            remove_tags: Tag names to take off.
            folder: Move into this folder (``"/<dataset>/sub/"``; never "/",
                and only inside the units' own dataset, as on the web).
            priority: Task priority, higher first in queues.
            archive: True archives, False brings archived units back.

        Returns:
            One server answer per change, by action (``add_tags``,
            ``remove_tags``, ``move``, ``priority``, ``archive`` or
            ``unarchive``): ``units`` changed, ``not_found`` ids, and the
            web's own counts (``updated`` rows). Changes run in that order,
            archiving last.

        Raises:
            ValueError: Nothing to change or a bad value; nothing was sent.
            ValidationError: The server refused the request (e.g. the folder,
                or ``selection_too_large`` above 10,000 units). Changes before
                the refused one were applied.
            PermissionDeniedError: The key or its creator's role may not.
        """
        changes: list[tuple[str, dict[str, Any]]] = []
        if add_tags is not None:
            changes.append(("add_tags", {"tags": _tag_names(add_tags, "add_tags")}))
        if remove_tags is not None:
            changes.append(
                ("remove_tags", {"tags": _tag_names(remove_tags, "remove_tags")})
            )
        if folder is not None:
            if not isinstance(folder, str) or not folder.strip():
                raise ValueError("folder must be a folder path such as '/data/a/'.")
            changes.append(("move", {"folder": folder}))
        if priority is not None:
            if isinstance(priority, bool) or not isinstance(priority, int):
                raise ValueError("priority must be an integer.")
            changes.append(("priority", {"priority": priority}))
        if archive is not None:
            if not isinstance(archive, bool):
                raise ValueError("archive must be True or False.")
            changes.append(("archive" if archive else "unarchive", {}))
        if not changes:
            raise ValueError(
                "Nothing to change: pass add_tags, remove_tags, folder, "
                "priority or archive."
            )
        path = f"/api/sdk/projects/{self.id}/data-units/"
        if isinstance(units, Mapping):
            params = _item_filters(self._client, units)
            if len(changes) == 1:
                selection: dict[str, Any] = {"filter": params}
            else:
                # Several changes: the filter is listed once, here, so a later
                # change does not miss units an earlier one took out of it.
                # One count first: a filter over the cap is never paged.
                count = self._client._api.get(path, params={**params, "limit": 1})
                _check_item_filters(params)(count)
                if int(count.get("count") or 0) > ITEM_SELECTION_LIMIT:
                    raise ValueError(
                        f"The filter lists more than {ITEM_SELECTION_LIMIT:,} "
                        "data units; narrow it."
                    )
                rows = self._client.projects._all_pages(
                    path, params={**params, "limit": 300}
                )
                selection = {"ids": [str(row["id"]) for row in rows]}
        else:
            ids = _unit_ids(units)
            if len(ids) > ITEM_SELECTION_LIMIT:
                raise ValueError(
                    f"Pass at most {ITEM_SELECTION_LIMIT:,} data units per call."
                )
            selection = {"ids": ids}
        return {
            action: self._client._api.post(
                f"{path}actions/",
                json={**selection, "action": action, **fields},
            )
            for action, fields in changes
        }

    def delete_items(
        self, units: Iterable[Any], *, confirm: bool = False
    ) -> dict[str, Any]:
        """Delete data units and their annotations for good.

        As the web's delete: an item's task goes with it, a Data Group with
        its files; the upload allowance comes back. Runs as the API key's
        creator (role with Manage data; only units their Data page lists).
        ``update_items(units, archive=True)`` is the reversible way.

        Args:
            units: ``DataUnit`` objects or ids; sent 100 per request.
            confirm: Must be True: without it nothing is sent.

        Returns:
            ``units`` and ``deleted`` (item rows) counts, ``failed`` rows
            (``{"id", "reason"}``), ``not_found`` ids and ``remaining`` rows
            (the failed ones, or rows left when a request made no progress),
            over all requests. A long delete is sent again until done.

        Raises:
            ValueError: ``confirm`` is not True, or no units; nothing was sent.
            UnitlabError: The first failing request's error; the requests
                before it were applied.
        """
        if confirm is not True:
            raise ValueError(
                "delete_items deletes for good: pass confirm=True. "
                "update_items(units, archive=True) is the reversible way."
            )
        ids = _unit_ids(units)
        totals: dict[str, Any] = {
            "units": 0,
            "deleted": 0,
            "remaining": 0,
            "failed": [],
            "not_found": [],
        }
        for start in range(0, len(ids), ITEM_DELETE_BATCH_SIZE):
            body = {"ids": ids[start : start + ITEM_DELETE_BATCH_SIZE], "confirm": True}
            first = True
            while True:
                # A request deletes for about 20 s and says what is left
                # (``remaining``, failed rows included); the same ids again
                # continue. Units and not_found are read from the first
                # answer: later ones no longer find what was deleted.
                raw = self._client._api.post(
                    f"/api/sdk/projects/{self.id}/data-units/delete/", json=body
                )
                if first:
                    totals["units"] += int(raw.get("units") or 0)
                    totals["not_found"].extend(raw.get("not_found") or [])
                    first = False
                deleted = int(raw.get("deleted") or 0)
                totals["deleted"] += deleted
                failed = list(raw.get("failed") or [])
                remaining = int(raw.get("remaining") or 0)
                # Each answer lists every failed row again: keep the last.
                if remaining <= len(failed) or not deleted:
                    break
            totals["failed"].extend(failed)
            totals["remaining"] += remaining
        return totals

    def save_annotations(
        self,
        unit,
        document: dict[str, Any],
        *,
        format: str = "uuef",
        expected_revision: str | None = None,
        datasource_id: str | None = None,
    ) -> str:
        """Overwrite one data unit's labels with ``document``; return the new revision.

        Creates a new version: it overwrites the item's current labels, and
        earlier versions stay in the item's history. Works in any workflow
        stage, through the unit's task (``unit.workflow_task_id``, the route
        of ``WorkflowTask.save_annotations``, same rules, formats and
        refusals; nbackend docs/sdk-additions-3-2-2.md "Save labels in any
        stage").

        Args:
            unit: A ``DataUnit`` from ``data_units()``, or its id (read with
                one detail request).
            document: The item's whole document in ``format``.
            format: ``"uuef"``, ``"geojson"`` (geospatial) or ``"model"``
                (images).
            expected_revision: The revision you read; a newer one on the
                server raises ``ConflictError`` (``revision_conflict``) and
                saves nothing. None: no check, the newest save wins.
            datasource_id: A Data Group unit only: the panel to save, one of
                ``unit.items``' ``datasource_id``.

        Raises:
            ValueError: Nothing sent: the unit has no workflow task, is a lidar
                scene (use ``task.get_annotations()`` and save that item), or
                is a Data Group without one of its panels as ``datasource_id``.
        """
        from .workflow import save_document

        if not isinstance(unit, DataUnit):
            unit = self._client.get_data_unit(self.id, unit)
        if unit.workflow_task_id is None:
            raise ValueError(
                f"Data unit {unit.id} has no workflow task to save it through."
            )
        data_type = unit.data_type
        if unit.kind == "group":
            panels = {
                str(row["datasource_id"]): _data_type_name(row.get("data_type"))
                for row in unit.items
                if row.get("datasource_id")
            }
            if str(datasource_id) not in panels:
                raise ValueError(
                    "A Data Group saves one panel at a time: pass datasource_id, "
                    f"one of {sorted(panels)}."
                )
            data_type = panels[str(datasource_id)]
        else:
            datasource_id = unit.datasource_id
        if data_type == "pointcloud":
            raise ValueError(
                "A lidar scene saves its native result: read it with "
                "task.get_annotations() and pass that item to task.save_annotations()."
            )
        return save_document(
            self._client,
            unit.workflow_task_id,
            str(datasource_id),
            document,
            format=format,
            expected_revision=expected_revision,
        )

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
        wait: bool | None = None,
        labels: str | Path | None = None,
        labels_allow_partial: bool | None = None,
        labels_preview_only: bool = False,
    ) -> UploadBatch:
        """Upload local files into this Project, optionally with their labels.

        With ``labels`` this is the web's "upload with labels" in one call:
        upload, wait for the Batch Queue to finish processing, preview the
        label file against the new items, then commit it::

            batch = project.upload("./images", labels="./coco.json")
            print(batch.uploaded, batch.labels_report["created"])
            print(batch.labels_report.get("skipped_media_notice"))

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
            wait: Wait for the Batch Queue's processing before returning
                (``UploadBatch.processed``). Default: only with ``labels``,
                which need it; ``wait=False`` with ``labels`` is a
                ``ValueError``.
            labels: A label file the import takes (COCO / UUEF / Audio
                JSON / GeoJSON ``.json`` or ``.geojson``, YOLO ``.zip``; at
                most 80 MiB), imported under the web Upload's source
                ("File uploads") as ``annotation_imports.create`` +
                ``commit``. The report is ``UploadBatch.labels_report``,
                incl. ``skipped_media`` / ``skipped_media_notice`` for files
                the labels name that the Project lacks or several items
                match; the import is ``UploadBatch.labels``.
            labels_allow_partial: ``commit(allow_partial=...)``: left out,
                unmatched and ambiguous files are skipped and listed;
                ``False`` refuses the import on any of them (CLI
                ``--strict``); ``True`` skips every blocked record.
            labels_preview_only: Preview the labels without committing:
                ``UploadBatch.labels.preview`` says what would change, and
                ``UploadBatch.labels.commit()`` imports it later.

        Returns:
            Local upload results and the server-side Batch Queue ID. Without
            ``wait`` server processing may still be running. Declared
            ``tabular`` uploads are accepted asynchronously and their
            datasource IDs are returned immediately. For lidar scenes every
            count is in scenes.

        Raises:
            ValueError: Before anything is sent: a label file of the wrong
                kind or size, ``labels`` with ``wait=False``, with
                ``benchmark=True`` (import answer keys with
                ``annotation_imports.create(..., benchmark=True)``) or with
                lidar scenes.
            LabelsNotImportedError: The files ARE uploaded, the labels are
                not: the wait, the preview or the commit stopped. ``upload``
                is this batch, ``detail`` the error (e.g. a commit refused on
                blocked rows, with ``rows``/``issues``).
        """
        if labels is not None:
            # Refused before any file is sent: past the upload, a label
            # problem leaves the files uploaded (LabelsNotImportedError).
            if wait is False:
                raise ValueError(
                    "labels need wait=True: they are matched to processed items."
                )
            if benchmark:
                raise ValueError(
                    "Import benchmark labels after the upload with "
                    "annotation_imports.create(..., benchmark=True)."
                )
            if generic_type == _scene_uploader.SCENE_TYPE:
                raise ValueError("Label files cannot be imported onto lidar scenes.")
            from .annotation_imports import checked_file

            checked_file("annotation_file", labels)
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
        if labels is not None:
            # Paths as a browser names a picked folder's files (the folder's
            # own name first), which the web's pinning rule expects.
            base = Path(source).expanduser().parent

            def named(path: Path) -> str:
                try:
                    return path.relative_to(base).as_posix()
                except ValueError:
                    return path.name

            uploaded = [
                (named(path), str(response["datasource_id"]))
                for path, response in zip(result.paths, result.responses, strict=False)
            ] + [(named(failure.path), None) for failure in result.failed]
            self._upload_labels(
                batch,
                labels,
                uploaded,
                allow_partial=labels_allow_partial,
                preview_only=labels_preview_only,
            )
        elif wait:
            batch.processed = batch.wait()
        return batch

    def upload_image_groups(
        self,
        source: str | Path,
        *,
        rule: str = "folder",
        pattern: str | None = None,
        name: str | None = None,
        tags: list[str] | None = None,
    ) -> ImageGroupUploadResult:
        """Upload pictures as image groups: each group is one task, paged like a PDF.

        The web\'s "Upload as image group": the pictures go to the project\'s
        library folder as plain images (one image unit of quota each) and only
        the groups are attached to this project; the pictures do not become
        tasks of their own. Grouping rules as in
        ``client.assets.upload_image_groups``.

        Args:
            source: Picture file or directory.
            rule: ``folder``, ``pattern`` or ``all``.
            pattern: The regular expression of ``rule="pattern"``; its
                ``group`` named group names the group.
            name: The group name of ``rule="all"``.
            tags: Tags applied to the uploaded pictures.

        Returns:
            The upload, the groups made (``attach`` holds the attach answer),
            refused or waiting for their pictures to finish processing.
        """
        source_path = Path(source).expanduser()
        groups, pictures = _planned_groups(source_path, rule, pattern, name)
        target = self._client._api.post(
            f"/api/sdk/projects/{self.id}/image-groups/folder/"
        )
        result, folder_id, folder_name = _uploader.upload_assets(
            self._client._api,
            source_path,
            folder_id=str(target["folder_id"]),
            tags=tags,
            show_progress=sys.stderr.isatty(),
        )
        upload = _asset_upload_result(
            self._client,
            result,
            folder_id,
            folder_name or str(target.get("folder_name", "")),
        )
        return _finish_image_groups(
            self._client._api,
            f"/api/sdk/projects/{self.id}/image-groups/",
            {},
            upload,
            result,
            groups,
            pictures,
        )

    def upload_image_sequences(
        self,
        source: str | Path,
        *,
        rule: str = "folder",
        pattern: str | None = None,
        name: str | None = None,
        fps: float | None = None,
        tags: list[str] | None = None,
    ) -> ImageGroupUploadResult:
        """Upload pictures as image sequences: each is one task, annotated as a video.

        Works as ``upload_image_groups``, at ``fps`` frames per second (the
        server uses 30 when omitted). All pictures of a sequence must have the
        same size and must all upload; otherwise it is listed in ``refused``.
        """
        source_path = Path(source).expanduser()
        groups, pictures = _planned_groups(source_path, rule, pattern, name)
        target = self._client._api.post(
            f"/api/sdk/projects/{self.id}/image-sequences/folder/"
        )
        result, folder_id, folder_name = _uploader.upload_assets(
            self._client._api,
            source_path,
            folder_id=str(target["folder_id"]),
            tags=tags,
            show_progress=sys.stderr.isatty(),
        )
        upload = _asset_upload_result(
            self._client,
            result,
            folder_id,
            folder_name or str(target.get("folder_name", "")),
        )
        return _finish_image_sequences(
            self._client._api,
            f"/api/sdk/projects/{self.id}/image-sequences/",
            {},
            fps,
            upload,
            result,
            groups,
            pictures,
        )

    def _upload_labels(
        self,
        batch: UploadBatch,
        labels: str | Path,
        uploaded: list[tuple[str, str | None]],
        *,
        allow_partial: bool | None,
        preview_only: bool,
    ) -> None:
        """``upload(labels=...)``'s label step: wait, preview, pin, commit.

        After the first preview the label file's media are pinned to this
        upload's items (``annotation_imports.pinned_media``, the web's
        ``matchUploadedMedia``; ``uploaded`` is ``(path, item id or None for
        a failed file)``) and previewed again, so an older item of the same
        name never takes the labels and a re-upload is not "ambiguous"; a
        failed file's labels are skipped and listed. Fills
        ``batch.processed``, ``batch.labels`` and ``batch.labels_report`` as
        each step ends. Any error past the upload (an SDK error, or
        ``batch.wait()``'s ``ValueError`` for a batch without a Batch Queue)
        becomes ``LabelsNotImportedError`` carrying ``batch``, so the caller
        keeps the uploaded items' IDs and can import the file again. The
        commit's retry rule is unchanged: calling ``batch.labels.commit()``
        again with the same arguments never duplicates labels.
        """
        from .annotation_imports import pinned_media

        try:
            batch.processed = batch.wait()
            batch.labels = self.annotation_imports.create(
                labels, source_name=LABEL_SOURCE_NAME
            )
            mapping = pinned_media(batch.labels.preview, uploaded)
            if mapping:
                batch.labels.refresh(
                    options={**batch.labels._options, "media_mapping": mapping}
                )
            if not preview_only:
                batch.labels_report = batch.labels.commit(allow_partial=allow_partial)
        except (UnitlabError, ValueError) as exc:
            raise LabelsNotImportedError(
                f"Uploaded {batch.uploaded} of {batch.total} files (Batch Queue "
                f"{batch.batch_queue_id}), but the labels were not imported: "
                f"{getattr(exc, 'message', exc)}",
                exc,
                upload=batch,
            ) from exc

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
    ) -> UploadBatch:
        """Import cloud files or folders into this Project.

        Args:
            cloud_storage: Cloud storage handle or ID.
            paths: Provider paths to import.
            fps: Frame rate required when imported data contains video.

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

    def preview_manifest(
        self,
        manifest: str | Path | Mapping[str, Any],
        *,
        cloud_storage=None,
        sequence_fps: float | None = None,
    ) -> dict[str, Any]:
        """What ``import_manifest`` would import, read from the list alone."""
        return post_manifest(
            self._client,
            f"/api/sdk/projects/{self.id}/manifest-imports/preview/",
            manifest,
            cloud_storage=cloud_storage,
            sequence_fps=sequence_fps,
        )

    def import_manifest(
        self,
        manifest: str | Path | Mapping[str, Any],
        *,
        cloud_storage=None,
        sequence_fps: float | None = None,
        video_fps: float | None = None,
    ) -> ManifestImport:
        """Import image groups, image sequences and files named by links in a list.

        Each group, sequence and single file becomes one task. Works as
        ``client.assets.import_manifest``.

        Args:
            manifest: A JSON or CSV file, or the JSON as a dict.
            cloud_storage: The connection the bucket links belong to; its files
                stay in the bucket. Without it only https links are taken.
            sequence_fps: Frame rate of sequences the list gives none (30 when
                omitted).
            video_fps: Frame rate videos are annotated at (30 when omitted).

        Returns:
            The import, still running on the server; ``wait()`` waits for it.
        """
        raw = post_manifest(
            self._client,
            f"/api/sdk/projects/{self.id}/manifest-imports/",
            manifest,
            cloud_storage=cloud_storage,
            sequence_fps=sequence_fps,
            video_fps=video_fps,
        )
        return ManifestImport._from_raw(self._client, raw)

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

    # --- Class hotkeys: /api/sdk/projects/<id>/classes/ ---
    # A hotkey belongs to the Project's class binding, not to the workspace
    # Ontology, so it is read and set here and never through Ontology.save().
    # The server sets it exactly as the web editor does (any letter, digit or
    # named key, with Ctrl/Cmd, Alt or Shift; the key's holder takes the
    # class's old key) and checks every key; the SDK checks none, so a key
    # the web accepts later needs no SDK release.

    def classes(self) -> list[ProjectClass]:
        """The Project's active classes with their hotkeys, in value order."""
        return [
            ProjectClass._from_raw(row, self.id)
            for row in self._class_hotkeys_call("GET").get("classes", [])
        ]

    def get_class(
        self,
        *,
        value: int | None = None,
        name: str | None = None,
        markup_type: str | None = None,
    ) -> ProjectClass:
        """Resolve exactly one class of this Project.

        Args:
            value: The class value (unique in the Project).
            name: Exact class name; several classes can share one.
            markup_type: Canonical markup type such as ``bbox``.

        Raises:
            ValueError: No class or several match; the message lists each
                candidate's value and markup type.
        """
        return _pick_class(
            self.classes(), value=value, name=name, markup_type=markup_type
        )

    def set_class_hotkeys(
        self,
        hotkeys: Mapping[ProjectClass | int | str, str | int | None],
        *,
        tool_hotkeys: Mapping[str, str | None] | None = None,
    ) -> ProjectClassList:
        """Set or clear the hotkeys of several classes in one request.

        All or nothing: one PATCH, one ontology revision. The classes are set
        in the order given, each as in the web editor: a class holding the
        key takes this class's old key (or none), and the answer's
        ``swapped`` says so.

        Args:
            hotkeys: Class -> key. A class is a ``ProjectClass``, its value
                (int) or its exact name (str; names cost one GET in total and
                must name one class). A key is what the web editor takes: a
                letter or digit (``"b"``, ``3``), a named key (``"escape"``,
                ``"enter"``, ``"space"``, ``"backspace"``, ``"delete"``,
                arrows ``"up"`` ...) or a combo such as ``"shift+b"`` or
                ``"ctrl+alt+x"``; None clears it.
            tool_hotkeys: Optional editor tool keys for this Project, sent as
                the web editor sends them when a class takes a tool's key:
                keymap id -> keys (``{"boundingBox": "3"}``; ``""`` = no key,
                None = the tool's default). The server stores them; it does
                not pick a tool's new key itself.

        Returns:
            Every class of the Project after the change, as a list whose
            ``swapped`` attribute holds the server's swaps (see
            ``ProjectClassList``).

        Raises:
            ValueError: Empty mapping, a ``bool`` class, or a name that
                matches no class or several; nothing was sent.
            ValidationError: The server refused the request (``code`` is
                ``invalid_hotkey``, ``duplicate_hotkey``, ``unknown_class``,
                ``invalid_tool_hotkeys``, ...); nothing changed.
        """
        listed: list[list[ProjectClass]] = []
        entries = [
            {"value": self._class_value(project_class, listed), "hotkey": hotkey}
            for project_class, hotkey in hotkeys.items()
        ]
        if not entries:
            raise ValueError("Give at least one class.")
        payload: dict[str, Any] = {"classes": entries}
        if tool_hotkeys is not None:
            payload["tool_hotkeys"] = dict(tool_hotkeys)
        answer = self._class_hotkeys_call("PATCH", payload)
        return ProjectClassList(
            (ProjectClass._from_raw(row, self.id) for row in answer.get("classes", [])),
            answer.get("swapped", []),
        )

    def set_class_hotkey(
        self, project_class: ProjectClass | int | str, hotkey: str | int | None
    ) -> ProjectClass:
        """Set (or clear with None) one class's hotkey; returns that class."""
        value = self._class_value(project_class, [])
        updated = self.set_class_hotkeys({value: hotkey})
        return next(row for row in updated if row.value == value)

    def _class_value(
        self, project_class: ProjectClass | int | str, listed: list[list[ProjectClass]]
    ) -> int:
        """The value of a class given as handle, value or name.

        ``listed`` caches ``classes()`` across one call, so any number of
        names costs a single GET.
        """
        if isinstance(project_class, ProjectClass):
            if project_class._project_id and project_class._project_id != self.id:
                raise ValueError(
                    f"Class {project_class.name!r} belongs to project "
                    f"{project_class._project_id}, not {self.id}."
                )
            return project_class.value
        if isinstance(project_class, int) and not isinstance(project_class, bool):
            return project_class
        if isinstance(project_class, str):
            if not listed:
                listed.append(self.classes())
            return _pick_class(listed[0], name=project_class).value
        raise ValueError(
            f"Name a class by ProjectClass, value or name, not {project_class!r}."
        )

    def _class_hotkeys_call(
        self, method: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Call the classes route; an older server without it gets a clear error.

        Such a server answers Django's HTML 404 (or 405), told apart from the
        route's own JSON 404 (a project the key cannot see) by the same test
        the benchmarks route uses.
        """
        try:
            return self._client._api.request(
                method, f"/api/sdk/projects/{self.id}/classes/", json=payload
            )
        except NetworkError as exc:
            if not _benchmark_route_missing(exc):
                raise
            raise UnitlabError(
                "This Unitlab server cannot read or set class hotkeys yet.",
                exc,
                "class_hotkeys_unsupported",
            ) from exc

    # --- Release destination: folders a Release can be written to ---

    def release_folders(self, cloud_storage, prefix: str = "") -> Iterator[str]:
        """Iterate the folder names a Release of this Project can be written to.

        Lets a script (or ``unitlab release folders``) pick the ``path`` for
        ``client.releases.create(..., cloud_storage=, path=)`` without the
        Manage cloud storage permission: the route needs only Manage
        releases and answers folders only, never file names. Any folder
        under the connection's own prefix is allowed, a new one too.

        Example::

            for folder in project.release_folders(storage, prefix="exports/"):
                print(folder)          # e.g. "exports/coco", usable as path=

        Args:
            cloud_storage: A ``CloudStorage`` handle or ID; one of the
                workspace's connections that holds items of this Project.
            prefix: The folder to list inside, relative to the connection
                (``""`` = its root). A missing trailing "/" is added, so
                ``"exports"`` lists inside ``exports/``, not ``exports2/``.

        Yields:
            The folders directly under ``prefix``, as the server names them
            (relative to the connection, usable as ``path``), across every
            page.

        Raises:
            ValueError: ``prefix`` breaks the path rules; nothing was sent.
            ValidationError: The connection is not one of this Project's, or
                the provider refused the listing (its message).
            UnitlabError: Code ``release_destination_unsupported`` when the
                server predates release destinations.
        """
        folder = _release_path(prefix)
        return self._release_folder_names(cloud_storage, f"{folder}/" if folder else "")

    def _release_folder_names(self, cloud_storage, prefix: str) -> Iterator[str]:
        # A generator of its own, so release_folders() checks the prefix at
        # call time instead of at the first next().
        next_token = None
        while True:
            page = _release_folders_page(
                self._client._api,
                self.id,
                cloud_storage,
                prefix,
                next_token=next_token,
            )
            yield from (str(name) for name in page.get("folders", []))
            next_token = page.get("next")
            if not next_token:
                return

    # --- Edit log: /api/sdk/statistics/edit-log/ (docs/statistics-edit-log.md) ---
    #
    # One row per person's label save (editor, SDK/API key, MCP) with a
    # per-class breakdown, newest first, read from the statistics ledger
    # (ObjectFact + ClassFact), so past saves are listed too. Same access as
    # Statistics: a workspace without the plan answers 403
    # statistics_plan_required, raised as SubscriptionError by _http.

    def edit_log(
        self,
        *,
        start: Any = None,
        end: Any = None,
        all_time: bool = False,
        member: str | None = None,
        action: str | None = None,
        class_name: ProjectClass | int | str | None = None,
        source: str | None = None,
        limit: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Iterate who changed which labels in this Project, one row per save.

        Answers "who deleted these boxes": every save by a person (web
        editor, API key, MCP) with its time, member, file, stage and the
        created / edited / deleted count of each class. Model results,
        label imports and copies are not listed. Rows are newest first and
        every page is fetched as you iterate.

        Example::

            for row in project.edit_log(start="2026-12-01", end="2026-12-10",
                                        member="annotator@example.com",
                                        action="deleted", class_name="Car"):
                print(row["at"], row["member"]["name"], row["item"]["name"],
                      row["classes"])

        A row (``member`` is None for a former member, ``item.name`` None and
        ``item.deleted`` True for a deleted file, ``version`` / ``stage`` None
        when unknown; ``classes`` can add up to less than ``totals``, objects
        without a class count in ``totals`` only)::

            {"id", "at", "source", "project_id", "history_id", "version",
             "member": {"id", "name", "avatar"},
             "item": {"id", "kind", "name", "generic_type", "thumbnail", "deleted"},
             "stage": {"client_id", "name", "type"},
             "totals": {"created", "edited", "deleted"},
             "classes": [{"value", "name", "color", "created", "edited",
                          "deleted", "class_deleted"}]}

        Args:
            start: First day (``"YYYY-MM-DD"`` or a ``date``), with ``end``.
                Without a period the server reads the last 30 days.
            end: Last day, included.
            all_time: The whole history instead of ``start``/``end``.
            member: A member's email or member id. The server finds the
                current member with that email (``member_email``); an
                unknown one is a ``ValidationError`` on the first page.
            action: ``"created"``, ``"edited"`` or ``"deleted"``: saves with
                that count above 0 (with ``class_name``, that class's count).
            class_name: A class name of this Project (any case; the server
                resolves it, so the key needs no ontology permission), or its
                value (int) or ``ProjectClass`` when several classes share the
                name. A string of digits is a class value.
            source: ``"editor"``, ``"api_key"`` or ``"mcp"`` (default: all three).
            limit: Stop after this many rows (default: every row).

        Raises:
            ValidationError: On the first page: an unknown class name (the
                message lists the Project's names), a name several classes
                share (the message lists their values), or an email no
                current member has.
            ValueError: A ``ProjectClass`` of another Project; no request
                was sent.
            SubscriptionError: Code ``statistics_plan_required`` when the
                workspace's plan has no Statistics.
            PermissionDeniedError: The key's creator cannot read the team's
                statistics.
            UnitlabError: Code ``edit_log_unsupported`` when the server
                predates the edit log.
        """
        params: dict[str, Any] = {"project_id": self.id}
        if all_time:
            params["all_time"] = "true"
        # The server reads days (YYYY-MM-DD); str() of a date or datetime
        # starts with exactly that.
        if start is not None:
            params["from"] = str(start)[:10]
        if end is not None:
            params["to"] = str(end)[:10]
        if isinstance(class_name, str):
            # The server resolves a name with MCP's rule
            # (statistics.service.edit_log_class_value): reading the classes
            # here needed view_ontology on top of Statistics.
            params["class_name"] = class_name
        elif class_name is not None:
            params["class_value"] = self._class_value(class_name, [])
        if member is not None:
            member = str(member)
            params["member_email" if "@" in member else "member_ids"] = member
        if action is not None:
            params["action"] = action
        if source is not None:
            params["sources"] = source
        return self._edit_log_rows(params, limit)

    def _edit_log_rows(
        self, params: dict[str, Any], limit: int | None
    ) -> Iterator[dict[str, Any]]:
        """Follow the keyset ``cursor`` until ``next`` is null or ``limit`` is met."""
        cursor = None
        left = limit
        while left is None or left > 0:
            page_params = {
                **params,
                "limit": min(left or EDIT_LOG_PAGE_SIZE, EDIT_LOG_PAGE_SIZE),
            }
            if cursor:
                page_params["cursor"] = cursor
            try:
                page = self._client._api.get(
                    "/api/sdk/statistics/edit-log/", params=page_params
                )
            except NetworkError as exc:
                if not _benchmark_route_missing(exc):
                    raise
                raise UnitlabError(
                    "This Unitlab server has no edit log yet.",
                    exc,
                    "edit_log_unsupported",
                ) from exc
            rows = list(page.get("results", []))
            if left is not None:
                rows = rows[:left]
                left -= len(rows)
            yield from rows
            cursor = page.get("next")
            if not cursor:
                return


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
    # ``upload(wait=True)`` or ``upload(labels=...)``: the Batch Queue's
    # status once processing ended; the label file's import (``preview``,
    # ``commit()``); its commit report (None with ``labels_preview_only``).
    processed: ProcessingStatus | None = None
    labels: AnnotationImport | None = None
    labels_report: dict[str, Any] | None = None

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
            upload ``status``.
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
