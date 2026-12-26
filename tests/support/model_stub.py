"""A scripted model on 127.0.0.1 for tests with real MCP clients.

    steps = [
        Call("tg_ask", {"question": "?"}),
        Call("tg_wait", lambda results: {"request_id": results[-1].data["request_id"]}),
        "done",
    ]
    with ModelStub(steps) as model:
        ... run one client session against model.url ...
        assert model.results[1].data["status"] == "answered"

It speaks the streaming subset of the Anthropic Messages API (`POST …/messages`) and of the
OpenAI Responses API (`POST …/responses`) that Claude Code, OMP and Codex use. One stub serves one
session.

The position in the script is the number of scripted calls that already have a result in the
request, so a request repeated by the client gets the same step again. Requests that do not offer
the scripted tools (titles, summaries) get a short text and do not move the script.

Clients do not always put MCP tools into the tool list. Claude Code names them in a message and
loads the schemas through its ToolSearch tool; OMP names them in the system prompt as commands of
its bash tool. The stub follows both ways, as a real model has to.
"""

import json
import re
import shlex
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

MODEL = "stub-model"


@dataclass(frozen=True)
class Result:
    """What the client returned to the model for one call."""

    tool: str
    text: str

    @property
    def data(self) -> dict[str, Any]:
        """The JSON object of the MCP server. Clients may put their own lines around it."""
        start = self.text.find("{")
        if start < 0:
            raise AssertionError(f"{self.tool} returned no JSON: {self.text[:500]}")
        found: dict[str, Any] = json.JSONDecoder().raw_decode(self.text, start)[0]
        return found


type Arguments = dict[str, Any] | Callable[[list[Result]], dict[str, Any]]


@dataclass(frozen=True)
class Call:
    tool: str
    arguments: Arguments = field(default_factory=dict)
    shell: dict[str, Any] = field(default_factory=dict)  # more bash arguments, when used by OMP


@dataclass(frozen=True)
class _Offered:
    name: str
    namespace: str | None = None


type _Step = tuple[str, _Offered, dict[str, Any]]  # call ID, tool, arguments


class _HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    stub: ModelStub

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a client that exits leaves broken connections


class _Handler(BaseHTTPRequestHandler):
    server: _HttpServer

    def log_message(self, *_: Any) -> None:
        pass

    def _json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _refuse(self) -> None:
        self.server.stub.other.append(f"{self.command} {self.path}")
        self._json(404, {"error": {"type": "not_found_error", "message": "stub"}})

    do_GET = do_HEAD = do_CONNECT = _refuse

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        path = self.path.partition("?")[0]
        if path.endswith("/messages"):
            events = self.server.stub._messages(json.loads(raw))
        elif path.endswith("/responses"):
            events = self.server.stub._responses(json.loads(raw))
        else:
            self._refuse()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for event in events:
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        self.close_connection = True


class ModelStub:
    def __init__(self, steps: list[Call | str]) -> None:
        self.steps = steps
        self.results: list[Result] = []
        self.requests: list[dict[str, Any]] = []  # only those that offer the scripted tools
        self.unscripted: list[dict[str, Any]] = []  # the other model turns
        self.issued: set[int] = set()  # steps handed to the client
        self.other: list[str] = []  # everything that is not a model turn, including proxy use
        self.errors: list[str] = []
        self._lock = threading.Lock()
        self._server: _HttpServer | None = None

    def __enter__(self) -> ModelStub:
        self._server = _HttpServer(("127.0.0.1", 0), _Handler)
        self._server.stub = self
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    # The script

    def _next(
        self, offered: dict[str, _Offered], outputs: dict[str, str], request: dict[str, Any]
    ) -> _Step | str:
        """The next call or the final text."""
        calls = [step for step in self.steps if isinstance(step, Call)]
        named: dict[str, str] = {}
        if "ToolSearch" in offered or "bash" in offered:
            found = re.findall(r"mcp__[\w-]*_tg_[a-z]+", json.dumps(request))
            named = {_short(name): name for name in found}
        if not any(call.tool in offered or call.tool in named for call in calls):
            self.unscripted.append(request)
            return "ok"
        with self._lock:
            self.requests.append(request)
            results = []
            for index, call in enumerate(calls):
                if _call_id(index) not in outputs:
                    break
                results.append(Result(call.tool, outputs[_call_id(index)]))
            if len(results) > len(self.results):
                self.results = results
            step = self.steps[len(results)] if len(results) < len(self.steps) else "done"
            if isinstance(step, str):
                return step
            try:
                arguments = step.arguments
                ready = arguments(results) if callable(arguments) else arguments
                if step.tool in offered or "bash" in offered:
                    self.issued.add(len(results))
                if step.tool in offered:
                    return _call_id(len(results)), offered[step.tool], ready
                if "bash" in offered:
                    command = f"{named[step.tool]} -j {shlex.quote(json.dumps(ready))}"
                    shell = {"command": command, "i": "Following the script", **step.shell}
                    return _call_id(len(results)), offered["bash"], shell
                if "toolu_stub_load" in outputs:
                    raise LookupError("the client did not load the tool")
                names = ",".join(named[call.tool] for call in calls)
                return "toolu_stub_load", offered["ToolSearch"], {"query": f"select:{names}"}
            except (AssertionError, LookupError, ValueError) as error:
                self.errors.append(f"{step.tool}: {error!r}")
                return "the script cannot continue"

    # Anthropic Messages

    def _messages(self, request: dict[str, Any]) -> Iterator[dict[str, Any]]:
        offered = {
            _short(tool["name"]): _Offered(tool["name"]) for tool in request.get("tools") or []
        }
        outputs = {
            block["tool_use_id"]: _text(block.get("content"))
            for message in request["messages"]
            if isinstance(message["content"], list)
            for block in message["content"]
            if block["type"] == "tool_result"
        }
        step = self._next(offered, outputs, request)
        yield {
            "type": "message_start",
            "message": {
                "id": f"msg_{len(outputs)}",
                "type": "message",
                "role": "assistant",
                "model": request["model"],
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        }
        block: dict[str, Any]
        if isinstance(step, str):
            reason = "end_turn"
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": step}
        else:
            reason = "tool_use"
            call_id, tool, arguments = step
            block = {"type": "tool_use", "id": call_id, "name": tool.name, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
        yield {"type": "content_block_start", "index": 0, "content_block": block}
        yield {"type": "content_block_delta", "index": 0, "delta": delta}
        yield {"type": "content_block_stop", "index": 0}
        yield {
            "type": "message_delta",
            "delta": {"stop_reason": reason, "stop_sequence": None},
            "usage": {"output_tokens": 1},
        }
        yield {"type": "message_stop"}

    # OpenAI Responses

    def _responses(self, request: dict[str, Any]) -> Iterator[dict[str, Any]]:
        offered = {}
        for tool in request.get("tools") or []:
            if tool["type"] == "namespace":
                for member in tool["tools"]:
                    offered[_short(member["name"])] = _Offered(member["name"], tool["name"])
            elif tool["type"] == "function":
                offered[_short(tool["name"])] = _Offered(tool["name"])
        outputs = {
            item["call_id"]: _text(item["output"])
            for item in request["input"]
            if item.get("type") == "function_call_output"
        }
        step = self._next(offered, outputs, request)
        response = {"id": f"resp_{len(outputs)}", "object": "response", "output": []}
        yield {"type": "response.created", "response": {**response, "status": "in_progress"}}
        item: dict[str, Any]
        if isinstance(step, str):
            item = {
                "type": "message",
                "id": f"item_{len(outputs)}",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": step, "annotations": []}],
            }
        else:
            call_id, tool, arguments = step
            item = {
                "type": "function_call",
                "id": f"item_{len(outputs)}",
                "call_id": call_id,
                "name": tool.name,
                "arguments": json.dumps(arguments),
                "status": "completed",
            }
            if tool.namespace is not None:
                item["namespace"] = tool.namespace
        yield {"type": "response.output_item.done", "output_index": 0, "item": item}
        usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        done = {**response, "status": "completed", "output": [item], "usage": usage}
        yield {"type": "response.completed", "response": done}


def _call_id(index: int) -> str:
    return f"toolu_stub_{index}"


def _short(name: str) -> str:
    """`mcp__tg-work__tg_ask` and `mcp__tg_work_tg_ask` are `tg_ask`."""
    found = re.search(r"tg_[a-z]+$", name)
    return found.group() if found else name


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(block.get("text", "") for block in content or [])
