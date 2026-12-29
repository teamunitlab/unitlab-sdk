<p align="center">
    <br>
        <img src="https://unitlab-storage.s3.us-east-2.amazonaws.com/Logo.png" width="400"/>
    <br>
<p>

<p align="center">
    <a href="https://pypi.org/project/unitlab/">
        <img alt="PyPI" src="https://img.shields.io/pypi/v/unitlab">
    </a>
    <a href="https://pypi.org/project/unitlab/">
        <img alt="Python" src="https://img.shields.io/pypi/pyversions/unitlab">
    </a>
    <a href="https://github.com/teamunitlab/unitlab-sdk">
        <img alt="Downloads" src="https://img.shields.io/pypi/dm/unitlab">
    </a>
    <a href="https://github.com/teamunitlab/unitlab-sdk/blob/main/LICENSE.md">
        <img alt="License" src="https://img.shields.io/pypi/l/unitlab">
    </a>
</p>

[Unitlab.ai](https://unitlab.ai/) is an AI-driven data annotation platform that automates the collection of raw data, facilitating collaboration with human annotators to produce highly accurate labels for your machine learning models. With our service, you can optimize work efficiency, improve data quality, and reduce costs.

![](https://unitlab-storage.s3.us-east-2.amazonaws.com/unitlab.png)

# Unitlab Python SDK

Native Python and CLI access to Unitlab projects, Ontologies, Assets, datasets,
published versions, Batch Queues, Releases, cloud storage, and multimodal Data
Groups and Workflow Tasks.

## Install

```bash
pip install --upgrade unitlab
```

Python 3.10 or newer is required.

## What's new in 3.2.2

- Class hotkeys: `project.classes()`, `set_class_hotkey(s)`, CLI
  `project classes` and `project set-hotkey`. Any key the web editor takes;
  a class that holds the key swaps with yours.
- YOLO label zips (detect, segment, pose, OBB, classify) in
  `annotation_imports.create`. `commit()` now skips files the project lacks
  or that several items match, and lists them (`skipped_media`);
  `allow_partial=False` or CLI `--strict` keeps the old strict rule.
- "Preview is outdated": `ConflictError.changes` names what changed after a
  label preview; `batch.refresh()`, then `commit()`.
- Upload with labels in one step: `project.upload(path, labels=...)`,
  `LabelsNotImportedError`, CLI `project upload --labels` and
  `project import-labels`.
- Releases: CLI `release create --completed-only`; a Release written into
  your cloud storage folder (`cloud_storage=`, `path=`,
  `project.release_folders()`, CLI `release folders`); `release.retry()`,
  `release.update()`, `release.delete()`; `download_files` on a YOLO Release
  lays out a folder ready for `yolo train`.
- Release clone is not part of the SDK: clone a Release in the web app or
  through MCP.
- Members and assignment by email: `client.members.list()`,
  `task.assign("annotator@example.com")`, `workflow.assign_tasks(ids, email)`, CLI
  `members list` and `workflow assign --user`.
- Data page filters and bulk actions: new `data_units()` filters,
  `update_items()`, `delete_items()`, CLI `project items`.
- Save one item's labels in any stage: `task.save_annotations()` and
  `project.save_annotations()`, with optional `expected_revision`.
- Reject categories: `task.reject(categories=[...])`, CLI `--category`.
- Edit log: `project.edit_log()`, CLI `project edit-log`.
- Statistics: `client.statistics` (overview, trend, people, projects, me,
  catalog, `all_time=True`), CLI `unitlab statistics`.

## Authenticate

Create an API key in Workspace settings, then use environment variables:

```bash
export UNITLAB_API_KEY="YOUR_API_KEY"
export UNITLAB_API_URL="https://api.unitlab.ai"  # optional
```

Or configure the CLI once:

```bash
unitlab configure --api-key YOUR_API_KEY
unitlab configure --api-url https://api.unitlab.ai
```

You can also pass both values directly:

```python
from unitlab import UnitlabClient

client = UnitlabClient(
    api_key="YOUR_API_KEY",
    api_url="https://api.unitlab.ai",
)
```


### 1. Upload multimodal data to a project

```python
from unitlab import UnitlabClient

client = UnitlabClient()
project = client.projects.create("Medical review")
batch = project.upload("./multimodal-data")
status = batch.wait()

print(batch.uploaded, batch.batch_queue_id)
```

The directory may mix images, video, audio, text, PDFs, DICOM, NIfTI, and NRRD.
One call creates one Batch Queue. Call `batch.wait()` when the next operation
depends on server-side processing. Lidar scenes are uploaded with
`generic_type="pointcloud"`; see [Lidar scenes](#lidar-scenes).

### 2. Curate in Assets, publish a dataset, and attach it

```python
from unitlab import UnitlabClient

client = UnitlabClient()
project = client.projects.create("Quality review")

uploaded = client.assets.upload(
    "./multimodal-data",
    folder="Raw data",
    tags=["incoming"],
)

dataset = client.datasets.create(
    "Review set",
    folder_ids=[uploaded.folder_id],
)
version = dataset.publish_version("Initial snapshot")

attached = client.attach_dataset(
    project,
    dataset,
    version=version.version_number,
)

print(attached.created_count)
```

Datasets are version-first. Editing a dataset creates Unpublished changes;
`publish_version()` freezes a version, and projects attach that published snapshot.
A folder given to `create()` or `add_sources()` is followed: files added to it
later join the draft, files moved out or trashed leave it, and each file keeps
its sub-folder path. `remove_assets()` takes files out of the draft only; a
followed folder does not bring them back until they are added again with
`add_sources()`. Published versions never change.

### 3. Import existing cloud data

```python
from unitlab import UnitlabClient

client = UnitlabClient()
project = client.projects.create("Cloud review")
storage = next(
    item for item in client.cloud_storages.list() if item.name == "Production data"
)

batch = project.import_cloud(
    storage,
    ["incoming/study-001/"],
)
status = batch.wait()

print(batch.batch_queue_id)
```

Directory paths end in `/`. Cloud credentials are never returned through the
SDK; list and browse responses expose only safe storage metadata.

## Resource handles

Namespace entrypoints return typed resource handles:

```python
project = client.projects.get("PROJECT_ID")
projects = client.projects.list()
dataset = client.datasets.get("DATASET_ID")
datasets = client.datasets.list()
folder = client.assets.folder("FOLDER_ID")
folders = client.assets.folders()
```

### Ontologies

```python
from unitlab import OntologyStructure, RadioAttribute, Shape

structure = OntologyStructure()
cat = structure.add_object("Cat", Shape.BOUNDING_BOX)
colour = cat.add_attribute(RadioAttribute, "Colour", required=True)
colour.add_option("Black")
colour.add_option("White")

ontology = client.ontologies.create("Cat labels", structure=structure)
project = client.projects.create(
    "Cat review",
    ontology_hash=ontology.id,
)
```

Use `client.ontologies.get()`, `client.ontologies.list()`, and
`ontology.save()` for the rest of the Ontology lifecycle. Project attachment
copies the Workspace Ontology so Unitlab can preserve project-specific version
history.

### Class hotkeys

A hotkey is the key that picks a class in the annotation editor. It belongs to
the project, not to the Ontology, so read and set it on the project. Classes
are identified by `value` (unique in the project); a name can be shared by
several classes of different markup types.

```python
project = client.projects.get("PROJECT_ID")
for cls in project.classes():
    print(cls.value, cls.name, cls.markup_type, cls.hotkey)  # "1", "b", "shift+b", None

# One request, all or nothing: by name, value or ProjectClass; None clears.
project.set_class_hotkeys({"Person": "p", "Bus": 2, 5: None})
car_polygon = project.get_class(name="Car", markup_type="polygon")
project.set_class_hotkey(car_polygon, "shift+c")
```

Keys are the ones the web editor takes: a letter or digit, Esc, Enter, Space,
Backspace, Delete or an arrow key (`"escape"`, `"up"`, ...), with Ctrl/Cmd,
Alt or Shift if you like (`"ctrl+alt+x"`). Tab, Ctrl/Cmd+C, Ctrl/Cmd+A and
browser shortcuts are refused. A server that does not have any-key class
shortcuts yet takes only the digits 1-9 and refuses other keys with
`invalid_hotkey`. `hotkey` reads back in the server's form
(`"shift+b"`, `"mod+3"` for Ctrl/Cmd+3). A name that matches several classes
raises `ValueError` listing their values and markup types. Classes are set in
the order you give, each as in the web editor: a class that holds the key
takes your class's old key (or none). The list `set_class_hotkeys` returns
says so in `.swapped` (`[{"class": 0, "from": "1", "to": "3"}]`: class 0 gave
key 1 away and now has 3). When a class takes a key an editor tool uses, the
web editor also gives that tool a new key for the project; pass the same with
`tool_hotkeys={"boundingBox": "3"}` (`""` = no key, `None` = the default) if
you need it, otherwise the class key wins over the tool in the editor. The
server checks every key and answers a `ValidationError` with a `code` such as
`invalid_hotkey`, `duplicate_hotkey` or `unknown_class`. Reading needs an API
key with View ontology; setting needs Manage classes, plus View ontology when
you name classes by name (the SDK reads the list first) and for every
`unitlab project set-hotkey`.

```bash
unitlab project classes PROJECT_ID
unitlab project set-hotkey PROJECT_ID Car b --markup-type bbox
unitlab project set-hotkey PROJECT_ID Bus shift+2
unitlab project set-hotkey PROJECT_ID 5 none    # 5 = class value when no class is named "5"
```

### Projects and Batch Queues

```python
projects = client.projects.list()
project = client.projects.get("PROJECT_ID")
project = client.projects.create("Road scenes")

batch = project.upload("./data", fps=2.0)
tiled_batch = project.upload("./maps")

status = batch.status()
status = batch.wait(timeout=1800)

queues = project.batch_queues()
queue = project.batch_queue(batch.batch_queue_id)
items = queue.data()
status = queue.wait()
```

`ProcessingStatus` exposes `total`, `completed`, `processing`, and `failed`.
Completion means `processing == 0`; a completed Batch Queue may still report
individual failures.

GeoTIFF and whole-slide files are detected automatically. Large tiled files
upload directly to storage in bounded parts. Tiled processing can take hours,
so use a longer timeout such as `batch.wait(timeout=25200)` when the next
operation depends on the generated COG/DZI derivative.

Video, medical (NIfTI, NRRD, DICOM), audio and PDF files larger than 64 MiB
also upload directly to storage, up to 500 MiB each; smaller ones keep the
ordinary upload. A large medical file becomes one volume on its own and is not
grouped with other files of the batch into a series. When the server says it
takes direct uploads, files of up to 100 MiB also go straight to storage (the
server checks them as it checks the ordinary upload) and images above 64 MiB
take the large-file route; a file whose direct upload fails is sent the
ordinary way.

DICOM files named without a usable extension (`IM00001`, or a UID) are found by
their content when a folder is uploaded and are sent as medical; nothing needs
to be renamed.

### Lidar scenes

A lidar scene is one item whatever it is made of. It is uploaded only when the
type is named; without it `.pcd`, `.ply`, `.bin` and scene `.zip` files are
skipped. The workspace needs lidar scenes enabled.

```python
from unitlab import detect_scenes

# Look first: what would be uploaded, nothing is sent.
for scene in detect_scenes("./recordings").scenes:
    print(scene.name, scene.frame_count, scene.point_sensors, scene.cameras)

batch = project.upload("./recordings", generic_type="pointcloud")
batch.wait()

for item_id in batch.data_item_ids:
    status = project.scene_status(item_id)
    print(status.status, status.frame_count, status.error)

project.retry_scene(item_id)  # a failed scene, about a minute after it failed
```

What `source` may be:

- One file: a `.pcd`, `.ply` or `.bin` cloud, or a `.zip` that contains such
  frames or a `scene.json`. Any other `.zip` is refused.
- A folder with a `scene.json`, or with the point clouds of one sensor
  (`drive_01/lidar/000.pcd`, ...). Image folders whose file names match the
  frames become its cameras (`drive_01/cam_front/000.jpg`).
- A folder with one subfolder per sensor that share file names. This is read as
  one scene with several sensors; pass `split_sensor_folders=True` when each
  folder is a recording of its own.
- A folder that holds several such scenes: each one is uploaded as its own
  item. Scene files left over in the folder are one scene each.
- A nuScenes dataset (the folder with `samples/` and `v1.0-*/`): one scene per
  recording, key frames only, with the calibration taken from its tables.

Other files in the folder are not uploaded by this call; upload the folder once
more without the type for ordinary media. A scene is limited to 20 GiB and
1,000 frames, and one data unit is used per frame.

`batch.wait()` covers scenes like any other upload. A failed scene is not in
`project.data_units()`; find it in the Batch Queue (`queue.data()`) and ask
`project.scene_status(item_id)` for the reason.

Scenes go into Assets the same way, and the existing Asset methods apply:

```python
result = client.assets.upload(
    "./recordings", generic_type="pointcloud", folder="Lidar"
)
asset = result.assets[0]
status = asset.wait()          # status.frame_count, status.error
asset.retry()                  # a failed scene
asset = client.assets.asset("ASSET_ID")  # a handle by ID, for status and retry
```

`release.download_files()` writes a scene that was uploaded as a folder under
`<item file name>/` with the paths it was uploaded with.

### Data Units and project lifecycle

```python
project.update(name="Road review v2", description="Second collection")

units = project.data_units(data_type="image", status="annotate")
unit = client.get_data_unit(project.id, units[0].id)

for unit in units:
    print(unit.kind, unit.name, unit.status)
```

A loose file is one `datasource` Data Unit. A Data Group is one `group` Data
Unit whose `items` contain its tile summaries; member files are not duplicated
in the top-level list. `project.delete()` soft-deletes the Project and schedules
the existing backend cleanup.

### Item filters and bulk actions

`data_units()` also takes the web Data page's filters, and `update_items()`
changes many units at once, as the page's action bar does. The server answers
as the API key's creator sees the Data page: a key made by an annotator lists
the items their workflow stages give them. A Data Group is one unit (it
matches when one of its files does, and an action changes all of its files).

```python
night = project.data_units(tag="night", classes=[0, 3], invalid=True)
mine = project.data_units(annotators=["annotator@example.com"], issues="unsolved")
like_it = project.data_units(similar_to=night[0])        # nearest first
in_folder = project.data_units(folder="/Road review/day/")

project.update_items(night, add_tags=["recheck"], priority=10)
project.update_items({"tag": "blurry"}, archive=True)    # what that filter lists
project.update_items({"archived": True, "tag": "blurry"}, archive=False)
project.update_items(night, folder="/Road review/recheck/", remove_tags=["night"])

project.delete_items(units, confirm=True)                # for good, with labels
```

- Filters: `classes` (class values) and `properties` (`"c0.p1.o2"`, item
  properties `"ip5.o1"`) match any of their values; `tag` takes one name;
  `annotators`/`reviewers` take member ids, `Member` objects or emails;
  `issues` is `"unsolved"` or `"solved"`; `invalid`, `unassigned` and
  `archived` are flags (archived units are listed only with `archived=True`).
  `folder` lists the folder's own items, and its sub-folders' too once another
  Data page filter is given. `upload_session_id` is `batch_queue`;
  `parent_file_id` lists the rows of one tabular or text file.
- `update_items(units, ...)` takes `DataUnit`s or ids (up to 10,000), or a dict
  of `data_units()` filters. Each change is one request, archiving last; with
  several changes a filter is listed once, so every change acts on the same
  units. It returns the server's answer per action (`units`, `not_found`,
  `updated`). The key's creator must still be a member whose role holds
  Manage data, and only units their Data page lists change (others come back
  in `not_found`).
- `folder` moves follow the web: never to "/", only inside the units' dataset
  folder.
- `delete_items(units, confirm=True)` deletes units and their annotations,
  100 per request, each sent again until only failures are left (a request
  works about 20 seconds); without `confirm=True` it raises `ValueError` and
  sends nothing. Archiving is the reversible way.
- Under `invalid`, `unassigned` and `archived` a Data Group is listed (and
  changed) only when one of its files has that flag; `archived=True` also
  lists groups whose every file is archived, so they can be brought back.
- A server older than 3.2.2 ignores the new filters: `data_units()` then
  raises `UnitlabError` with code `item_filters_unsupported` instead of
  returning every unit. A key whose creator has left the workspace stops
  working (`PermissionDeniedError`); create a new key.
- A tag removed (or added) here follows the item's next save in the editor,
  which sets the item's tags to the ones it saves, as on the web.

### Assets and folders

```python
folders = client.assets.folders()
folder = client.assets.create_folder("Raw data")
children = folder.children()
every_folder = client.assets.all_folders()
items = folder.list_items()

result = client.assets.upload("./images", folder_id=folder.id, tags=["train"])
asset = result.assets[0]

tiled = client.assets.upload(
    "./slides",
    folder_id=folder.id,
)
tiled.assets[0].wait()

cloud_folder = client.assets.create_cloud_folder(
    "Incoming",
    "CLOUD_STORAGE_ID",
    prefix="incoming/",
)
cloud_folder.sync_cloud()  # Tiled files are registered as processing Assets.
```

`sync_cloud()` returns `registered`, `folders`, `skipped`, `skipped_in_trash`
and `missing`. Files you put in library Trash are not added back by a sync.
Files the bucket no longer lists stay in the library but are left out of
dataset drafts, new versions and attach until a later sync finds them again.

### Datasets and published versions

```python
dataset = client.datasets.create(
    "Training set",
    folder_ids=["FOLDER_ID"],
)

dataset.add_sources(asset_ids=["ASSET_ID"])
dataset.remove_assets(["OTHER_ASSET_ID"])  # Draft only, like the web app.
changes = dataset.unpublished_changes()
version = dataset.publish_version("Added edge cases")
versions = dataset.versions()
items = dataset.list_items(version=version.version_number)
```

In folder and Dataset item lists, `file_name` is the stored name, the one
releases use; match files by it. `uploaded_name` is the name shown in the web
app. They differ for files uploaded to a project (`a91f...3c.jpg` and
`cat.jpg`) and are the same for files uploaded to the library.

### Workflow Tasks

```python
workflow = project.workflow
annotate = workflow.get_stage(name="Annotate")

for task in annotate.get_tasks():
    task.assign("annotator@example.com")  # an email, a member id or a Member
    task.submit()
```

Find who can be given work: the members the web's assignee picker offers
(needs Manage data), in name order:

```python
for member in client.members.list(role="Annotator"):  # also search="ann"
    print(member.email, member.can_annotate, member.can_review, member.invited)

workflow.assign_tasks([task.id for task in annotate.get_tasks()], "annotator@example.com")
```

An email is matched in any case, its exact case first. One that names no
current member of the workspace raises `ValidationError` (code
`unknown_member`), whatever the reason; one several members have only in other
letter cases raises code `ambiguous_member` (send its exact case). A member the
task's stage does not take is refused by `task.assign()` and skipped by
`assign_tasks()` (`skipped_count`). `user_id=` keeps working on both. A server
too old to assign by email raises `UnitlabError` (code
`assign_by_email_unsupported`): pass the member's id there.

Review Tasks provide `approve()` and `reject()`. Managers can use `move()` for
a direct stage override and `get_timeline()` to inspect Task history.

A reject can name the project's reject categories (project Settings), in any
case; an unknown name raises `ValidationError` listing the project's names:

```python
task.reject(categories=["Bad mask", "Missed object"], reason="Check the left edge")
```

```bash
unitlab workflow reject TASK_ID --category "Bad mask" --category "Missed object" --reason "Check the left edge"
```

#### Save labels in any stage

A script can overwrite one item's labels in any stage (Annotate, Review,
Complete, ...), from a task or from a data unit. Each save creates a new
version: it overwrites the item's current labels, and earlier versions stay
in the item's history. It is saved as the API key's creator (shown as an API
save in the Edit log) and nothing checks whether someone holds the task: that
is the script's responsibility.

```python
[item] = task.get_annotations()                      # UUEF, any stage
document = item.document
document["labels"].append(new_label)
task.save_annotations(item, document)                # new latest version

unit = project.data_units(tag="recheck")[0]
project.save_annotations(unit, document)             # through the unit's task
project.save_annotations(unit, document, expected_revision=item.revision)
project.save_annotations(group_unit, document, datasource_id=panel_id)
```

- The stage rules are the web editor's for the key's creator: a member with
  Manage data saves in any stage but Consensus (votes go through the
  Consensus calls) and an archived item, and in a Model stage only when its
  settings allow edits; an annotator or reviewer saves
  tasks assigned to them (an open one they may take is claimed for them, as
  in the editor), never another member's or a completed one. A refusal is
  `ValidationError` (400) or `PermissionDeniedError` (403) and saves nothing.
- `expected_revision` is optional: given and stale, `ConflictError` (code
  `revision_conflict`; its message names the current revision); left out,
  the newest save wins.
- `project.save_annotations` takes a `DataUnit` or its id; a Data Group unit
  needs `datasource_id` (one of `unit.items`). A unit without a workflow
  task, or a lidar scene (save it through `task.get_annotations()`), raises
  `ValueError` and sends nothing.

### Agent webhooks (no task polling)

An Agent stage tells your HTTPS webhook which tasks are ready: one event per
task, sent as soon as it enters the stage. The webhook carries IDs only; your service reads and saves annotations with a workspace API
key, then reports the run. A successful webhook response acknowledges delivery;
only `complete_agent` advances the task through the stage's single outgoing edge.

```python
from unitlab import AgentWebhook, UnitlabClient

client = UnitlabClient()  # workspace API key


def handle(body: bytes, headers, secret: str) -> int:
    """Return the HTTP status to answer the webhook with."""
    # body: original request bytes; headers: incoming HTTP headers.
    # secret: the signing secret configured in the Agent stage. A stage saved
    # without one sends unsigned events: use AgentWebhook.parse(body) instead.
    event = AgentWebhook.verify(body, headers, secret)
    if event.is_test:  # "Test connection": acknowledge only
        return 204
    ref = event.task
    task = client.get_workflow_task(ref.task_id)
    for item in task.get_annotations():  # one item, or one per Data Group panel
        # item.document: the item's UUEF; your_model returns a new one, or None
        # when it changes nothing (a save always writes a new version).
        document = your_model(item.document, item.source_url)
        if document is not None:
            task.save_annotations(item, document)  # replaces the item whole
    task.complete_agent(ref.run_id)
    # On model failure: task.fail_agent(ref.run_id, "A useful processing error")
    return 200
```

The payload is a [CloudEvents 1.0](https://cloudevents.io/) structured JSON event
(`Content-Type: application/cloudevents+json`,
`type: ai.unitlab.agent.task.ready.v1`) whose `data` is:

```json
{
  "project_id": "PROJECT_ID",
  "workflow_id": "WORKFLOW_ID",
  "stage_id": "STAGE_ID",
  "task": {"task_id": "TASK_ID", "run_id": "RUN_ID", "datasource_ids": ["DATASOURCE_ID"]}
}
```

Each event carries exactly one task (there is no batching).
`AgentWebhook.verify` (or `parse`) returns `id`, `project_id`, `workflow_id`, `stage_id` and
`task`, an `AgentTaskRef(task_id, run_id, datasource_ids)`. Any missing
or wrongly typed field, or a `task` that is not one object, raises `ValueError`.

The stage's **Test connection** button sends the same envelope (signed only
when the stage has a secret) with
`type: ai.unitlab.agent.test.v1` and `data: {"test": true, "project_id", "workflow_id",
"stage_id", "task": null}`, where the IDs may be `null` for an unsaved workflow.
For it `event.is_test` is `True` and `event.task` is `None`: answer `2xx` and do
nothing else.

Signatures use [Standard Webhooks](https://www.standardwebhooks.com/):
`webhook-id`, `webhook-timestamp`, and `webhook-signature`. The secret is
optional; a stage without one sends no `webhook-signature`.
Verification uses HMAC-SHA256 over `id.timestamp.raw_body`, accepts `v1,BASE64`
signatures and a 300-second clock tolerance, and supports plain configured secrets
or `whsec_` base64 keys. Pass the original body bytes; parsing and re-encoding JSON
changes the signed content. Keep your receiver clock synchronized.

`get_annotations()` returns one `TaskAnnotation` per item with `datasource_id`,
`generic_type`, `revision`, `source_url` (a signed media URL; empty or `None` for an item without a file),
`format` and `document`: the item's UUEF, the same per-item JSON a UUEF release
exports. Its JSON Schema is `uuef.schema.json`, at the root of every UUEF
release export (`client.releases.create(project, export_type="UUEF")`). A
large document arrives as a signed link that the SDK downloads, so `document`
is always one whole dict. Hidden objects are included with `visible: false`.
Tracks (video, medical) list their stored keyframes only;
`get_annotations(only_keyframes=False)` lists every frame a track is visible
on. Both save back safely: a save keeps only frames marked `keyframe: true`.

`save_annotations(item, document)` replaces the item with `document` and
returns the new revision. It is a whole overwrite: objects missing from the
document are deleted, and by default a save made by someone else since your
read is overwritten (no revision check). Pass
`expected_revision=item.revision` to get `ConflictError` (code
`revision_conflict`) instead when the item changed since your read. Keep the
`id` of every object you keep. Every object in the saved version is credited
to the API key's creator, so skip the save when your model changed nothing.
Afterwards `item.revision` and `item.document` hold what was saved. Saves and
reads work in any stage (see "Save labels in any stage" below); a late
`complete_agent` after a manager moved the task out is still refused. Two
other answer formats are accepted, each also replacing the item whole:

```python
# Geospatial and pathology items: an RFC 7946 FeatureCollection (lon/lat, raster CRS units or pixels).
task.save_annotations(item, feature_collection, format="geojson")
# Image items: the custom-model reply JSON ("bboxes", "polygons", "brush", ...).
task.save_annotations(item, model_reply, format="model")
```

A format the item's type does not take is refused (`ValidationError`, 400) and
nothing is saved. One bad shape never refuses the whole document: a
self-crossing outline is repaired, a shape past the media's edge is clipped, a
shape that cannot be stored (no area) is skipped, and the rest is saved.

After a `geojson` or `model` save `item.document` is `None`:
read again to see the UUEF the server built. A document over 64 MiB is sent to
a signed upload link first; the SDK does this for you.

Lidar scenes (`generic_type == "pointcloud"`) are not UUEF yet: their `format`
is `"native"`, `document` is `None` and `result` holds the editor's
track-first result, `{"tracks": {"cuboids3d": {"<track id>": {"ranges":
[[0, 21]], "value": 7, "keyframes": {"0": {...}, "20": {...}}}}},
"item_properties": {...}}`, stitched from its pages. Save the complete new
result with `save_annotations(item, result)`: only changed tracks are sent
(nothing when unchanged), in parts within the server's limits, each an
ordinary save carrying the previous part's revision. A stale revision raises
`ConflictError` with `code == "revision_conflict"`; parts sent before it stay
saved: read again and save again. A track larger than one save takes raises
`ValueError` before anything is sent. Leave `segments3d` tracks as you read
them (their points live in label arrays).

The raw HTTP calls, all with `Authorization: Api-Key <key>`:

| Call | Body |
| --- | --- |
| `GET /api/sdk/workflow-tasks/{task_id}/annotations/?only_keyframes=true` | a row has `document`, or `document_url` (GET it without the API key) |
| `PUT /api/sdk/workflow-tasks/{task_id}/annotations/` | `{"datasource_id", "format", "document"}` or `{"datasource_id", "format", "document_upload_id"}` |
| `POST /api/sdk/workflow-tasks/{task_id}/annotations/uploads/` | `{"datasource_id", "format", "size"}`; then PUT the JSON to the returned `upload_url` without the API key, `Content-Type: application/json` |
| `PUT /api/sdk/workflow-tasks/{task_id}/annotations/` (lidar) | `{"datasource_id", "revision", "result"}` |
| `GET /api/sdk/workflow-tasks/{task_id}/annotations/pages/` (lidar) | query: the item's `pages.params` plus `cursor` |
| `POST /api/sdk/workflow-tasks/{task_id}/agent-result/` | `{"run_id", "status": "complete"}` or `{"run_id", "status": "failed", "error"}` |

Delivery can repeat. Deduplicate processing by `run_id`. A run not completed
within 7 days (fixed, not a stage setting) fails, as does one reported with
`fail_agent` (its `error` is cut to the 4,000 characters the server takes); the
task stays in the stage until a manager clicks Retry, which starts a new run
with a new `run_id` and refuses results for the old one. Production receivers
should acknowledge with `2xx` only after durable enqueueing, then process
asynchronously. Never log signing secrets, API keys, full payloads, or signed
media URLs.

For a local smoke test, give the stage a signing secret (the sample verifies
signatures) and run [the receiver](examples/agent_webhook.py) with it as
`UNITLAB_AGENT_WEBHOOK_SECRET`, plus `UNITLAB_API_KEY` and, for a non-default
API, `UNITLAB_API_URL` in its environment:

```bash
python examples/agent_webhook.py
cloudflared tunnel --url http://127.0.0.1:8091
```

Run the tunnel command in a second terminal and put its HTTPS address in the Agent
stage. The sample's `transform()` returns `None`, so it saves nothing and only
completes the run; replace it with your model.

### Attach data

```python
preview = project.attach_preview(dataset_ids=[dataset.id])

result = project.attach(dataset_ids=[dataset.id])

# Attach an exact version instead of latest:
result = project.attach(
    dataset_versions=[
        {"dataset_id": dataset.id, "version_number": 2},
    ]
)

for source in project.attached_sources():
    print(source.name, source.detach_preview())
    # source.detach() removes only the Project copy and keeps annotations.
```

Video attachment may require `fps=`. Call `attach_preview()` when you need
counts before committing; `attach()` validates the same rule and raises an
actionable `ValidationError` if FPS is missing.

A dataset in `dataset_ids` that has no published version yet is listed in
`preview.unpublished_datasets` and left out of `attach()`; the result names it
in `skipped_datasets`. Pass `publish_unpublished=True` to publish such datasets
as v1 and attach them (`published_datasets`). If nothing else is selected, the
attach is refused and names the dataset.

Files in library Trash, and cloud files the last sync of their folder did not
find in the bucket, are left out of an attach and of a new version;
`preview.skipped_files` and `result.skipped_files` count them as
`{"in_trash": n, "missing_in_bucket": n}`. One attach into a Project runs at a
time: a second one meanwhile raises `ConflictError` and attaches nothing.

### Cloud storage

```python
storages = client.cloud_storages.list()
storage = storages[0]

for entry in storage.browse(prefix="incoming/"):
    print(entry.name, entry.type, entry.size)

batch = project.import_cloud(
    storage,
    ["incoming/file.png", "incoming/study/"],
)
status = batch.wait()
```

### Import annotation JSON

Media can come from S3 while the annotation JSON stays on your computer:

```python
project = client.projects.get("PROJECT_ID")
media = project.import_cloud("CLOUD_STORAGE_ID", ["images/"])
status = media.wait()
if status.failed:
    raise RuntimeError("Some media failed processing; inspect the Batch Queue.")

batch = project.annotation_imports.create(
    "./predictions.json",
    source_name="my-model",  # Reuse this namespace for the same prediction source.
)
print(batch.preview["counts"], batch.preview["issues"])
# Inspect the preview before saving labels. Approval is a separate review step.
report = batch.commit()
print(report)
```

Supported inputs are COCO JSON, Unitlab exports (UUEF item JSON, Audio JSON and
GeoJSON, as `.json` or `.geojson`), `unitlab-image/1` and `unitlab-video/1`. They
cover image, video, medical, document, audio, time series, text, HTML, geospatial
and pathology items. A UUEF file holds one item: import each file as its own batch.
Each JSON file is limited to 80 MiB. The backend matches original media paths/IDs,
with a unique-filename fallback; ambiguous names require an explicit mapping.
YOLO labels are accepted as one `.zip` (SDK 3.2.2): a `<picture name>.txt` per
picture, anywhere in the zip, plus `data.yaml` or `classes.txt` with the class
names. Boxes and polygons (an extra confidence column is ignored) are scaled by
each matched picture's size; YOLO is for pictures (image, geospatial, pathology)
only. One zip covers at most 5,000 pictures: split a larger dataset into several
zips. Other tools' project files are not accepted by this importer.
Ultralytics pose zips (`kpt_shape` in the YAML) come in as skeletons, oriented boxes
(OBB) as 4-corner polygons, and a classification zip (pictures in class folders,
no `.txt`) adds each folder name as a Data-page tag to its picture. Picture
extensions match in any case (`a.jPg`), and two pictures of one name are told
apart by the zip's folders (`labels/val/a.txt` -> the `val` picture). A file that
still matches several pictures, or none, is skipped by `commit()` and listed in the
report's `skipped_media` (see below).

For COCO video, pass `frame_mapping_file="./frames.json"` in
`unitlab-frame-map/1` format. Use `track_profile="attributes.track_id"` only for
COCO exports with that explicit track-ID convention. Import video media at its
original frame rate; annotations for frames omitted by sampling are rejected.

`project.annotation_imports.sources()` lists saved prediction sources, and
`project.annotation_imports.media(search="road.jpg")` finds media IDs for mappings.
Pass `source_id=` instead of `source_name=` to reuse a source by ID. Set
`options={"stable_ids": True}` only when your exporter keeps annotation IDs stable
between prediction runs. Otherwise the default protects existing objects from
unconfirmed ID reuse.

After processing completes or you supply mappings, call `batch.refresh()` to
rebuild the preview. `batch.refresh(options={...})` replaces all import options;
omitting `options` preserves them. Supported options are `stable_ids`,
`media_mapping`, `class_mapping`, `object_mapping`, and `review_mapping`.

`batch.commit()` preserves conflicts and human deletions by default. To resolve
a specific preview annotation, pass `decisions={annotation_key: "keep"}` (or
`"incoming"` / `"skip"`). As the web's Upload does, `commit()` skips the files
the labels name that the project lacks or that several of its items match (any
format), imports the rest and lists them in the report: `skipped_media`
(`reference`, `file`, `status`, `reason`), `skipped_media_count` and
`skipped_media_notice` ("labels.zip: 1 label file had no picture in the project
and was skipped: labels/a.txt."). When no file matches, the commit is
refused. Other invalid records and bad lines still prevent the whole commit
unless you explicitly choose `allow_partial=True`; `allow_partial=False` makes
any unmatched file stop it too (the behaviour before SDK 3.2.2). The report
includes created, updated, kept, unchanged and skipped counts when applicable.
If the project changed
after the preview in a way that affects the import (labels saved on one of its
items, an item moved to another stage, a class it uses changed), nothing is
imported and `commit()` raises `ConflictError` with
`code == "annotation_import_changed"`; its `changes` say what changed. Preview
the file again with `batch.refresh()`, inspect `batch.preview`, then commit. If a
commit response is lost, repeat the same batch's `commit()` with the same
decisions; the server returns the saved report without duplicating labels.

To upload benchmark answer keys, upload the media first (`batch.wait()`), then
pass `benchmark=True` to `create()`. The labels go into each matched item's
hidden benchmark key; the item and its own labels are untouched, an existing
key is replaced, and Data Group panels fill the group's key. Add
`approve_keys=True` to approve each non-empty key when the import commits
(`approve_keys` without `benchmark` raises `ValueError`). Both are sent as
import options; `batch.refresh(options={...})` keeps them. The commit
report then has a `benchmarks` entry with `created`, `replaced`, `approved`,
`not_approved` (keys left as drafts, with the reason) and `items`.

Files without labels become benchmarks with
`project.upload("./gold", benchmark=True)` (CLI: `unitlab project upload ...
--benchmark`), or later with `project.mark_benchmarks(batch.data_item_ids)`.
Items still processing are marked when they finish; failed files are not
marked. `batch.benchmarks` holds the `created`, `existing`, `deferred` and
`skipped_by_reason` counts. Add the keys' labels with
`annotation_imports.create(..., benchmark=True)` or in the web editor; keys
stay drafts until approved. If marking fails, `upload()` still returns the
batch: `batch.benchmarks["error"]` says why and
`project.mark_benchmarks(batch.benchmarks["unmarked_ids"])` retries (the CLI
warns and exits 1). `mark_benchmarks()` itself raises; on a server without
this route that is `UnitlabError` with `code="benchmarks_unsupported"`.

For annotations already in connected storage, omit the local file and pass
`cloud_storage=storage`, `annotation_key="labels/predictions.json"`, and optionally
`frame_mapping_key="labels/frames.json"`. Keys are relative to that connection's
prefix. Media and annotations must resolve within the API key's workspace and
the selected project.

This requires a backend with the `/api/sdk/projects/{id}/annotation-imports/`
routes and the annotation-import database migration installed. Commit requires
a user-created API key so saved labels have an audit author. Legacy keys without
a creator can preview but receive `PermissionDeniedError` when committing.

### Upload with labels in one step

`project.upload(path, labels=...)` uploads the files, waits until the Batch
Queue has processed them, previews the label file against the new items and
commits it (SDK 3.2.2). `labels` takes any file the import takes: COCO, a YOLO
`.zip`, UUEF, GeoJSON or Audio JSON. It is imported under the web Upload's
source ("File uploads"), so the same file imported in the browser is the same
import.

```python
from unitlab import LabelsNotImportedError

try:
    batch = project.upload("./images", labels="./coco.json")
except LabelsNotImportedError as error:
    # The files ARE uploaded; only the labels stopped (wait, preview or commit).
    print(error, error.upload.data_item_ids)
else:
    print(batch.uploaded, batch.processed.completed, batch.labels_report["created"])
    print(batch.labels_report.get("skipped_media_notice"))
```

As the web's Upload does, the labels are pinned to the items this upload made,
so an older file of the same name never takes them and a re-upload is not
ambiguous; labels of a file that failed to upload are skipped and listed.
As `commit()` does by default, files the labels name that the project lacks or
that several items match are skipped and listed (`labels_report["skipped_media"]`,
`skipped_media_notice`). `labels_allow_partial=False` refuses the import on any
of them; `labels_preview_only=True` stops after the preview
(`batch.labels.preview`; `batch.labels.commit()` imports it later). A wrong
label file (extension, over 80 MiB), `wait=False`, `benchmark=True` (import
answer keys with `annotation_imports.create(..., benchmark=True)`) or lidar
scenes raise `ValueError` before anything is sent. `wait=True` without labels
only waits (`batch.processed`).

From the CLI:

```bash
unitlab project upload PROJECT_ID --source ./images --labels coco.json
unitlab project import-labels PROJECT_ID labels.zip --preview-only
unitlab project import-labels PROJECT_ID labels.zip           # skips unmatched files, prints the notice
unitlab project import-labels PROJECT_ID labels.zip --strict  # allow_partial=False
```

### Data Groups

Let Unitlab suggest a filename pattern:

```python
folder = client.assets.folder("FOLDER_ID")
grouped = folder.auto_group()
```

Or compile a literal filename template:

```python
from unitlab import tiles_from_template

config = tiles_from_template(
    "{patient_id}_{view}",
    tile_values={
        "view": ["L_CC", "R_CC", "L_MLO", "R_MLO"],
    },
)

estimate = folder.estimate_grouping(config)
grouped = folder.auto_group(config)
```

For folders above 5,000 files or estimates above 1,000 groups, `auto_group()`
raises an actionable `ValidationError`. Split the source into smaller folders
and retry; the SDK does not return a job that will never run.

### Image groups

An image group is several pictures annotated as one item, paged like a PDF.
Pages are ordered by file name; a group needs at least two pictures and keeps
its pages once made.

```python
# Pictures already in the library: free, no quota.
group = client.assets.create_image_group(["ASSET_ID_1", "ASSET_ID_2"], name="scene-01")

# A library folder: one group per sub-folder, per name pattern, or all in one.
folder = client.assets.folder("FOLDER_ID")
plan = folder.preview_image_groups(rule="pattern", pattern=r"^(?P<group>.+?)_\d+\.jpg$")
groups = folder.create_image_groups(rule="folder")

# Upload pictures and group them in one step (each picture is one image unit).
result = client.assets.upload_image_groups("./scenes", rule="folder", folder="Scenes")
result = project.upload_image_groups("./scenes", rule="folder")  # only the groups become tasks
```

### Image sequences

An image sequence is several pictures of one size annotated as a video: each
picture is one frame, ordered by file name. `fps` is 30 when omitted.

```python
# Pictures already in the library, or an image group's pages: free, no quota.
sequence = client.assets.create_image_sequence(["ASSET_ID_1", "ASSET_ID_2"], fps=10)
sequence = client.assets.create_image_sequence_from_group("IMAGE_GROUP_ID", fps=10)

# A library folder, or an upload: one sequence per folder, name pattern, or all in one.
sequences = folder.create_image_sequences(rule="folder", fps=10)
result = client.assets.upload_image_sequences("./clips", rule="folder", fps=10, folder="Clips")
result = project.upload_image_sequences("./clips", rule="folder", fps=10)  # only the sequences become tasks
```

A sequence whose pictures differ in size, or that lost a picture during the
upload, is not made: it is listed in `result.refused`.

### Import from a list

A JSON or CSV file can name image groups, image sequences and single files by
their links. A JSON list has one list per data type:

```json
{
  "image_groups": [
    {"name": "scene-01", "files": ["s3://bucket/a/1.jpg", "s3://bucket/a/2.jpg"],
     "custom_metadata": {"site": "A"}}
  ],
  "image_sequences": [
    {"name": "drive-07", "fps": 10,
     "files": ["https://example.com/1.jpg", "https://example.com/2.jpg"]}
  ],
  "data_groups": [
    {"name": "drive-07", "layout": "grid",
     "files": ["s3://bucket/c/clip.mp4", "s3://bucket/e/contract.pdf"]}
  ],
  "images": [{"file": "s3://bucket/b/1.jpg", "custom_metadata": {"site": "B"}}],
  "videos": [{"file": "s3://bucket/c/clip.mp4"}],
  "audio": [{"file": "s3://bucket/d/talk.mp3"}],
  "documents": [{"file": "s3://bucket/e/contract.pdf", "name": "Contract 1"}],
  "text": [{"file": "s3://bucket/e/note.txt"}],
  "html": [{"file": "s3://bucket/e/page.html"}],
  "timeseries": [{"file": "s3://bucket/f/sensor.csv"}],
  "tables": [{"file": "s3://bucket/f/rows.csv"}],
  "medical": [{"file": "s3://bucket/g/brain.nii.gz"}],
  "conversations": [{"file": "s3://bucket/h/chats.jsonl"}],
  "scenes": [{"file": "s3://bucket/i/scene.zip", "name": "drive-1"}],
  "dicom_series": [{"name": "CT-001", "files": ["https://example.com/ct/1.dcm", "https://example.com/ct/2.dcm"]}]
}
```

| List | Files |
| --- | --- |
| `images`, `videos`, `audio` | pictures, videos, audio files |
| `documents` | PDF |
| `text` | text files (`.txt`) |
| `html` | `.html`, `.htm` |
| `timeseries` | a CSV shown as a chart |
| `tables` | a CSV whose rows become items |
| `medical` | one DICOM, NIfTI (`.nii`, `.nii.gz`) or NRRD file |
| `conversations` | a `.json` or `.jsonl` file of LLM chats (project imports only) |
| `scenes` | one point-cloud scene file (`.zip`, `.pcd`, `.bin`, `.ply`), or the files of its frames (below); always copied to the platform |

A Data Group shows files of any of these types side by side as one item;
`layout` is `grid` (the default) or `list`. New Data Groups go into a new folder
named after the import's folder with `_grouped` added. A repeated import finds a
group with the same name, layout and files in the same order and does not make
it twice. A
CSV of a Data Group is a chart unless `tables` lists it too.
In a project import a file that only `data_groups` names is a panel of its
group, not an item of its own.

A row of `conversations` names one `.json` or `.jsonl` file of LLM chats; every
conversation in it becomes an item. Conversation files are imported into a
project only, and the same file is not imported twice into a project.

A row of `dicom_series` names, in `files`, the DICOM files of one series; they
become one volume named by `name`. DICOM series are imported into a project
only and from https links only (not from a connected storage). A row with
files of different series is refused, and the same links are not imported
twice into a project.

A row of `scenes` can also put one scene together from separate files. Give it a
`name` and `frames` in place of `file`:

```json
{
  "scenes": [
    {
      "name": "drive-1",
      "sensors": {
        "front": {
          "type": "camera",
          "intrinsics": [[1000, 0, 960], [0, 1000, 540], [0, 0, 1]],
          "extrinsics": {
            "position": {"x": 1.5, "y": 0, "z": -0.3},
            "rotation": {"qx": -0.5, "qy": 0.5, "qz": -0.5, "qw": 0.5}
          }
        }
      },
      "frames": [
        {
          "lidar": "s3://bucket/drive-1/lidar/000.pcd",
          "images": {"front": "s3://bucket/drive-1/front/000.jpg"},
          "ego_pose": {
            "position": {"x": 0, "y": 0, "z": 0},
            "rotation": {"qx": 0, "qy": 0, "qz": 0, "qw": 1}
          }
        }
      ]
    }
  ]
}
```

It is the `scene.json` of a scene archive with links in place of paths.
`extrinsics` is the camera's pose relative to the lidar, `ego_pose` the lidar's
pose in the world; both are optional. Several lidars need `frames_of_reference`,
and a frame then has `clouds` (sensor name to link) and `poses`. Links must end
in `.pcd`, `.bin` or `.ply`, camera images in `.jpg`, `.jpeg` or `.png`. Poses
and calibration are checked before anything is copied. One file that cannot be
read refuses the whole scene; the same files with the same poses and calibration
are not imported twice.

A list takes only files of its own type; a row with a file of another type is
refused. A single file's `name` is the name it is shown under. The pictures of
a group or sequence keep the order of `files`. In CSV the columns are `file`,
`name` and `type` (`image_group` or `image_sequence`): two or more rows with the
same name are one group; a name on one row without a `type` is the name that
file is shown under. A single file is of the type its file name says (a `.csv`
is a chart). Put a link that holds a comma in double quotes. A file holds up to
25,000 links.

Lists and fields that are not read, such as a mistyped `custom_metadata`, are
counted in `job.skipped`.

```python
job = project.import_manifest("list.json", cloud_storage="CLOUD_STORAGE_ID")
job = client.assets.import_manifest("list.csv", folder="FOLDER_ID", cloud_storage="CLOUD_STORAGE_ID")
job.wait()
print(job.status, job.counts)
for row in job.all_refused():
    print(row["row"], row["name"], row["reason"])
```

Links into the given cloud storage stay in the bucket. Other https links are
downloaded into Unitlab and count toward your plan. A group with a missing
picture is not made; the rest of the list is imported. Importing a list again
makes no second copy; `"upsert_metadata": true` replaces the metadata and the
name of files that exist.

### Releases

Releases are exported annotation snapshots. They are separate from Assets
datasets.

```python
release = client.releases.create(
    project,
    export_type="UUEF",
    split_ratios={"train": 80, "test": 20},
)

releases = client.releases.list()
release = client.releases.get(release.id)

annotation_path = release.download(split="train", dest="./release-annotations")
files_folder = release.download_files(dest="./release-files")
```

`client.releases.create()` waits until the Release is ready. To return immediately
and wait later:

```python
release = client.releases.create(project, wait=False)
release.wait(timeout=7200)  # Wait before downloading.
```

Check progress with `release.refresh()`, then read `release.status` and
`release.progress`. Lists show ready Releases; use `client.releases.get(release_id)`
to check one still being prepared.

A YOLOv8 or YOLOv5 Release is an Ultralytics dataset: per task folder (`detect/`,
`segment/`, `obb/`) a `data.yaml` and `labels/{train,val,test}/<name>.txt`, class
ids 0..n-1 (`manifest.yaml` maps each to its Unitlab class value). The annotation
zip holds labels only. `download_files` on a YOLO release lays out a folder ready
for `yolo train`: the labels (downloaded unless the folder already holds them) and
every picture next to its label (`<task>/images/<split>/<name>.<ext>`; a classify
picture in its class folder; one picture per labelled video or volume frame).
Pictures already there are kept, so a rerun fetches only what is missing. On every
other format `download_files` writes the files flat, as before:

```python
folder = release.download_files(dest="./data")
# yolo train data=./data/detect/data.yaml model=yolo11n.pt
```

Pictures are named after the name they were uploaded under when no other item of
the Release has that name, else after the item id. Large rasters and slides keep
their labels but get no picture.

COCO category ids start at 0 (valid COCO; pycocotools, Detectron2, MMDetection and
FiftyOne read it as is). torchvision detection models reserve label 0 for
background, so add 1 to every category_id. For Ultralytics, use our YOLO export
directly rather than `convert_coco`, which assumes COCO's original 1–90 ids.

Release only the items whose task reached a Complete stage of the workflow (for
example approved in Review); items still in Annotate or Review stay out:

```python
release = client.releases.create(project, export_type="COCO", completed_only=True)
release.completed_only  # True
```

A server without the option raises `UnitlabError` (code
`completed_only_unsupported`); it has already made a Release of every labelled item.

Release item download tokens are persistent Unitlab URLs. For files stored in
customer cloud storage, the URL redirects to a signed target URL; only that target
URL is temporary.

Write a Release into your own connected cloud storage, at a folder a training
script can know in advance (`<path>/<release name>-v<version>/<format>-<split>.<ext>`):

```python
for folder in project.release_folders(storage, prefix="exports/"):
    print(folder)

release = client.releases.create(
    project, export_type="COCO", cloud_storage=storage, path="exports"
)
print(release.destination["url"])  # s3://bucket/.../exports/Traffic cams-v1.3/
```

The storage must hold items of the project; `path` is relative to it (`""` = its
root). Nothing is overwritten: a target folder that already has files is refused
with `ValidationError` (code `destination_not_empty`). A bad `path`, or `path`
without `cloud_storage`, raises `ValueError` before any request. A server without
release destinations raises `UnitlabError` (code `release_destination_unsupported`)
and creates nothing.

Recover, change or remove a Release:

```python
release.retry()   # a failed Release resumes; release.wait() follows it
release.update(public=True, license_id="LICENSE_ID")  # public=False: private again
release.delete(confirm=True)  # for good; an unfinished Release is cancelled
```

`retry()` takes only a failed Release (`ConflictError`, code
`release_not_failed`) and keeps what was already built; the server resumes it
about 3.5 minutes later. Visibility and license cover every finished version; a
Release written into your cloud storage is never public.

### Edit log

Who changed which labels: one row per person's save (web editor, API key, MCP),
newest first, with the created/edited/deleted count of each class. Every page is
read as you iterate; it needs the Statistics plan (`SubscriptionError`, code
`statistics_plan_required`, otherwise).

```python
for row in project.edit_log(start="2026-12-01", end="2026-12-10",
                            member="annotator@example.com", action="deleted",
                            class_name="Car"):
    print(row["at"], row["member"]["name"], row["item"]["name"], row["classes"])
```

`all_time=True` reads the whole history (default: the last 30 days); `member`
takes an email or member id, `source` one of `editor`, `api_key`, `mcp`, and
`limit` stops after that many rows. `class_name` takes a name in any case (the
server resolves it, so the key needs Statistics only) or a class value; an unknown
name is a `ValidationError` listing the project's classes, and when several
classes share a name, pass its value.

### Statistics

`client.statistics` reads the Statistics pages (Pro and Enterprise plans;
otherwise `SubscriptionError` with code `statistics_plan_required`). The key's
creator is the viewer: the team's numbers need `view_team_statistics`
(`PermissionDeniedError` otherwise), `scope="own"` and `me()` only
`view_statistics`. Each method returns the server's JSON answer.

```python
stats = client.statistics
stats.catalog()                                          # every metric's key and unit
stats.overview(start="2026-12-01", end="2026-12-10", compare=True)["metrics"]
stats.trend(project, keys=["submissions", "approvals"], granularity="week")
stats.people(sort="approvals", direction="asc", limit=200)["results"]
stats.projects(start="2026-11-01", end="2026-11-30")
stats.me(project)                                        # your own numbers
```

`project` takes a Project or ID, or a list of them; `start`/`end` are days
(at most 366, default the last 30); `all_time=True` asks for the whole history
(trend, people, me; overview and projects need a period and answer
`ValidationError`). Other filters use the server's names: `tz`,
`granularity`, `member_ids`, `sources`, `data_types`, `workflow_ids`,
`stage_ids`, `include_deleted`; an unknown name is a `TypeError`. `people` and
`projects` return one page (`offset`, `limit` up to 200, `count`).

```bash
unitlab statistics overview --from 2026-12-01 --to 2026-12-10
unitlab statistics people --project PROJECT_ID --csv > people.csv
unitlab statistics projects --csv
unitlab statistics trend --from 2026-11-01 --to 2026-11-30
unitlab statistics me --all-time
```

The CLI reads every page of people and projects; `--csv` escapes cells a
spreadsheet would run as formulas, `--json` prints the server's answer.

## CLI quick reference

```bash
# Projects and Batch Queues
unitlab project create "Medical review" --ontology ONTOLOGY_ID
unitlab project list
unitlab project detail PROJECT_ID
unitlab project update PROJECT_ID --name "Medical review v2"
unitlab project data-units PROJECT_ID --data-type image
unitlab project data-unit PROJECT_ID DATA_UNIT_ID
unitlab project items list PROJECT_ID --tag night --class 0 --invalid
unitlab project items tag PROJECT_ID UNIT_ID --add recheck --remove night
unitlab project items move PROJECT_ID --where tag=night --folder "/Road review/night/"
unitlab project items archive PROJECT_ID --where classes=0,3 --where invalid=true
unitlab project items archive PROJECT_ID UNIT_ID --restore
unitlab project items delete PROJECT_ID UNIT_ID UNIT_ID --yes
unitlab project sources PROJECT_ID
unitlab project detach-source PROJECT_ID SOURCE_LINK_ID --preview
unitlab project upload PROJECT_ID --source ./data
unitlab project upload PROJECT_ID --source ./images --labels coco.json
unitlab project import-labels PROJECT_ID labels.zip --preview-only
unitlab project upload PROJECT_ID --source ./maps
unitlab project upload PROJECT_ID --source ./recordings --type pointcloud --dry-run
unitlab project upload PROJECT_ID --source ./recordings --type pointcloud
unitlab project upload PROJECT_ID --source ./rig --type pointcloud \
  --split-sensor-folders
unitlab project scene-status PROJECT_ID ITEM_ID
unitlab project scene-retry PROJECT_ID ITEM_ID
unitlab project edit-log PROJECT_ID --from 2026-12-01 --to 2026-12-10 --action deleted --class Car
unitlab project edit-log PROJECT_ID --all-time --member annotator@example.com --csv > edits.csv
unitlab batch-queue list PROJECT_ID
unitlab batch-queue detail PROJECT_ID BATCH_QUEUE_ID
unitlab batch-queue status PROJECT_ID BATCH_QUEUE_ID
unitlab batch-queue data PROJECT_ID BATCH_QUEUE_ID
unitlab batch-queue wait PROJECT_ID BATCH_QUEUE_ID --timeout 1800

# Cloud import and attach
unitlab project import-cloud PROJECT_ID CLOUD_STORAGE_ID incoming/study/
unitlab project attach PROJECT_ID --dataset DATASET_ID
unitlab project attach PROJECT_ID --dataset DATASET_ID --preview
unitlab project attach PROJECT_ID --dataset-version DATASET_ID:2
unitlab project attach PROJECT_ID --dataset DATASET_ID --publish-unpublished

# Assets
unitlab assets upload ./data --folder "Raw data" --tag incoming
unitlab assets upload ./slides --folder "Slides"
unitlab assets upload ./recordings --folder "Lidar" --type pointcloud
unitlab assets status ASSET_ID
unitlab assets retry ASSET_ID

# Folders
unitlab folders create "Raw data"
unitlab folders create "Incoming" \
  --cloud-storage CLOUD_STORAGE_ID --prefix incoming/
unitlab folders list
unitlab folders list --parent PARENT_FOLDER_ID
unitlab folders detail FOLDER_ID
unitlab assets upload ./data --folder-id FOLDER_ID
unitlab folders sync-cloud FOLDER_ID

# Data Groups
unitlab assets group FOLDER_ID --config grouping.json
unitlab assets group FOLDER_ID --config grouping.json --preview
unitlab assets group FOLDER_ID --preview
unitlab assets group FOLDER_ID \
  --template '{patient_id}_{view}' \
  --tile-values view=L_CC,R_CC,L_MLO,R_MLO

# Datasets
unitlab dataset list
unitlab dataset create "Training set" --folder FOLDER_ID
unitlab dataset detail DATASET_ID
unitlab dataset add-sources DATASET_ID --asset ASSET_ID
unitlab dataset remove-assets DATASET_ID --asset ASSET_ID
unitlab dataset unpublished-changes DATASET_ID
unitlab dataset publish DATASET_ID --title "Initial snapshot"
unitlab dataset versions DATASET_ID

# Releases (create returns immediately; add --wait to wait until ready)
unitlab release create PROJECT_ID --format UUEF --splits train=100
unitlab release create PROJECT_ID --format COCO --splits train=80,validation=10,test=10 --completed-only
unitlab release folders PROJECT_ID --cloud-storage CLOUD_STORAGE_ID --prefix exports/
unitlab release create PROJECT_ID --format COCO --cloud-storage CLOUD_STORAGE_ID --path exports
unitlab release wait RELEASE_ID --timeout 7200
unitlab release list
unitlab release detail RELEASE_ID
unitlab release download RELEASE_ID --split-type train --dest ./release-annotations
unitlab release download RELEASE_ID --download-type files --dest ./data  # YOLO: ready for yolo train
unitlab release retry RELEASE_ID --wait
unitlab release delete RELEASE_ID --yes

# Members and Workflow Tasks
unitlab members list --role Annotator --search ann
unitlab workflow assign TASK_ID --user annotator@example.com
unitlab workflow bulk-assign PROJECT_ID --task TASK_ID --task TASK_ID --user annotator@example.com

# Statistics (Pro and Enterprise)
unitlab statistics overview --from 2026-12-01 --to 2026-12-10
unitlab statistics people --project PROJECT_ID --csv > people.csv

# Ontologies
unitlab ontology list
unitlab ontology list --title-like Medical --created-after 2026-01-01
unitlab ontology create "Medical labels" --structure ontology.json
unitlab ontology update ONTOLOGY_ID --title "Medical labels v2"

# Cloud storage
unitlab cloud list
unitlab cloud browse CLOUD_STORAGE_ID --prefix incoming/
```

Run `unitlab COMMAND --help` for every option.

## License

[MIT](LICENSE.md)
