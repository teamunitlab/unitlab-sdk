import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from unitlab import UnitlabError, __version__
from unitlab.cli import _jsonable, _summary, app, main
from unitlab.resources.projects import Project, ProjectClass, ProjectClassList
from unitlab.resources.workflow import WorkflowTask

runner = CliRunner()


def test_configure_uses_stdlib_url_validation(monkeypatch):
    monkeypatch.setattr("unitlab.cli._config.write_config", lambda **_values: None)
    valid = runner.invoke(app, ["configure", "--api-url", "http://localhost:8000"])
    invalid = runner.invoke(app, ["configure", "--api-url", "ftp://example.com"])
    assert valid.exit_code == 0
    assert invalid.exit_code != 0


def test_cli_exposes_canonical_command_trees():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in (
        "project",
        "batch-queue",
        "assets",
        "folders",
        "dataset",
        "workflow",
        "release",
        "ontology",
        "cloud",
    ):
        assert command in result.stdout

    project_help = runner.invoke(app, ["project", "--help"])
    assert project_help.exit_code == 0
    for command in (
        "create",
        "list",
        "detail",
        "upload",
        "import-cloud",
        "update",
        "delete",
        "data-unit",
        "data-units",
        "sources",
        "detach-source",
        "classes",
        "set-hotkey",
    ):
        assert command in project_help.stdout
    assert "upload-requirements" not in project_help.stdout
    assert "sessions" not in project_help.stdout
    assert "wait" not in project_help.stdout

    for command in ("upload", "import-cloud"):
        command_help = runner.invoke(app, ["project", command, "--help"])
        assert command_help.exit_code == 0
        assert "--wait" not in command_help.stdout
    attach_help = runner.invoke(app, ["project", "attach", "--help"])
    assert attach_help.exit_code == 0
    assert "--asset" not in attach_help.stdout

    dataset_help = runner.invoke(app, ["dataset", "--help"])
    assert dataset_help.exit_code == 0
    assert "download" not in dataset_help.stdout
    for command in (
        "create",
        "detail",
        "add-sources",
        "remove-assets",
        "items",
        "publish",
        "versions",
        "unpublished-changes",
    ):
        assert command in dataset_help.stdout
    publish_help = runner.invoke(app, ["dataset", "publish", "--help"])
    assert publish_help.exit_code == 0
    assert "--splits" not in publish_help.stdout

    batch_help = runner.invoke(app, ["batch-queue", "--help"])
    assert batch_help.exit_code == 0
    for command in ("list", "detail", "status", "data", "wait"):
        assert command in batch_help.stdout

    folders_help = runner.invoke(app, ["folders", "--help"])
    assert folders_help.exit_code == 0
    assert "items" in folders_help.stdout
    assert "upload" not in folders_help.stdout

    workflow_help = runner.invoke(app, ["workflow", "--help"])
    assert workflow_help.exit_code == 0
    for command in (
        "stages",
        "tasks",
        "task",
        "claim",
        "assign",
        "release",
        "priority",
        "submit",
        "approve",
        "reject",
        "skip",
        "move",
        "timeline",
        "bulk-assign",
        "bulk-move",
    ):
        assert command in workflow_help.stdout

    release_help = runner.invoke(app, ["release", "--help"])
    assert release_help.exit_code == 0
    assert "create" in release_help.stdout

    ontology_help = runner.invoke(app, ["ontology", "--help"])
    assert ontology_help.exit_code == 0
    for command in ("list", "detail", "create", "update"):
        assert command in ontology_help.stdout

    assets_help = runner.invoke(app, ["assets", "--help"])
    assert assets_help.exit_code == 0
    assert "set-metadata" in assets_help.stdout
    for command in ("upload", "set-metadata"):
        command_help = runner.invoke(app, ["assets", command, "--help"])
        assert "--custom-metadata" in command_help.stdout
        assert "--custom-metadata-file" in command_help.stdout


def test_cli_basics():
    no_command = runner.invoke(app, [])
    short_help = runner.invoke(app, ["-h"])
    version = runner.invoke(app, ["--version"])

    assert no_command.exit_code == 0
    assert "Manage Unitlab projects" in no_command.stdout
    assert "Example: unitlab project list" in no_command.stdout
    assert "https://docs.unitlab.ai" in no_command.stdout
    assert "https://github.com/teamunitlab/unitlab-sdk/issues" in no_command.stdout
    assert short_help.exit_code == 0
    assert "Project commands" in short_help.stdout
    assert version.exit_code == 0
    assert version.stdout.strip() == __version__


def test_human_output_is_concise(monkeypatch):
    project = Project(
        id="project-1",
        name="Review",
        raw={"pk": "project-1"},
        _client=object(),
    )
    projects = type("Projects", (), {"list": lambda self: [project]})()
    monkeypatch.setattr(
        "unitlab.cli.get_client",
        lambda _api_key: type("Client", (), {"projects": projects})(),
    )

    result = runner.invoke(app, ["project", "list"])

    assert result.exit_code == 0
    assert "id=project-1" in result.stdout
    assert "name=Review" in result.stdout
    assert "Project(" not in result.stdout


PROJECT_ID = "11111111-1111-1111-1111-111111111111"


def hotkey_cli(monkeypatch, classes, meanwhile=None):
    """Point the CLI at a Project whose classes are ``classes``.

    Returns the list of ``set_class_hotkeys`` mappings the CLI sent; the stub
    applies them (the holder of a taken key takes the class's old key and is
    listed in ``swapped``, as the server does) so output after a change reads
    the new state. ``meanwhile`` ({value: key}) is someone else's change
    landing between the CLI's GET and its PATCH.
    """
    sent = []
    rows = [dict(row) for row in classes]

    class StubProject:
        def classes(self):
            return [ProjectClass(**row) for row in rows]

        def set_class_hotkeys(self, hotkeys):
            sent.append(hotkeys)
            for row in rows:
                row["hotkey"] = (meanwhile or {}).get(row["value"], row.get("hotkey"))
            swapped = []
            for value, key in hotkeys.items():
                target = next(row for row in rows if row["value"] == value)
                old = target.get("hotkey")
                for row in rows:
                    held = key is not None and row.get("hotkey") == key
                    if held and row is not target:
                        swapped.append({"class": row["value"], "from": key, "to": old})
                        row["hotkey"] = old
                target["hotkey"] = key
            return ProjectClassList(self.classes(), swapped)

    projects = SimpleNamespace(get=lambda _project_id: StubProject())
    monkeypatch.setattr(
        "unitlab.cli.get_client", lambda _api_key: SimpleNamespace(projects=projects)
    )
    return sent


CLASSES = [
    {"value": 0, "name": "Car", "markup_type": "bbox", "hotkey": "1"},
    {"value": 1, "name": "Car", "markup_type": "polygon"},
    {"value": 2, "name": "Bus", "markup_type": "bbox", "hotkey": "3"},
    {"value": 3, "name": "7", "markup_type": "point"},
]


def test_project_classes_prints_one_row_per_class_or_json(monkeypatch):
    hotkey_cli(monkeypatch, CLASSES)

    rows = runner.invoke(app, ["project", "classes", PROJECT_ID])
    as_json = runner.invoke(app, ["project", "classes", PROJECT_ID, "--json"])

    assert rows.exit_code == 0, rows.stdout
    assert [line.split() for line in rows.stdout.splitlines()] == [
        ["0", "Car", "bbox", "1"],
        ["1", "Car", "polygon", "-"],
        ["2", "Bus", "bbox", "3"],
        ["3", "7", "point", "-"],
    ]
    assert as_json.exit_code == 0, as_json.stdout
    assert json.loads(as_json.stdout)[0] == {
        "value": 0,
        "name": "Car",
        "markup_type": "bbox",
        "color": "",
        "hotkey": "1",
    }


def test_set_hotkey_by_name_prints_the_swap(monkeypatch):
    sent = hotkey_cli(monkeypatch, CLASSES)

    result = runner.invoke(app, ["project", "set-hotkey", PROJECT_ID, "Bus", "1"])

    assert result.exit_code == 0, result.stdout
    assert sent == [{2: "1"}]
    assert result.stdout.splitlines() == [
        "Bus (bbox): hotkey 1",
        "Car (bbox): hotkey 1 -> 3",
    ]


def test_set_hotkey_sends_any_key_to_the_server(monkeypatch):
    # No key check in the CLI: letters and combos go as typed; the server
    # checks and normalizes them as the web editor does.
    sent = hotkey_cli(monkeypatch, CLASSES)

    result = runner.invoke(app, ["project", "set-hotkey", PROJECT_ID, "Bus", "Shift+B"])
    four = runner.invoke(app, ["project", "set-hotkey", PROJECT_ID, "Bus", "four"])

    assert result.exit_code == 0, result.stdout
    assert four.exit_code == 0, four.stdout
    assert sent == [{2: "Shift+B"}, {2: "four"}]
    assert result.stdout.strip() == "Bus (bbox): hotkey Shift+B"


def test_set_hotkey_by_value_by_name_first_and_none_clears(monkeypatch):
    sent = hotkey_cli(monkeypatch, CLASSES)

    by_value = runner.invoke(app, ["project", "set-hotkey", PROJECT_ID, "2", "4"])
    # "7" is a class name here, so it is not read as value 7.
    by_name = runner.invoke(app, ["project", "set-hotkey", PROJECT_ID, "7", "5"])
    set_car = ["project", "set-hotkey", PROJECT_ID, "Car"]
    cleared = runner.invoke(app, [*set_car, "none", "--markup-type", "bbox"])
    as_json = runner.invoke(app, [*set_car, "6", "--markup-type", "polygon", "--json"])

    for result in (by_value, by_name, cleared, as_json):
        assert result.exit_code == 0, result.stdout
    assert sent == [{2: "4"}, {3: "5"}, {0: None}, {1: "6"}]
    assert cleared.stdout.strip() == "Car (bbox): no hotkey"
    assert json.loads(as_json.stdout)["class"]["hotkey"] == "6"
    assert json.loads(as_json.stdout)["swapped"] == []


def test_set_hotkey_with_an_ambiguous_name_exits_listing_the_candidates(monkeypatch):
    sent = hotkey_cli(monkeypatch, CLASSES)

    result = runner.invoke(app, ["project", "set-hotkey", PROJECT_ID, "Car", "4"])

    assert result.exit_code != 0
    assert "value 0 (bbox); value 1 (polygon)" in str(result.exception)
    assert sent == []


def test_set_hotkey_ambiguous_name_is_one_error_line_through_main(monkeypatch, capsys):
    # CliRunner turns any exception into exit 1; main() is what users run.
    sent = hotkey_cli(monkeypatch, CLASSES)
    argv = ["unitlab", "project", "set-hotkey", PROJECT_ID, "Car", "4"]
    monkeypatch.setattr("sys.argv", argv)

    with pytest.raises(SystemExit) as exited:
        main()

    assert exited.value.code == 1
    error = capsys.readouterr().err
    assert error.startswith("Error: 2 classes match name='Car'")
    assert "value 0 (bbox); value 1 (polygon)" in error
    assert error.count("\n") == 1 and "Traceback" not in error
    assert sent == []


def test_set_hotkey_reads_a_unicode_digit_class_as_a_name(monkeypatch):
    # "²".isdigit() is True but int("²") fails: it must be looked up by name.
    sent = hotkey_cli(monkeypatch, CLASSES)

    result = runner.invoke(app, ["project", "set-hotkey", PROJECT_ID, "²", "3"])

    assert isinstance(result.exception, ValueError)
    assert "No class of this Project matches name='²'" in str(result.exception)
    assert sent == []


def test_set_hotkey_reports_the_servers_swap_not_its_own_snapshot(monkeypatch):
    # After the CLI's GET someone moves key 1 from Car (bbox) to "7"; the
    # PATCH takes it from "7", so the CLI names "7", not Car.
    outputs = []
    for flags in ([], ["--json"]):
        hotkey_cli(monkeypatch, CLASSES, meanwhile={0: None, 3: "1"})
        args = ["project", "set-hotkey", PROJECT_ID, "Bus", "1", *flags]
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.stdout
        outputs.append(result.stdout)

    assert outputs[0].splitlines() == [
        "Bus (bbox): hotkey 1",
        "7 (point): hotkey 1 -> 3",
    ]
    as_json = json.loads(outputs[1])
    assert as_json["class"]["hotkey"] == "1"
    assert [(row["value"], row["hotkey"]) for row in as_json["swapped"]] == [(3, "3")]


def test_workflow_task_cli_serializes_and_summarizes_task_kind():
    task = WorkflowTask(
        id="branch-task-1",
        project_id="p1",
        stage_id="consensus",
        stage_type="review",
        status="consensus",
        task_status="new",
        priority=0,
        raw={},
        _client=object(),
        task_kind="consensus_branch",
    )

    value = _jsonable(task)
    assert value["task_kind"] == "consensus_branch"
    assert "task_kind=consensus_branch" in _summary(value)


def test_workflow_reject_cli_passes_repeated_categories(monkeypatch):
    calls = []

    class Task:
        def reject(self, **kwargs):
            calls.append(kwargs)
            return {"id": "t1"}

    client = SimpleNamespace(get_workflow_task=lambda _task_id: Task())
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    task_id = "11111111-1111-1111-1111-111111111111"

    result = runner.invoke(
        app,
        [
            "workflow",
            "reject",
            task_id,
            "--category",
            "Bad mask",
            "--category",
            "Overlap",
            "--reason",
            "Left edge",
        ],
    )
    assert result.exit_code == 0, result.stdout
    plain = runner.invoke(app, ["workflow", "reject", task_id])
    assert plain.exit_code == 0, plain.stdout
    assert calls == [
        {"reason": "Left edge", "comment": "", "categories": ["Bad mask", "Overlap"]},
        {"reason": "", "comment": "", "categories": None},
    ]


def test_dataset_list_only_lists_datasets(monkeypatch):
    class Datasets:
        @staticmethod
        def list():
            return [{"pk": "dataset-1"}]

    client = type("Client", (), {"datasets": Datasets()})()
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)

    result = runner.invoke(app, ["dataset", "list"])
    assert result.exit_code == 0
    assert "dataset-1" in result.stdout

    duplicate = runner.invoke(app, ["dataset", "list", "--kind", "releases"])
    assert duplicate.exit_code != 0


def test_project_attach_passes_publish_unpublished(monkeypatch):
    calls = []
    result = SimpleNamespace(
        data_item_ids=[],
        batch_queue_id=None,
        created_count=0,
        unassigned_count=0,
        already_attached_count=0,
        resolved_asset_count=0,
        attachment_ids=[],
        data_group_ids=[],
        project_dataset_version_number=None,
        skipped_datasets=[{"dataset_id": "d2", "name": "Bikes"}],
        published_datasets=[],
        skipped_files={"in_trash": 1, "missing_in_bucket": 0},
    )
    project = SimpleNamespace(attach=lambda **kwargs: calls.append(kwargs) or result)
    projects = SimpleNamespace(get=lambda _pk: project)
    client = SimpleNamespace(projects=projects)
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    project_id = "00000000-0000-0000-0000-000000000001"
    dataset_id = "00000000-0000-0000-0000-000000000002"

    default = runner.invoke(
        app, ["project", "attach", project_id, "--dataset", dataset_id, "--json"]
    )
    opted = runner.invoke(
        app,
        [
            "project",
            "attach",
            project_id,
            "--dataset",
            dataset_id,
            "--publish-unpublished",
        ],
    )

    assert default.exit_code == 0, default.stdout
    assert opted.exit_code == 0, opted.stdout
    assert [call["publish_unpublished"] for call in calls] == [False, True]
    output = json.loads(default.stdout)
    assert output["skipped_datasets"][0]["name"] == "Bikes"
    assert output["skipped_files"] == {"in_trash": 1, "missing_in_bucket": 0}


def test_dataset_remove_assets_sends_every_asset(monkeypatch):
    calls = []
    dataset = SimpleNamespace(
        remove_assets=lambda ids: calls.append(ids) or {"removed": 2, "skipped": 0}
    )
    client = SimpleNamespace(datasets=SimpleNamespace(get=lambda _pk: dataset))
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    first = "00000000-0000-0000-0000-000000000001"
    second = "00000000-0000-0000-0000-000000000002"

    command = ["dataset", "remove-assets", first, "--asset", first, "--asset", second]
    result = runner.invoke(app, [*command, "--json"])
    missing = runner.invoke(app, ["dataset", "remove-assets", first])

    assert result.exit_code == 0, result.stdout
    assert calls == [[first, second]]
    assert json.loads(result.stdout) == {"removed": 2, "skipped": 0}
    assert missing.exit_code != 0


def test_json_output_uses_public_resource_names():
    project = Project(
        id="project-1",
        name="Review",
        raw={"pk": "project-1", "backend_only": True},
        _client=object(),
    )
    output = _jsonable(project)
    assert output["id"] == "project-1"
    assert output["name"] == "Review"
    assert output["data_item_count"] == 0
    assert "pk" not in output
    assert "backend_only" not in output


def test_project_data_unit_uses_project_scope(monkeypatch):
    calls = []
    client = type(
        "Client",
        (),
        {
            "get_data_unit": lambda self, project_id, unit_id: (
                calls.append((project_id, unit_id)) or {"id": unit_id}
            ),
        },
    )()
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    project_id = "00000000-0000-0000-0000-000000000001"
    unit_id = "00000000-0000-0000-0000-000000000002"

    result = runner.invoke(
        app,
        ["project", "data-unit", project_id, unit_id, "--json"],
    )

    assert result.exit_code == 0
    assert calls == [(project_id, unit_id)]
    assert unit_id in result.stdout


def test_project_upload_exits_nonzero_on_partial_failure(monkeypatch, tmp_path):
    calls = []
    batch = type(
        "Batch",
        (),
        {
            "total": 2,
            "uploaded": 1,
            "failed": [object()],
            "batch_queue_id": "queue-1",
        },
    )()
    project = type(
        "Project",
        (),
        {"upload": lambda self, *args, **kwargs: calls.append((args, kwargs)) or batch},
    )()
    projects = type("Projects", (), {"get": lambda self, _project_id: project})()
    client = type("Client", (), {"projects": projects})()
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)

    result = runner.invoke(
        app,
        [
            "project",
            "upload",
            "00000000-0000-0000-0000-000000000001",
            "--directory",
            str(tmp_path),
            "--json",
        ],
    )
    assert result.exit_code == 1
    assert '"failed": 1' in result.stdout
    assert "data_type" not in calls[0][1]
    assert "show_progress" not in calls[0][1]


def test_project_upload_benchmark_flag_marks_and_reports(monkeypatch, tmp_path):
    calls = []
    counts = {"created": 2, "existing": 1, "deferred": 0, "skipped_by_reason": {}}
    batch = SimpleNamespace(
        total=3, uploaded=3, failed=[], batch_queue_id="queue-1", benchmarks=counts
    )
    project = SimpleNamespace(
        upload=lambda source, **kwargs: calls.append(kwargs) or batch
    )
    monkeypatch.setattr(
        "unitlab.cli.get_client",
        lambda _api_key: SimpleNamespace(
            projects=SimpleNamespace(get=lambda _project_id: project)
        ),
    )
    args = ["project", "upload", "00000000-0000-0000-0000-000000000001"]
    args += ["--source", str(tmp_path), "--benchmark"]

    as_json = runner.invoke(app, [*args, "--json"])
    as_text = runner.invoke(app, args)

    assert (as_json.exit_code, as_text.exit_code) == (0, 0)
    assert calls == [{"fps": 1.0, "benchmark": True}] * 2
    assert json.loads(as_json.stdout)["benchmarks"] == counts
    assert "Benchmarks: 2 created, 1 existing" in as_text.stdout


def test_project_upload_warns_and_fails_when_marking_fails(monkeypatch, tmp_path):
    counts = {
        "created": 0,
        "existing": 0,
        "deferred": 0,
        "skipped_by_reason": {},
        "error": "This Unitlab server cannot mark benchmarks yet.",
        "unmarked_ids": ["item-1", "item-2"],
    }
    batch = SimpleNamespace(
        total=2, uploaded=2, failed=[], batch_queue_id="queue-1", benchmarks=counts
    )
    project = SimpleNamespace(upload=lambda source, **kwargs: batch)
    monkeypatch.setattr(
        "unitlab.cli.get_client",
        lambda _api_key: SimpleNamespace(
            projects=SimpleNamespace(get=lambda _project_id: project)
        ),
    )
    args = ["project", "upload", "00000000-0000-0000-0000-000000000001"]
    args += ["--source", str(tmp_path), "--benchmark"]

    as_json = runner.invoke(app, [*args, "--json"])
    as_text = runner.invoke(app, args)

    assert (as_json.exit_code, as_text.exit_code) == (1, 1)
    assert json.loads(as_json.stdout)["benchmarks"]["unmarked_ids"] == [
        "item-1",
        "item-2",
    ]
    for result in (as_json, as_text):
        assert "2 uploaded items were not marked as benchmarks" in result.stderr
        assert "cannot mark benchmarks yet. They are in Batch Queue queue-1" in (
            result.stderr
        )


def test_assets_cli_supports_custom_metadata(monkeypatch, tmp_path):
    calls = []
    metadata = {"region": "CA-BC", "camera": {"settings": ["night"]}}
    metadata_file = tmp_path / "metadata.json"
    metadata_file.write_text(json.dumps(metadata))
    asset = SimpleNamespace(
        id="asset-1",
        file_name="image.png",
        data_type="image",
        folder_id="folder-1",
        custom_metadata=metadata,
    )
    upload = SimpleNamespace(
        folder_id="folder-1",
        folder_name="Regional",
        uploaded=1,
        failed=[],
        assets=[asset],
    )

    class Assets:
        @staticmethod
        def upload(source, **kwargs):
            calls.append(("upload", source, kwargs))
            return upload

        @staticmethod
        def set_custom_metadata(asset_id, custom_metadata):
            calls.append(("set", asset_id, custom_metadata))
            return asset

    monkeypatch.setattr(
        "unitlab.cli.get_client",
        lambda _api_key: SimpleNamespace(assets=Assets()),
    )

    upload_result = runner.invoke(
        app,
        [
            "assets",
            "upload",
            str(tmp_path),
            "--custom-metadata-file",
            str(metadata_file),
            "--json",
        ],
    )
    set_result = runner.invoke(
        app,
        [
            "assets",
            "set-metadata",
            "00000000-0000-0000-0000-000000000001",
            "--custom-metadata-file",
            str(metadata_file),
            "--json",
        ],
    )

    assert upload_result.exit_code == 0
    assert set_result.exit_code == 0
    assert calls[0][2]["custom_metadata"] == metadata
    assert "data_type" not in calls[0][2]
    assert calls[1] == (
        "set",
        "00000000-0000-0000-0000-000000000001",
        metadata,
    )
    assert '"custom_metadata"' in upload_result.stdout
    assert '"custom_metadata"' in set_result.stdout


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("{", "must be valid JSON"),
        ("[]", "must be a JSON object or null"),
    ],
)
def test_assets_cli_rejects_non_object_custom_metadata(
    monkeypatch,
    tmp_path,
    value,
    message,
):
    monkeypatch.setattr(
        "unitlab.cli.get_client",
        lambda _api_key: pytest.fail("invalid metadata reached the SDK"),
    )

    result = runner.invoke(
        app,
        [
            "assets",
            "upload",
            str(tmp_path),
            "--custom-metadata",
            value,
        ],
    )

    assert result.exit_code != 0
    assert message in result.output


@pytest.mark.parametrize("command", ["upload", "set-metadata"])
def test_assets_cli_custom_metadata_options_are_mutually_exclusive(
    monkeypatch,
    tmp_path,
    command,
):
    monkeypatch.setattr(
        "unitlab.cli.get_client",
        lambda _api_key: pytest.fail("invalid metadata reached the SDK"),
    )
    metadata_file = tmp_path / "metadata.json"
    metadata_file.write_text("{}")
    target = (
        str(tmp_path) if command == "upload" else "00000000-0000-0000-0000-000000000001"
    )

    result = runner.invoke(
        app,
        [
            "assets",
            command,
            target,
            "--custom-metadata",
            "{}",
            "--custom-metadata-file",
            str(metadata_file),
        ],
    )

    assert result.exit_code != 0
    assert "not both" in result.output


def test_assets_set_metadata_requires_inline_or_file(monkeypatch):
    monkeypatch.setattr(
        "unitlab.cli.get_client",
        lambda _api_key: pytest.fail("missing metadata reached the SDK"),
    )

    result = runner.invoke(
        app,
        [
            "assets",
            "set-metadata",
            "00000000-0000-0000-0000-000000000001",
        ],
    )

    assert result.exit_code != 0
    assert "Provide --custom-metadata or --custom-metadata-file" in result.output


def test_assets_set_metadata_accepts_null(monkeypatch):
    calls = []
    asset = SimpleNamespace(
        id="asset-1",
        file_name="image.png",
        custom_metadata=None,
    )

    class Assets:
        @staticmethod
        def set_custom_metadata(asset_id, custom_metadata):
            calls.append((asset_id, custom_metadata))
            return asset

    monkeypatch.setattr(
        "unitlab.cli.get_client",
        lambda _api_key: SimpleNamespace(assets=Assets()),
    )

    result = runner.invoke(
        app,
        [
            "assets",
            "set-metadata",
            "00000000-0000-0000-0000-000000000001",
            "--custom-metadata",
            "null",
            "--json",
        ],
    )

    assert result.exit_code == 0
    assert calls == [("00000000-0000-0000-0000-000000000001", None)]
    assert '"custom_metadata": null' in result.stdout


def test_ontology_list_passes_supported_filters(monkeypatch):
    calls = []

    class Ontologies:
        @staticmethod
        def list(**filters):
            calls.append(filters)
            return []

    client = type("Client", (), {"ontologies": Ontologies()})()
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)

    result = runner.invoke(
        app,
        [
            "ontology",
            "list",
            "--title-eq",
            "Cats",
            "--title-like",
            "Cat",
            "--description-eq",
            "Labels",
            "--description-like",
            "Lab",
            "--created-before",
            "2026-01-01",
            "--created-after",
            "2025-01-01",
            "--edited-before",
            "2026-02-01",
            "--edited-after",
            "2025-02-01",
        ],
    )

    assert result.exit_code == 0
    assert calls == [
        {
            "title_eq": "Cats",
            "title_like": "Cat",
            "desc_eq": "Labels",
            "desc_like": "Lab",
            "created_before": "2026-01-01",
            "created_after": "2025-01-01",
            "edited_before": "2026-02-01",
            "edited_after": "2025-02-01",
        }
    ]


def test_folder_list_defaults_to_all_and_parent_scopes(monkeypatch):
    calls = []

    class Assets:
        @staticmethod
        def all_folders():
            calls.append("all")
            return ["all-folders"]

        @staticmethod
        def folders(*, parent):
            calls.append(parent)
            return ["child-folders"]

    client = type("Client", (), {"assets": Assets()})()
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)

    result = runner.invoke(app, ["folders", "list"])
    assert result.exit_code == 0
    assert "all-folders" in result.stdout

    parent_id = "00000000-0000-0000-0000-000000000001"
    result = runner.invoke(
        app,
        ["folders", "list", "--parent", parent_id],
    )
    assert result.exit_code == 0
    assert "child-folders" in result.stdout
    assert calls == ["all", parent_id]

    help_result = runner.invoke(app, ["folders", "list", "--help"])
    assert help_result.exit_code == 0
    assert "--all" not in help_result.stdout

    folders_help = runner.invoke(app, ["folders", "--help"])
    assert folders_help.exit_code == 0
    assert "Asset folder" not in folders_help.stdout

    assets_help = runner.invoke(app, ["assets", "--help"])
    assert assets_help.exit_code == 0
    assert "folder" not in assets_help.stdout.lower()


def test_release_annotation_download_passes_destination(monkeypatch, tmp_path):
    calls = []

    class Release:
        @staticmethod
        def download(split, *, dest):
            calls.append((split, dest))
            return str(dest / "release.zip")

    releases = SimpleNamespace(get=lambda _release_id: Release())
    monkeypatch.setattr(
        "unitlab.cli.get_client",
        lambda _api_key: SimpleNamespace(releases=releases),
    )
    release_id = "00000000-0000-0000-0000-000000000001"
    destination = tmp_path / "annotations"

    result = runner.invoke(
        app,
        [
            "release",
            "download",
            release_id,
            "--split-type",
            "train",
            "--dest",
            str(destination),
        ],
    )

    assert result.exit_code == 0
    assert calls == [("train", destination)]
    assert result.stdout.strip() == str(destination / "release.zip")


def test_release_create_returns_immediately_unless_wait_is_requested(monkeypatch):
    calls = []

    def create(_project, **kwargs):
        calls.append((kwargs["wait"], kwargs["timeout"]))
        return {"id": "r1", "status": "pending"}

    client = SimpleNamespace(
        projects=SimpleNamespace(get=lambda project_id: project_id),
        releases=SimpleNamespace(create=create),
    )
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    command = ["release", "create", "00000000-0000-0000-0000-000000000001"]

    default = runner.invoke(app, command)
    waited = runner.invoke(app, [*command, "--wait", "--timeout", "30"])

    assert (default.exit_code, waited.exit_code) == (0, 0)
    assert "status: pending" in default.stdout
    assert calls == [(False, 7200), (True, 30)]


def test_release_create_passes_completed_only(monkeypatch):
    sent = []
    client = SimpleNamespace(
        projects=SimpleNamespace(get=lambda project_id: project_id),
        releases=SimpleNamespace(
            create=lambda _project, **kwargs: (
                sent.append(kwargs["completed_only"])
                or {"id": "r1", "status": "pending"}
            )
        ),
    )
    monkeypatch.setattr("unitlab.cli.get_client", lambda _api_key: client)
    command = ["release", "create", "00000000-0000-0000-0000-000000000001"]

    every = runner.invoke(app, command)
    complete = runner.invoke(app, [*command, "--completed-only"])

    assert (every.exit_code, complete.exit_code) == (0, 0)
    assert sent == [False, True]


def test_release_wait_waits_on_the_fetched_release(monkeypatch):
    calls = []

    class Release:
        @staticmethod
        def wait(**kwargs):
            calls.append(kwargs)
            return {"id": "r1", "status": "ready"}

    def get(release_id):
        calls.append(release_id)
        return Release()

    monkeypatch.setattr(
        "unitlab.cli.get_client",
        lambda _api_key: SimpleNamespace(releases=SimpleNamespace(get=get)),
    )
    release_id = "00000000-0000-0000-0000-000000000001"

    result = runner.invoke(app, ["release", "wait", release_id, "--timeout", "30"])

    assert result.exit_code == 0
    assert calls == [release_id, {"timeout": 30}]
    assert "status: ready" in result.stdout


def test_console_entrypoint_prints_concise_sdk_errors(monkeypatch, capsys):
    def fail():
        raise UnitlabError("Actionable failure")

    monkeypatch.setattr("unitlab.cli.app", fail)
    with pytest.raises(SystemExit) as exited:
        main()

    assert exited.value.code == 1
    assert capsys.readouterr().err == "Error: Actionable failure\n"
