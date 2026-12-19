# Copyright (c) 2026 DataRobot, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Contract tests for the datarobot-coding-agents scripts.

The proxy is exercised end to end against a fake chat-completions upstream, so the
Responses <-> chat translation and the model-name routing are checked on the wire.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import threading
import tomllib
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "skills/datarobot-coding-agents/scripts"


def load(name: str) -> ModuleType:
    # codex_dr imports responses_proxy by name, so both must come from sys.path.
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module(name)


@pytest.fixture(scope="module")
def proxy() -> ModuleType:
    return load("responses_proxy")


@pytest.fixture(scope="module")
def codex_dr() -> ModuleType:
    return load("codex_dr")


def sse_chunks(*deltas: dict[str, Any]) -> bytes:
    lines = [f"data: {json.dumps({'choices': [{'delta': d}]})}\n\n" for d in deltas]
    return ("".join(lines) + "data: [DONE]\n\n").encode()


# --- translation ---------------------------------------------------------------------------


def test_input_to_messages_round_trips_tool_calls(proxy: ModuleType) -> None:
    messages = proxy.input_to_messages(
        [
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "rules"}],
            },
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}],
            },
            {"type": "reasoning", "summary": []},
            {
                "type": "function_call",
                "call_id": "c1",
                "name": "shell",
                "arguments": "{}",
            },
            {"type": "function_call_output", "call_id": "c1", "output": "ok"},
        ]
    )
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool"]
    assert messages[2]["tool_calls"][0]["function"]["name"] == "shell"
    assert messages[3] == {"role": "tool", "tool_call_id": "c1", "content": "ok"}


def test_images_become_a_placeholder(proxy: ModuleType) -> None:
    text = proxy.text_of([{"type": "input_text", "text": "a"}, {"type": "input_image"}])
    assert text.startswith("a[image omitted")


def test_non_function_tools_are_dropped(proxy: ModuleType) -> None:
    chat = proxy.build_chat_request(
        [],
        "m",
        [{"type": "function", "name": "f"}, {"type": "web_search"}, {"type": "custom"}],
    )
    assert [t["function"]["name"] for t in chat["tools"]] == ["f"]


def test_routing_by_model_name(proxy: ModuleType) -> None:
    endpoint = "https://dr.example/api/v2/"
    assert proxy.resolve_route("deployment/abc123", endpoint) == (
        "https://dr.example/api/v2/deployments/abc123/chat/completions",
        "datarobot-deployed-llm",
    )
    assert proxy.resolve_route("datarobot/azure/gpt-5", endpoint) == (
        "https://dr.example/api/v2/genai/llmgw/chat/completions",
        "azure/gpt-5",
    )


def test_stream_translation_emits_text_and_tool_call(proxy: ModuleType) -> None:
    translator = proxy.ChatToResponses("m")
    events = translator.start()
    events += translator.feed({"choices": [{"delta": {"content": "hel"}}]})
    events += translator.feed({"choices": [{"delta": {"content": "lo"}}]})
    events += translator.feed(
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "c",
                                "function": {"name": "f", "arguments": "{}"},
                            }
                        ]
                    }
                }
            ]
        }
    )
    events += translator.finish()
    kinds = [
        json.loads(e.decode()[6:])["type"] for e in events if e != b"data: [DONE]\n\n"
    ]
    assert kinds[:2] == ["response.created", "response.in_progress"]
    assert (
        "response.output_text.delta" in kinds
        and "response.function_call_arguments.done" in kinds
    )
    assert kinds[-1] == "response.completed"
    assert translator.assistant_message()["content"] == "hello"


# --- proxy on the wire ---------------------------------------------------------------------

Upstream = tuple[int, list[dict[str, Any]]]


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    """A fake chat-completions endpoint that rejects any token other than `good`."""
    seen: list[dict[str, Any]] = []

    class Fake(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(
                {"path": self.path, "auth": self.headers["Authorization"], "body": body}
            )
            if self.headers["Authorization"] != "Bearer good":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"message":"bad token"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(sse_chunks({"content": "Hello"}, {"content": "!"}))

        def log_message(self, *_: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], seen
    server.shutdown()


@contextmanager
def running_proxy(proxy: ModuleType, endpoint: str, tokens: list[str]) -> Iterator[str]:
    """The real Handler on a free port. `tokens` is what each credential load returns."""
    queue = list(tokens)
    proxy.Handler.key = "local-key"
    proxy.Handler.credentials = proxy.Credentials(
        lambda: (endpoint, queue.pop(0) if len(queue) > 1 else queue[0])
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


def post_responses(base: str, body: dict[str, Any]) -> str:
    request = urllib.request.Request(
        f"{base}/v1/responses",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer local-key",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request) as response:
        return str(response.read().decode())


def test_proxy_translates_routes_and_authenticates(
    proxy: ModuleType, upstream: Upstream
) -> None:
    port, seen = upstream
    with running_proxy(proxy, f"http://127.0.0.1:{port}/api/v2", ["good"]) as base:
        denied = urllib.request.Request(
            f"{base}/v1/responses", data=b"{}", method="POST"
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(denied)
        assert error.value.code == 401
        stream = post_responses(
            base, {"model": "deployment/d1", "instructions": "be brief", "input": "hi"}
        )
    assert "response.output_text.delta" in stream and "response.completed" in stream
    assert seen[0]["path"] == "/api/v2/deployments/d1/chat/completions"
    assert seen[0]["auth"] == "Bearer good"
    assert seen[0]["body"]["messages"][0] == {"role": "system", "content": "be brief"}


def test_credentials_are_reloaded_once_after_a_401(
    proxy: ModuleType, upstream: Upstream
) -> None:
    port, seen = upstream
    # First load returns a stale token; the reload after the 401 returns the good one.
    with running_proxy(
        proxy, f"http://127.0.0.1:{port}/api/v2", ["stale", "good"]
    ) as base:
        stream = post_responses(base, {"model": "m", "input": "hi"})
        post_responses(base, {"model": "m", "input": "again"})
    assert "response.completed" in stream
    assert [call["auth"] for call in seen] == [
        "Bearer stale",
        "Bearer good",
        "Bearer good",
    ]


def test_an_unchanged_credential_is_not_retried(
    proxy: ModuleType, upstream: Upstream
) -> None:
    port, seen = upstream
    with running_proxy(proxy, f"http://127.0.0.1:{port}/api/v2", ["stale"]) as base:
        stream = post_responses(base, {"model": "m", "input": "hi"})
    assert "response.failed" in stream and "401" in stream
    assert len(seen) == 1


def test_healthz_identifies_the_proxy(proxy: ModuleType, codex_dr: ModuleType) -> None:
    with running_proxy(proxy, "http://127.0.0.1:1/api/v2", ["x"]) as base:
        assert codex_dr.proxy_pid(int(base.rsplit(":", 1)[1])) == os.getpid()


def test_credentials_come_from_drconfig_when_env_is_unset(
    proxy: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "drconfig.yaml"
    config.write_text("endpoint: https://dr.example\ntoken: abc # note\n")
    monkeypatch.delenv("DATAROBOT_ENDPOINT", raising=False)
    monkeypatch.delenv("DATAROBOT_API_TOKEN", raising=False)
    monkeypatch.setenv("DATAROBOT_CONFIG_FILE", str(config))
    assert proxy.load_credentials() == ("https://dr.example/api/v2", "abc")


# --- codex config --------------------------------------------------------------------------


@pytest.fixture
def codex_dr_keyed(
    codex_dr: ModuleType,
    proxy: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> ModuleType:
    monkeypatch.setattr(proxy, "KEY_FILE", tmp_path / "key.json")
    return codex_dr


USER_CONFIG = (
    '# mine\nmodel = "gpt-5"\nsandbox_mode = "read-only"\n\n[tui]\ntheme = "dark"\n'
)


def test_default_sets_aside_the_users_model_and_unconfigure_restores_it(
    codex_dr_keyed: ModuleType,
) -> None:
    rendered = codex_dr_keyed.render_config(USER_CONFIG, "azure/gpt-5", True)
    parsed = tomllib.loads(rendered)
    assert (
        parsed["model_provider"] == "datarobot-local"
        and parsed["model"] == "azure/gpt-5"
    )
    assert parsed["tui"] == {"theme": "dark"}
    assert parsed["model_providers"]["datarobot-local"]["wire_api"] == "responses"
    assert codex_dr_keyed.strip_blocks(rendered) == USER_CONFIG


def test_render_config_is_idempotent(codex_dr_keyed: ModuleType) -> None:
    once = codex_dr_keyed.render_config(USER_CONFIG, "azure/gpt-5", True)
    assert codex_dr_keyed.render_config(once, "azure/gpt-5", True) == once
    plain = codex_dr_keyed.render_config(USER_CONFIG, "azure/gpt-5", False)
    assert codex_dr_keyed.render_config(plain, "azure/gpt-5", False) == plain
    assert (
        tomllib.loads(plain)["model"] == "gpt-5"
    )  # without --default the user's model stays


# --- platform pieces -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("darwin", ["AbandonProcessGroup", "RunAtLoad", "ensure"]),
        ("linux", ["KillMode=process", "WantedBy=default.target", "ensure"]),
        ("win32", ["\r\n", '"', "ensure"]),
    ],
)
def test_autostart_entry_runs_ensure_and_stores_no_secret(
    codex_dr: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    expected: list[str],
) -> None:
    monkeypatch.setenv("DATAROBOT_API_TOKEN", "super-secret-token")
    monkeypatch.setattr(sys, "platform", platform)
    entry = codex_dr.render_autostart(["/py", "/app/codex_dr.py", "ensure"])
    assert all(fragment in entry for fragment in expected)
    assert "super-secret-token" not in entry


def test_launcher_forwards_arguments(
    codex_dr: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert 'launch "$@"' in codex_dr.render_launcher()
    monkeypatch.setattr(sys, "platform", "win32")
    assert "launch %*" in codex_dr.render_launcher()
