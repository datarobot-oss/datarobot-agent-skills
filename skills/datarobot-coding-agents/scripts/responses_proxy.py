#!/usr/bin/env python3
# Copyright (c) 2026 DataRobot, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local OpenAI Responses -> DataRobot chat-completions proxy for coding agents.

Codex speaks the OpenAI Responses API; every DataRobot model speaks chat completions.
This proxy sits on 127.0.0.1, accepts ``POST /v1/responses``, translates it to a chat
completion request, adds the DataRobot credential, and translates the streamed reply
back into Responses events. Standard library only.

The model name in the request picks the route, so one proxy serves every model:

    deployment/<id>   -> {endpoint}/deployments/<id>/chat/completions
    anything else     -> {endpoint}/genai/llmgw/chat/completions  (LLM Gateway id)

Credentials come from DATAROBOT_ENDPOINT / DATAROBOT_API_TOKEN, else drconfig.yaml, and
are read once at startup. They are read again only when DataRobot answers 401 or 403, and
the request is retried once if they changed. The key clients must present to this proxy
lives in the data directory and is not the DataRobot token. Nothing here is ever printed.
"""

from __future__ import annotations

import argparse
import hmac
import http.client
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger("responses_proxy")

SERVICE_NAME = "datarobot-codex-helper"
DEFAULT_PORT = 4310
PORT_ENV = "DR_CODEX_HELPER_PORT"
AUTH_FAILURE_STATUSES = (401, 403)

DEPLOYMENT_PREFIX = "deployment/"
DEPLOYED_LLM_MODEL = "datarobot-deployed-llm"
GATEWAY_PATH = "/genai/llmgw/chat/completions"
SUPPORTED_TOOL_TYPES = frozenset({"function"})
UPSTREAM_TIMEOUT_SECONDS = 600
MAX_STORED_CONVERSATIONS = 256

_TEXT_PART_TYPES = ("text", "input_text", "output_text")
_IMAGE_PLACEHOLDER = "[image omitted: the gateway does not support image input]"
# Chat completions has no developer role; DataRobot's providers reject it.
_ROLE_MAP = {"developer": "system"}

# resp_id -> full chat-completions history, so previous_response_id can rebuild a turn.
_CONVERSATIONS: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()


# --- paths, local key, credentials ---------------------------------------------------------


class UsageError(Exception):
    """A problem the user can fix; reported without a traceback."""


def data_dir() -> Path:
    """The per-user data folder for this platform. Always user-writable, never needs admin."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / SERVICE_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / SERVICE_NAME


KEY_FILE = data_dir() / "key.json"


def port() -> int:
    return int(os.environ.get(PORT_ENV) or DEFAULT_PORT)


def write_private(path: Path, text: str) -> None:
    """Atomically write *text* to *path*, owner-only where the platform supports it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def local_key() -> str:
    """The key Codex presents to this proxy, created on first use. Not the DataRobot token."""
    if KEY_FILE.is_file():
        try:
            return str(json.loads(KEY_FILE.read_text(encoding="utf-8"))["key"])
        except (json.JSONDecodeError, KeyError):
            log.warning("key file unreadable; creating a new key")
    key = secrets.token_hex(32)
    write_private(KEY_FILE, json.dumps({"key": key}))
    return key


def drconfig_path() -> Path:
    explicit = os.environ.get("DATAROBOT_CONFIG_FILE")
    if explicit:
        return Path(explicit)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "datarobot" / "drconfig.yaml"


def read_drconfig(path: Path) -> dict[str, str]:
    """Top-level `endpoint` and `token` from a drconfig.yaml-style file."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"(endpoint|token)\s*:\s*(\S.*?)\s*$", line)
        if match and match.group(1) not in values:
            value = re.sub(r"\s+#.*$", "", match.group(2))
            values[match.group(1)] = value.strip().strip("'\"")
    return values


def load_credentials() -> tuple[str, str]:
    """Endpoint and token as a pair from one source: the environment, else drconfig.yaml."""
    endpoint = os.environ.get("DATAROBOT_ENDPOINT", "").strip()
    token = os.environ.get("DATAROBOT_API_TOKEN", "").strip()
    if not (endpoint and token):
        config = read_drconfig(drconfig_path())
        endpoint, token = config.get("endpoint", ""), config.get("token", "")
    if not (endpoint and token):
        raise UsageError(
            "DataRobot credentials not found. Set DATAROBOT_ENDPOINT and "
            "DATAROBOT_API_TOKEN, or run the datarobot-setup skill."
        )
    endpoint = endpoint.rstrip("/")
    parsed = urlsplit(endpoint)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise UsageError(f"DATAROBOT_ENDPOINT must be a full URL, got {endpoint!r}.")
    if parsed.path in ("", "/"):
        endpoint += "/api/v2"
    return endpoint, token


class Credentials:
    """The DataRobot credentials in use. Re-read only after DataRobot rejects them."""

    def __init__(
        self, loader: Callable[[], tuple[str, str]] = load_credentials
    ) -> None:
        self._loader = loader
        self._lock = threading.Lock()
        self._endpoint, self._token = loader()

    def snapshot(self) -> tuple[str, str]:
        with self._lock:
            return self._endpoint, self._token

    def refresh(self, rejected_token: str) -> bool:
        """Reload after *rejected_token* failed. True if there is something new to retry with."""
        with self._lock:
            if self._token != rejected_token:
                return True  # another request already refreshed
            try:
                endpoint, token = self._loader()
            except UsageError as exc:
                log.error("could not reload credentials: %s", exc)
                return False
            if (endpoint, token) == (self._endpoint, self._token):
                return False
            self._endpoint, self._token = endpoint, token
            log.info("credentials reloaded after an authentication failure")
            return True


# --- request translation -------------------------------------------------------------------


def text_of(parts: list[Any]) -> str:
    """A Responses content list as plain text, with each image replaced by a placeholder."""
    return "".join(
        part.get("text", "")
        if part.get("type") in _TEXT_PART_TYPES
        else _IMAGE_PLACEHOLDER
        if part.get("type") == "input_image"
        else ""
        for part in parts
        if isinstance(part, dict)
    )


def input_to_messages(value: object) -> list[dict[str, Any]]:
    """Convert a Responses ``input`` value to a chat-completions messages list."""
    if isinstance(value, str):
        return [{"role": "user", "content": value}]
    if not isinstance(value, list):
        return [{"role": "user", "content": str(value)}]

    messages: list[dict[str, Any]] = []
    pending_calls: list[dict[str, Any]] = []

    def flush_calls() -> None:
        if pending_calls:
            messages.append({"role": "assistant", "tool_calls": list(pending_calls)})
            pending_calls.clear()

    for item in value:
        if isinstance(item, str):
            flush_calls()
            messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, dict):
            continue

        item_type = item.get("type")
        if item_type == "function_call":
            pending_calls.append(
                {
                    "id": item.get("call_id", ""),
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", ""),
                    },
                }
            )
            continue

        flush_calls()
        if item_type == "function_call_output":
            output = item.get("output", "")
            if isinstance(output, list):
                output = text_of(output)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": item.get("call_id", ""),
                    "content": output
                    if isinstance(output, str)
                    else json.dumps(output),
                }
            )
            continue

        # Reasoning items and other typed non-messages have no chat-completions form.
        if "role" not in item:
            continue
        content = item.get("content", "")
        messages.append(
            {
                "role": _ROLE_MAP.get(item["role"], item["role"]),
                "content": text_of(content) if isinstance(content, list) else content,
            }
        )

    flush_calls()
    return messages


def to_chat_tool(tool: dict[str, Any]) -> dict[str, Any]:
    """Convert a Responses function tool to the chat-completions tool shape."""
    return {
        "type": "function",
        "function": {
            "name": tool.get("name", ""),
            "description": tool.get("description", ""),
            "parameters": tool.get("parameters", {}),
        },
    }


def build_chat_request(
    messages: list[dict[str, Any]], model: str, raw_tools: list[dict[str, Any]]
) -> dict[str, Any]:
    """The chat-completions body. Non-function tools are dropped: the gateway rejects them."""
    function_tools = [t for t in raw_tools if t.get("type") in SUPPORTED_TOOL_TYPES]
    removed = len(raw_tools) - len(function_tools)
    if removed:
        log.info("removed %d unsupported tool(s)", removed)
    chat: dict[str, Any] = {"model": model, "messages": messages, "stream": True}
    if function_tools:
        chat["tools"] = [to_chat_tool(t) for t in function_tools]
    return chat


def resolve_route(model: str, endpoint: str) -> tuple[str, str]:
    """Return ``(upstream_url, upstream_model)`` for the model name a client asked for."""
    base = endpoint.rstrip("/")
    if model.startswith(DEPLOYMENT_PREFIX):
        deployment_id = model[len(DEPLOYMENT_PREFIX) :]
        return (
            f"{base}/deployments/{deployment_id}/chat/completions",
            DEPLOYED_LLM_MODEL,
        )
    # The datarobot/ prefix is litellm routing metadata; the gateway answers 404 for it.
    while model.startswith("datarobot/"):
        model = model[len("datarobot/") :]
    return f"{base}{GATEWAY_PATH}", model


# --- response translation ------------------------------------------------------------------


def sse(data: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


def failed_events(model: str, status_code: int, body: str) -> list[bytes]:
    """A ``response.failed`` stream, which is how Codex learns the upstream call broke."""
    failed = {
        "type": "response.failed",
        "response": {
            "id": f"resp_{uuid.uuid4().hex}",
            "object": "response",
            "created_at": int(time.time()),
            "model": model,
            "status": "failed",
            "output": [],
            "error": {"code": str(status_code), "message": body},
        },
    }
    return [sse(failed), b"data: [DONE]\n\n"]


class ChatToResponses:
    """Turns chat-completions stream chunks into Responses API server-sent events."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.resp_id = f"resp_{uuid.uuid4().hex}"
        self.msg_id = f"msg_{uuid.uuid4().hex}"
        self.created_at = int(time.time())
        self._next_output_index = 0
        self._text_index: int | None = None
        self._sent_item = False
        self._sent_part = False
        self._text_parts: list[str] = []
        self._calls: dict[int, dict[str, Any]] = {}

    def _response(
        self, status: str, output: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        return {
            "id": self.resp_id,
            "created_at": self.created_at,
            "model": self.model,
            "object": "response",
            "output": output or [],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "top_p": 1.0,
            "reasoning": {"effort": None, "summary": None},
            "status": status,
            "store": True,
        }

    def start(self) -> list[bytes]:
        return [
            sse(
                {
                    "type": event,
                    "response": self._response("in_progress"),
                    "model": self.model,
                }
            )
            for event in ("response.created", "response.in_progress")
        ]

    def feed(self, chunk: dict[str, Any]) -> list[bytes]:
        choices = chunk.get("choices") or []
        if not choices:
            return []
        delta = choices[0].get("delta") or {}
        events: list[bytes] = []
        content = delta.get("content")
        if content is not None:
            events.extend(self._text_delta(content))
        for call_delta in delta.get("tool_calls") or []:
            events.extend(self._call_delta(call_delta))
        return events

    def _text_delta(self, content: str) -> list[bytes]:
        events: list[bytes] = []
        if self._text_index is None:
            self._text_index = self._next_output_index
            self._next_output_index += 1
        if not self._sent_item:
            self._sent_item = True
            events.append(
                sse(
                    {
                        "type": "response.output_item.added",
                        "output_index": self._text_index,
                        "sequence_number": 1,
                        "item": {
                            "id": self.msg_id,
                            "type": "message",
                            "status": "in_progress",
                            "role": "assistant",
                            "content": [],
                        },
                    }
                )
            )
        if not self._sent_part:
            self._sent_part = True
            events.append(
                sse(
                    {
                        "type": "response.content_part.added",
                        "item_id": self.msg_id,
                        "output_index": self._text_index,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": "", "annotations": []},
                    }
                )
            )
        if content:
            self._text_parts.append(content)
            events.append(
                sse(
                    {
                        "type": "response.output_text.delta",
                        "item_id": self.msg_id,
                        "output_index": self._text_index,
                        "content_index": 0,
                        "delta": content,
                    }
                )
            )
        return events

    def _call_delta(self, call_delta: dict[str, Any]) -> list[bytes]:
        events: list[bytes] = []
        index = call_delta.get("index", 0)
        function = call_delta.get("function") or {}
        if index not in self._calls:
            self._calls[index] = {
                "call_id": call_delta.get("id") or f"call_{uuid.uuid4().hex[:16]}",
                "item_id": f"fc_{uuid.uuid4().hex}",
                "name": function.get("name", ""),
                "arguments": "",
                "output_index": self._next_output_index,
                "announced": False,
            }
            self._next_output_index += 1
        call = self._calls[index]
        if function.get("name") and not call["name"]:
            call["name"] = function["name"]

        # Announce the item as soon as its name is known.
        if call["name"] and not call["announced"]:
            call["announced"] = True
            events.append(
                sse(
                    {
                        "type": "response.output_item.added",
                        "output_index": call["output_index"],
                        "item": {
                            "id": call["item_id"],
                            "type": "function_call",
                            "status": "in_progress",
                            "name": call["name"],
                            "call_id": call["call_id"],
                            "arguments": "",
                        },
                    }
                )
            )

        arguments = function.get("arguments", "")
        if arguments:
            call["arguments"] += arguments
            events.append(
                sse(
                    {
                        "type": "response.function_call_arguments.delta",
                        "item_id": call["item_id"],
                        "output_index": call["output_index"],
                        "call_id": call["call_id"],
                        "delta": arguments,
                    }
                )
            )
        return events

    def finish(self) -> list[bytes]:
        events: list[bytes] = []
        full_text = "".join(self._text_parts)
        text_index = self._text_index if self._text_index is not None else 0

        text_item = {
            "id": self.msg_id,
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": full_text, "annotations": []}],
        }
        if self._sent_part:
            events.append(
                sse(
                    {
                        "type": "response.output_text.done",
                        "item_id": self.msg_id,
                        "output_index": text_index,
                        "content_index": 0,
                        "text": full_text,
                    }
                )
            )
            events.append(
                sse(
                    {
                        "type": "response.content_part.done",
                        "item_id": self.msg_id,
                        "output_index": text_index,
                        "content_index": 0,
                        "part": text_item["content"][0],
                    }
                )
            )
        if self._sent_item:
            events.append(
                sse(
                    {
                        "type": "response.output_item.done",
                        "output_index": text_index,
                        "item": text_item,
                    }
                )
            )

        call_items: list[dict[str, Any]] = []
        for index in sorted(self._calls):
            call = self._calls[index]
            events.append(
                sse(
                    {
                        "type": "response.function_call_arguments.done",
                        "item_id": call["item_id"],
                        "output_index": call["output_index"],
                        "call_id": call["call_id"],
                        "arguments": call["arguments"],
                    }
                )
            )
            item = {
                "id": call["item_id"],
                "type": "function_call",
                "status": "completed",
                "name": call["name"],
                "call_id": call["call_id"],
                "arguments": call["arguments"],
            }
            events.append(
                sse(
                    {
                        "type": "response.output_item.done",
                        "output_index": call["output_index"],
                        "item": item,
                    }
                )
            )
            call_items.append(item)

        output = ([text_item] if self._sent_item else []) + call_items
        events.append(
            sse(
                {
                    "type": "response.completed",
                    "response": self._response("completed", output),
                    "model": self.model,
                }
            )
        )
        events.append(b"data: [DONE]\n\n")
        return events

    def assistant_message(self) -> dict[str, Any]:
        """The assistant turn to append to history for the next ``previous_response_id``."""
        message: dict[str, Any] = {"role": "assistant"}
        full_text = "".join(self._text_parts)
        if full_text:
            message["content"] = full_text
        if self._calls:
            message["tool_calls"] = [
                {
                    "id": call["call_id"],
                    "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }
                for call in (self._calls[i] for i in sorted(self._calls))
            ]
        return message


def remember(resp_id: str, history: list[dict[str, Any]]) -> None:
    _CONVERSATIONS[resp_id] = history
    while len(_CONVERSATIONS) > MAX_STORED_CONVERSATIONS:
        _CONVERSATIONS.popitem(last=False)


def messages_for(request: dict[str, Any]) -> list[dict[str, Any]]:
    """Chat history for a Responses request: stored turns, instructions, then new input."""
    previous = _CONVERSATIONS.get(request.get("previous_response_id") or "")
    messages = list(previous) if previous else []
    instructions = request.get("instructions")
    if instructions and not previous:
        messages.append({"role": "system", "content": instructions})
    return messages + input_to_messages(request.get("input") or "")


def sse_data_lines(lines: Iterator[bytes]) -> Iterator[dict[str, Any]]:
    """Parsed JSON payloads of an upstream chat-completions SSE stream."""
    for raw in lines:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line.startswith("data: "):
            continue
        payload = line[len("data: ") :]
        if payload == "[DONE]":
            return
        try:
            yield json.loads(payload)
        except json.JSONDecodeError:
            log.warning("skipping a non-JSON upstream stream line")


# --- HTTP server ---------------------------------------------------------------------------


def open_upstream(url: str, token: str, body: bytes) -> http.client.HTTPResponse:
    parts = urlsplit(url)
    connection_class = (
        http.client.HTTPSConnection
        if parts.scheme == "https"
        else http.client.HTTPConnection
    )
    connection = connection_class(parts.netloc, timeout=UPSTREAM_TIMEOUT_SECONDS)
    connection.request(
        "POST",
        parts.path,
        body=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
    )
    return connection.getresponse()


def call_upstream(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    endpoint: str,
    token: str,
) -> http.client.HTTPResponse:
    url, upstream_model = resolve_route(model, endpoint)
    chat = build_chat_request(messages, upstream_model, tools)
    return open_upstream(url, token, json.dumps(chat).encode())


class Handler(BaseHTTPRequestHandler):
    server_version = "dr-responses-proxy"
    # Set by serve() / main() before the first request.
    key: str
    credentials: Credentials
    # HTTP/1.0 semantics: the stream ends when we close, so no chunked framing is needed.
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        log.info("%s %s", self.address_string(), format % args)

    def _authorized(self) -> bool:
        expected = f"Bearer {self.key}"
        return hmac.compare_digest(self.headers.get("Authorization", ""), expected)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            # Identity lets the helper tell this proxy from any other process on the port.
            self._send_json(200, {"service": SERVICE_NAME, "pid": os.getpid()})
            return
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        if self.path not in ("/v1/responses", "/responses"):
            self._send_json(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            request = json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            self._send_json(400, {"error": "request body is not JSON"})
            return
        self._respond(request)

    def _write(self, events: list[bytes]) -> None:
        for event in events:
            self.wfile.write(event)
        self.wfile.flush()

    def _respond(self, request: dict[str, Any]) -> None:
        model = request.get("model") or ""
        messages = messages_for(request)
        tools = request.get("tools") or []

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        endpoint, token = self.credentials.snapshot()
        try:
            upstream = call_upstream(model, messages, tools, endpoint, token)
            if upstream.status in AUTH_FAILURE_STATUSES and self.credentials.refresh(
                token
            ):
                upstream.close()
                endpoint, token = self.credentials.snapshot()
                upstream = call_upstream(model, messages, tools, endpoint, token)
        except (OSError, http.client.HTTPException) as exc:
            log.error("upstream unreachable: %s", exc)
            self._write(failed_events(model, 502, f"upstream unreachable: {exc}"))
            return

        if upstream.status != 200:
            error_body = upstream.read(8192).decode("utf-8", errors="replace")
            log.error("upstream returned %s: %s", upstream.status, error_body[:500])
            self._write(failed_events(model, upstream.status, error_body))
            return

        translator = ChatToResponses(model)
        try:
            self._write(translator.start())
            for chunk in sse_data_lines(iter(upstream.readline, b"")):
                self._write(translator.feed(chunk))
            self._write(translator.finish())
        except (BrokenPipeError, ConnectionResetError):
            log.info("client went away mid-stream")
            return
        except (OSError, http.client.HTTPException) as exc:
            log.error("upstream stream broke: %s", exc)
            self._write(failed_events(model, 502, f"upstream stream broke: {exc}"))
            return
        remember(translator.resp_id, messages + [translator.assistant_message()])


def serve(port: int) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    log.info("listening on 127.0.0.1:%d", port)
    server.serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--port", type=int, default=port())
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        Handler.credentials = Credentials()
    except UsageError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    Handler.key = local_key()
    try:
        serve(args.port)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
