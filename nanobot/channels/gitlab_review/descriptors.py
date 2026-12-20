"""Package elements a merge request changed while their ModifiedOnUtc stayed the same.

Creatio installs a package element only when the ModifiedOnUtc in its
descriptor.json differs from the date in the database, so a changed element
with the old date can stay stale on the stand. The rule is mechanical, so code
finds these elements in the MR diff and the review gets them as facts.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

_ELEMENT_RE = re.compile(r"^(?:Pkg/)?[^/]+/(?:Schemas|Data|SqlScripts|Assemblies)/[^/]+/")
_DESCRIPTOR = "descriptor.json"


def stale_descriptors(changes: Sequence[Mapping[str, Any]]) -> list[str]:
    """descriptor.json paths of changed elements whose ModifiedOnUtc the diff leaves as it was.

    A new or deleted element, a renamed descriptor and a descriptor whose diff
    GitLab did not return are not judged: the diff does not show the answer.
    """
    touched: set[str] = set()
    descriptors: dict[str, Mapping[str, Any]] = {}
    for change in changes:
        path = str(change.get("new_path") or "")
        match = _ELEMENT_RE.match(path)
        if match is None:
            continue
        element = match.group(0)
        if path == element + _DESCRIPTOR:
            descriptors[element] = change
        else:
            touched.add(element)
    stale: list[str] = []
    for element in sorted(touched):
        descriptor = descriptors.get(element)
        if descriptor is None:
            stale.append(element + _DESCRIPTOR)
            continue
        if any(descriptor.get(flag) for flag in ("new_file", "deleted_file", "renamed_file")):
            continue
        diff = str(descriptor.get("diff") or "")
        if diff and not _date_changed(diff):
            stale.append(element + _DESCRIPTOR)
    return stale


def _date_changed(diff: str) -> bool:
    return any(
        line.startswith("+") and not line.startswith("+++") and "ModifiedOnUtc" in line
        for line in diff.splitlines()
    )
