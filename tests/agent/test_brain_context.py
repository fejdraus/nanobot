import json

import httpx
import pytest

from nanobot.agent.tools import brain_context


def _serve(monkeypatch, handler):
    class _Routes:
        def transport(self):
            return httpx.MockTransport(handler)

    monkeypatch.setattr(brain_context, "ProxyRoutes", _Routes)


@pytest.mark.asyncio
async def test_jev_scores_sends_only_facts_and_reads_probabilities(monkeypatch):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"answers": {"f1": {"noul": 0.7}, "f2": {"noul": True}}})

    _serve(monkeypatch, handler)
    entries = [{"header": "Food"}, {"fact": "- likes rice", "more": []}, {"fact": "- owns a cat", "more": []}]

    assert await brain_context._jev_scores("k", "dinner?", entries) == {1: 0.7}
    assert seen["auth"] == "Bearer k"
    assert set(seen["body"]["questions"]) == {"f1", "f2"}


@pytest.mark.asyncio
async def test_jev_scores_raises_on_http_error(monkeypatch):
    _serve(monkeypatch, lambda request: httpx.Response(402))
    with pytest.raises(httpx.HTTPStatusError):
        await brain_context._jev_scores("k", "dinner?", [{"fact": "- x", "more": []}])
