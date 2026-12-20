"""Schema titles a merge request adds in a form users of a culture cannot read.

Only the schema's own title (the ``Caption`` item) on lines the MR adds is
judged. The team leaves most other en-US strings untranslated, so checking them
would bury the review's own remarks. Three faults are mechanical enough for
code: Cyrillic text in en-US, a default name the wizard gives a new schema, and
a kk-KZ title copied from en-US.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html import unescape
from typing import Any

_RESOURCE_RE = re.compile(r"^(?P<folder>(?:Pkg/)?[^/]+/Resources/.+/)resource\.(?P<culture>[a-z]{2}-[A-Z]{2})\.xml$")
_ITEM_RE = re.compile(r'<Item\s+Name="(?P<name>[^"]*)"\s+Value="(?P<value>[^"]*)"')
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁёІіЇїЄєҐґ]")
_LETTER_RE = re.compile(r"[^\W\d_]")
_DEFAULT_NAME_RE = re.compile(
    r"^(?:Object|Base object|Base lookup|New page|Новая (?:модальная )?страница(?: редактирования)?"
    r"|(?:Клиентская схема|Бизнес-процесс|Исходный код|Объект|Object|Business process|Client module"
    r"|Source code) \d+)$"
)
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TITLE = "Caption"


@dataclass(frozen=True, slots=True)
class LocalizationFault:
    path: str
    value: str
    fault: str

    def render(self) -> str:
        return f'{self.path}: "{self.value}" — {self.fault}'


def localization_faults(changes: Sequence[Mapping[str, Any]]) -> list[LocalizationFault]:
    """Faults in the schema titles the MR adds."""
    added: dict[str, dict[str, str]] = {}
    paths: dict[tuple[str, str], str] = {}
    for change in changes:
        path = str(change.get("new_path") or "")
        match = _RESOURCE_RE.match(path)
        if match is None or change.get("deleted_file"):
            continue
        folder, culture = match.group("folder"), match.group("culture")
        paths[folder, culture] = path
        for line in str(change.get("diff") or "").splitlines():
            if not line.startswith("+") or line.startswith("+++"):
                continue
            item = _ITEM_RE.search(line)
            if item is not None and item.group("name") == _TITLE:
                added.setdefault(folder, {})[culture] = unescape(item.group("value")).strip()
    faults: list[LocalizationFault] = []
    for folder, titles in added.items():
        for culture, value in titles.items():
            fault = _fault(culture, value, titles)
            if fault:
                faults.append(LocalizationFault(paths[folder, culture], value, fault))
    return faults


def _fault(culture: str, value: str, titles: Mapping[str, str]) -> str | None:
    if not _LETTER_RE.search(value):
        return None
    if _DEFAULT_NAME_RE.match(value):
        return "default name the wizard gives a new schema"
    if culture == "en-US" and _CYRILLIC_RE.search(value):
        return "Cyrillic text in en-US"
    if culture == "kk-KZ" and titles.get("en-US") == value and not _IDENTIFIER_RE.match(value):
        return "same text as in en-US"
    return None
