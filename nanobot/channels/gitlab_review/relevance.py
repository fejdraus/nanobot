"""Ask Jev (TypeSafe) which memory notes matter for a merge request.

Picking lessons by path globs and keywords is cheap but blunt: broadly tagged
notes reach every review, and a note whose tags miss the change never does.
Jev reads the MR (title, description, changed files, an excerpt of the diff)
and gives each note a probability of helping the reviewer. The channel uses it
to drop tagged notes that do not concern the change and to add untagged ones
that do. The change is shown to Jev in parts, and a note counts by its best part.
Jev is paid per input token, so what all notes share (the change, the task) is
sent once per request, with many notes to a request, and only the notes that
already match the change are asked about beyond its first part.
A note Jev did not answer about is ``None``, not zero: it must not be dropped
as irrelevant.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any, cast

import httpx
from loguru import logger

API_URL = "https://api.typesafe.ai/v1/systemone"
BATCH = 100
PARALLEL = 8
RETRIES = 3
BACKOFF_S = 0.5
TASK = (
    "A code reviewer is about to review the change in the `change` section. A memory note records "
    "a lesson, convention or mechanism of this project. Would knowing it help judge THIS change — "
    "does it concern the same code, module, platform mechanism or kind of defect? Rules about how "
    "to write code or run tools, not about what this code does, do not count."
)
QUESTION = "Answer the `task` section for this note: "


class JevError(RuntimeError):
    """Jev gave no usable answer, retries included."""


class JevScorer:
    """Ask the TypeSafe API for probabilities."""

    def __init__(self, api_key: str, *, client: httpx.AsyncClient | None = None, timeout_s: float = 60.0) -> None:
        self._key = api_key
        self._client = client or httpx.AsyncClient(timeout=timeout_s)
        self._owns_client = client is None
        self._gate = asyncio.Semaphore(PARALLEL)
        self.input_tokens = 0

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def ask(self, state: object, questions: Mapping[str, Mapping[str, Any]]) -> dict[str, float | None]:
        """P(yes) per question, ``None`` where Jev gave no answer; :class:`JevError` when it cannot be asked."""
        for attempt in range(RETRIES + 1):
            if attempt:
                await asyncio.sleep(BACKOFF_S * 2 ** (attempt - 1))
            try:
                async with self._gate:
                    response = await self._client.post(
                        API_URL,
                        headers={"Authorization": f"Bearer {self._key}"},
                        json={"model": "jev-latest", "state": state, "questions": questions},
                    )
                if (response.status_code == 429 or response.status_code >= 500) and attempt < RETRIES:
                    continue
                response.raise_for_status()
                payload: object = response.json()
            except httpx.TransportError as exc:
                if attempt < RETRIES:
                    continue
                raise JevError(type(exc).__name__) from None
            except httpx.HTTPStatusError as exc:
                raise JevError(f"HTTP {exc.response.status_code}") from None
            except ValueError:
                raise JevError("not JSON") from None
            self.input_tokens += _input_tokens(payload)
            answers = _answers(payload)
            return {key: _probability(answers.get(key)) for key in questions}
        raise JevError("no answer")

    async def score(
        self, parts: Sequence[str], matched: Sequence[tuple[str, str]], others: Sequence[tuple[str, str]]
    ) -> dict[str, float | None] | None:
        """Best probability per note name, or ``None`` if Jev answered nothing.

        The *matched* notes are asked about every part of the change, the
        *others* only about the first.
        """
        async def ask(state: str, batch: Sequence[tuple[str, str]]) -> dict[str, float | None]:
            questions = {
                f"n{index}": {"type": "noul", "instructions": f"{QUESTION}{name}: {description}"}
                for index, (name, description) in enumerate(batch)
            }
            try:
                answers = await self.ask({"task": TASK, "change": state}, questions)
            except JevError as exc:
                logger.warning("Jev did not answer about {} lessons: {}", len(batch), exc)
                return {}
            return {name: answers[f"n{index}"] for index, (name, _) in enumerate(batch)}

        everything = [*matched, *others]
        work = [
            (part, notes[start:start + BATCH])
            for index, part in enumerate(parts)
            for notes in (everything if index == 0 else matched,)
            for start in range(0, len(notes), BATCH)
        ]
        results = await asyncio.gather(*(ask(part, batch) for part, batch in work))
        scores: dict[str, float | None] = {name: None for name, _ in everything}
        for result in results:
            for name, value in result.items():
                best = scores[name]
                if value is not None and (best is None or value > best):
                    scores[name] = value
        return scores if any(value is not None for value in scores.values()) else None


def _input_tokens(payload: object) -> int:
    usage = cast("dict[str, Any]", payload).get("usage") if isinstance(payload, dict) else None
    tokens = cast("dict[str, Any]", usage).get("input_tokens") if isinstance(usage, dict) else None
    return tokens if isinstance(tokens, int) else 0


def _answers(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    data = cast("dict[str, Any]", payload)
    answers = data.get("answers")
    if not isinstance(answers, dict):
        result = data.get("result")
        answers = cast("dict[str, Any]", result).get("answers") if isinstance(result, dict) else None
    return cast("dict[str, Any]", answers) if isinstance(answers, dict) else {}


def _probability(answer: object) -> float | None:
    if not isinstance(answer, dict):
        return None
    fields = cast("dict[str, Any]", answer)
    for key in ("noul", "probability", "value"):
        value = fields.get(key)
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
    return None
