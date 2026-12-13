# ruff: noqa: B008
from __future__ import annotations

import csv
import itertools
import json
import sys
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

import typer

from . import __version__, _config
from ._grouping import tiles_from_template
from ._scene_uploader import SCENE_TYPE, detect_scenes
from .client import UnitlabClient
from .exceptions import UnitlabError
from .ontology import OntologyStructure
from .resources.projects import LABEL_SOURCE_NAME, _pick_class

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}
app = typer.Typer(
    help="Manage Unitlab projects, data, Ontologies, and Releases.",
    epilog=(
        "Example: unitlab project list\n"
        "Docs: https://docs.unitlab.ai\n"
        "Support: https://github.com/teamunitlab/unitlab-sdk/issues"
    ),
    no_args_is_help=False,
    context_settings=CONTEXT_SETTINGS,
)
project_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
batch_queue_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
assets_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
folders_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
dataset_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
workflow_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
release_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
ontology_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
cloud_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
embeddings_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
members_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
statistics_app = typer.Typer(context_settings=CONTEXT_SETTINGS)

app.add_typer(project_app, name="project", help="Project commands")
app.add_typer(batch_queue_app, name="batch-queue", help="Batch Queue commands")
app.add_typer(assets_app, name="assets", help="Assets commands")
app.add_typer(folders_app, name="folders", help="Folder commands")
app.add_typer(dataset_app, name="dataset", help="Dataset commands")
app.add_typer(workflow_app, name="workflow", help="Workflow Task commands")
app.add_typer(release_app, name="release", help="Release commands")
app.add_typer(ontology_app, name="ontology", help="Ontology commands")
app.add_typer(cloud_app, name="cloud", help="Cloud storage commands")
app.add_typer(members_app, name="members", help="Workspace member commands")
app.add_typer(
    embeddings_app,
    name="embeddings",
    help="Custom embedding space commands",
)
app.add_typer(
    statistics_app,
    name="statistics",
    help="Workspace statistics (Pro and Enterprise plans)",
)

API_KEY = Annotated[
    str | None,
    typer.Option(
        help=(
            "The API key obtained from Unitlab. If omitted, reads "
            "UNITLAB_API_KEY, then the configured key."
        )
    ),
]
JSON_OUTPUT = Annotated[bool, typer.Option("--json", help="Print JSON output")]
# Shared by `project upload` and `assets upload`. Lidar scenes are uploaded only
# when the type is named; without it both commands behave as before.
DATA_TYPE = Annotated[
    str | None,
    typer.Option(
        "--type",
        help="Upload as this data type; pointcloud uploads lidar scenes",
    ),
]
DRY_RUN = Annotated[
    bool,
    typer.Option(
        "--dry-run",
        help="List the lidar scenes that would be uploaded and send nothing",
    ),
]
SPLIT_SENSOR_FOLDERS = Annotated[
    bool,
    typer.Option(
        "--split-sensor-folders",
        help="Read each sensor folder of a lidar scene as a scene of its own",
    ),
]


class DownloadType(str, Enum):
    annotation = "annotation"
    files = "files"


class EmbeddingLevel(str, Enum):
    asset = "asset"
    frame = "frame"


class EditAction(str, Enum):
    created = "created"
    edited = "edited"
    deleted = "deleted"


class EditSource(str, Enum):
    editor = "editor"
    api_key = "api_key"
    mcp = "mcp"


EMBEDDING_UPLOAD_BATCH_SIZE = 1000


def get_client(api_key: str | None) -> UnitlabClient:
    return UnitlabClient(api_key=api_key)


def _scene_options(
    data_type: str | None, dry_run: bool, split_sensor_folders: bool
) -> dict[str, Any]:
    """Keyword arguments ``upload()`` gets for ``--type`` and the scene flags.

    Only what was given is passed on, so an upload without these options calls
    ``upload()`` exactly as it did before they existed.
    """
    if (dry_run or split_sensor_folders) and data_type != SCENE_TYPE:
        raise typer.BadParameter(
            f"--dry-run and --split-sensor-folders need --type {SCENE_TYPE}"
        )
    options: dict[str, Any] = {}
    if data_type is not None:
        options["generic_type"] = data_type
    if split_sensor_folders:
        options["split_sensor_folders"] = True
    return options


def _format_bytes(size: float) -> str:
    for unit in ("B", "KiB", "MiB"):
        if size < 1024:
            return f"{size:.0f} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def _emit_scene_preview(
    source: Path, split_sensor_folders: bool, json_output: bool
) -> None:
    """Print what ``--type pointcloud`` would upload from ``source``.

    The CLI's replacement for the browser's confirmation dialog: which scenes
    were found, their frames, sensors and cameras, the warnings the dialog
    shows (files a dataset names but the folder lacks, image folders left out
    as cameras), and whether a scene could also be read as one scene per sensor
    folder. Nothing is sent and no API key is needed.
    """
    detection = detect_scenes(source, split_sensor_folders=split_sensor_folders)
    scenes = detection.scenes
    if json_output:
        emit(
            {
                "scenes": [
                    {
                        "name": scene.name,
                        "source": scene.source,
                        "frame_count": scene.frame_count,
                        "point_sensors": scene.point_sensors,
                        "cameras": scene.cameras,
                        "file_count": len(scene.files),
                        "total_bytes": scene.total_bytes,
                        "missing_files": scene.missing_files,
                        "notes": scene.notes,
                        "split_scenes": len(scene.split.scenes) if scene.split else 0,
                    }
                    for scene in scenes
                ],
                "unused_files": detection.unused_files,
                "other_files": len(detection.other_files),
            },
            True,
        )
        return
    noun = "scene" if len(scenes) == 1 else "scenes"
    typer.echo(f"{len(scenes)} {noun} found, nothing uploaded")
    typer.echo("")
    rows = []
    for scene in scenes:
        if scene.frame_count is None:
            frames = "archive"
        else:
            frames = f"{scene.frame_count} frame{'' if scene.frame_count == 1 else 's'}"
        rows.append(
            (
                scene.name or "-",
                frames,
                ", ".join(scene.point_sensors) or "-",
                ", ".join(scene.cameras) or "-",
                _format_bytes(scene.total_bytes),
            )
        )
    # Each column as wide as its longest value, so the table lines up.
    widths = [max(len(row[column]) for row in rows) for column in range(5)]
    indent = " " * (widths[0] + 4)
    for scene, (name, frames, sensors, cameras, size) in zip(scenes, rows, strict=True):
        typer.echo(
            f"  {name:<{widths[0]}}  {frames:>{widths[1]}}  {sensors:<{widths[2]}}  "
            f"{cameras:<{widths[3]}}  {size:>{widths[4]}}"
        )
        if scene.split:
            typer.echo(
                f"{indent}can also be read as {len(scene.split.scenes)} scenes "
                "(--split-sensor-folders)"
            )
        if scene.missing_files:
            typer.echo(
                f"{indent}{scene.missing_files} file(s) named by the dataset are "
                "not in the folder"
            )
        for note in scene.notes:
            typer.echo(f"{indent}{note}")
    left_out = detection.unused_files + len(detection.other_files)
    if left_out:
        typer.echo("")
        typer.echo(
            f"  {left_out} other {'file' if left_out == 1 else 'files'} in these "
            f"folders {'is' if left_out == 1 else 'are'} not part of a scene"
        )


def _parse_custom_metadata(
    value: str,
    option: str = "--custom-metadata",
) -> dict[str, Any] | None:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"{option} must be valid JSON") from exc
    if parsed is not None and not isinstance(parsed, dict):
        raise typer.BadParameter(f"{option} must be a JSON object or null")
    return parsed


def _load_custom_metadata(
    value: str | None,
    file: Path | None,
    *,
    required: bool = False,
) -> dict[str, Any] | None:
    if value is not None and file is not None:
        raise typer.BadParameter(
            "Use --custom-metadata or --custom-metadata-file, not both"
        )
    if value is None and file is None:
        if required:
            raise typer.BadParameter(
                "Provide --custom-metadata or --custom-metadata-file"
            )
        return None
    if file is not None:
        try:
            value = file.read_text()
        except OSError as exc:
            raise typer.BadParameter(
                f"--custom-metadata-file could not be read: {exc}"
            ) from exc
    return _parse_custom_metadata(
        value,
        "--custom-metadata-file" if file is not None else "--custom-metadata",
    )


def _load_vector(path: Path) -> list[float]:
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise typer.BadParameter(f"Could not read vector JSON from {path}") from exc
    if not isinstance(value, list) or any(
        not isinstance(item, (int, float)) or isinstance(item, bool) for item in value
    ):
        raise typer.BadParameter("Vector file must contain one JSON array of numbers")
    return [float(item) for item in value]


def _embedding_jsonl_batches(path: Path):
    batch = []
    found_item = False
    try:
        with path.open() as source:
            for line_number, line in enumerate(source, start=1):
                if not line.strip():
                    continue
                found_item = True
                try:
                    item = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise typer.BadParameter(
                        f"Invalid JSON on line {line_number} of {path}"
                    ) from exc
                if not isinstance(item, dict):
                    raise typer.BadParameter(
                        f"Line {line_number} of {path} must be a JSON object"
                    )
                missing = {"asset_id", "vector"} - item.keys()
                if missing:
                    fields = ", ".join(sorted(missing))
                    raise typer.BadParameter(
                        f"Line {line_number} of {path} is missing: {fields}"
                    )
                batch.append(item)
                if len(batch) == EMBEDDING_UPLOAD_BATCH_SIZE:
                    yield batch
                    batch = []
    except OSError as exc:
        raise typer.BadParameter(f"Could not read {path}") from exc
    if not found_item:
        raise typer.BadParameter(f"{path} contains no embeddings")
    if batch:
        yield batch


def _jsonable(value: Any) -> Any:
    if is_dataclass(value):
        return {
            field.name: _jsonable(getattr(value, field.name))
            for field in fields(value)
            if field.name != "raw" and not field.name.startswith("_")
        }
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    return value


SUMMARY_FIELDS = (
    "id",
    "name",
    "title",
    "file_name",
    "kind",
    "task_kind",
    "type",
    "version",
    "status",
    "state",
    "data_type",
    "item_count",
    "data_item_count",
    "dimensions",
    "model_name",
    "ann_index_status",
    "vector_search_supported",
    "task_count",
    "created_count",
)


def _display(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, default=str, separators=(",", ":"))
    return "-" if value is None else str(value)


def _summary(value: Any) -> str:
    if not isinstance(value, dict):
        return _display(value)
    pairs = [
        (key, value[key])
        for key in SUMMARY_FIELDS
        if key in value and value[key] not in (None, "")
    ]
    if not pairs:
        pairs = [
            (key, item)
            for key, item in value.items()
            if not isinstance(item, (dict, list))
        ][:4]
    return "  ".join(f"{key}={_display(item)}" for key, item in pairs)


def emit(value: Any, json_output: bool = False) -> None:
    value = _jsonable(value)
    if json_output:
        typer.echo(json.dumps(value, default=str, indent=2))
    elif isinstance(value, list):
        for item in value:
            typer.echo(_summary(item))
    elif isinstance(value, dict):
        for key, item in value.items():
            typer.echo(f"{key}: {_display(item)}")
    else:
        typer.echo(value)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Show the installed version and exit",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
):
    """Manage Unitlab from the command line."""
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())


@app.command(help="Configure credentials")
def configure(
    api_key: Annotated[str | None, typer.Option(help="API key from Unitlab")] = None,
    api_url: Annotated[str | None, typer.Option(help="API base URL")] = None,
):
    if api_key is None and api_url is None:
        raise typer.BadParameter("Provide --api-key, --api-url, or both")
    if api_url is not None:
        parsed = urlsplit(api_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise typer.BadParameter("Invalid API URL")
    _config.write_config(api_key=api_key, api_url=api_url)
    typer.echo("Configuration saved.")


@project_app.command(name="list", help="Project list")
def project_list(api_key: API_KEY = None, json_output: JSON_OUTPUT = False):
    emit(get_client(api_key).projects.list(), json_output)


@project_app.command(name="detail", help="Project detail")
def project_detail(
    pk: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).projects.get(str(pk)), json_output)


@project_app.command(name="create", help="Create a project")
def project_create(
    name: str,
    ontology: UUID | None = typer.Option(None, "--ontology"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).projects.create(
            name,
            ontology_hash=str(ontology) if ontology else None,
        ),
        json_output,
    )


@project_app.command(name="update", help="Rename or describe a project")
def project_update(
    project_id: UUID,
    name: str | None = typer.Option(None),
    description: str | None = typer.Option(None),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key)
        .projects.get(str(project_id))
        .update(name=name, description=description),
        json_output,
    )


@project_app.command(name="delete", help="Delete a project")
def project_delete(
    project_id: UUID,
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation"),
    api_key: API_KEY = None,
):
    if not yes and not typer.confirm("Delete this project?"):
        raise typer.Abort()
    get_client(api_key).projects.get(str(project_id)).delete()
    typer.echo("Project deleted.")


@project_app.command(name="data-units", help="List a project's Data Units")
def project_data_units(
    project_id: UUID,
    search: str | None = typer.Option(None),
    data_type: str | None = typer.Option(None, "--data-type"),
    status: str | None = typer.Option(None),
    batch_queue: UUID | None = typer.Option(None, "--batch-queue"),
    kind: str | None = typer.Option(None),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    project = get_client(api_key).projects.get(str(project_id))
    emit(
        project.data_units(
            search=search,
            data_type=data_type,
            status=status,
            batch_queue=str(batch_queue) if batch_queue else None,
            kind=kind,
        ),
        json_output,
    )


@project_app.command(name="data-unit", help="Show one Project Data Unit")
def project_data_unit(
    project_id: UUID,
    data_unit_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).get_data_unit(str(project_id), str(data_unit_id)),
        json_output,
    )


# --- project items: the Data page's filters and action bar ------------------
#
# `items list` takes the Data page filters as options. The actions (tag, move,
# archive, delete) take data unit ids, or for tag/move/archive `--where
# NAME=VALUE` filters with the names of Project.data_units() (the units that
# list holds), e.g. `--where tag=night --where classes=0,3 --where invalid=true`.
items_app = typer.Typer(context_settings=CONTEXT_SETTINGS)
project_app.add_typer(
    items_app, name="items", help="List and change a project's items (Data page)"
)
WHERE = Annotated[
    list[str] | None,
    typer.Option(
        "--where",
        help="A data_units() filter as NAME=VALUE (repeat), instead of unit ids",
    ),
]


def _item_units(unit_ids: list[UUID] | None, where: list[str] | None) -> Any:
    """The selection of an items action: unit ids, or a filter dict."""
    if bool(unit_ids) == bool(where):
        raise typer.BadParameter("Name data unit ids, or pass --where filters.")
    if unit_ids:
        return [str(unit_id) for unit_id in unit_ids]
    filters: dict[str, Any] = {}
    for entry in where or ():
        name, sep, value = entry.partition("=")
        name = name.strip().replace("-", "_")
        if not sep or not name:
            raise typer.BadParameter(f"--where takes NAME=VALUE, not {entry!r}")
        if name in ("invalid", "unassigned", "archived"):
            filters[name] = value.strip().lower() in {"1", "true", "yes"}
        else:
            filters[name] = value.strip()
    return filters


@items_app.command(name="list", help="List data units, filtered as on the Data page")
def items_list(
    project_id: UUID,
    classes: list[int] | None = typer.Option(
        None, "--class", help="Class value (repeat: any of them)"
    ),
    properties: list[str] | None = typer.Option(
        None, "--property", help="Option key such as c0.p1.o2 (repeat: any of them)"
    ),
    tag: str | None = typer.Option(None, "--tag"),
    annotators: list[str] | None = typer.Option(
        None, "--annotator", help="Member id or email (repeat)"
    ),
    reviewers: list[str] | None = typer.Option(
        None, "--reviewer", help="Member id or email (repeat)"
    ),
    issues: str | None = typer.Option(None, "--issues", help="unsolved or solved"),
    invalid: bool = typer.Option(False, "--invalid"),
    unassigned: bool = typer.Option(False, "--unassigned"),
    archived: bool = typer.Option(False, "--archived"),
    folder: str | None = typer.Option(None, "--folder"),
    similar_to: UUID | None = typer.Option(None, "--similar-to"),
    upload_session: UUID | None = typer.Option(None, "--upload-session"),
    parent_file: UUID | None = typer.Option(None, "--parent-file"),
    search: str | None = typer.Option(None),
    data_type: str | None = typer.Option(None, "--data-type"),
    status: str | None = typer.Option(None),
    kind: str | None = typer.Option(None),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    project = get_client(api_key).projects.get(str(project_id))
    emit(
        project.data_units(
            classes=classes,
            properties=properties,
            tag=tag,
            annotators=annotators,
            reviewers=reviewers,
            issues=issues,
            invalid=invalid,
            unassigned=unassigned,
            archived=archived,
            folder=folder,
            similar_to=str(similar_to) if similar_to else None,
            upload_session_id=str(upload_session) if upload_session else None,
            parent_file_id=str(parent_file) if parent_file else None,
            search=search,
            data_type=data_type,
            status=status,
            kind=kind,
        ),
        json_output,
    )


@items_app.command(name="tag", help="Add or remove tags on data units")
def items_tag(
    project_id: UUID,
    unit_ids: list[UUID] | None = typer.Argument(None),
    add: list[str] | None = typer.Option(None, "--add", help="Tag to add (repeat)"),
    remove: list[str] | None = typer.Option(
        None, "--remove", help="Tag to take off (repeat)"
    ),
    where: WHERE = None,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    if not add and not remove:
        raise typer.BadParameter("Pass --add or --remove.")
    project = get_client(api_key).projects.get(str(project_id))
    emit(
        project.update_items(
            _item_units(unit_ids, where),
            add_tags=add or None,
            remove_tags=remove or None,
        ),
        json_output,
    )


@items_app.command(name="move", help="Move data units into a folder")
def items_move(
    project_id: UUID,
    unit_ids: list[UUID] | None = typer.Argument(None),
    folder: str = typer.Option(..., "--folder", help="Target folder, e.g. /data/a/"),
    where: WHERE = None,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    project = get_client(api_key).projects.get(str(project_id))
    emit(
        project.update_items(_item_units(unit_ids, where), folder=folder),
        json_output,
    )


@items_app.command(name="archive", help="Archive data units (--restore: bring back)")
def items_archive(
    project_id: UUID,
    unit_ids: list[UUID] | None = typer.Argument(None),
    restore: bool = typer.Option(False, "--restore", help="Unarchive instead"),
    where: WHERE = None,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    project = get_client(api_key).projects.get(str(project_id))
    emit(
        project.update_items(_item_units(unit_ids, where), archive=not restore),
        json_output,
    )


@items_app.command(name="delete", help="Delete data units and their annotations")
def items_delete(
    project_id: UUID,
    unit_ids: list[UUID] = typer.Argument(...),
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    if not yes and not typer.confirm(
        f"Delete {len(unit_ids)} data unit(s) and their annotations for good?"
    ):
        raise typer.Abort()
    project = get_client(api_key).projects.get(str(project_id))
    emit(
        project.delete_items([str(unit_id) for unit_id in unit_ids], confirm=True),
        json_output,
    )


@project_app.command(name="scene-status", help="Show a lidar scene's processing")
def project_scene_status(
    project_id: UUID,
    item_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).projects.get(str(project_id)).scene_status(str(item_id)),
        json_output,
    )


@project_app.command(name="scene-retry", help="Process a failed lidar scene again")
def project_scene_retry(
    project_id: UUID,
    item_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).projects.get(str(project_id)).retry_scene(str(item_id)),
        json_output,
    )


@project_app.command(name="sources", help="List attached project sources")
def project_sources(
    project_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).projects.get(str(project_id)).attached_sources(),
        json_output,
    )


@project_app.command(name="detach-source", help="Detach a source from a project")
def project_detach_source(
    project_id: UUID,
    source_link_id: UUID,
    preview: bool = typer.Option(False),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    project = get_client(api_key).projects.get(str(project_id))
    emit(
        project.detach_source(str(source_link_id), preview=preview),
        json_output,
    )


# Class hotkeys (nbackend docs/sdk-class-hotkeys.md). Rows are printed
# explicitly: through emit(), _summary would show only name=, because value,
# markup_type and hotkey are not SUMMARY_FIELDS.
@project_app.command(name="classes", help="List a project's classes and hotkeys")
def project_classes(
    project_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    classes = get_client(api_key).projects.get(str(project_id)).classes()
    if json_output:
        emit(classes, json_output)
        return
    width = max((len(row.name) for row in classes), default=0)
    for row in classes:
        typer.echo(
            f"{row.value:>4}  {row.name:<{width}}  {row.markup_type:<10}  "
            f"{_display(row.hotkey)}"
        )


@project_app.command(name="set-hotkey", help="Set or clear one class's hotkey")
def project_set_hotkey(
    project_id: UUID,
    class_ref: Annotated[
        str,
        typer.Argument(
            metavar="CLASS",
            help="Class name; a number is the class value when no class has that name",
        ),
    ],
    key: Annotated[
        str,
        typer.Argument(
            metavar="KEY",
            help='A key as in the web editor (b, 3, shift+b), or "none" to clear',
        ),
    ],
    markup_type: str | None = typer.Option(
        None, "--markup-type", help="Pick among classes that share the name"
    ),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    # Any key goes to the server, which checks it as the web editor does.
    hotkey = None if key.strip().lower() == "none" else key
    project = get_client(api_key).projects.get(str(project_id))
    before = project.classes()
    # A name wins over a value: a class may be called "7". isdecimal(), not
    # isdigit(): "²" is a digit that int() refuses, so it is read as a name.
    if class_ref.isdecimal() and all(row.name != class_ref for row in before):
        target = _pick_class(before, value=int(class_ref), markup_type=markup_type)
    else:
        target = _pick_class(before, name=class_ref, markup_type=markup_type)
    after = project.set_class_hotkeys({target.value: hotkey})
    updated = next(row for row in after if row.value == target.value)
    # The server's own swaps (not a guess from `before`, which someone else
    # may have changed since): value of the class that gave its key -> that
    # key. --json rows are those classes as they are now.
    gave = {swap["class"]: swap["from"] for swap in after.swapped if "class" in swap}
    swapped = [row for row in after if row.value in gave]
    if json_output:
        emit({"class": updated, "swapped": swapped}, json_output)
        return
    shown = f"hotkey {updated.hotkey}" if updated.hotkey is not None else "no hotkey"
    typer.echo(f"{updated.name} ({updated.markup_type}): {shown}")
    for row in swapped:
        now = row.hotkey if row.hotkey is not None else "none"
        typer.echo(f"{row.name} ({row.markup_type}): hotkey {gave[row.value]} -> {now}")


# Edit log (nbackend docs/statistics-edit-log.md): one row per person's label
# save. The table and CSV split a save into its classes plus an unnamed
# remainder for objects without a class (totals minus the class sums), as
# the web tab ("+2 unclassified") and its CSV export do.
EDIT_COUNTS = ("created", "edited", "deleted")
EDIT_LOG_CSV_COLUMNS = (
    "occurred_at",
    "member",
    "source",
    "project_id",
    "item_id",
    "item_name",
    "version",
    "stage",
    "stage_type",
    "class",
    *EDIT_COUNTS,
)


def _edit_log_classes(row: dict[str, Any]) -> list[dict[str, Any]]:
    """[{"class", "created", "edited", "deleted"}] of a save; class "" = no class."""
    parts = [
        {
            "class": item.get("name") or f"Class {item.get('value')}",
            **{key: int(item.get(key) or 0) for key in EDIT_COUNTS},
        }
        for item in row.get("classes") or []
    ]
    totals = row.get("totals") or {}
    rest = {
        key: int(totals.get(key) or 0) - sum(part[key] for part in parts)
        for key in EDIT_COUNTS
    }
    if not parts or any(count > 0 for count in rest.values()):
        parts.append({"class": "", **{key: max(0, n) for key, n in rest.items()}})
    return parts


# What a spreadsheet would run as a formula (nbackend statistics/exports.py
# FORMULA_PREFIXES): such a cell gets a leading "'", as the server's CSV
# export writes it (exports.safe_cell). File, member and class names are
# user-written, e.g. a file named "=HYPERLINK(...)".
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: Any) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


# The table's names for a save's source, as the web tab shows them; --json
# and --csv keep the raw values (editor, api_key, mcp) for scripts.
_EDIT_LOG_VIA = {"editor": "Editor", "api_key": "SDK", "mcp": "MCP"}


def _edit_log_changes(row: dict[str, Any]) -> str:
    """``Car -6, Person +1, Car ~2``: deletions, creations, then edits."""
    parts = _edit_log_classes(row)
    changes = [
        f"{part['class'] or 'unclassified'} {sign}{part[key]}"
        for key, sign in (("deleted", "-"), ("created", "+"), ("edited", "~"))
        for part in parts
        if part[key]
    ]
    return ", ".join(changes) or "-"


def _edit_log_names(row: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """(member name, file name, stage) as the web tab shows them."""
    member = (row.get("member") or {}).get("name") or "Former member"
    item_name = (row.get("item") or {}).get("name") or "Deleted file"
    return member, item_name, row.get("stage") or {}


@project_app.command(
    name="edit-log", help="List who changed which labels, one row per save"
)
def project_edit_log(
    project_id: UUID,
    start: str | None = typer.Option(None, "--from", help="First day, YYYY-MM-DD"),
    end: str | None = typer.Option(None, "--to", help="Last day, YYYY-MM-DD"),
    all_time: bool = typer.Option(
        False, "--all-time", help="The whole history (default: last 30 days)"
    ),
    member: str | None = typer.Option(None, "--member", help="Member email or id"),
    action: EditAction | None = typer.Option(None, "--action"),
    class_name: str | None = typer.Option(
        None, "--class", help="Class name (any case) or class value"
    ),
    source: EditSource | None = typer.Option(
        None, "--source", help="editor, api_key (SDK) or mcp (default: all)"
    ),
    limit: int | None = typer.Option(
        None, "--limit", min=1, help="At most N saves, newest first"
    ),
    csv_output: bool = typer.Option(
        False, "--csv", help="Print CSV, one line per class of a save"
    ),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    if json_output and csv_output:
        raise typer.BadParameter("Use --json or --csv, not both")
    project = get_client(api_key).projects.get(str(project_id))
    # The class goes as typed: the server resolves a name, any case, and
    # takes digits as the class value (MCP's rule), with no classes read,
    # which needed view_ontology on top of Statistics.
    rows = iter(
        project.edit_log(
            start=start,
            end=end,
            all_time=all_time,
            member=member,
            action=action.value if action else None,
            class_name=class_name,
            source=source.value if source else None,
            limit=limit,
        )
    )
    # Read the first page before printing anything: a refusal (an unknown
    # --member or --class) is then main()'s one "Error:" line, not a header
    # followed by it.
    first = next(rows, None)
    if first is not None:
        rows = itertools.chain([first], rows)
    if json_output:
        emit(list(rows), json_output)
        return
    if csv_output:
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(EDIT_LOG_CSV_COLUMNS)
        for row in rows:
            member_name, item_name, stage = _edit_log_names(row)
            for part in _edit_log_classes(row):
                writer.writerow(
                    _csv_safe(cell)
                    for cell in (
                        row.get("at"),
                        member_name,
                        row.get("source"),
                        row.get("project_id"),
                        (row.get("item") or {}).get("id"),
                        item_name,
                        row.get("version") or "",
                        stage.get("name") or "",
                        stage.get("type") or "",
                        *(part[key] for key in ("class", *EDIT_COUNTS)),
                    )
                )
        return
    # Rows stream page by page, so columns have fixed widths (cut to fit).
    typer.echo(
        f"{'time (UTC)':<16}  {'member':<20}  {'file':<28}  {'stage':<14}  "
        f"{'via':<7}  changes"
    )
    for row in rows:
        member_name, item_name, stage = _edit_log_names(row)
        time = str(row.get("at") or "")[:16].replace("T", " ")
        source = row.get("source")
        via = _EDIT_LOG_VIA.get(source, source or "-")
        typer.echo(
            f"{time:<16}  {member_name:<20.20}  {item_name:<28.28}  "
            f"{stage.get('name') or '-':<14.14}  {via:<7.7}  "
            f"{_edit_log_changes(row)}"
        )


# Statistics (resources/statistics.py; nbackend api/v1/sdk/statistics_views.py).
# One command per view; --json prints the server's answer (people/projects
# with every page in ``results``), --csv one line per metric / bucket / row
# with every cell through _csv_safe (member and project names are
# user-written). A plan without Statistics is SubscriptionError, main()'s one
# "Error:" line.
STAT_PROJECT = Annotated[
    list[UUID] | None,
    typer.Option("--project", help="Only this project (repeat for several)"),
]
STAT_FROM = Annotated[str | None, typer.Option("--from", help="First day, YYYY-MM-DD")]
STAT_TO = Annotated[str | None, typer.Option("--to", help="Last day, YYYY-MM-DD")]
STAT_ALL_TIME = Annotated[
    bool,
    typer.Option("--all-time", help="The whole history (default: last 30 days)"),
]
STAT_CSV = Annotated[bool, typer.Option("--csv", help="Print CSV")]
# The server's page cap (statistics_views: limit 1-200).
STATISTICS_PAGE = 200
# Table columns of people / projects; --csv and --json have every column.
PEOPLE_TABLE = (
    "name",
    "email",
    "submissions",
    "items_reviewed",
    "active_time",
    "first_pass_rate",
)
PROJECTS_TABLE = (
    "name",
    "items_completed",
    "progress",
    "backlog",
    "submissions",
    "active_members",
)


def _statistics_args(project, start, end, all_time, json_output, csv_output):
    if json_output and csv_output:
        raise typer.BadParameter("Use --json or --csv, not both")
    return {
        "project": [str(pk) for pk in project] if project else None,
        "start": start,
        "end": end,
        "all_time": all_time,
    }


def _csv_rows(header, rows) -> None:
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow(
            _csv_safe(
                json.dumps(cell, default=str)
                if isinstance(cell, (dict, list))
                else cell
            )
            for cell in row
        )


def _echo_table(header, rows) -> None:
    """Columns as wide as their longest cell, names cut at 30."""
    shown = [[_display(cell) for cell in row] for row in rows]
    widths = [
        min(30, max([len(title)] + [len(row[index]) for row in shown]))
        for index, title in enumerate(header)
    ]
    for row in [list(header), *shown]:
        cells = zip(row, widths, strict=True)
        typer.echo("  ".join(f"{cell:<{n}.{n}}" for cell, n in cells).rstrip())


def _echo_period(answer: dict[str, Any]) -> None:
    period = answer.get("period") or {}
    whole = " (all time)" if period.get("all_time") else ""
    zone = answer.get("tz") or "UTC"
    typer.echo(f"{period.get('from')} to {period.get('to')}{whole}, {zone}")


def _emit_metrics(answer, json_output: bool, csv_output: bool) -> None:
    """overview / me: one line per metric, with the period before when compared."""
    if json_output:
        emit(answer, True)
        return
    previous = answer.get("previous") or {}
    rows = [
        (
            key,
            (metric or {}).get("value"),
            (metric or {}).get("unit"),
            (previous.get(key) or {}).get("value"),
        )
        for key, metric in (answer.get("metrics") or {}).items()
    ]
    if csv_output:
        _csv_rows(("metric", "value", "unit", "previous"), rows)
        return
    _echo_period(answer)
    _echo_table(
        ("metric", "value", "unit", "previous"),
        [
            (
                key,
                value,
                unit if unit != "count" else "",
                before if key in previous else "",
            )
            for key, value, unit, before in rows
        ],
    )


def _emit_rows(answer, table, json_output: bool, csv_output: bool) -> None:
    """people / projects: every row; CSV columns in the order rows name them."""
    if json_output:
        emit(answer, True)
        return
    rows = answer.get("results") or []
    if csv_output:
        columns = list(dict.fromkeys(key for row in rows for key in row))
        _csv_rows(columns, ([row.get(key) for key in columns] for row in rows))
        return
    _echo_period(answer)
    _echo_table(table, [[row.get(key) for key in table] for row in rows])


def _all_rows(read, args: dict[str, Any]) -> dict[str, Any]:
    """Every page of people / projects in one answer (``results`` = all rows)."""
    answer = read(**args, offset=0, limit=STATISTICS_PAGE)
    rows = list(answer.get("results") or [])
    while len(rows) < int(answer.get("count") or 0):
        page = read(**args, offset=len(rows), limit=STATISTICS_PAGE)
        more = page.get("results") or []
        if not more:  # rows went away between pages
            break
        rows.extend(more)
    return {**answer, "offset": 0, "limit": len(rows), "results": rows}


@statistics_app.command(name="overview", help="Every metric for the period")
def statistics_overview(
    project: STAT_PROJECT = None,
    start: STAT_FROM = None,
    end: STAT_TO = None,
    csv_output: STAT_CSV = False,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    args = _statistics_args(project, start, end, False, json_output, csv_output)
    answer = get_client(api_key).statistics.overview(**args, compare=True)
    _emit_metrics(answer, json_output, csv_output)


@statistics_app.command(name="me", help="Your own numbers (the API key's creator)")
def statistics_me(
    project: STAT_PROJECT = None,
    start: STAT_FROM = None,
    end: STAT_TO = None,
    all_time: STAT_ALL_TIME = False,
    csv_output: STAT_CSV = False,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    args = _statistics_args(project, start, end, all_time, json_output, csv_output)
    _emit_metrics(get_client(api_key).statistics.me(**args), json_output, csv_output)


@statistics_app.command(name="trend", help="Metrics per day, week or month")
def statistics_trend(
    project: STAT_PROJECT = None,
    start: STAT_FROM = None,
    end: STAT_TO = None,
    all_time: STAT_ALL_TIME = False,
    csv_output: STAT_CSV = False,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    args = _statistics_args(project, start, end, all_time, json_output, csv_output)
    answer = get_client(api_key).statistics.trend(**args)
    if json_output:
        emit(answer, True)
        return
    series = answer.get("series") or {}
    header = ("bucket", *series)
    rows = [
        (
            bucket,
            *(
                values[index] if index < len(values) else None
                for values in series.values()
            ),
        )
        for index, bucket in enumerate(answer.get("buckets") or [])
    ]
    if csv_output:
        _csv_rows(header, rows)
        return
    _echo_period(answer)
    _echo_table(header, rows)


@statistics_app.command(name="people", help="One row per member")
def statistics_people(
    project: STAT_PROJECT = None,
    start: STAT_FROM = None,
    end: STAT_TO = None,
    all_time: STAT_ALL_TIME = False,
    csv_output: STAT_CSV = False,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    args = _statistics_args(project, start, end, all_time, json_output, csv_output)
    answer = _all_rows(get_client(api_key).statistics.people, args)
    _emit_rows(answer, PEOPLE_TABLE, json_output, csv_output)


@statistics_app.command(name="projects", help="One row per project")
def statistics_projects(
    project: STAT_PROJECT = None,
    start: STAT_FROM = None,
    end: STAT_TO = None,
    csv_output: STAT_CSV = False,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    args = _statistics_args(project, start, end, False, json_output, csv_output)
    answer = _all_rows(get_client(api_key).statistics.projects, args)
    _emit_rows(answer, PROJECTS_TABLE, json_output, csv_output)


@project_app.command(help="Upload local data into a project Batch Queue")
def upload(
    pk: UUID,
    source: Annotated[
        Path,
        typer.Option(
            "--source",
            "--directory",
            help="File or directory to upload",
        ),
    ],
    api_key: API_KEY = None,
    fps: Annotated[float, typer.Option(help="Frames per second for video")] = 1.0,
    data_type: DATA_TYPE = None,
    dry_run: DRY_RUN = False,
    split_sensor_folders: SPLIT_SENSOR_FOLDERS = False,
    benchmark: Annotated[
        bool,
        typer.Option(
            "--benchmark",
            help="Make the uploaded items benchmarks (draft answer keys)",
        ),
    ] = False,
    labels: Annotated[
        Path | None,
        typer.Option(
            "--labels",
            exists=True,
            dir_okay=False,
            help=(
                "Then import this label file (COCO, YOLO zip, UUEF, GeoJSON, "
                "Audio JSON) once the files are processed"
            ),
        ),
    ] = None,
    json_output: JSON_OUTPUT = False,
):
    scene_options = _scene_options(data_type, dry_run, split_sensor_folders)
    if dry_run:
        _emit_scene_preview(source, split_sensor_folders, json_output)
        return
    if benchmark:
        # Passed only when given, like the scene options.
        scene_options["benchmark"] = True
    if labels is not None:
        # Project.upload(labels=...) waits for processing, previews and
        # commits; past the upload a refusal is LabelsNotImportedError,
        # main()'s one "Error:" line saying the files were uploaded.
        scene_options["labels"] = labels
    client = get_client(api_key)
    batch = client.projects.get(str(pk)).upload(
        source,
        fps=fps,
        **scene_options,
    )
    if json_output:
        summary = {
            "total": batch.total,
            "uploaded": batch.uploaded,
            "failed": len(batch.failed),
            "batch_queue_id": batch.batch_queue_id,
        }
        if benchmark:
            summary["benchmarks"] = batch.benchmarks
        if labels is not None:
            summary["labels"] = batch.labels_report
        emit(summary, True)
    else:
        unit = "scenes" if data_type == SCENE_TYPE else "files"
        typer.echo(f"Uploaded {batch.uploaded} of {batch.total} {unit}")
        if benchmark and batch.benchmarks:
            counts = batch.benchmarks
            typer.echo(
                f"Benchmarks: {counts['created']} created, "
                f"{counts['existing']} existing, "
                f"{counts['deferred']} marked once processed"
            )
        if labels is not None:
            _echo_label_report(batch.labels_report or {})
    marking_error = benchmark and batch.benchmarks and batch.benchmarks.get("error")
    if marking_error:
        typer.echo(
            f"Warning: {len(batch.benchmarks['unmarked_ids'])} uploaded items "
            f"were not marked as benchmarks: {marking_error.rstrip('.')}. "
            f"They are in Batch Queue {batch.batch_queue_id}; mark them with "
            "Project.mark_benchmarks() (--json lists unmarked_ids).",
            err=True,
        )
    if batch.failed or marking_error:
        raise typer.Exit(code=1)


# Label import (resources/annotation_imports.py; nbackend docs/yolo-label-import.md,
# .claude/rules/sdk-imports.md): preview, then commit unless --preview-only.
# The commit's default skips files the labels name that the project lacks or
# that several of its items match and lists them; the CLI prints the
# server's skipped_media_notice (the web's Details line) after the counts.
LABEL_REPORT_COUNTS = ("created", "updated", "kept", "unchanged", "skipped")


def _echo_label_preview(preview: dict[str, Any]) -> None:
    """``Labels: 12 create, 1 conflict`` / ``Files: 4 matched, 1 missing``."""
    counts = preview.get("counts") or {}
    media: dict[str, int] = {}
    for row in preview.get("media") or []:
        status = str(row.get("status"))
        media[status] = media.get(status, 0) + 1
    for title, values in (("Labels", counts), ("Files", media)):
        shown = ", ".join(f"{count} {status}" for status, count in values.items())
        typer.echo(f"{title}: {shown or 'none'}")
    issues = preview.get("issues") or []
    if issues:
        first = issues[0]
        typer.echo(
            f"Issues: {len(issues)} (first: {first.get('row')}: {first.get('reason')})"
        )


def _echo_label_report(report: dict[str, Any]) -> None:
    """``Labels imported: 10 created, 2 updated`` plus the skipped-files notice."""
    counts = ", ".join(
        f"{report[key]} {key}" for key in LABEL_REPORT_COUNTS if report.get(key)
    )
    typer.echo(f"Labels imported: {counts or 'nothing changed'}")
    if report.get("skipped_media_notice"):
        typer.echo(report["skipped_media_notice"])


@project_app.command(
    name="import-labels",
    help="Import a label file (COCO, YOLO zip, UUEF, GeoJSON, Audio JSON)",
)
def project_import_labels(
    project_id: UUID,
    file: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),
    preview_only: bool = typer.Option(
        False, "--preview-only", help="Show what would change; import nothing"
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Import nothing if any file the labels name is missing or ambiguous",
    ),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    project = get_client(api_key).projects.get(str(project_id))
    batch = project.annotation_imports.create(file, source_name=LABEL_SOURCE_NAME)
    if preview_only:
        if json_output:
            emit(batch.preview, True)
            return
        _echo_label_preview(batch.preview)
        typer.echo("Nothing imported (--preview-only).")
        return
    # --strict = allow_partial=False; otherwise left out: the server's
    # default skips and lists unmatched files (SDK 3.2.2).
    report = batch.commit(allow_partial=False if strict else None)
    if json_output:
        emit(report, True)
        return
    _echo_label_report(report)


@project_app.command(name="import-cloud", help="Import cloud paths into a project")
def project_import_cloud(
    pk: UUID,
    cloud_storage_id: UUID,
    paths: list[str] = typer.Argument(...),
    api_key: API_KEY = None,
    fps: Annotated[float | None, typer.Option(help="Video FPS")] = None,
    json_output: JSON_OUTPUT = False,
):
    client = get_client(api_key)
    batch = client.projects.get(str(pk)).import_cloud(
        str(cloud_storage_id),
        paths,
        fps=fps,
    )
    emit(
        {
            "file_count": batch.total,
            "batch_queue_id": batch.batch_queue_id,
        },
        json_output,
    )


@project_app.command(name="attach", help="Attach published data to a project")
def project_attach(
    pk: UUID,
    folder: list[UUID] | None = typer.Option(None, "--folder"),
    dataset: list[UUID] | None = typer.Option(None, "--dataset"),
    dataset_version: list[str] | None = typer.Option(None, "--dataset-version"),
    fps: float | None = typer.Option(None),
    preview: bool = typer.Option(False, help="Preview without attaching"),
    publish_unpublished: bool = typer.Option(
        False,
        help=(
            "Publish each --dataset without a published version as v1 and "
            "attach it; otherwise it is skipped"
        ),
    ),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    versions = []
    for value in dataset_version or []:
        try:
            dataset_id, number = value.rsplit(":", 1)
            versions.append({"dataset_id": dataset_id, "version_number": int(number)})
        except ValueError as exc:
            raise typer.BadParameter("Use DATASET_ID:VERSION") from exc
    project = get_client(api_key).projects.get(str(pk))
    selection = {
        "folder_ids": [str(value) for value in folder or []],
        "dataset_ids": [str(value) for value in dataset or []],
        "dataset_versions": versions,
        "fps": fps,
        "publish_unpublished": publish_unpublished,
    }
    if preview:
        emit(project.attach_preview(**selection), json_output)
        return
    result = project.attach(**selection)
    emit(
        {
            "data_item_ids": result.data_item_ids,
            "batch_queue_id": result.batch_queue_id,
            "created_count": result.created_count,
            "unassigned_count": result.unassigned_count,
            "already_attached_count": result.already_attached_count,
            "resolved_asset_count": result.resolved_asset_count,
            "attachment_ids": result.attachment_ids,
            "data_group_ids": result.data_group_ids,
            "project_dataset_version_number": (result.project_dataset_version_number),
            "skipped_datasets": result.skipped_datasets,
            "published_datasets": result.published_datasets,
            "skipped_files": result.skipped_files,
        },
        json_output,
    )


@batch_queue_app.command(name="list", help="List a project's Batch Queues")
def batch_queue_list(
    project_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    queues = get_client(api_key).projects.get(str(project_id)).batch_queues()
    emit(queues, json_output)


@batch_queue_app.command(name="detail", help="Show one Batch Queue")
def batch_queue_detail(
    project_id: UUID,
    batch_queue_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    queue = (
        get_client(api_key)
        .projects.get(str(project_id))
        .batch_queue(str(batch_queue_id))
    )
    emit(queue, json_output)


@batch_queue_app.command(name="wait", help="Wait for a Batch Queue")
def batch_queue_wait(
    project_id: UUID,
    batch_queue_id: UUID,
    timeout: float = typer.Option(1800),
    api_key: API_KEY = None,
):
    status = (
        get_client(api_key)
        .projects.get(str(project_id))
        .batch_queue(str(batch_queue_id))
        .wait(timeout=timeout, show_progress=sys.stderr.isatty())
    )
    emit(status, True)


@batch_queue_app.command(name="status", help="Show Batch Queue processing status")
def batch_queue_status(
    project_id: UUID,
    batch_queue_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    queue = (
        get_client(api_key)
        .projects.get(str(project_id))
        .batch_queue(str(batch_queue_id))
    )
    emit(queue.status(), json_output)


@batch_queue_app.command(name="data", help="List data in a Batch Queue")
def batch_queue_data(
    project_id: UUID,
    batch_queue_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    queue = (
        get_client(api_key)
        .projects.get(str(project_id))
        .batch_queue(str(batch_queue_id))
    )
    emit(queue.data(), json_output)


@assets_app.command(name="upload", help="Upload files into Assets")
def assets_upload(
    source: Path,
    folder: str | None = typer.Option(None),
    folder_id: UUID | None = typer.Option(None),
    path: str | None = typer.Option(None),
    tag: list[str] | None = typer.Option(None, "--tag"),
    custom_metadata: str | None = typer.Option(
        None,
        "--custom-metadata",
        help="JSON object or null applied to every uploaded Asset",
    ),
    custom_metadata_file: Path | None = typer.Option(
        None,
        "--custom-metadata-file",
        help="Path to a JSON object or null applied to every uploaded Asset",
    ),
    api_key: API_KEY = None,
    data_type: DATA_TYPE = None,
    dry_run: DRY_RUN = False,
    split_sensor_folders: SPLIT_SENSOR_FOLDERS = False,
    json_output: JSON_OUTPUT = False,
):
    scene_options = _scene_options(data_type, dry_run, split_sensor_folders)
    if dry_run:
        _emit_scene_preview(source, split_sensor_folders, json_output)
        return
    metadata = _load_custom_metadata(custom_metadata, custom_metadata_file)
    result = get_client(api_key).assets.upload(
        source,
        folder=folder,
        folder_id=str(folder_id) if folder_id else None,
        path=path,
        tags=tag,
        custom_metadata=metadata,
        **scene_options,
    )
    emit(
        {
            "folder_id": result.folder_id,
            "folder_name": result.folder_name,
            "uploaded": result.uploaded,
            "failed": len(result.failed),
            "assets": [
                {
                    "id": asset.id,
                    "file_name": asset.file_name,
                    "data_type": asset.data_type,
                    "folder_id": asset.folder_id,
                    "custom_metadata": asset.custom_metadata,
                    "upload_status": getattr(asset, "upload_status", ""),
                }
                for asset in result.assets
            ],
        },
        json_output,
    )
    if result.failed:
        raise typer.Exit(code=1)


@assets_app.command(name="status", help="Show an Asset's processing status")
def assets_status(
    asset_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).assets.asset(str(asset_id)).status(), json_output)


@assets_app.command(name="retry", help="Process a failed Asset again")
def assets_retry(
    asset_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).assets.asset(str(asset_id)).retry(), json_output)


@assets_app.command(name="set-metadata", help="Replace an Asset's custom metadata")
def assets_set_metadata(
    asset_id: UUID,
    custom_metadata: str | None = typer.Option(
        None,
        "--custom-metadata",
        help="JSON object or null replacing the Asset's custom metadata",
    ),
    custom_metadata_file: Path | None = typer.Option(
        None,
        "--custom-metadata-file",
        help="Path to a JSON object or null replacing the Asset's custom metadata",
    ),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    metadata = _load_custom_metadata(
        custom_metadata,
        custom_metadata_file,
        required=True,
    )
    asset = get_client(api_key).assets.set_custom_metadata(
        str(asset_id),
        metadata,
    )
    emit(
        {
            "id": asset.id,
            "file_name": asset.file_name,
            "custom_metadata": asset.custom_metadata,
        },
        json_output,
    )


@folders_app.command(name="create", help="Create a folder")
def folder_create(
    name: str,
    parent: UUID | None = typer.Option(None),
    cloud_storage: UUID | None = typer.Option(None, "--cloud-storage"),
    prefix: str = typer.Option(""),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    client = get_client(api_key)
    if cloud_storage:
        result = client.assets.create_cloud_folder(
            name,
            str(cloud_storage),
            prefix=prefix,
        )
    else:
        result = client.assets.create_folder(
            name,
            parent_id=str(parent) if parent else None,
        )
    emit(result, json_output)


@folders_app.command(name="list", help="List folders")
def folder_list(
    parent: UUID | None = typer.Option(None),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    assets = get_client(api_key).assets
    folders = assets.folders(parent=str(parent)) if parent else assets.all_folders()
    emit(folders, json_output)


@folders_app.command(name="sync-cloud", help="Sync a cloud folder")
def folder_sync_cloud(
    folder_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).assets.folder(str(folder_id)).sync_cloud(),
        json_output,
    )


@folders_app.command(name="detail", help="Show a folder")
def folder_detail(
    folder_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).assets.folder(str(folder_id)), json_output)


@assets_app.command(name="group", help="Create Data Groups")
def assets_group(
    folder_id: UUID,
    config: Path | None = typer.Option(None),
    template: str | None = typer.Option(None),
    tile_values: list[str] | None = typer.Option(None, "--tile-values"),
    preview: bool = typer.Option(False, help="Suggest or estimate without creating"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    grouping = None
    if config:
        grouping = json.loads(config.read_text())
    elif template:
        parsed = {}
        for value in tile_values or []:
            key, raw_values = value.split("=", 1)
            parsed[key] = raw_values.split(",")
        grouping = tiles_from_template(template, parsed)
    folder = get_client(api_key).assets.folder(str(folder_id))
    if preview:
        result = (
            folder.estimate_grouping(grouping)
            if grouping is not None
            else folder.suggest_grouping()
        )
        emit(result, json_output)
        return
    result = folder.auto_group(grouping)
    emit(result, json_output)


@embeddings_app.command(name="list", help="List custom embedding spaces")
def embeddings_list(
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).embedding_spaces.list(), json_output)


@embeddings_app.command(name="create", help="Create a custom embedding space")
def embeddings_create(
    name: str,
    dimensions: int = typer.Option(..., min=1, max=4096),
    model_name: str | None = typer.Option(None, "--model-name"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).embedding_spaces.create(
            name,
            dimensions=dimensions,
            model_name=model_name,
        ),
        json_output,
    )


@embeddings_app.command(name="detail", help="Show a custom embedding space")
def embeddings_detail(
    space_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).embedding_spaces.get(str(space_id)), json_output)


@embeddings_app.command(name="delete", help="Delete a custom embedding space")
def embeddings_delete(
    space_id: UUID,
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation"),
    api_key: API_KEY = None,
):
    if not yes and not typer.confirm("Delete this embedding space?"):
        raise typer.Abort()
    get_client(api_key).embedding_spaces.get(str(space_id)).delete()
    typer.echo("Embedding space deleted.")


@embeddings_app.command(name="upsert", help="Add or replace one embedding")
def embeddings_upsert(
    space_id: UUID,
    asset_id: UUID,
    vector_file: Path = typer.Option(..., "--vector-file"),
    frame_index: int | None = typer.Option(None, "--frame-index", min=0),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    space = get_client(api_key).embedding_spaces.get(str(space_id))
    emit(
        space.upsert(
            str(asset_id),
            _load_vector(vector_file),
            frame_index=frame_index,
        ),
        json_output,
    )


@embeddings_app.command(name="upload", help="Upload embeddings from JSONL")
def embeddings_upload(
    space_id: UUID,
    jsonl: Path,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    space = get_client(api_key).embedding_spaces.get(str(space_id))
    submitted = created = updated = batches = 0
    result_space_id = space.id
    for batch in _embedding_jsonl_batches(jsonl):
        result = space.upsert_many(batch)
        result_space_id = str(result.get("space_id", result_space_id))
        submitted += int(result.get("submitted", len(batch)))
        created += int(result.get("created", 0))
        updated += int(result.get("updated", 0))
        batches += 1
    emit(
        {
            "space_id": result_space_id,
            "submitted": submitted,
            "created": created,
            "updated": updated,
            "batches": batches,
        },
        json_output,
    )


@embeddings_app.command(name="search", help="Search with a query vector")
def embeddings_search(
    space_id: UUID,
    vector_file: Path = typer.Option(..., "--vector-file"),
    limit: int | None = typer.Option(None, min=1, max=100),
    project: UUID | None = typer.Option(None, "--project"),
    level: EmbeddingLevel = typer.Option(EmbeddingLevel.asset),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    space = get_client(api_key).embedding_spaces.get(str(space_id))
    emit(
        space.search(
            _load_vector(vector_file),
            limit=limit,
            project_id=str(project) if project else None,
            level=level.value,
        ),
        json_output,
    )


@dataset_app.command(name="list", help="List datasets")
def dataset_list(
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).datasets.list(), json_output)


@dataset_app.command(name="create", help="Create a dataset")
def dataset_create(
    name: str,
    folder: list[UUID] | None = typer.Option(
        None, "--folder", help="Folder the draft follows: its new files join it"
    ),
    asset: list[UUID] | None = typer.Option(None, "--asset"),
    description: str = typer.Option(""),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    result = get_client(api_key).datasets.create(
        name,
        description=description,
        folder_ids=[str(value) for value in folder or []],
        asset_ids=[str(value) for value in asset or []],
    )
    emit(result, json_output)


@dataset_app.command(name="detail", help="Show a dataset")
def dataset_detail(
    dataset_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).datasets.get(str(dataset_id)), json_output)


@dataset_app.command(name="add-sources", help="Add sources to a dataset")
def dataset_add_sources(
    dataset_id: UUID,
    folder: list[UUID] | None = typer.Option(None, "--folder"),
    asset: list[UUID] | None = typer.Option(None, "--asset"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    result = (
        get_client(api_key)
        .datasets.get(str(dataset_id))
        .add_sources(
            folder_ids=[str(value) for value in folder or []],
            asset_ids=[str(value) for value in asset or []],
        )
    )
    emit(result, json_output)


@dataset_app.command(name="remove-assets", help="Remove files from a dataset's draft")
def dataset_remove_assets(
    dataset_id: UUID,
    asset: list[UUID] = typer.Option(..., "--asset"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    result = (
        get_client(api_key)
        .datasets.get(str(dataset_id))
        .remove_assets([str(value) for value in asset])
    )
    emit(result, json_output)


@dataset_app.command(name="publish", help="Publish a dataset version")
def dataset_publish(
    dataset_id: UUID,
    title: str = typer.Option(...),
    description: str = typer.Option(""),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    result = (
        get_client(api_key)
        .datasets.get(str(dataset_id))
        .publish_version(
            title,
            description=description,
        )
    )
    emit(result, json_output)


@dataset_app.command(name="versions", help="List dataset versions")
def dataset_versions(
    dataset_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).datasets.get(str(dataset_id)).versions(),
        json_output,
    )


@dataset_app.command(
    name="unpublished-changes",
    help="Show a dataset's Unpublished changes",
)
def dataset_unpublished_changes(
    dataset_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    changes = get_client(api_key).datasets.get(str(dataset_id)).unpublished_changes()
    emit(changes, json_output)


@folders_app.command(name="items", help="List items in a folder")
def folder_items(
    folder_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).assets.folder(str(folder_id)).list_items(),
        json_output,
    )


@dataset_app.command(name="items", help="List draft or published Dataset items")
def dataset_items(
    dataset_id: UUID,
    version: int | None = typer.Option(None, min=1),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).datasets.get(str(dataset_id)).list_items(version=version),
        json_output,
    )


@workflow_app.command(name="stages", help="List a Project's Workflow stages")
def workflow_stages(
    project_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).projects.get(str(project_id)).workflow.stages, json_output)


@workflow_app.command(name="tasks", help="List tasks in one Workflow stage")
def workflow_tasks(
    project_id: UUID,
    stage: str = typer.Option(...),
    include_unavailable: bool = typer.Option(False),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    workflow = get_client(api_key).projects.get(str(project_id)).workflow
    emit(
        workflow.get_stage(stage_id=stage).get_tasks(
            include_unavailable=include_unavailable
        ),
        json_output,
    )


@workflow_app.command(name="task", help="Show one Workflow Task")
def workflow_task(
    task_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).get_workflow_task(str(task_id)), json_output)


@workflow_app.command(name="claim", help="Claim a Workflow Task")
def workflow_claim(
    task_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).get_workflow_task(str(task_id)).claim(), json_output)


@workflow_app.command(name="assign", help="Assign a Workflow Task")
def workflow_assign(
    task_id: UUID,
    user_id: UUID | None = typer.Argument(None, help="The member's id, or use --user"),
    user: str | None = typer.Option(None, "--user", help="The member's email or id"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    if (user_id is None) == (user is None):
        raise typer.BadParameter("Give the member as USER_ID or --user, not both")
    emit(
        get_client(api_key)
        .get_workflow_task(str(task_id))
        .assign(user if user is not None else str(user_id)),
        json_output,
    )


@workflow_app.command(name="release", help="Release a Workflow Task")
def workflow_release(
    task_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).get_workflow_task(str(task_id)).release(), json_output)


@workflow_app.command(name="priority", help="Set Workflow Task priority")
def workflow_priority(
    task_id: UUID,
    priority: int,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).get_workflow_task(str(task_id)).set_priority(priority),
        json_output,
    )


@workflow_app.command(name="submit", help="Send a task through its forward edge")
def workflow_submit(
    task_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).get_workflow_task(str(task_id)).submit(),
        json_output,
    )


@workflow_app.command(name="approve", help="Approve a Review task")
def workflow_approve(
    task_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).get_workflow_task(str(task_id)).approve(),
        json_output,
    )


@workflow_app.command(name="reject", help="Reject a Review task")
def workflow_reject(
    task_id: UUID,
    reason: str = typer.Option(""),
    comment: str = typer.Option(""),
    category: list[str] | None = typer.Option(
        None,
        "--category",
        help="Reject category name from the project's Settings; repeatable.",
    ),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key)
        .get_workflow_task(str(task_id))
        .reject(reason=reason, comment=comment, categories=category),
        json_output,
    )


@workflow_app.command(name="skip", help="Send a task through its skip edge")
def workflow_skip(
    task_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).get_workflow_task(str(task_id)).skip(),
        json_output,
    )


@workflow_app.command(name="move", help="Move a task directly to another stage")
def workflow_move(
    task_id: UUID,
    stage_id: str,
    reason: str = typer.Option(""),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key)
        .get_workflow_task(str(task_id))
        .move(stage_id, reason=reason),
        json_output,
    )


@workflow_app.command(name="timeline", help="Show Workflow Task history")
def workflow_timeline(
    task_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).get_workflow_task(str(task_id)).get_timeline(),
        json_output,
    )


@workflow_app.command(name="bulk-assign", help="Assign multiple Workflow Tasks")
def workflow_bulk_assign(
    project_id: UUID,
    task: list[UUID] = typer.Option(..., "--task"),
    user: str = typer.Option(..., "--user", help="The member's email or id"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    workflow = get_client(api_key).projects.get(str(project_id)).workflow
    emit(workflow.assign_tasks([str(value) for value in task], user), json_output)


@workflow_app.command(name="bulk-move", help="Move multiple Workflow Tasks")
def workflow_bulk_move(
    project_id: UUID,
    task: list[UUID] = typer.Option(..., "--task"),
    stage_id: str = typer.Option(..., "--stage"),
    reason: str = typer.Option(""),
    dry_run: bool = typer.Option(False),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    workflow = get_client(api_key).projects.get(str(project_id)).workflow
    emit(
        workflow.move_tasks(
            [str(value) for value in task],
            destination_stage=stage_id,
            reason=reason,
            dry_run=dry_run,
        ),
        json_output,
    )


@release_app.command(name="list", help="List Releases")
def release_list(api_key: API_KEY = None, json_output: JSON_OUTPUT = False):
    emit(get_client(api_key).releases.list(), json_output)


@release_app.command(name="download", help="Download a Release")
def release_download(
    pk: UUID,
    download_type: DownloadType = typer.Option(DownloadType.annotation),
    split_type: str | None = typer.Option(None),
    dest: Path | None = typer.Option(
        None,
        help="Destination directory for annotations or source files.",
    ),
    api_key: API_KEY = None,
):
    release = get_client(api_key).releases.get(str(pk))
    result = (
        release.download(split_type, dest=dest)
        if download_type == DownloadType.annotation
        else release.download_files(dest=dest)
    )
    typer.echo(result)


@release_app.command(name="detail", help="Show a Release")
def release_detail(
    release_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).releases.get(str(release_id)), json_output)


@release_app.command(name="create", help="Create a Release from a project")
def release_create(
    project_id: UUID,
    export_type: str = typer.Option("UUEF", "--format"),
    splits: str = typer.Option("train=100"),
    data_type: list[str] | None = typer.Option(None, "--data-type"),
    include_download_tokens: bool = typer.Option(
        False,
        help=(
            "Include persistent Unitlab item download tokens; only a "
            "customer-cloud signed target URL is temporary."
        ),
    ),
    license_id: UUID | None = typer.Option(None, "--license"),
    completed_only: bool = typer.Option(
        False,
        "--completed-only",
        help=(
            "Only items whose task reached a Complete stage of the workflow "
            "(for example approved in Review), with their latest labels."
        ),
    ),
    cloud_storage: UUID | None = typer.Option(
        None,
        "--cloud-storage",
        help=(
            "Write the Release into this connected cloud storage, at "
            "PATH/<name>-v<version>/<format>-<split>.<ext>; never overwrites."
        ),
    ),
    path: str | None = typer.Option(
        None,
        "--path",
        help="Folder inside --cloud-storage, e.g. exports (default: its root)",
    ),
    # Unlike the Python API, the CLI does not wait by default: a Release can
    # take a long time to prepare and a shell command should not hang on it.
    wait: bool = typer.Option(
        False,
        "--wait/--no-wait",
        help=(
            "Wait until the Release is ready. Without it the command returns "
            "the pending Release; follow it with `unitlab release wait`."
        ),
    ),
    timeout: float = typer.Option(7200, help="Seconds to wait with --wait."),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    try:
        split_ratios = {
            key: int(value)
            for key, value in (part.split("=", 1) for part in splits.split(","))
        }
    except ValueError as exc:
        raise typer.BadParameter(
            "Use SPLIT=PERCENT, for example train=80,test=20"
        ) from exc
    if path is not None and cloud_storage is None:
        raise typer.BadParameter("--path needs --cloud-storage")
    client = get_client(api_key)
    release = client.releases.create(
        client.projects.get(str(project_id)),
        export_type=export_type,
        split_ratios=split_ratios,
        data_types=data_type,
        include_download_tokens=include_download_tokens,
        license_id=str(license_id) if license_id else None,
        completed_only=completed_only,
        cloud_storage=str(cloud_storage) if cloud_storage else None,
        path=path,
        wait=wait,
        timeout=timeout,
    )
    emit(release, json_output)
    if cloud_storage and not json_output:
        # The folder a training script reads; --json has it in destination.
        typer.echo(f"destination_url: {release.destination['url']}")


@release_app.command(name="folders", help="List folders a Release can be written to")
def release_folders(
    project_id: UUID,
    cloud_storage: UUID = typer.Option(..., "--cloud-storage"),
    prefix: str = typer.Option("", help="List inside this folder, e.g. exports/"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    project = get_client(api_key).projects.get(str(project_id))
    emit(list(project.release_folders(str(cloud_storage), prefix=prefix)), json_output)


@release_app.command(name="wait", help="Wait until a Release is ready")
def release_wait(
    release_id: UUID,
    timeout: float = typer.Option(7200),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    release = get_client(api_key).releases.get(str(release_id))
    emit(release.wait(timeout=timeout), json_output)


@release_app.command(name="retry", help="Retry a failed Release; it resumes")
def release_retry(
    release_id: UUID,
    wait: bool = typer.Option(
        False, "--wait/--no-wait", help="Wait until the Release is ready."
    ),
    timeout: float = typer.Option(7200, help="Seconds to wait with --wait."),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    release = get_client(api_key).releases.get(str(release_id)).retry()
    emit(release.wait(timeout=timeout) if wait else release, json_output)


@release_app.command(
    name="delete", help="Delete a Release; an unfinished one is cancelled"
)
def release_delete(
    release_id: UUID,
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation"),
    api_key: API_KEY = None,
):
    if not yes and not typer.confirm("Delete this Release? This cannot be undone."):
        raise typer.Abort()
    get_client(api_key).releases.get(str(release_id)).delete(confirm=True)
    typer.echo("Release deleted.")


@members_app.command(name="list", help="List who can be given work")
def members_list(
    search: str | None = typer.Option(None, help="Name or email contains this"),
    role: str | None = typer.Option(None, help="Role name, e.g. Annotator"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).members.list(search=search, role=role), json_output)


@ontology_app.command(name="list", help="List Ontologies")
def ontology_list(
    title_eq: str | None = typer.Option(None, "--title-eq"),
    title_like: str | None = typer.Option(None, "--title-like"),
    desc_eq: str | None = typer.Option(None, "--description-eq"),
    desc_like: str | None = typer.Option(None, "--description-like"),
    created_before: str | None = typer.Option(None, "--created-before"),
    created_after: str | None = typer.Option(None, "--created-after"),
    edited_before: str | None = typer.Option(None, "--edited-before"),
    edited_after: str | None = typer.Option(None, "--edited-after"),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(
        get_client(api_key).ontologies.list(
            title_eq=title_eq,
            title_like=title_like,
            desc_eq=desc_eq,
            desc_like=desc_like,
            created_before=created_before,
            created_after=created_after,
            edited_before=edited_before,
            edited_after=edited_after,
        ),
        json_output,
    )


@ontology_app.command(name="detail", help="Show an Ontology")
def ontology_detail(
    ontology_id: UUID,
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    emit(get_client(api_key).ontologies.get(str(ontology_id)), json_output)


@ontology_app.command(name="create", help="Create an Ontology")
def ontology_create(
    title: str,
    description: str = typer.Option(""),
    data_type: str = typer.Option("image", "--data-type"),
    structure: Path | None = typer.Option(None),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    structure_data = json.loads(structure.read_text()) if structure else None
    emit(
        get_client(api_key).ontologies.create(
            title,
            description=description,
            data_type=data_type,
            structure=structure_data,
        ),
        json_output,
    )


@ontology_app.command(name="update", help="Update an Ontology")
def ontology_update(
    ontology_id: UUID,
    title: str | None = typer.Option(None),
    description: str | None = typer.Option(None),
    data_type: str | None = typer.Option(None, "--data-type"),
    structure: Path | None = typer.Option(None),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    ontology = get_client(api_key).ontologies.get(str(ontology_id))
    if title is not None:
        ontology.title = title
    if description is not None:
        ontology.description = description
    if data_type is not None:
        ontology.data_type = data_type
    if structure is not None:
        ontology.structure = OntologyStructure.from_dict(
            json.loads(structure.read_text())
        )
    ontology.save()
    emit(ontology, json_output)


@cloud_app.command(name="list", help="List cloud storage integrations")
def cloud_list(api_key: API_KEY = None, json_output: JSON_OUTPUT = False):
    emit(get_client(api_key).cloud_storages.list(), json_output)


@cloud_app.command(name="browse", help="Browse cloud storage")
def cloud_browse(
    cloud_storage_id: UUID,
    prefix: str = typer.Option(""),
    project: UUID | None = typer.Option(None),
    page_size: int = typer.Option(500, min=1, max=1000),
    api_key: API_KEY = None,
    json_output: JSON_OUTPUT = False,
):
    entries = list(
        get_client(api_key)
        .cloud_storages.get(str(cloud_storage_id))
        .browse(
            prefix=prefix,
            project=str(project) if project else None,
            page_size=page_size,
        )
    )
    emit(entries, json_output)


def main() -> None:
    try:
        app()
    except (UnitlabError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
