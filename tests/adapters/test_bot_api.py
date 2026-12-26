import logging
import traceback
from typing import Any

import pytest
from aiogram.types import Message

from tests.support.bot_api import OWNER, BotApiStub, Failure
from tg_folder.adapters import bot_api as adapter
from tg_folder.domains.entities import bot as api


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (Failure(lost=True), api.Uncertain),
        (Failure(status=502), api.Uncertain),
        (Failure(status=400), api.Rejected),
        (Failure(status=403), api.Rejected),
        (Failure(status=401), api.Unauthorized),
        (Failure(status=409), api.Conflict),
        (Failure(status=429, retry_after=7), api.RetryAfter),
        # A proxy or an overloaded server answers without the usual JSON.
        (Failure(status=502, body="<html>Bad Gateway</html>"), api.Uncertain),
        (Failure(status=404, body="<html>Not Found</html>"), api.Uncertain),
        (Failure(status=413, body=""), api.Uncertain),
        (Failure(status=502, body='{"ok": false, "error_code": 502}'), api.Uncertain),
        (Failure(status=429), api.RetryAfter),
        (Failure(body="<html>OK</html>"), api.Uncertain),
        (Failure(body='{"ok": true}'), api.Uncertain),
        (Failure(body='{"ok": true, "result": {}}'), api.Uncertain),
        (Failure(body='{"ok": false, "description": "private-words"}'), api.Rejected),
    ],
)
async def test_failures_are_classified_without_the_token(
    failure: Failure, expected: type[api.ApiError], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    text = "-".join(["private", "words"])  # never literally in a quoted source line
    with BotApiStub() as stub:
        async with adapter.BotApi(stub.token, base_url=stub.url) as client:
            stub.fail("sendMessage", failure)
            with pytest.raises(expected) as caught:
                await client.send_message(1, text, force_reply=False)
            await client.get_me()
    error = caught.value
    assert error.__context__ is None and error.__cause__ is None
    shown = "".join(traceback.format_exception(error)) + repr(error) + repr(client) + caplog.text
    assert stub.token not in shown
    assert text not in shown
    if isinstance(error, api.RetryAfter):
        assert error.seconds == (failure.retry_after or 5)


async def test_a_refused_connection_is_known_to_be_unsent() -> None:
    with BotApiStub() as stub:
        url = stub.url
    async with adapter.BotApi(stub.token, base_url=url) as client:
        with pytest.raises(api.NotSent) as caught:
            await client.send_message(1, "x", force_reply=False)
    assert caught.value.__context__ is None


async def test_a_timeout_leaves_the_delivery_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "REQUEST_S", 0.1)
    with BotApiStub() as stub:
        async with adapter.BotApi(stub.token, base_url=stub.url) as client:
            stub.fail("sendMessage", Failure(delay=0.5))
            with pytest.raises(api.Uncertain):
                await client.send_message(1, "x", force_reply=False)
    assert len(stub.requests("sendMessage")) == 1


async def test_polling_asks_only_for_messages() -> None:
    with BotApiStub() as stub:
        async with adapter.BotApi(stub.token, base_url=stub.url) as client:
            assert await client.get_updates(None, wait_s=0) == []
            assert await client.get_updates(7, wait_s=0) == []
    first, second = stub.requests("getUpdates")
    assert first == {"timeout": 0, "limit": 50, "allowed_updates": ["message"]}
    assert second == {**first, "offset": 7}


async def test_only_a_text_typed_in_a_private_chat_is_returned() -> None:
    person = {"id": OWNER, "is_bot": False, "first_name": "Synthetic"}
    bot = {**person, "id": 9, "is_bot": True}
    group = {"id": -100, "type": "group", "title": "Synthetic"}
    foreign: list[dict[str, Any]] = [
        {"chat": group},
        {"chat": {"id": OWNER + 1, "type": "private"}},
        {"from": {**person, "is_bot": True}},
        {"from": {**person, "id": OWNER + 1}},
        {"sender_chat": group},
        {"via_bot": bot},
        {"edit_date": 2},
        {"is_automatic_forward": True},
        {"forward_date": 1},
        {"forward_origin": {"type": "user", "date": 1, "sender_user": person}},
        {"text": None},
    ]
    with BotApiStub() as stub:
        async with adapter.BotApi(stub.token, base_url=stub.url) as client:
            for extra in foreign:
                message = {**stub.message("text"), **extra}
                Message.model_validate(message)  # well formed, so refused for its origin
                stub.push({"message": message})
            stub.push({"edited_message": stub.message("text")})
            stub.say("typed", date=1_800_000_000)
            updates = await client.get_updates(None, wait_s=0)
    assert updates[:-1] == [api.Update(number) for number in range(100, 112)]
    assert updates[-1] == api.Update(112, OWNER, "typed", 1_800_000_000)


async def test_a_reply_counts_only_for_a_message_of_this_bot() -> None:
    with BotApiStub() as stub:
        async with adapter.BotApi(stub.token, base_url=stub.url) as client:
            mine = stub.quoted(42)
            stub.reply(42, "text")
            stub.reply(42, "text", reply_to_message={**stub.message("own"), "message_id": 42})
            stub.reply(42, "text", reply_to_message={**mine, "chat": {"id": -1, "type": "group"}})
            stub.reply(42, "text", reply_to_message={**mine, "from": None})
            updates = await client.get_updates(None, wait_s=0)
    assert [update.reply_to for update in updates] == [42, None, None, None]


async def test_malformed_updates_do_not_hide_the_others() -> None:
    with BotApiStub() as stub:
        async with adapter.BotApi(stub.token, base_url=stub.url) as client:
            stub.push({"message": {"message_id": "?"}})
            stub.push({"message": ["unexpected"]})
            stub.say("unknown origin", forward_origin={"type": "from_the_future"})
            stub.push({"from_the_future": {}})
            last = stub.say("typed")
            updates = await client.get_updates(None, wait_s=0)
            assert [update.update_id for update in updates] == list(range(100, last + 1))
            assert [update.text for update in updates] == ["", "", "", "", "typed"]


async def test_environment_proxies_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    with BotApiStub() as stub:
        async with adapter.BotApi(stub.token, base_url=stub.url) as client:
            assert await client.get_me() == stub.bot_id
