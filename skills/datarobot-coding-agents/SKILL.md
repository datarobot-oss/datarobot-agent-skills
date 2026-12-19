---
name: datarobot-coding-agents
description: >-
  Use when the user wants to run a coding agent (OpenAI Codex first) on DataRobot
  instead of the vendor's own API: "use DataRobot with Codex", "point Codex at the
  LLM Gateway", "run Codex on my deployed LLM", "switch my coding agent's model".
  Discovers LLM Gateway and deployed models, installs a small local proxy that adds
  DataRobot auth and translates the OpenAI Responses API to chat completions,
  configures Codex (CLI and desktop app) to use it, and verifies Codex can answer.
compatibility: Needs the dr CLI signed in (dr auth login), codex on PATH, and Python 3.11+. macOS, Linux and Windows.
---

# DataRobot coding agents (Codex)

Codex speaks the OpenAI Responses API. DataRobot models speak chat completions. A small
local proxy on `127.0.0.1` translates between the two and adds the DataRobot credential.
Codex only holds a local key, never the DataRobot token. **One proxy is shared** by every
terminal session and the desktop app.

**You run every command below. The user types none of them.** Their only command afterwards
is `datarobot-codex-helper`. Never hand them a script path or a subcommand.

## Resolve script path once per session

`<skill_scripts_dir>` = the `scripts/` subdirectory of the directory containing this `SKILL.md`.
Use `python` on Windows and `python3` elsewhere. Pass `<skill_scripts_dir>/codex_dr.py` a
subcommand, for example `python3 <skill_scripts_dir>/codex_dr.py models`.

## Hard rules

1. Never read, print, or ask for `DATAROBOT_API_TOKEN`, `.env`, or `drconfig.yaml`
   contents. The scripts read credentials themselves and never echo them.
2. Never paste the local proxy key in chat.
3. Do not edit `~/.codex/config.toml` by hand. Only `configure` and `unconfigure` touch it.
4. Do not start the proxy or enable login startup without the user's yes. Stop only the proxy
   this skill started, with `stop`. Never `kill` or `pkill` by pattern.
5. Show every model the script returns, as plain text, labelled with one scheme.
   No picker widget, no "and N more", no catch-all row.
6. Do not edit the user's PATH or shell rc. Tell them the one line to add if needed.

## Workflow

### 1. Prerequisites

Check `dr` and `codex` are on PATH. If `dr` is missing or any command reports bad
credentials, invoke `datarobot-setup` and retry. If `codex` is missing, tell the user how
to install it (https://github.com/openai/codex) and stop.

### 2. Pick a model

Run `models`. Each line is `<id>`, source (`gateway` or `deployed`), and display name.
Deployed LLMs appear as `deployment/<id>`. Present all of them and let the user choose.
Recommend a current `gpt-5` family model unless they state a cost or latency constraint.
Entries marked as failing through chat completions are refused by `configure`.

### 3. Ask two questions

- **Desktop app too?** If yes, use `configure --default`. That makes DataRobot Codex's
  default provider, so plain `codex` and the app use it. Their own `model` setting is set
  aside, and `unconfigure` or `uninstall` restores it. Say this before doing it.
- **Start the proxy at login?** Default no. It adds a per-user login entry (macOS
  LaunchAgent, Linux systemd user unit, Windows Startup folder; no admin needed, and it
  stores no credential). Without it, the desktop app needs `datarobot-codex-helper` run once
  after each login. A locked-down machine may block it; if so, say so and carry on without.

### 4. Install, configure, start, verify

Run, in order: `install`, then `configure --model <id> [--default]`, then `ensure`, then
`verify`, then (only if they said yes) `autostart on`. After `install`, run later commands
from the installed copy that `install` printed, so the launcher and your commands agree.
Show the user the hello that `verify` printed. If it fails, read the proxy log tail it
prints: 401 means re-run `dr auth login`; a 500 on one model means pick another; a busy
port means set `DR_CODEX_HELPER_PORT`, then re-run `configure`.

### 5. Tell the user, in plain words

Print the real launcher path from `install`, not a placeholder:

```
Codex now runs on <model> through DataRobot.
  Terminal:  datarobot-codex-helper   (same as codex; extra arguments pass through)
  Desktop:   open the Codex app <it already works | after running datarobot-codex-helper once per login>
  Status / stop / remove:  datarobot-codex-helper --dr-status | --dr-stop | --dr-uninstall
  Anything else, such as another model: ask me.
```

If `install` said the launcher folder is not on PATH, include the full path to the launcher
and the one line they can add to their PATH. Do not add it for them.

## How it behaves

- The proxy reads the DataRobot credentials once at startup and again only after DataRobot
  answers 401 or 403, retrying that request once. `dr auth login` needs no restart.
- Switching models is `configure --model <id>`; no restart.
- The proxy keeps running after Codex exits, until `stop`, logout or reboot.

## Limits

- Codex's freeform `apply_patch` tool and other non-function tools are dropped by the
  translation, so the model edits via shell. Images become a text placeholder.
- No auto-restart if the proxy crashes; the next `datarobot-codex-helper` starts it again.
