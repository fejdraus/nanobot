"""How a merge request is named when one reviewer serves several projects.

MR numbers repeat between projects, so an MR is always the pair of the
project's short name from the config and the number: ``motors!6308``.
"""
from __future__ import annotations

import re
from typing import NamedTuple

PROJECT_NAME = r"[A-Za-z0-9][A-Za-z0-9_-]*"
_REF_RE = re.compile(rf"(?P<project>{PROJECT_NAME})!(?P<iid>[1-9]\d*)")


class MrRef(NamedTuple):
    project: str
    iid: int

    def __str__(self) -> str:
        return f"{self.project}!{self.iid}"


def parse_ref(text: str) -> MrRef | None:
    """``motors!6308`` and nothing else; the project name is not checked against the config."""
    match = _REF_RE.fullmatch(text.strip())
    return MrRef(match.group("project"), int(match.group("iid"))) if match else None
