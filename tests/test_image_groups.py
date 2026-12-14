"""Image groups: grouping uploaded pictures as the web uploader does, and the routes.

Routes are mocked; the server side is pinned by the backend's
``api/v1/sdk/tests/test_image_groups.py``.
"""

import json
from pathlib import Path

import httpx
import pytest

from unitlab import UnitlabClient
from unitlab._image_groups import batch_body, plan_groups

ASSET_A = "11111111-1111-1111-1111-111111111111"
ASSET_B = "22222222-2222-2222-2222-222222222222"
FOLDER_ID = "33333333-3333-3333-3333-333333333333"


def tree(root: Path, *names: str) -> list[Path]:
    paths = []
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        paths.append(path)
    return paths


def summary(groups):
    return [(group.name, [path.name for path in group.paths]) for group in groups]


def test_each_folder_is_one_group(tmp_path):
    source = tmp_path / "shots"
    paths = tree(source, "left/1.jpg", "left/2.jpg", "right/1.jpg", "right/2.jpg")

    groups, ungrouped = plan_groups(paths, source, rule="folder")

    assert summary(groups) == [
        ("left", ["1.jpg", "2.jpg"]),
        ("right", ["1.jpg", "2.jpg"]),
    ]
    assert ungrouped == []


def test_a_pattern_groups_by_its_named_group_and_leaves_others_out(tmp_path):
    source = tmp_path / "shots"
    paths = tree(source, "cam_1.jpg", "cam_2.jpg", "door_1.jpg", "door_2.jpg", "x.jpg")

    groups, ungrouped = plan_groups(
        paths, source, rule="pattern", pattern=r"^(?P<group>[a-z]+)_\d+\.jpg$"
    )

    assert [group.name for group in groups] == ["cam", "door"]
    assert [path.name for path in ungrouped] == ["x.jpg"]


def test_a_group_of_one_picture_is_not_made(tmp_path):
    source = tmp_path / "shots"
    paths = tree(source, "a/1.jpg", "a/2.jpg", "b/1.jpg")

    groups, ungrouped = plan_groups(paths, source, rule="folder")

    assert [group.name for group in groups] == ["a"]
    assert [path.as_posix().endswith("b/1.jpg") for path in ungrouped] == [True]


def test_all_makes_one_named_group(tmp_path):
    source = tmp_path / "shots"
    paths = tree(source, "1.jpg", "2.jpg", "3.jpg")

    groups, _ = plan_groups(paths, source, rule="all", name="scene")

    assert summary(groups) == [("scene", ["1.jpg", "2.jpg", "3.jpg"])]


def test_a_bad_rule_or_pattern_is_refused(tmp_path):
    with pytest.raises(ValueError):
        plan_groups([], tmp_path, rule="nope")
    with pytest.raises(ValueError):
        plan_groups([], tmp_path, rule="pattern", pattern="(")


def test_the_batch_sends_only_uploaded_pictures(tmp_path):
    source = tmp_path / "shots"
    paths = tree(source, "a/1.jpg", "a/2.jpg", "a/3.jpg")
    groups, _ = plan_groups(paths, source, rule="folder")

    body = batch_body(groups, {paths[0]: ASSET_A, paths[2]: ASSET_B})

    assert body == [{"name": "a", "asset_ids": [ASSET_A, ASSET_B]}]


def mocked(answers):
    queue, seen = list(answers), []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        return queue.pop(0)

    client = UnitlabClient(api_key="key", api_url="http://testserver")
    client._api.client.close()
    client._api.client = httpx.Client(
        base_url="http://testserver", transport=httpx.MockTransport(handler)
    )
    return client, seen


def test_create_image_group_posts_the_pictures():
    client, seen = mocked(
        [
            httpx.Response(
                201,
                json={
                    "group": {"id": "g", "name": "scene", "page_count": 2},
                    "created": True,
                    "skipped": [],
                },
            )
        ]
    )

    answer = client.assets.create_image_group([ASSET_A, ASSET_B], name="scene")

    assert seen == [
        (
            "POST",
            "/api/sdk/data-assets/image-groups/",
            {"asset_ids": [ASSET_A, ASSET_B], "name": "scene"},
        )
    ]
    assert answer["group"]["page_count"] == 2


def test_a_folder_creates_its_groups_by_rule():
    client, seen = mocked(
        [
            httpx.Response(200, json={"pk": FOLDER_ID, "name": "Shots"}),
            httpx.Response(201, json={"groups": [], "created_count": 0}),
        ]
    )

    folder = client.assets.folder(FOLDER_ID)
    folder.create_image_groups(rule="pattern", pattern=r"^(?P<group>.+)_\d+")

    method, path, body = seen[-1]
    assert (method, path) == (
        "POST",
        f"/api/sdk/data-assets/folders/{FOLDER_ID}/image-groups/",
    )
    assert body["rule"] == "pattern"
    assert body["pattern"] == r"^(?P<group>.+)_\d+"
