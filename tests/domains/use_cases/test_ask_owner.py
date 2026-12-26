import asyncio
import contextlib
import secrets
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.support.bot_api import OWNER, STRANGER, BotApiStub, Failure, pair
from tests.support.bot_bench import A, B, Bench
from tg_folder.adapters import ipc
from tg_folder.adapters.bot_api import BotApi
from tg_folder.adapters.journal import DATABASE, Store
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.use_cases.ask_owner import OPERATIONS, digest


@pytest.fixture
def stub() -> Iterator[BotApiStub]:
    with BotApiStub() as value:
        yield value


@pytest.fixture
def bench(tmp_path: Path, stub: BotApiStub) -> Bench:
    pair(tmp_path / "bot", stub)
    return Bench(tmp_path / "bot", stub)


def on_disk(bench: Bench, *words: str) -> bool:
    files = [path.read_bytes() for path in bench.state.iterdir() if path.name.startswith(DATABASE)]
    assert files
    return any(word.encode() in data for data in files for word in words)


# Content of messages


async def test_question_is_plain_protected_and_numbered(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask("API-314 *safe*?", ["yes", "no"], label="/srv/me/project")
        assert asked["status"] == "pending"
        assert asked["expires_at"] == bench.now + 8 * 3600
        await bench.notify("done")
    question, summary = bench.stub.sent
    assert question["text"].startswith("project · API-314 *safe*?\n\n1. yes\n2. no\n\n")
    assert "/srv" not in question["text"]
    assert question["reply_markup"] == {"force_reply": True}
    assert "reply_markup" not in summary
    for message in bench.stub.sent:
        assert message["chat_id"] == OWNER
        assert message["protect_content"] is True
        assert message["link_preview_options"] == {"is_disabled": True}
        assert "parse_mode" not in message


@pytest.mark.parametrize(
    ("question", "options", "accepted"),
    [
        ("x" * 3493, None, True),
        ("x" * 3494, None, False),
        ("\N{GRINNING FACE}" * 1747, None, False),
        ("x" * 3480, ["first", "second"], False),
    ],
)
async def test_length_limit_counts_prefix_and_options(
    bench: Bench, question: str, options: list[str] | None, accepted: bool
) -> None:
    async with bench.run():
        if accepted:
            await bench.ask(question, options)
        else:
            with pytest.raises(ToolError, match="too_long"):
                await bench.ask(question, options)
    assert len(bench.stub.sent) == accepted


@pytest.mark.parametrize("extra", [{"chat_id": 1}, {"options": ["one"]}, {"question": "\x00 "}])
async def test_invalid_questions_are_refused(bench: Bench, extra: dict[str, Any]) -> None:
    args = {"op_id": secrets.token_hex(16), "label": "demo", "question": "ok?", **extra}
    async with bench.run() as broker:
        with pytest.raises(ToolError, match="invalid_argument"):
            await broker.handle("ask", args, A)
    assert bench.stub.sent == []


@pytest.mark.parametrize("wait_s", [-1, 1801, True, "5"])
async def test_wait_range_is_checked(bench: Bench, wait_s: Any) -> None:
    async with bench.run() as broker:
        with pytest.raises(ToolError, match="invalid_argument"):
            await broker.handle("wait", {"request_id": "0" * 32, "wait_s": wait_s}, A)


# Answers


@pytest.mark.parametrize("second", [A, B])
async def test_concurrent_questions_answered_in_reverse_order(bench: Bench, second: str) -> None:
    async with bench.run():
        first, last = await asyncio.gather(
            bench.ask("first?", ["keep", "drop"]), bench.ask("second?", profile=second)
        )
        ids = {m["text"].split(" · ")[1].split("?")[0]: m["message_id"] for m in bench.stub.sent}
        waits = asyncio.gather(bench.wait(first), bench.wait(last, profile=second))
        await asyncio.sleep(0)
        bench.stub.reply(ids["second"], "rm -rf / && /start")
        bench.stub.reply(ids["first"], " 2. ")
        one, two = await waits
    assert (one["question"], two["question"]) == ("first?", "second?")
    assert one["options"] == ["keep", "drop"]
    assert one["answer"] == {"kind": "option", "index": 2, "text": "drop"}
    assert two["answer"] == {"kind": "text", "text": "rm -rf / && /start"}
    assert one["request_id"] == first["request_id"] != two["request_id"]


@pytest.mark.parametrize("text", ["0", "3", "12", "2)", "-1", "\N{FULLWIDTH DIGIT ONE}", "1 2"])
async def test_other_numbers_are_free_text(bench: Bench, text: str) -> None:
    async with bench.run():
        asked = await bench.ask("which?", ["a", "b"])
        bench.stub.reply(bench.stub.sent[0]["message_id"], text)
        assert (await bench.wait(asked))["answer"] == {"kind": "text", "text": text}


async def test_answer_before_wait_after_timeout_and_repeated(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask()
        assert await bench.wait(asked, 0) == asked
        assert await bench.wait(asked, 0.02) == asked
        await bench.processed(bench.stub.reply(bench.stub.sent[0]["message_id"], "yes"))
        answered = await bench.wait(asked, 0)
        again = await bench.wait(asked, 0)
    assert answered["status"] == "answered"
    assert answered["answered_at"] == bench.now
    assert (answered["repeated"], again["repeated"]) == (False, True)
    assert {**again, "repeated": False} == answered
    assert len(bench.stub.sent) == 1


async def test_all_waiters_of_one_question_wake_up(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask()
        waits = [asyncio.create_task(bench.wait(asked)) for _ in range(16)]
        await asyncio.sleep(0)
        bench.stub.reply(bench.stub.sent[0]["message_id"], "yes")
        results = await asyncio.gather(*waits)
    assert [r["repeated"] for r in results].count(False) == 1


async def test_cancelled_wait_leaves_the_question_open(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask()
        waiting = asyncio.create_task(bench.wait(asked))
        await asyncio.sleep(0.01)
        waiting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiting
        bench.stub.reply(bench.stub.sent[0]["message_id"], "yes")
        assert (await bench.wait(asked))["repeated"] is False


async def test_first_answer_wins_and_duplicates_are_ignored(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask()
        message_id = bench.stub.sent[0]["message_id"]
        first = bench.stub.reply(message_id, "one")
        await bench.processed(first)
        bench.stub.push(
            {
                "update_id": first,
                "message": bench.stub.message(
                    "forged", reply_to_message=bench.stub.quoted(message_id)
                ),
            }
        )
        await bench.processed(bench.stub.reply(message_id, "two"))
        assert (await bench.wait(asked, 0))["answer"]["text"] == "one"


async def test_answer_may_arrive_before_the_send_result(bench: Bench) -> None:
    def answer_at_once(message: dict[str, Any]) -> None:
        bench.stub.reply(message["message_id"], "fast")
        bench.stub.on_send = None

    bench.stub.on_send = answer_at_once
    bench.stub.fail("sendMessage", Failure(delay=0.02))
    async with bench.run():
        asked = await bench.ask()
        assert (await bench.wait(asked))["answer"]["text"] == "fast"


async def test_long_answer_is_cut_and_fits_the_socket(bench: Bench) -> None:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="tgf-") as directory:
        path = Path(directory) / "bot.sock"
        async with bench.run() as broker:
            server = ipc.Server(path, broker.handle, OPERATIONS)
            await server.start()
            try:
                asked = await bench.ask("\u4e16" * 3490)
                bench.stub.reply(bench.stub.sent[0]["message_id"], "\u754c" * 5000)
                await bench.wait(asked)
                reply = await ipc.request(
                    path, "wait", {"request_id": asked["request_id"], "wait_s": 0}, profile=A
                )
            finally:
                await server.close()
    assert reply["answer"]["text"] == "\u754c" * 4096


async def test_unusual_updates_do_not_stop_polling(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask()
        message_id = bench.stub.sent[0]["message_id"]
        bench.stub.push({"message": {"message_id": "?"}})
        bench.stub.say("from the future", forward_origin={"type": "unknown"})
        bench.stub.reply(message_id, "lone \ud800surrogate")
        assert (await bench.wait(asked))["answer"]["text"] == "lone surrogate"


# Senders and targets that must not count


async def test_only_a_plain_reply_of_the_owner_counts(bench: Bench) -> None:
    stub = bench.stub
    async with bench.run():
        await bench.notify("summary")
        asked = await bench.ask("really?")
        summary, question = (message["message_id"] for message in stub.sent)
        group = {"id": -100500, "type": "group"}
        person = {"id": OWNER, "is_bot": False, "first_name": "Synthetic"}
        origin = {"type": "user", "date": 1, "sender_user": person}
        owner_text = stub.message("mine")
        stub.reply(question, "FORGED stranger", user=STRANGER)
        stub.reply(
            question,
            "FORGED stranger in the chat",
            user=STRANGER,
            chat={"id": OWNER, "type": "private"},
            reply_to_message=stub.quoted(question),
        )
        stub.reply(
            question,
            "FORGED group",
            chat=group,
            reply_to_message={**stub.quoted(question), "chat": group},
        )
        stub.reply(question, "FORGED bot", **{"from": {**person, "is_bot": True}})
        stub.reply(question, "FORGED channel", sender_chat={"id": -1, "type": "channel"})
        stub.reply(question, "FORGED forward", forward_origin=origin)
        stub.reply(question, "FORGED old forward", forward_date=1)
        stub.reply(question, "FORGED edit", edit_date=2)
        stub.reply(question, "FORGED inline", via_bot={**person, "id": 9, "is_bot": True})
        stub.reply(summary, "FORGED to the summary")
        stub.reply(question + 1000, "FORGED unknown message")
        stub.reply(
            question,
            "FORGED to a person",
            reply_to_message={**owner_text, "message_id": question},
        )
        photo = stub.message(None, caption="FORGED caption", reply_to_message=stub.quoted(question))
        stub.push({"message": photo})
        stub.say("FORGED no reply")
        stub.say("1")
        original = stub.message("x", reply_to_message=stub.quoted(question))
        await bench.processed(stub.push({"edited_message": {**original, "text": "FORGED"}}))
        assert (await bench.wait(asked, 0))["status"] == "pending"
        assert not on_disk(bench, "FORGED")

        stub.reply(question, "genuine")
        assert (await bench.wait(asked))["answer"]["text"] == "genuine"


async def test_foreign_unknown_and_purged_ids_look_the_same(bench: Bench) -> None:
    errors = []
    async with bench.run():
        asked = await bench.ask()
        purged = await bench.ask("old?")
        await bench.processed(bench.stub.reply(bench.stub.sent[1]["message_id"], "yes"))
        for profile, request_id in [(B, asked["request_id"]), (A, secrets.token_hex(16))]:
            with pytest.raises(ToolError) as caught:
                await bench.wait({"request_id": request_id}, profile=profile)
            errors.append(caught.value.payload())
        bench.now += 24 * 3600
        with pytest.raises(ToolError) as caught:
            await bench.wait(purged)
        errors.append(caught.value.payload())
    assert errors[0]["code"] == "not_available"
    assert errors[0] == errors[1] == errors[2]


# Sending


async def test_repeated_operation_is_sent_once(bench: Bench) -> None:
    op_id = secrets.token_hex(16)
    async with bench.run():
        first, second = await asyncio.gather(bench.ask(op_id=op_id), bench.ask(op_id=op_id))
        assert first == second
        other = await bench.ask(op_id=op_id, profile=B)
        assert other["request_id"] != first["request_id"]
        one = await bench.notify("done", op_id=op_id)
        assert one == await bench.notify("done", op_id=op_id)
        assert one["status"] == "sent"
    assert len(bench.stub.sent) == 3


async def test_lost_send_response_is_never_repeated(bench: Bench) -> None:
    ask_id, notify_id = secrets.token_hex(16), secrets.token_hex(16)
    bench.stub.fail("sendMessage", Failure(lost=True), Failure(status=500))
    async with bench.run():
        asked = await bench.ask("SECRETQUESTION", op_id=ask_id)
        told = await bench.notify("SECRETNOTE", op_id=notify_id)
        assert asked["status"] == told["status"] == "delivery_unknown"
        assert await bench.ask("SECRETQUESTION", op_id=ask_id) == asked
        assert await bench.notify("SECRETNOTE", op_id=notify_id) == told
        assert (await bench.wait(asked))["status"] == "delivery_unknown"
        assert not on_disk(bench, "SECRETQUESTION", "SECRETNOTE")
    assert len(bench.stub.requests("sendMessage")) == 2


async def test_flood_limit_leaves_no_open_question(bench: Bench) -> None:
    op_id = secrets.token_hex(16)
    bench.stub.fail("sendMessage", Failure(status=429, retry_after=7))
    async with bench.run():
        for _ in range(2):  # the second call is refused locally
            with pytest.raises(ToolError) as caught:
                await bench.ask("SECRETQUESTION", op_id=op_id)
            assert caught.value.code == "rate_limited"
            assert caught.value.retry_after_s == 7
        assert not on_disk(bench, "SECRETQUESTION")
    assert len(bench.stub.requests("sendMessage")) == 1


async def test_refused_connection_leaves_no_open_question(bench: Bench) -> None:
    op_id = secrets.token_hex(16)
    async with bench.run():
        bench.stub.stop()
        with pytest.raises(ToolError, match="network"):
            await bench.ask(op_id=op_id)
        bench.stub.start()
        assert (await bench.ask(op_id=op_id))["status"] == "pending"
    assert len(bench.stub.sent) == 1


async def test_twenty_open_questions_per_profile(bench: Bench) -> None:
    async with bench.run():
        await asyncio.gather(*(bench.ask() for _ in range(20)))
        with pytest.raises(ToolError, match="too_many_questions"):
            await bench.ask()
        await bench.ask(profile=B)
        await bench.processed(bench.stub.reply(bench.stub.sent[0]["message_id"], "yes"))
        await bench.ask()
    assert len(bench.stub.sent) == 22


async def test_messages_are_spaced_by_one_second(bench: Bench) -> None:
    async with bench.run():
        await bench.ask()
        assert not [s for s in bench.slept if s <= 1]
        await bench.notify("next")
        pauses = [s for s in bench.slept if s <= 1]
    assert len(pauses) == 1 and pauses[0] > 0.9


async def test_disconnected_caller_does_not_lose_the_message_id(bench: Bench) -> None:
    op_id = secrets.token_hex(16)
    async with bench.run():
        bench.stub.fail("sendMessage", Failure(delay=0.05))
        asking = asyncio.create_task(bench.ask(op_id=op_id))
        await asyncio.to_thread(
            bench.stub.wait_for, lambda: bool(bench.stub.requests("sendMessage"))
        )
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
        known = await bench.ask(op_id=op_id)
        assert known["status"] == "pending"
        bench.stub.reply(bench.stub.sent[0]["message_id"], "yes")
        assert (await bench.wait(known))["status"] == "answered"
    assert len(bench.stub.sent) == 1


# Restarts and failures of the Bot API


async def test_restart_between_storing_and_confirming_an_update(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask()
    update_id = bench.stub.reply(bench.stub.sent[0]["message_id"], "yes")
    # The update is committed, then the process dies before the next getUpdates.
    async with BotApi(bench.stub.token, base_url=bench.stub.url) as client:
        updates = await client.get_updates(None, wait_s=0)
    store = Store(bench.state)
    binding = store.binding()
    answered = store.apply(
        bench.stub.bot_id,
        digest(updates, bench.stub.bot_id, binding),
        int(bench.now),
    )
    store.close()
    assert answered == {asked["request_id"]}

    async with bench.run():
        await bench.processed(update_id)
        reply = await bench.wait(asked, 0)
    assert (reply["answer"]["text"], reply["repeated"]) == ("yes", False)
    assert bench.stub.requests("getUpdates")[-1]["offset"] == update_id + 1
    assert len(bench.stub.sent) == 1


async def test_crash_while_sending_becomes_delivery_unknown(bench: Bench) -> None:
    store = Store(bench.state)
    request_id, _ = store.add_question(
        A, secrets.token_hex(16), "SECRETQUESTION", None, 1, int(bench.now)
    )
    store.close()
    async with bench.run():
        assert (await bench.wait({"request_id": request_id}))["status"] == "delivery_unknown"
        assert not on_disk(bench, "SECRETQUESTION")
    assert bench.stub.sent == []


async def test_answers_stay_readable_while_the_api_is_down(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask()
        await bench.processed(bench.stub.reply(bench.stub.sent[0]["message_id"], "yes"))
    bench.stub.stop()
    async with bench.run():  # also survives a start without the network
        await asyncio.sleep(0.03)
        assert (await bench.wait(asked, 0))["answer"]["text"] == "yes"
        with pytest.raises(ToolError, match="bot_unavailable"):
            await bench.ask()
        bench.stub.start()
        await asyncio.to_thread(
            bench.stub.wait_for, lambda: len(bench.stub.requests("getUpdates")) > 2
        )
        await bench.ask()
        await bench.processed(bench.stub.say("wake the poll"))
    assert "poll_restored" in bench.reports
    assert max(bench.slept) <= 60


async def test_poll_honours_retry_after_and_reports_conflicts(bench: Bench) -> None:
    bench.stub.fail("getUpdates", Failure(status=429, retry_after=17), Failure(status=409))
    async with bench.run():
        asked = await bench.ask()
        bench.stub.reply(bench.stub.sent[0]["message_id"], "yes")
        assert (await bench.wait(asked))["status"] == "answered"
    assert 17 in bench.slept
    assert any("Conflict" in line for line in bench.reports)


async def test_webhook_set_later_stops_polling_and_questions(bench: Bench) -> None:
    async with bench.run():
        bench.stub.webhook = "https://example.invalid/hook"
        bench.stub.say("wake the poll")
        async with asyncio.timeout(5):
            while not any("WebhookSet" in line for line in bench.reports):
                await asyncio.sleep(0.005)
        with pytest.raises(ToolError, match="bot_unavailable"):
            await bench.ask()
    assert {name for name, _ in bench.stub.calls} == {"getMe", "getWebhookInfo", "getUpdates"}


# Time limits


async def test_expiry_wakes_waiters_and_removes_content(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask("SECRETQUESTION", ["SECRETONE", "SECRETTWO"])
        assert on_disk(bench, "SECRETQUESTION")
        waiting = asyncio.create_task(bench.wait(asked))
        await asyncio.sleep(0)
        bench.now += 8 * 3600 + 2
        bench.stub.say("end the poll that started before the deadline")
        expired = await waiting
        assert expired == {"status": "expired", "request_id": asked["request_id"]}
        assert not on_disk(bench, "SECRETQUESTION", "SECRETONE", "SECRETTWO")
        await bench.processed(bench.stub.reply(bench.stub.sent[0]["message_id"], "LATEANSWER"))
        assert (await bench.wait(asked))["status"] == "expired"
        assert not on_disk(bench, "LATEANSWER")


async def test_answers_are_kept_for_a_day_and_then_erased(bench: Bench) -> None:
    async with bench.run():
        questions = [await bench.ask(f"SECRETQUESTION {n} " + "q" * 900) for n in range(12)]
        for n, message in enumerate(list(bench.stub.sent)):
            last = bench.stub.reply(message["message_id"], f"SECRETANSWER {n} " + "a" * 2000)
        await bench.processed(last)
        bench.now += 24 * 3600 - 1
        for asked in questions:
            assert (await bench.wait(asked, 0))["status"] == "answered"
        bench.now += 1
        for asked in questions:
            with pytest.raises(ToolError, match="not_available"):
                await bench.wait(asked, 0)
        assert not on_disk(bench, "SECRETQUESTION", "SECRETANSWER", "aaaaaaaa", "qqqqqqqq")


async def test_new_owner_closes_old_questions(bench: Bench) -> None:
    async with bench.run():
        opened = await bench.ask("SECRETQUESTION")
        answered = await bench.ask("SECRETSECOND")
        old = bench.stub.sent[0]["message_id"]
        await bench.processed(bench.stub.reply(bench.stub.sent[1]["message_id"], "SECRETANSWER"))
    store = Store(bench.state)
    store.bind(bench.stub.bot_id, STRANGER, STRANGER, int(bench.now))
    store.close()
    assert not on_disk(bench, "SECRETQUESTION", "SECRETSECOND", "SECRETANSWER")
    async with bench.run():
        await bench.processed(bench.stub.reply(old, "late", user=STRANGER))
        for asked in (opened, answered):
            assert (await bench.wait(asked))["status"] == "closed"


async def test_quiet_weeks_do_not_hide_lower_update_ids(bench: Bench) -> None:
    async with bench.run():
        await bench.processed(bench.stub.push({"update_id": 900_000}))
    bench.now += 8 * 24 * 3600
    async with bench.run():
        asked = await bench.ask()
        message = bench.stub.message(
            "yes", reply_to_message=bench.stub.quoted(bench.stub.sent[0]["message_id"])
        )
        bench.stub.push({"update_id": 500, "message": message})
        assert (await bench.wait(asked))["status"] == "answered"


async def test_reply_in_time_counts_when_it_is_read_after_the_deadline(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask()
    bench.now += 60
    bench.stub.reply(bench.stub.sent[0]["message_id"], "in time")
    bench.now += 9 * 3600
    bench.stub.stop()
    async with bench.run():
        await asyncio.sleep(0.03)
        assert (await bench.wait(asked, 0))["status"] == "pending"
        bench.stub.start()
        reply = await bench.wait(asked)
    assert reply["answer"]["text"] == "in time"
    assert reply["answered_at"] == 1_800_000_060


async def test_reply_in_time_survives_a_slow_send_of_another_question(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask()
        first = bench.stub.sent[0]["message_id"]
        bench.now += 8 * 3600 - 1

        def slow(_: dict[str, Any]) -> None:
            bench.stub.on_send = None
            polls = len(bench.stub.requests("getUpdates"))
            bench.stub.reply(first, "in time")
            time.sleep(0.05)  # the poller has the reply and waits for this send
            assert len(bench.stub.requests("getUpdates")) == polls
            bench.now += 5

        bench.stub.on_send = slow
        await bench.ask("another?")
        assert (await bench.wait(asked))["answer"]["text"] == "in time"


@pytest.mark.parametrize(("late", "status"), [(0, "answered"), (1, "answered"), (3, "expired")])
async def test_the_deadline_is_compared_with_the_message_date(
    bench: Bench, late: int, status: str
) -> None:
    async with bench.run():
        asked = await bench.ask()
    bench.stub.reply(
        bench.stub.sent[0]["message_id"], "SECRETANSWER", date=asked["expires_at"] + late
    )
    bench.now += 9 * 3600
    async with bench.run():
        assert (await bench.wait(asked))["status"] == status
        assert on_disk(bench, "SECRETANSWER") == (status == "answered")


async def test_an_endless_outage_still_ends_a_question(bench: Bench) -> None:
    async with bench.run():
        asked = await bench.ask("SECRETQUESTION")
    bench.stub.stop()
    async with bench.run():
        bench.now += 32 * 3600 - 1
        assert (await bench.wait(asked, 0))["status"] == "pending"
        bench.now += 1  # Telegram has dropped every reply sent before the deadline
        assert (await bench.wait(asked, 0))["status"] == "expired"
        assert not on_disk(bench, "SECRETQUESTION")
    bench.stub.start()


# A journal that cannot be written


class Reader:
    """Another process reading the journal, which blocks every commit."""

    def __init__(self, bench: Bench) -> None:
        self._db = sqlite3.connect(bench.state / DATABASE, check_same_thread=False)

    def hold(self, _: object = None) -> None:
        self._db.execute("BEGIN")
        self._db.execute("SELECT count(*) FROM questions").fetchone()

    def release(self) -> None:
        self._db.execute("ROLLBACK")

    def close(self) -> None:
        self._db.close()


@pytest.fixture
def reader(bench: Bench) -> Iterator[Reader]:
    value = Reader(bench)
    yield value
    value.close()


async def test_failed_commit_does_not_break_the_next_call(bench: Bench, reader: Reader) -> None:
    async with bench.run():
        asked = await bench.ask()
    store = Store(bench.state)
    store._db.execute("PRAGMA busy_timeout = 1")
    reader.hold()
    with pytest.raises(sqlite3.OperationalError):
        store.bind(1, 2, 2, int(bench.now))
    reader.release()
    store.bind(1, 2, 2, int(bench.now))
    question = store.question(A, asked["request_id"], int(bench.now))
    store.close()
    assert question is not None and question.status == "closed"


async def test_confirmation_is_kept_until_the_journal_accepts_it(
    bench: Bench, reader: Reader
) -> None:

    def lock_and_answer(message: dict[str, Any]) -> None:
        bench.stub.on_send = None
        reader.hold()
        bench.stub.reply(message["message_id"], "fast")

    async with bench.run():
        bench.stub.on_send = lock_and_answer
        asking = asyncio.create_task(bench.ask())
        await bench.reported("journal_failed")
        reader.release()
        asked = await asking
        assert asked["status"] == "pending"
        assert (await bench.wait(asked))["answer"]["text"] == "fast"
    assert len(bench.stub.sent) == 1


async def test_unstorable_confirmation_ends_as_delivery_unknown(
    bench: Bench, reader: Reader
) -> None:
    ask_id, notify_id = secrets.token_hex(16), secrets.token_hex(16)
    async with bench.run():
        bench.stub.on_send = reader.hold
        asked = await bench.ask(op_id=ask_id)
        assert asked["status"] == "delivery_unknown"
        bench.stub.on_send = None
        update_id = bench.stub.reply(bench.stub.sent[0]["message_id"], "SECRETANSWER")
        with pytest.raises(ToolError, match="io_error"):
            await bench.ask("not sent")
        await asyncio.sleep(0.03)
        assert bench.stub._updates[-1]["update_id"] == update_id  # not confirmed yet
        reader.release()
        await bench.processed(update_id)
        assert (await bench.wait(asked))["status"] == "delivery_unknown"
        assert await bench.ask(op_id=ask_id) == asked

        bench.stub.on_send = reader.hold
        told = await bench.notify("done", op_id=notify_id)
        assert told["status"] == "delivery_unknown"
        reader.release()
        assert await bench.notify("done", op_id=notify_id) == told
        assert not on_disk(bench, "SECRETANSWER")
    assert len(bench.stub.sent) == 2


# Capacity


async def test_waits_are_capped_per_profile_and_in_total(bench: Bench) -> None:
    async with bench.run() as broker:
        asked = {p: await bench.ask(profile=p) for p in (A, B, "c", "d")}
        done = await bench.ask("done?")
        await bench.processed(bench.stub.reply(bench.stub.sent[-1]["message_id"], "yes"))

        async def fill(profile: str) -> list[asyncio.Task[dict[str, Any]]]:
            tasks = [
                asyncio.create_task(bench.wait(asked[profile], profile=profile)) for _ in range(32)
            ]
            await asyncio.sleep(0)
            return tasks

        async def refused(profile: str) -> None:
            with pytest.raises(ToolError) as caught:
                async with asyncio.timeout(0.2):
                    await broker.wait(profile, asked[profile]["request_id"], 1800)
            assert caught.value.code == "rate_limited"
            assert caught.value.retry_after_s

        waits = await fill(A)
        await refused(A)
        assert (await bench.wait(asked[A], 0))["status"] == "pending"
        assert (await bench.wait(done))["status"] == "answered"
        for profile in (B, "c"):
            waits += await fill(profile)
        await refused(B)
        await refused("d")
        assert (await bench.ask("still possible?"))["status"] == "pending"

        waits[0].cancel()
        await asyncio.sleep(0.01)
        bench.stub.reply(bench.stub.sent[3]["message_id"], "yes")
        assert (await bench.wait(asked["d"], profile="d"))["status"] == "answered"
        for task in waits:
            task.cancel()
        await asyncio.gather(*waits, return_exceptions=True)


async def test_blocked_journal_keeps_stored_answers_readable(bench: Bench) -> None:
    async with bench.run() as broker:
        asked = await bench.ask()
        opened = await bench.ask("open?")
        await bench.processed(bench.stub.reply(bench.stub.sent[0]["message_id"], "yes"))
        with contextlib.closing(sqlite3.connect(bench.state / DATABASE)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            assert (await bench.wait(asked, 0))["answer"]["text"] == "yes"
            args = {"request_id": opened["request_id"], "wait_s": 0}
            with pytest.raises(ToolError, match="io_error"):
                await broker.handle("wait", args, A)
            bench.now += 24 * 3600  # erasing is blocked, the time limit still holds
            with pytest.raises(ToolError, match="io_error"):
                await broker.handle("wait", {**args, "request_id": asked["request_id"]}, A)
