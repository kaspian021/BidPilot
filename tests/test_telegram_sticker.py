from __future__ import annotations

import asyncio

import httpx
import pytest

from bidpilot.bot import BotAPIError, TelegramAPI
from bidpilot.hourglass_sticker import STICKER_WEBP


def test_hourglass_asset_is_a_valid_static_webp():
    assert STICKER_WEBP.startswith(b"RIFF")
    assert b"WEBP" in STICKER_WEBP[:16]
    assert len(STICKER_WEBP) < 512 * 1024


def test_telegram_api_uploads_hourglass_as_multipart_webp():
    async def handler(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        assert request.method == "POST"
        assert request.url.path == "/botTEST_TOKEN/sendSticker"
        assert b'name="chat_id"' in body and b"77" in body
        assert b'filename="hourglass.webp"' in body
        assert b"Content-Type: image/webp" in body
        assert STICKER_WEBP in body
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        api = TelegramAPI("TEST_TOKEN", client=client, base_url="https://telegram.test")
        try:
            await api.send_sticker("77", STICKER_WEBP)
        finally:
            await client.aclose()

    asyncio.run(run())


def test_telegram_api_rejects_non_webp_sticker_bytes():
    async def run():
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
        )
        api = TelegramAPI("TEST_TOKEN", client=client)
        try:
            with pytest.raises(BotAPIError):
                await api.send_sticker("77", b"not a webp")
        finally:
            await client.aclose()

    asyncio.run(run())
