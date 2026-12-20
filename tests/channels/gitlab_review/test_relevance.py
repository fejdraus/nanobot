import json

import httpx
import pytest

from nanobot.channels.gitlab_review import relevance
from nanobot.channels.gitlab_review.relevance import JevError, JevScorer


@pytest.mark.asyncio
async def test_notes_are_scored_in_batches_and_answers_read() -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        answers = {
            key: {"noul": 0.9 if "relevant" in question["instructions"] else 0.1}
            for key, question in body["questions"].items()
        }
        return httpx.Response(200, json={"answers": answers})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    notes = [(f"note{i}.md", "relevant" if i == 21 else "other") for i in range(125)]
    scores = await JevScorer("key", client=client).score(["MR state"], notes[:3], notes[3:])
    await client.aclose()
    assert scores is not None and len(scores) == 125
    assert scores["note21.md"] == 0.9 and scores["note0.md"] == 0.1
    assert sorted(len(batch["questions"]) for batch in seen) == [25, 100]
    assert all(batch["state"] == {"task": relevance.TASK, "change": "MR state"} for batch in seen)


@pytest.mark.asyncio
async def test_failure_gives_none_so_tags_stand(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relevance, "BACKOFF_S", 0)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(503)))
    assert await JevScorer("key", client=client).score(["s"], [("a.md", "x")], []) is None
    await client.aclose()


@pytest.mark.asyncio
async def test_a_note_counts_by_its_best_part_and_no_answer_is_not_zero() -> None:
    asked: list[tuple[bool, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        second = body["state"]["change"] == "second part"
        asked.append((second, len(body["questions"])))
        return httpx.Response(200, json={"answers": {"n0": {"noul": 0.9 if second else 0.1}}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    scores = await JevScorer("key", client=client).score(["first part", "second part"], [("a.md", "x")], [("b.md", "y")])
    await client.aclose()
    assert scores == {"a.md": 0.9, "b.md": None}
    assert sorted(asked) == [(False, 2), (True, 1)]


@pytest.mark.asyncio
async def test_a_passing_failure_is_retried_and_a_refusal_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relevance, "BACKOFF_S", 0)
    statuses = [503, 429, 200, 402]
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(statuses[len(seen)])
        return httpx.Response(seen[-1], json={"answers": {"q": {"noul": 0.4}}, "usage": {"input_tokens": 7}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    jev = JevScorer("key", client=client)
    assert await jev.ask("s", {"q": {}}) == {"q": 0.4}
    assert jev.input_tokens == 7
    with pytest.raises(JevError, match="402"):
        await jev.ask("s", {"q": {}})
    await client.aclose()
    assert seen == statuses
