import logging
import traceback

import pytest

from tests.support.bot_api import BotApiStub, Failure
from tg_folder.adapters import bot_api as api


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
    ],
)
async def test_failures_are_classified_without_the_token(
    failure: Failure, expected: type[api.ApiError], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    text = "-".join(["private", "words"])  # never literally in a quoted source line
    with BotApiStub() as stub:
        async with api.BotApi(stub.token, base_url=stub.url) as client:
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
        assert error.seconds == 7


async def test_a_refused_connection_is_known_to_be_unsent() -> None:
    with BotApiStub() as stub:
        url = stub.url
    async with api.BotApi(stub.token, base_url=url) as client:
        with pytest.raises(api.NotSent) as caught:
            await client.send_message(1, "x", force_reply=False)
    assert caught.value.__context__ is None


async def test_environment_proxies_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    with BotApiStub() as stub:
        async with api.BotApi(stub.token, base_url=stub.url) as client:
            assert await client.get_me() == stub.bot_id
