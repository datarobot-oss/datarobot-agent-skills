#!/usr/bin/env python3
# Copyright (c) 2026 DataRobot, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run OpenAI Codex against DataRobot models through a local translating proxy.

These subcommands are for the agent running the skill, not for people to type:
    models      List LLM Gateway and deployed models Codex can use.
    install     Copy the scripts to the user data folder and create the launcher.
    configure   Point Codex at the local proxy for one model.
    ensure      Start the shared proxy unless one is already running.
    verify      Have Codex say hello through the proxy.
    autostart   `on` / `off`: start the proxy at login (opt-in).
    status      Show whether the proxy is running.
    stop        Stop the proxy.
    unconfigure Remove everything `configure` added.
    uninstall   Undo install, configure and autostart.

People run `datarobot-codex-helper`, which calls `launch`: it makes sure the proxy is up
and runs codex. Its only other flags are --dr-status, --dr-stop and --dr-uninstall.

Every launcher run and the Codex desktop app share ONE proxy on 127.0.0.1. The DataRobot
token never reaches Codex; Codex holds a separate local key.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from responses_proxy import (
    SERVICE_NAME,
    UsageError,
    data_dir,
    load_credentials,
    local_key,
    port,
    write_private,
)

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

PROFILE = "datarobot-local"
LAUNCHER_NAME = "datarobot-codex-helper"
AUTOSTART_LABEL = "com.datarobot.codex-helper"
SCRIPT_NAMES = ("codex_dr.py", "responses_proxy.py")
SOURCE_DIR = Path(__file__).resolve().parent

DATA_DIR = data_dir()
APP_DIR = DATA_DIR / "app"
APP_SCRIPT = APP_DIR / "codex_dr.py"
APP_PROXY = APP_DIR / "responses_proxy.py"
LOG_FILE = DATA_DIR / "proxy.log"
LOCK_FILE = DATA_DIR / "proxy.lock"

CODEX_DIR = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
CODEX_CONFIG = CODEX_DIR / "config.toml"
CODEX_BACKUP = CODEX_DIR / "config.toml.datarobot-backup"
PROFILE_CONFIG = CODEX_DIR / f"{PROFILE}.config.toml"

BLOCK_BEGIN = "# >>> datarobot-coding-agents ({kind}) - managed, do not edit >>>"
BLOCK_END = "# <<< datarobot-coding-agents ({kind}) <<<"
KINDS = ("default", "provider")
# Prefix on a user's own top-level `model` / `model_provider` line that --default set aside.
DISABLED_PREFIX = "# datarobot-coding-agents: disabled # "
TABLE_HEADER = re.compile(r"^\s*\[\[?[^\]\n]+\]\]?\s*(#.*)?$")
DEFAULT_KEYS = re.compile(r"^\s*(model|model_provider)\s*=")

STARTUP_TIMEOUT_SECONDS = 20.0
SHUTDOWN_TIMEOUT_SECONDS = 10.0
VERIFY_TIMEOUT_SECONDS = 180
DEPLOYMENT_PREFIX = "deployment/"


# --- models --------------------------------------------------------------------------------


def fetch_models() -> list[dict[str, str]]:
    """Gateway and deployed LLMs from `dr llm-gateway list`, as ``{name, id, source, note}``."""
    if not shutil.which("dr"):
        raise UsageError("The `dr` CLI is not on PATH. Run the datarobot-setup skill.")
    result = subprocess.run(
        ["dr", "llm-gateway", "list", "--output-format", "json"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr.strip().splitlines() or ["no output"])[-1]
        raise UsageError(
            f"`dr llm-gateway list` failed ({detail}). Try `dr auth login`."
        )
    models: list[dict[str, str]] = []
    for entry in json.loads(result.stdout).get("llms", []):
        source = str(entry.get("source") or "gateway")
        deployment_id = str(entry.get("deployment_id") or "")
        if source == "deployed":
            if not deployment_id:
                continue
            proxy_id = f"{DEPLOYMENT_PREFIX}{deployment_id}"
        else:
            proxy_id = re.sub(r"^(?:datarobot/)+", "", str(entry.get("model") or ""))
            if not proxy_id:
                continue
        # DataRobot's gpt-5-codex deployment answers 500 to chat-completions requests.
        note = "fails through chat completions" if "gpt-5-codex" in proxy_id else ""
        models.append(
            {
                "id": proxy_id,
                "name": str(entry.get("name") or proxy_id),
                "source": source,
                "note": note,
            }
        )
    return models


def cmd_models(args: argparse.Namespace) -> int:
    models = fetch_models()
    if args.json:
        print(json.dumps(models, indent=2))
        return 0
    for model in models:
        note = f"  ({model['note']})" if model["note"] else ""
        print(f"{model['id']}\t{model['source']}\t{model['name']}{note}")
    return 0


# --- codex config --------------------------------------------------------------------------


def block_pattern(kind: str) -> re.Pattern[str]:
    return re.compile(
        rf"^{re.escape(BLOCK_BEGIN.format(kind=kind))}\n.*?^{re.escape(BLOCK_END.format(kind=kind))}\n?",
        re.DOTALL | re.MULTILINE,
    )


def disable_default_keys(text: str) -> str:
    """Comment out the user's own top-level `model` / `model_provider`, reversibly."""
    lines: list[str] = []
    in_tables = False
    for line in text.splitlines(keepends=True):
        in_tables = in_tables or bool(TABLE_HEADER.match(line))
        if not in_tables and DEFAULT_KEYS.match(line):
            line = DISABLED_PREFIX + line
        lines.append(line)
    return "".join(lines)


def strip_blocks(text: str) -> str:
    """*text* as the user had it: our blocks removed and any disabled keys restored."""
    for kind in KINDS:
        text = block_pattern(kind).sub("", text)
    text = re.sub(rf"^{re.escape(DISABLED_PREFIX)}", "", text, flags=re.MULTILINE)
    # Drop the blank separators our blocks leave behind so repeated edits are stable.
    text = text.strip("\n")
    return f"{text}\n" if text else ""


def managed_block(kind: str, body: str) -> str:
    return f"{BLOCK_BEGIN.format(kind=kind)}\n{body}\n{BLOCK_END.format(kind=kind)}\n"


def toml_string(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid TOML basic string


def render_config(existing: str, model: str, make_default: bool) -> str:
    """*existing* with our provider block appended and, optionally, a default block on top.

    Top-level keys must precede every table, so the default block goes first and the
    provider table goes last. Anything of the user's outside our markers is left alone,
    except that --default sets aside their own top-level `model` / `model_provider`.
    """
    text = strip_blocks(existing)
    if make_default:
        text = disable_default_keys(text)
    provider = managed_block(
        "provider",
        "\n".join(
            [
                f"[model_providers.{PROFILE}]",
                'name = "DataRobot"',
                f"base_url = {toml_string(f'http://127.0.0.1:{port()}/v1')}",
                'wire_api = "responses"',
                # Static header so the desktop app works without a shell environment.
                f"http_headers = {{ Authorization = {toml_string(f'Bearer {local_key()}')} }}",
            ]
        ),
    )
    result = (text + "\n" if text else "") + provider
    if make_default:
        default = managed_block(
            "default",
            f'model_provider = "{PROFILE}"\nmodel = {toml_string(model)}',
        )
        result = default + "\n" + result
    return result


def cmd_configure(args: argparse.Namespace) -> int:
    known = {m["id"]: m for m in fetch_models()}
    if args.model not in known:
        raise UsageError(
            f"{args.model!r} is not in `models`. Run `models` and copy an id exactly."
        )
    if known[args.model]["note"]:
        raise UsageError(
            f"{args.model!r} {known[args.model]['note']}. Pick another model."
        )

    existing = CODEX_CONFIG.read_text(encoding="utf-8") if CODEX_CONFIG.exists() else ""
    rendered = render_config(existing, args.model, args.default)
    try:
        tomllib.loads(rendered)
    except tomllib.TOMLDecodeError as exc:
        raise UsageError(
            f"{CODEX_CONFIG} would not parse after the edit ({exc}). Nothing was changed."
        ) from exc

    CODEX_DIR.mkdir(parents=True, exist_ok=True)
    if CODEX_CONFIG.exists() and not CODEX_BACKUP.exists():
        shutil.copy2(CODEX_CONFIG, CODEX_BACKUP)
    write_private(CODEX_CONFIG, rendered)
    # codex >= 0.134: `--profile <name>` reads ~/.codex/<name>.config.toml with top-level keys.
    write_private(
        PROFILE_CONFIG,
        f'model_provider = "{PROFILE}"\nmodel = {toml_string(args.model)}\n',
    )
    print(f"Configured Codex for {args.model} (profile '{PROFILE}').")
    if args.default:
        print("DataRobot is now Codex's default provider, which the desktop app uses.")
        if DISABLED_PREFIX in rendered:
            print("Your own `model` setting was set aside; `unconfigure` restores it.")
    return 0


def cmd_unconfigure(_: argparse.Namespace) -> int:
    if CODEX_CONFIG.exists():
        write_private(
            CODEX_CONFIG, strip_blocks(CODEX_CONFIG.read_text(encoding="utf-8"))
        )
    PROFILE_CONFIG.unlink(missing_ok=True)
    print("Removed the DataRobot provider and profile from the Codex config.")
    return 0


# --- proxy lifecycle -----------------------------------------------------------------------


def port_open(target: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", target)) == 0


def proxy_pid(target: int) -> int:
    """PID of our proxy if it answers on *target*, else 0. Identity comes from /healthz,
    so nothing else on the port is ever mistaken for it, and no `ps` is needed."""
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{target}/healthz", timeout=2
        ) as resp:
            info = json.load(resp)
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(info, dict) or info.get("service") != SERVICE_NAME:
        return 0
    return int(info.get("pid") or 0)


def wait_until(predicate: Callable[[], bool], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.25)
    return predicate()


def stop_proxy() -> bool:
    """Stop our proxy if it is running. True if one was stopped."""
    target = port()
    pid = proxy_pid(target)
    if not pid:
        return False
    os.kill(pid, signal.SIGTERM)
    wait_until(lambda: not port_open(target), SHUTDOWN_TIMEOUT_SECONDS)
    return True


@contextmanager
def file_lock() -> Iterator[None]:
    """Serialize start/stop across concurrent launchers so they never spawn two proxies."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "a+") as handle:
        if sys.platform == "win32":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def spawn_proxy(target: int) -> None:
    detach: dict[str, Any] = {}
    if sys.platform == "win32":
        detach["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        detach["start_new_session"] = True
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as log:
        subprocess.Popen(
            [sys.executable, str(APP_PROXY), "--port", str(target)],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            **detach,
        )


def tail_log(lines: int = 15) -> str:
    if not LOG_FILE.exists():
        return ""
    text = LOG_FILE.read_text(encoding="utf-8", errors="replace")
    return "\n".join(text.splitlines()[-lines:])


def ensure_proxy() -> int:
    """Return the proxy's port, starting it only if it is not already running."""
    if not APP_PROXY.is_file():
        raise UsageError("Not installed yet. Run `install` first.")
    load_credentials()  # fail here, with a clear message, rather than inside the proxy
    target = port()
    with file_lock():
        if proxy_pid(target):
            return target
        if port_open(target):
            raise UsageError(
                f"Port {target} is held by another program. Set DR_CODEX_HELPER_PORT "
                "to a free port and run `configure` again."
            )
        spawn_proxy(target)
        if not wait_until(lambda: bool(proxy_pid(target)), STARTUP_TIMEOUT_SECONDS):
            raise UsageError(
                f"The proxy did not come up on port {target}.\n{tail_log()}"
            )
    return target


def cmd_ensure(_: argparse.Namespace) -> int:
    print(f"Proxy ready on http://127.0.0.1:{ensure_proxy()}")
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    pid = proxy_pid(port())
    print(
        json.dumps(
            {
                "installed": APP_SCRIPT.is_file(),
                "running": bool(pid),
                "pid": pid,
                "port": port(),
                "autostart": autostart_file().exists(),
                "log": str(LOG_FILE),
            }
        )
    )
    return 0 if pid else 1


def cmd_stop(_: argparse.Namespace) -> int:
    with file_lock():
        stopped = stop_proxy()
    print("Stopped the proxy." if stopped else "The proxy was not running.")
    return 0


# --- install, launcher, autostart ----------------------------------------------------------


def bin_dir() -> Path:
    if sys.platform == "win32":
        return DATA_DIR / "bin"
    return Path.home() / ".local" / "bin"


def launcher_path() -> Path:
    return bin_dir() / (LAUNCHER_NAME + (".cmd" if sys.platform == "win32" else ""))


def render_launcher() -> str:
    if sys.platform == "win32":
        return f'@echo off\r\n"{sys.executable}" "{APP_SCRIPT}" launch %*\r\n'
    return f'#!/bin/sh\nexec "{sys.executable}" "{APP_SCRIPT}" launch "$@"\n'


def cmd_install(_: argparse.Namespace) -> int:
    # A running proxy still holds the old code; ensure restarts it when it is next needed.
    with file_lock():
        stop_proxy()
    APP_DIR.mkdir(parents=True, exist_ok=True)
    for name in SCRIPT_NAMES:
        source, target = SOURCE_DIR / name, APP_DIR / name
        if source.resolve() != target.resolve():
            shutil.copy2(source, target)
    launcher = launcher_path()
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(render_launcher(), encoding="utf-8")
    launcher.chmod(0o755)
    print(f"Installed to {APP_DIR}")
    print(f"Launcher: {launcher}")
    if shutil.which(LAUNCHER_NAME) is None:
        print(
            f"{launcher.parent} is not on your PATH, so give people the full launcher path "
            f"above, or have them add that folder to PATH themselves."
        )
    return 0


def platform() -> str:
    """sys.platform behind a call so the OS-specific branches below all type-check on any host."""
    return sys.platform


def autostart_file() -> Path:
    if platform() == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{AUTOSTART_LABEL}.plist"
    if platform() == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        startup = Path(appdata) / "Microsoft/Windows/Start Menu/Programs/Startup"
        return startup / f"{LAUNCHER_NAME}.cmd"
    config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config) / "systemd" / "user" / f"{LAUNCHER_NAME}.service"


def ensure_command() -> list[str]:
    python = sys.executable
    if sys.platform == "win32":
        windowless = Path(python).with_name("pythonw.exe")
        python = str(windowless) if windowless.exists() else python
    return [python, str(APP_SCRIPT), "ensure"]


def render_autostart(command: list[str]) -> str:
    """The login entry for this platform. It only runs `ensure`: no credential is stored."""
    if platform() == "darwin":
        return plistlib.dumps(
            {
                "Label": AUTOSTART_LABEL,
                "ProgramArguments": command,
                "RunAtLoad": True,
                # `ensure` leaves the proxy running after it exits; do not reap it.
                "AbandonProcessGroup": True,
            }
        ).decode()
    quoted = " ".join(f'"{part}"' for part in command)
    if platform() == "win32":
        return f"@echo off\r\n{quoted}\r\n"
    return (
        "[Unit]\nDescription=DataRobot Codex helper proxy\n\n"
        "[Service]\nType=oneshot\nRemainAfterExit=yes\nKillMode=process\n"
        f"ExecStart={quoted}\n\n[Install]\nWantedBy=default.target\n"
    )


def run_tool(*command: str, check: bool = True) -> None:
    subprocess.run(command, check=check, capture_output=True, stdin=subprocess.DEVNULL)


def autostart_off() -> None:
    path = autostart_file()
    if sys.platform == "darwin":
        run_tool(
            "launchctl", "bootout", f"gui/{os.getuid()}/{AUTOSTART_LABEL}", check=False
        )
    elif sys.platform != "win32" and shutil.which("systemctl"):
        run_tool(
            "systemctl",
            "--user",
            "disable",
            "--now",
            f"{LAUNCHER_NAME}.service",
            check=False,
        )
    path.unlink(missing_ok=True)


def cmd_autostart(args: argparse.Namespace) -> int:
    if args.state == "off":
        autostart_off()
        print("The proxy will no longer start at login.")
        return 0
    if not APP_SCRIPT.is_file():
        raise UsageError("Not installed yet. Run `install` first.")
    if sys.platform not in ("darwin", "win32") and not shutil.which("systemctl"):
        raise UsageError(
            "Login startup needs systemd user services, which this system lacks. "
            f"Run `{LAUNCHER_NAME}` before opening the Codex app instead."
        )
    path = autostart_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_autostart(ensure_command()), encoding="utf-8")
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        run_tool("launchctl", "bootout", f"{domain}/{AUTOSTART_LABEL}", check=False)
        run_tool("launchctl", "bootstrap", domain, str(path))
    elif sys.platform != "win32":
        run_tool("systemctl", "--user", "daemon-reload")
        run_tool("systemctl", "--user", "enable", "--now", f"{LAUNCHER_NAME}.service")
    print(f"The proxy will start at login ({path}).")
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    with file_lock():
        stop_proxy()
    cmd_unconfigure(args)
    autostart_off()
    launcher_path().unlink(missing_ok=True)
    try:
        shutil.rmtree(DATA_DIR)
    except FileNotFoundError:
        pass
    except OSError as exc:  # Windows keeps files open that a running process still uses
        raise UsageError(
            f"Everything is undone except {DATA_DIR} ({exc}). Delete it by hand."
        ) from exc
    print("Uninstalled. Codex is back to its own configuration.")
    return 0


# --- running codex -------------------------------------------------------------------------


def find_codex() -> str:
    found = shutil.which("codex") or str(Path.home() / ".codex" / "bin" / "codex")
    if not Path(found).exists():
        raise UsageError(
            "codex was not found. Install it from https://github.com/openai/codex "
            "(for example `brew install codex` or `npm install -g @openai/codex`)."
        )
    return found


def require_configured() -> None:
    if not PROFILE_CONFIG.exists():
        raise UsageError(
            "Codex is not configured for DataRobot yet. Run `configure` first."
        )


def run_codex(codex: str, args: list[str]) -> int:
    command = [codex, "--profile", PROFILE, *args]
    if sys.platform == "win32":
        return subprocess.run(command, check=False).returncode  # no exec() on Windows
    os.execvp(codex, command)  # noqa: S606


def cmd_launch(args: list[str]) -> int:
    if args[:1] == ["--dr-status"]:
        return cmd_status(argparse.Namespace())
    if args[:1] == ["--dr-stop"]:
        return cmd_stop(argparse.Namespace())
    if args[:1] == ["--dr-uninstall"]:
        return cmd_uninstall(argparse.Namespace())
    require_configured()
    codex = find_codex()
    ensure_proxy()
    return run_codex(codex, args[1:] if args[:1] == ["--"] else args)


def cmd_verify(_: argparse.Namespace) -> int:
    require_configured()
    codex = find_codex()
    ensure_proxy()
    with tempfile.TemporaryDirectory() as workdir:
        result = subprocess.run(
            [
                codex,
                "exec",
                "--profile",
                PROFILE,
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "Reply with one short friendly hello and nothing else. Do not run any commands.",
            ],
            cwd=workdir,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=VERIFY_TIMEOUT_SECONDS,
            check=False,
        )
    reply = result.stdout.strip()
    if result.returncode != 0 or not reply:
        print(f"Codex did not answer (exit {result.returncode}).", file=sys.stderr)
        print((result.stderr.strip().splitlines() or [""])[-1], file=sys.stderr)
        print(f"--- proxy log tail ---\n{tail_log()}", file=sys.stderr)
        return 1
    print(f"Codex replied: {reply}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    models = sub.add_parser("models", help="list usable models")
    models.add_argument("--json", action="store_true")
    models.set_defaults(handler=cmd_models)

    configure = sub.add_parser("configure", help="point Codex at the local proxy")
    configure.add_argument("--model", required=True, help="an id printed by `models`")
    configure.add_argument(
        "--default",
        action="store_true",
        help="also make DataRobot Codex's default provider (needed by the desktop app)",
    )
    configure.set_defaults(handler=cmd_configure)

    autostart = sub.add_parser("autostart", help="start the proxy at login (opt-in)")
    autostart.add_argument("state", choices=("on", "off"))
    autostart.set_defaults(handler=cmd_autostart)

    for name, handler, help_text in (
        (
            "install",
            cmd_install,
            "copy scripts to the data folder, create the launcher",
        ),
        ("ensure", cmd_ensure, "start the shared proxy unless it is running"),
        ("status", cmd_status, "show proxy status"),
        ("stop", cmd_stop, "stop the proxy"),
        ("verify", cmd_verify, "have Codex say hello through the proxy"),
        ("unconfigure", cmd_unconfigure, "remove the DataRobot Codex config"),
        ("uninstall", cmd_uninstall, "undo install, configure and autostart"),
    ):
        sub.add_parser(name, help=help_text).set_defaults(handler=handler)
    return parser


def main() -> int:
    argv = sys.argv[1:]
    try:
        if argv[:1] == ["launch"]:
            return cmd_launch(argv[1:])
        args = build_parser().parse_args(argv)
        return int(args.handler(args))
    except UsageError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
