from pathlib import Path

import httpx
import pytest

from nanobot.channels.gitlab_review.telegram_api import TelegramApi, TelegramApiError

TOKEN = "123:SECRET"


@pytest.mark.asyncio
async def test_transport_error_carries_no_request_and_no_token() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = httpx.AsyncClient(
        base_url=f"https://api.telegram.org/bot{TOKEN}", transport=httpx.MockTransport(fail)
    )
    api = TelegramApi(TOKEN, client=client)
    with pytest.raises(TelegramApiError) as caught:
        await api.get_updates(None)
    assert TOKEN not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    await client.aclose()


@pytest.mark.asyncio
async def test_document_is_uploaded_with_its_name(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def accept(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    report = tmp_path / "Отчёт.docx"
    report.write_bytes(b"content")
    client = httpx.AsyncClient(
        base_url=f"https://api.telegram.org/bot{TOKEN}", transport=httpx.MockTransport(accept)
    )
    assert await TelegramApi(TOKEN, client=client).send_document("5", report) == 7
    body = requests[0].read()
    assert requests[0].url.path.endswith("/sendDocument")
    assert b"content" in body and "Отчёт.docx".encode() in body
    await client.aclose()
