"""Image groups of uploaded pictures: the web uploader's grouping, in Python.

An image group is one item made of several library pictures, paged in the
editor like a PDF. ``upload_image_groups`` uploads the pictures as ordinary
library images, groups them here by the same rules as the web upload window
(``src/utils/image-group-upload.ts`` in the frontend) and asks the server to
make the groups (``image-groups/batch/``, or the project's
``image-groups/`` that also attaches them).

Rules:

* ``folder``: the pictures of one folder are one group, named after the
  folder; the folder of ``source`` itself is a folder too. A single file has
  no folder, so it falls back to ``all``.
* ``pattern``: a regular expression on the file name; its ``group`` named
  group (else its first group, else the whole match) is the group's name.
  Files it does not match are left out of every group.
* ``all``: every picture is one group, named ``name``.

A group of fewer than ``MIN_PAGES`` pictures is not made: its pictures stay
plain library images. The server orders a group's pages by file name.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ._scenes import natural_compare
from ._uploader import detect_file_generic_type

RULES = ("folder", "pattern", "all")
MIN_PAGES = 2


@dataclass
class PlannedGroup:
    name: str
    paths: list[Path] = field(default_factory=list)


def is_picture(path: Path) -> bool:
    return detect_file_generic_type(path) == "img"


def relative_path(path: Path, source: Path) -> str:
    """``path`` as the web reads a chosen folder: from the folder's own name."""
    if source.is_file():
        return path.name
    return path.relative_to(source.parent).as_posix()


def has_folders(paths: list[Path], source: Path) -> bool:
    return any("/" in relative_path(path, source) for path in paths)


def compile_pattern(pattern: str | None) -> re.Pattern[str]:
    text = (pattern or "").strip()
    if not text:
        raise ValueError('rule="pattern" needs a pattern.')
    try:
        return re.compile(text)
    except re.error as error:
        raise ValueError(f"The name pattern is not valid: {error}") from error


def _pattern_key(pattern: re.Pattern[str], file_name: str) -> str | None:
    match = pattern.search(file_name)
    if not match:
        return None
    named = match.groupdict().get("group")
    if named is not None:
        key = named
    elif match.groups():
        key = match.group(1) or ""
    else:
        key = match.group(0)
    return key.strip() or None


def plan_groups(
    paths: list[Path],
    source: Path,
    *,
    rule: str,
    pattern: str | None = None,
    name: str | None = None,
) -> tuple[list[PlannedGroup], list[Path]]:
    """The groups ``paths`` make under ``rule``, and the pictures in none.

    Groups come in the natural order of their keys (folder paths, pattern
    keys), as in the web preview.
    """
    if rule not in RULES:
        raise ValueError(f"rule must be one of {', '.join(RULES)}.")
    if rule == "folder" and not has_folders(paths, source):
        rule = "all"
    compiled = compile_pattern(pattern) if rule == "pattern" else None
    fallback_name = (name or "").strip()
    keyed: dict[str, PlannedGroup] = {}
    ungrouped: list[Path] = []
    for path in paths:
        relative = relative_path(path, source).strip("/")
        folder, _, file_name = relative.rpartition("/")
        if rule == "folder":
            key: str | None = folder
            label = folder.rsplit("/", 1)[-1] if folder else fallback_name
        elif compiled is not None:
            key = _pattern_key(compiled, file_name)
            label = key or ""
        else:
            key = ""
            label = fallback_name
        if key is None:
            ungrouped.append(path)
            continue
        keyed.setdefault(key, PlannedGroup(name=label)).paths.append(path)
    groups: list[PlannedGroup] = []
    for key in sorted(keyed, key=functools.cmp_to_key(natural_compare)):
        group = keyed[key]
        if len(group.paths) < MIN_PAGES:
            ungrouped.extend(group.paths)
        else:
            groups.append(group)
    return groups, ungrouped


def batch_body(
    groups: list[PlannedGroup], asset_ids: dict[Path, str]
) -> list[dict[str, Any]]:
    """The batch request's ``groups``: each group's uploaded pictures only.

    A picture that failed to upload is left out of its group; a group left
    with fewer than ``MIN_PAGES`` pictures is still sent, and the server
    names why it refused it.
    """
    return [
        {
            "name": group.name,
            "asset_ids": [asset_ids[path] for path in group.paths if path in asset_ids],
        }
        for group in groups
    ]
