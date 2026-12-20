from dataclasses import replace
from typing import Any

import pytest

from nanobot.channels.gitlab_review.checks import cut_parts, find_signals
from nanobot.channels.gitlab_review.lessons import Lesson, parse_lesson
from nanobot.channels.gitlab_review.relevance import JevError

NOTE = """---
name: no_swallowed
description: "errors"
metadata:
  applies_to: ["Pkg/**/*.cs"]
check: "no swallowed errors"
check_broken: "caught and ignored"
check_kept: "logged"
check_except: ["Pkg/Old/**"]
check_min: 0.7
---

Log it.
"""

DIFF = "@@ -1,3 +1,4 @@\n keep\n+first\n-gone\n+second\n keep\n@@ -20,1 +21,3 @@\n keep\n+third\n+\n"


def _check() -> Lesson:
    lesson = parse_lesson("no_swallowed.md", NOTE)
    assert lesson is not None
    return lesson


class FakeJev:
    def __init__(self, follows: float | None) -> None:
        self.follows = follows
        self.states: list[Any] = []
        self.questions: list[Any] = []

    async def ask(self, state: Any, questions: dict[str, Any]) -> dict[str, float | None]:
        self.states.append(state)
        self.questions.append(questions)
        if self.follows == -1:
            raise JevError("down")
        return {key: self.follows for key in questions}


def test_a_note_carries_its_requirement() -> None:
    check = _check()
    assert (check.check, check.min_confidence, check.except_paths) == ("no swallowed errors", 0.7, ("Pkg/Old/**",))
    assert (check.broken_when, check.kept_when) == ("caught and ignored", "logged")


def test_parts_hold_added_lines_with_their_numbers() -> None:
    [part] = cut_parts("a.cs", DIFF)
    assert (part.start, part.end, part.added) == (2, 22, "first\nsecond\nthird")
    assert "-gone" in part.diff
    assert [(p.start, p.end) for p in cut_parts("a.cs", DIFF, max_lines=2)] == [(2, 3), (22, 22)]
    assert cut_parts("a.cs", "@@ -1,2 +1,1 @@\n keep\n-gone\n") == []


@pytest.mark.asyncio
async def test_only_files_of_the_requirement_are_asked_and_the_threshold_holds() -> None:
    changes = [
        {"new_path": "Pkg/New/A.cs", "diff": DIFF},
        {"new_path": "Pkg/New/a.js", "diff": DIFF},
        {"new_path": "Pkg/Old/B.cs", "diff": DIFF},
        {"new_path": "Pkg/New/Gone.cs", "diff": DIFF, "deleted_file": True},
    ]
    jev = FakeJev(0.2)
    signals, missing = await find_signals(jev, [_check()], changes)  # type: ignore[arg-type]
    assert [(s.path, s.start, s.end, round(s.confidence, 2)) for s in signals] == [("Pkg/New/A.cs", 2, 22, 0.8)]
    assert missing == 0 and len(jev.states) == 1
    assert jev.questions[0]["c0"]["criteria"] == {"true": "logged", "false": "caught and ignored"}

    assert await find_signals(FakeJev(0.4), [_check()], changes) == ([], 0)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, -1])
async def test_no_answer_is_counted_as_missing_not_as_kept(answer: float | None) -> None:
    changes = [{"new_path": "Pkg/New/A.cs", "diff": DIFF}]
    assert await find_signals(FakeJev(answer), [_check()], changes) == ([], 1)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_one_check_does_not_crowd_out_the_others() -> None:
    class Uneven(FakeJev):
        async def ask(self, state: Any, questions: dict[str, Any]) -> dict[str, float | None]:
            return {"c0": 0.01, "c1": 0.2 if state["path"].endswith("C.cs") else 0.9}

    other = replace(_check(), name="other.md")
    changes = [{"new_path": f"Pkg/New/{name}.cs", "diff": DIFF} for name in "ABC"]
    signals, _ = await find_signals(Uneven(0), [_check(), other], changes)  # type: ignore[arg-type]
    assert [s.check.name for s in signals] == ["no_swallowed.md", "other.md", "no_swallowed.md", "no_swallowed.md"]
