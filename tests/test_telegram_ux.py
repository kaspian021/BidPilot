"""The Telegram UX layer, with Telegram fully mocked (no network)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from bidpilot.bot import BotAPIError, BotService, TelegramAPI
from bidpilot.settings_store import SettingsStore
from bidpilot.telegram_ux import (
    HELP_SECTIONS,
    SendQueue,
    TelegramUX,
    help_menu,
    help_section,
    job_keyboard,
    progress_bar,
    split_html,
    spoiler,
    user_error,
)


class RawAPI:
    """Records raw Bot API calls like ``TelegramAPI.call`` would make them."""

    def __init__(self, fail: dict[str, Exception] | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail = fail or {}
        self.sent: list[tuple] = []
        self.answered: list[str] = []

    async def call(self, method, **params):
        self.calls.append((method, params))
        if method in self.fail:
            raise self.fail[method]
        if method == "sendMessage":
            return {"message_id": 900 + len(self.calls)}
        return True

    async def send_message(self, chat_id, text, *, reply_markup=None, parse_mode="HTML"):
        self.sent.append((str(chat_id), text, reply_markup))

    async def answer_callback(self, callback_id, text=""):
        self.answered.append(callback_id)

    def methods(self):
        return [m for m, _ in self.calls]


# ---------------------------------------------------------------- reactions
async def test_working_reacts_hourglass_then_done_and_keeps_typing():
    api = RawAPI()
    ux = TelegramUX(api, refresh=0.01)
    async with ux.working(5, 11):
        await asyncio.sleep(0.05)
    reactions = [p["reaction"] for m, p in api.calls if m == "setMessageReaction"]
    assert reactions == [[{"type": "emoji", "emoji": "⏳"}], [{"type": "emoji", "emoji": "✅"}]]
    actions = [p for m, p in api.calls if m == "sendChatAction"]
    assert len(actions) >= 2 and actions[0]["action"] == "typing"  # refreshed while working
    assert api.methods()[0] == "setMessageReaction"


async def test_working_marks_failure_and_reraises():
    api = RawAPI()
    ux = TelegramUX(api)
    with pytest.raises(ValueError):
        async with ux.working(5, 11):
            raise ValueError("boom")
    assert api.calls[-1][1]["reaction"] == [{"type": "emoji", "emoji": "❌"}]


async def test_react_none_removes_and_refusal_is_not_fatal():
    api = RawAPI(fail={"setMessageReaction": BotAPIError("REACTION_INVALID")})
    ux = TelegramUX(api)
    assert await ux.react(1, 2, "✅") is False  # refused, but nothing raised
    ok = RawAPI()
    assert await TelegramUX(ok).react(1, 2, None) is True
    assert ok.calls[0][1]["reaction"] == []


async def test_chat_action_kinds_and_cancelled_refresher():
    api = RawAPI()
    ux = TelegramUX(api, refresh=0.01)
    for kind in ("upload_document", "upload_photo"):
        async with ux.action(3, kind):
            await asyncio.sleep(0.03)
    assert {p["action"] for m, p in api.calls if m == "sendChatAction"} == {"upload_document", "upload_photo"}
    before = len(api.calls)
    await asyncio.sleep(0.05)
    assert len(api.calls) == before  # the refresher stopped with the context


async def test_transport_without_raw_call_is_a_no_op():
    class Fake:
        pass

    ux = TelegramUX(Fake())
    assert not ux.enabled
    async with ux.working(1, 2):
        pass
    assert await ux.react(1, 2, "✅") is False


# ------------------------------------------------------------ status message
async def test_status_message_is_sent_once_edited_and_finished():
    api = RawAPI()
    ux = TelegramUX(api, send_gap=0)
    status = ux.status(7, "پیش‌نمایش", ["گام یک", "گام دو"])
    await status.start(job_keyboard("preview"))
    assert api.calls[0][0] == "sendMessage" and "reply_markup" in api.calls[0][1]
    status.MIN_EDIT_GAP = 0
    await status.update(done=1, note="نیمه‌راه")
    edit = api.calls[-1][1]
    assert api.calls[-1][0] == "editMessageText" and "✅ گام یک" in edit["text"] and "1/2" in edit["text"]
    await status.update(done=1, note="نیمه‌راه")  # same text: no second edit
    assert api.methods().count("editMessageText") == 1
    await status.finish("<b>تمام شد</b>")
    final = api.calls[-1][1]
    assert final["text"] == "<b>تمام شد</b>" and final["reply_markup"] == {"inline_keyboard": []}
    await status.delete()
    assert api.calls[-1][0] == "deleteMessage"


async def test_status_edits_are_throttled():
    api = RawAPI()
    ux = TelegramUX(api, send_gap=0)
    status = ux.status(7, "t", ["a", "b", "c"])
    await status.start()
    await status.update(done=1)
    await status.update(done=2)  # inside the 1 s window: skipped, not an error
    assert api.methods().count("editMessageText") == 0
    await status.update(done=2, force=True)
    assert api.methods().count("editMessageText") == 1


# ------------------------------------------------------------------ helpers
def test_split_html_stays_under_the_limit_and_balances_tags():
    body = "\n".join(f"line {i} " + "x" * 80 for i in range(120))
    chunks = split_html(f"<b>{body}</b>", 1000)
    assert len(chunks) > 5 and all(len(c) <= 1000 + 10 for c in chunks)
    for chunk in chunks:
        assert chunk.count("<b>") == chunk.count("</b>")
    assert split_html("") == [] and split_html("short") == ["short"]


def test_split_html_hard_cuts_a_giant_line():
    chunks = split_html("y" * 9000, 3800)
    assert [len(c) for c in chunks] == [3800, 3800, 1400]


def test_spoiler_error_and_progress_are_escaped():
    assert spoiler("a<b>") == "<tg-spoiler>a&lt;b&gt;</tg-spoiler>"
    message = user_error("خطا <x>", "کاری کن")
    assert "&lt;x&gt;" in message and "👉" in message
    assert progress_bar(5, 10) == "▓▓▓▓▓░░░░░" and progress_bar(0, 0) == "░" * 10


def test_job_keyboard_and_help_menu_callbacks():
    plain = job_keyboard("run")["inline_keyboard"]
    assert [b["callback_data"] for b in plain[0]] == ["job:stop:run", "job:status:run"] and len(plain) == 1
    assert job_keyboard("run", retry=True)["inline_keyboard"][1][0]["callback_data"] == "job:retry:run"
    text, markup = help_menu()
    data = {b["callback_data"] for row in markup["inline_keyboard"] for b in row}
    assert data == {f"help:{k}" for k in HELP_SECTIONS} | {"help:all"}
    assert help_section("nope") is None
    assert help_section("all", "FULL")[0] == "FULL"
    assert help_section("menu")[0] == text
    assert all(len(v[1]) < 4096 for v in HELP_SECTIONS.values())


# ---------------------------------------------------------------- send queue
async def test_send_queue_orders_one_chat_and_spaces_sends():
    queue = SendQueue(gap=0.05)
    stamps: list[float] = []

    async def job(tag):
        stamps.append(asyncio.get_running_loop().time())
        return tag

    results = await asyncio.gather(*(queue.run(1, lambda t=t: job(t)) for t in "abc"))
    assert results == ["a", "b", "c"]
    assert stamps[1] - stamps[0] >= 0.04 and stamps[2] - stamps[1] >= 0.04


# ------------------------------------------------- 429 handling in the client
@respx.mock
async def test_flood_wait_429_is_retried_after_retry_after(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("bidpilot.bot.asyncio.sleep", fake_sleep)
    route = respx.post("https://api.telegram.org/botTOKEN/sendMessage").mock(
        side_effect=[
            httpx.Response(
                429, json={"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 3}}
            ),
            httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}),
        ]
    )
    api = TelegramAPI("TOKEN")
    assert await api.call("sendMessage", chat_id="1", text="x") == {"message_id": 1}
    assert route.call_count == 2 and sleeps == [3.0]
    await api.aclose()


@respx.mock
async def test_flood_wait_gives_up_after_the_retry_budget_and_other_4xx_do_not_retry(monkeypatch):
    async def fake_sleep(delay):
        return None

    monkeypatch.setattr("bidpilot.bot.asyncio.sleep", fake_sleep)
    flood = respx.post("https://api.telegram.org/botTOKEN/sendMessage").mock(
        return_value=httpx.Response(
            429, json={"ok": False, "description": "flood", "parameters": {"retry_after": 1}}
        )
    )
    api = TelegramAPI("TOKEN")
    with pytest.raises(BotAPIError) as info:
        await api.call("sendMessage", chat_id="1", text="x")
    assert info.value.status == 429 and info.value.retry_after == 1.0
    assert flood.call_count == 1 + TelegramAPI.MAX_RETRIES

    bad = respx.post("https://api.telegram.org/botTOKEN/editMessageText").mock(
        return_value=httpx.Response(400, json={"ok": False, "description": "Bad Request"})
    )
    with pytest.raises(BotAPIError):
        await api.call("editMessageText", chat_id="1")
    assert bad.call_count == 1
    await api.aclose()


@respx.mock
async def test_a_very_long_retry_after_is_capped(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("bidpilot.bot.asyncio.sleep", fake_sleep)
    respx.post("https://api.telegram.org/botTOKEN/getMe").mock(
        side_effect=[
            httpx.Response(429, json={"ok": False, "description": "x", "parameters": {"retry_after": 9999}}),
            httpx.Response(200, json={"ok": True, "result": {}}),
        ]
    )
    api = TelegramAPI("TOKEN")
    await api.call("getMe")
    assert sleeps == [TelegramAPI.MAX_RETRY_SLEEP]
    await api.aclose()


# ---------------------------------------------------- wired into the service
def _service(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = SettingsStore(tmp_path / "settings.json")
    store.set("telegram.chat_ids", ["777"])
    api = RawAPI()
    service = BotService(store, api, config_path=str(tmp_path / "config.yaml"))
    service.ux.queue.gap = 0
    return service, api


async def test_a_message_gets_hourglass_then_check(tmp_path, monkeypatch):
    service, api = _service(tmp_path, monkeypatch)
    update = {"update_id": 1, "message": {"chat": {"id": 777}, "message_id": 42, "text": "/help"}}
    service._dispatch_update(update)
    await asyncio.gather(*service._update_tasks)
    emojis = [p["reaction"][0]["emoji"] for m, p in api.calls if m == "setMessageReaction"]
    assert emojis == ["⏳", "✅"]
    assert api.sent and "help:all" in json.dumps(api.sent[-1][2])


async def test_a_crashing_handler_ends_with_a_cross(tmp_path, monkeypatch):
    service, api = _service(tmp_path, monkeypatch)

    async def boom(update):
        raise RuntimeError("x")

    monkeypatch.setattr(service, "handle_update", boom)
    service._dispatch_update(
        {"update_id": 1, "message": {"chat": {"id": 777}, "message_id": 5, "text": "hi"}}
    )
    await asyncio.gather(*service._update_tasks)
    emojis = [p["reaction"][0]["emoji"] for m, p in api.calls if m == "setMessageReaction"]
    assert emojis == ["⏳", "❌"]


async def test_help_buttons_edit_the_menu_in_place_and_answer_first(tmp_path, monkeypatch):
    service, api = _service(tmp_path, monkeypatch)
    callback = {
        "id": "cb1",
        "data": "help:sites",
        "message": {"chat": {"id": 777}, "message_id": 31},
    }
    await service.handle_update({"callback_query": callback})
    assert api.answered == ["cb1"]  # answered before anything else
    edit = next(p for m, p in api.calls if m == "editMessageText")
    assert edit["message_id"] == 31 and "/sites" in edit["text"]
    assert edit["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "help:menu"


async def test_job_buttons_route_to_status_and_unknown_jobs_do_nothing(tmp_path, monkeypatch):
    service, api = _service(tmp_path, monkeypatch)
    routed: list[str] = []

    async def fake_handle(update):
        routed.append(update["message"]["text"])

    real = service.handle_update

    async def passthrough(update):
        if "callback_query" in update:
            await real(update)
        else:
            await fake_handle(update)

    monkeypatch.setattr(service, "handle_update", passthrough)
    for data in ("job:status:run", "job:stop:run", "job:retry:preview", "job:retry:evil", "job:zzz:run"):
        await service.handle_update(
            {"callback_query": {"id": data, "data": data, "message": {"chat": {"id": 777}, "message_id": 1}}}
        )
    assert routed == ["/status", "/stop", "/preview"]
    assert api.answered[0] == "job:status:run"


async def test_set_commands_lists_the_essentials():
    api = TelegramAPI("T")
    seen: list[dict] = []

    async def fake_call(method, **params):
        seen.append(params)

    api.call = fake_call  # type: ignore[method-assign]
    await api.set_commands()
    names = {c["command"] for c in seen[0]["commands"]}
    assert {"start", "help", "cancel", "run", "stop", "status"} <= names
