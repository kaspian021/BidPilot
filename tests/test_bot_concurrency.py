"""One user's slow work must never block another user's updates."""

import asyncio

from bidpilot.bot import BotService


def _service():
    svc = BotService.__new__(BotService)
    svc.handled = []
    svc.gate_event = asyncio.Event()
    return svc


async def _handle(self, update):
    text = (update.get("message") or {}).get("text", "") or "cb"
    chat = self._update_chat_key(update)
    if text == "slow":
        await self.gate_event.wait()
    self.handled.append((chat, text))


def _upd(chat, text):
    return {"update_id": 1, "message": {"chat": {"id": chat}, "text": text}}


def test_slow_user_does_not_block_other_users(monkeypatch):
    async def scenario():
        svc = _service()
        monkeypatch.setattr(BotService, "handle_update", _handle)
        svc._dispatch_update(_upd(1, "slow"))
        svc._dispatch_update(_upd(2, "hello"))
        await asyncio.sleep(0.05)
        assert ("2", "hello") in svc.handled and ("1", "slow") not in svc.handled
        svc.gate_event.set()
        await asyncio.gather(*svc._update_tasks)
        assert ("1", "slow") in svc.handled

    asyncio.run(scenario())


def test_same_chat_messages_stay_in_order_but_cancel_is_immediate(monkeypatch):
    async def scenario():
        svc = _service()
        monkeypatch.setattr(BotService, "handle_update", _handle)
        svc._dispatch_update(_upd(1, "slow"))
        svc._dispatch_update(_upd(1, "second"))
        svc._dispatch_update(_upd(1, "/cancel"))
        await asyncio.sleep(0.05)
        assert svc.handled == [("1", "/cancel")]  # 'second' waits behind 'slow'
        svc.gate_event.set()
        await asyncio.gather(*svc._update_tasks)
        assert [t for _, t in svc.handled] == ["/cancel", "slow", "second"]

    asyncio.run(scenario())
