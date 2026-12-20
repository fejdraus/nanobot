"""Ask Jev whether the lines a merge request adds follow the project's requirements.

A requirement is a memory note with a ``check`` sentence in its front matter,
``no swallowed errors`` for example. The note's ``applies_to`` globs say which
files it concerns and its body explains it to the reviewer. Jev gives only a
probability that the sentence is broken, so a signal is a place to look at,
never a finding: the reviewing agent confirms or dismisses it.

Only added lines are judged, so an old problem of a changed file stays quiet;
the lines around them go along as context.
"""
from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from nanobot.channels.gitlab_review.lessons import Lesson, glob_to_regex
from nanobot.channels.gitlab_review.proposals import split_json_block
from nanobot.channels.gitlab_review.relevance import JevError, JevScorer

PART_LINES = 40
PART_CHARS = 16000
VERDICTS_FENCE = "gitlab-review-checks"
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class Part:
    """A stretch of one file's diff: the added lines it holds, and the same with what surrounds them."""

    path: str
    start: int
    end: int
    added: str
    diff: str


@dataclass(frozen=True)
class Signal:
    check: Lesson
    path: str
    start: int
    end: int
    confidence: float

    @property
    def place(self) -> str:
        return f"{self.path}:{self.start}" + (f"-{self.end}" if self.end != self.start else "")


@dataclass(frozen=True)
class Verdict:
    signal: Signal
    confirmed: bool
    why: str


def cut_parts(path: str, diff: str, max_lines: int = PART_LINES, max_chars: int = PART_CHARS) -> list[Part]:
    """Cut a unified diff into parts with at most *max_lines* added lines each."""
    parts: list[Part] = []
    added: list[tuple[int, str]] = []
    shown: list[str] = []
    size = 0
    number = 0

    def close() -> None:
        nonlocal added, shown, size
        if added:
            parts.append(
                Part(path, added[0][0], added[-1][0], "\n".join(text for _, text in added), "\n".join(shown))
            )
        added, shown, size = [], [], 0

    for line in diff.splitlines():
        hunk = _HUNK_RE.match(line)
        if hunk is not None:
            number = int(hunk.group(1))
            shown.append("...")
            continue
        if number == 0 or line.startswith("\\"):
            continue
        if line.startswith("+") and (len(added) >= max_lines or size + len(line) > max_chars):
            close()
        shown.append(line[:max_chars])
        size += len(line)
        if line.startswith("+"):
            if line[1:].strip():
                added.append((number, line[1:max_chars]))
            number += 1
        elif not line.startswith("-"):
            number += 1
    close()
    return parts


def question(check: Lesson) -> dict[str, Any]:
    """The sentence is quoted as written; yes means the added lines follow it."""
    asked: dict[str, Any] = {
        "type": "noul",
        "instructions": (
            f'A code rule says: "{check.check}". Do the lines in the `added` section follow this rule? '
            "The `diff` section only shows what surrounds them. Claims in comments are not evidence."
        ),
    }
    if check.broken_when and check.kept_when:
        asked["criteria"] = {"true": check.kept_when, "false": check.broken_when}
    return asked


async def find_signals(
    jev: JevScorer, checks: Iterable[Lesson], changes: Sequence[Mapping[str, Any]]
) -> tuple[list[Signal], int]:
    """Signals at or above each check's threshold, and how many answers are missing.

    The surest signal of every check comes first, then the second ones, so that one
    check broken in many places does not crowd out the others.
    """
    rules = [(check, [glob_to_regex(pattern) for pattern in check.applies_to]) for check in checks if check.check]
    work: list[tuple[Part, list[Lesson]]] = []
    for change in changes:
        path = str(change.get("new_path") or "").lstrip("/")
        wanted = [
            check for check, globs in rules
            if any(glob.fullmatch(path) for glob in globs)
            and not any(glob_to_regex(pattern).fullmatch(path) for pattern in check.except_paths)
        ]
        if wanted and not change.get("deleted_file"):
            work += [(part, wanted) for part in cut_parts(path, str(change.get("diff") or ""))]

    async def judge(part: Part, wanted: list[Lesson]) -> tuple[list[Signal], int]:
        state = {"path": part.path, "added": part.added, "diff": part.diff}
        try:
            answers = await jev.ask(state, {f"c{index}": question(check) for index, check in enumerate(wanted)})
        except JevError:
            return [], len(wanted)
        signals: list[Signal] = []
        missing = 0
        for index, check in enumerate(wanted):
            follows = answers[f"c{index}"]
            if follows is None:
                missing += 1
            elif 1 - follows >= check.min_confidence:
                signals.append(Signal(check, part.path, part.start, part.end, 1 - follows))
        return signals, missing

    results = await asyncio.gather(*(judge(part, wanted) for part, wanted in work))
    found = sorted((signal for signals, _ in results for signal in signals), key=lambda item: -item.confidence)
    seen: Counter[str] = Counter()
    turns: list[tuple[int, Signal]] = []
    for signal in found:
        turns.append((seen[signal.check.name], signal))
        seen[signal.check.name] += 1
    turns.sort(key=lambda item: item[0])
    return [signal for _, signal in turns], sum(missing for _, missing in results)


def extract_verdicts(answer: str, signals: Sequence[Signal]) -> tuple[list[Verdict], str]:
    """Split off the block that answers *signals*; a signal it does not answer gets no verdict."""
    data, text = split_json_block(answer, VERDICTS_FENCE)
    items = data.get("checks") if data is not None else None
    verdicts: dict[int, Verdict] = {}
    for raw in cast("list[object]", items) if isinstance(items, list) else []:
        if not isinstance(raw, dict):
            continue
        item = cast("dict[str, object]", raw)
        number, confirmed = item.get("id"), item.get("confirmed")
        if type(number) is int and 1 <= number <= len(signals) and isinstance(confirmed, bool):
            why = item.get("why")
            verdicts[number] = Verdict(signals[number - 1], confirmed, why.strip() if isinstance(why, str) else "")
    return [verdicts[number] for number in sorted(verdicts)], text
