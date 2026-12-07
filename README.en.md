# Nexus-AI-HARNESS

**A local agent with full access to the computer.** One process, a browser UI, its own tools, hooks on every action and external MCP servers — including control of the owner's real browser.

[Русская версия](README.md) · interface RU / EN

![Dark theme](docs/theme-dark.png)

## What's new in 1.2.4

The closing wave of the fourth audit:

- **Restore from `data/.backup` in the UI.** A rollback button in the header lists the copies, asks for confirmation and puts the critical files back with their original permissions; foreign files are rejected. Copies were already made before every update — now you can actually recover from them.
- **Copying.** A button on every assistant reply and code block, clipboard with a fallback, a toast confirmation.
- **Markdown export.** A `<title>.md` file with the whole conversation and tool calls.
- **Calm streaming.** Replies re-render at most once per 150 ms even with quotes in the text — 30 deltas yield 11 re-renders instead of 31, the final text is complete.
- **One test run.** display.js node checks joined the unittest suite: 65 tests in a single run.

Full list — in [release-notes-1.2.4.md](release-notes-1.2.4.md) (RU).

## What's new in 1.2.3

Reliability and speed release from the third audit:

- **Orphan processes.** Model and MCP child processes are spawned with correct argument quoting and shut down gently: SIGTERM first, then a forced kill; daemon shutdown runs atexit handlers, so children no longer outlive the parent.
- **Clean SIGTERM handling.** The daemon catches the signal and shuts down properly: saves state, releases resources, cleans up processes.
- **`/api/state` is 69% lighter.** The bulky training block is gone: 10 889 → 3 397 bytes. Reply parts are assembled incrementally instead of quadratic re-joining.
- **Session auto-pruning.** Empty "New session" entries are pruned at startup and after creation — five in a row no longer pile up.
- **Small-size icon.** Favicon and the 16/20 px ICO layers use a simplified mark that no longer smears into a dot.
- **Escape rendering.** Raw `\n`, `\t`, `\uXXXX` and broken-JSON slurry is normalized for display; fenced and inline code stays untouched.
- **Data survives updates.** Before an update, critical files (`config.local.json`, `config.json`, `hooks.json`, token) are copied to `data/.backup`, last three kept; the zip update is verified not to overwrite `data/`.

Full list — in [release-notes-1.2.3.md](release-notes-1.2.3.md) (RU).

## What's new in 1.2.2

- New logo v3-harness-4 — a terminal window with an amber block on a near-black tile: exe icon with all sizes 16–256 (Windows Explorer), web-UI favicon and the header logo.
- Updating from older versions: 1.1.x/1.2.x builds see 1.2.2 via GitHub `/releases/latest` and update through the same mechanism (size and SHA-256 verification, exe swap on restart).

Full list — in [release-notes-1.2.2.md](release-notes-1.2.2.md) (RU).

| Light (warm) |
|---|
| ![Light theme](docs/theme-light.png) |

## What it is

A harness, not a chat wrapper: the daemon keeps sessions, the model calls tools, and the tools touch files, the terminal, mouse, keyboard and browser. Everything is local, no cloud — the model can be anything from Ollama to llama.cpp or an external API.

Three levels of PC access:

| Mode | Allowed |
|---|---|
| **Plan** | every action needs your approval |
| **Act** | files, terminal and browser without questions; mouse and keyboard on demand |
| **Full** | full access: mouse, keyboard, screen, everything |

## Interface language

The button in the top bar switches between Russian and English: `EN` → English, `RU` → Russian. The choice is stored in the browser and applied instantly without a reload. The initial language follows the browser: Russian UI for `ru`, English for everything else. A link can force it: `http://127.0.0.1:8848/?lang=en`, theme as `?theme=light`. The `?nostream=1` parameter disables the event stream — handy for screenshots and embedding.

Every interface label is translated: buttons, tabs, modes, hints, training section cards, errors, the approval dialog. Data that comes from the daemon (session titles, provider names, material contents) stays in its original language.

Two themes, the same across every Nexus app on v2: dark (near-black + amber) and light (warm). Screenshots:

| Russian: dark | Russian: light |
|---|---|
| ![Чат RU тёмная](docs/screenshots/ru-dark.png) | ![Чат RU светлая](docs/screenshots/ru-light.png) |

| English: dark | English: light |
|---|---|
| ![Chat EN dark](docs/screenshots/en-dark.png) | ![Chat EN light](docs/screenshots/en-light.png) |

| Training | Русский интерфейс: обучение |
|---|---|
| ![Training EN](docs/screenshots/en-train.png) | ![Обучение RU](docs/screenshots/ru-train.png) |

## Design system

Nexus design system v2: flat surfaces with 1px borders, elevation via background steps, no glass, gradients or glow. Two themes switch with a button in the header and the choice is remembered:

| Theme | Background | Accent |
|---|---|---|
| **Dark** | `#0B0C0E` near-black | `#E8A33D` amber |
| **Light** | `#F6F4EF` warm | `#9A650D` muted amber |

Radii 4-12px, 4/8 spacing grid, work density: 36px rows, 32px buttons. Skeletons instead of text loading states. Every element — buttons, fields, modals, scrollbars, text selection — is described by `--nx-*` variables, themes are two blocks in `nexus/ui/style.css`.

## Features

- **25 tools** — files, search, terminal, desktop, browser and MCP.
- **Hooks on events** — `pre_tool`, `post_tool`, `on_error`, `session_start`, `agent_end`: an external command receives JSON on stdin and can block an action (exit code 2).
- **MCP client** — stdio servers, their tools are registered as `mcp__<server>__<tool>`. `browse` (the owner's real Chrome) is connected but disabled by default.
- **Training control** — a dashboard card: choose sections, build `train/val`, start QLoRA in an external environment, watch progress and stop. Resume, adapter merge and GGUF export are not implemented in the harness yet; use the scripts in `D:\finetune` for those.
- **Self-update** — the daemon compares its copy with `origin` on startup, the update button pulls changes (`git pull --ff-only`, local edits are never overwritten).
- **Your own training data** — sections for school subjects, law, code, music and agents, with JSONL and plain text upload right from the UI.

## Download

Three builds, all with self-update:

| Build | File | For whom |
|---|---|---|
| **Portable (single exe)** | `Nexus-AI-HARNESS.exe` | run it and work, data lives next to the file |
| **Portable archive** | `Nexus-AI-HARNESS-1.2.2-portable.zip` | exe + README + LICENSE, unpack anywhere |
| **Installer** | `Nexus-AI-HARNESS-Setup-1.2.2.exe` | Start menu and desktop shortcuts, uninstaller, no admin rights |

Ready files: [releases](https://github.com/roma1231jjj-cpu/Nexus-AI-HARNESS/releases).

Building from source lays them out like this:

```bash
python packaging/build.py --clean
```

```
dist/portable/Nexus-AI-HARNESS.exe
dist/archive/Nexus-AI-HARNESS-1.2.2-portable.zip
dist/setup/Nexus-AI-HARNESS-Setup-1.2.2.exe
build/            PyInstaller intermediates
```

## A new version

1. Change `VERSION` in `nexus/version.py`.
2. `python packaging/build.py --clean` — three files appear in `dist/`.
3. `python packaging/release.py` — tag, release and asset upload.

## Updating

- **From source**: `git pull`, or the update button (`git pull --ff-only`).
- **From the exe**: the app checks the latest release every 6 hours, downloads the new exe next to itself and replaces it on the next launch. `Nexus-AI-HARNESS.exe --update` updates immediately, `--check-update` only checks.

## Install

```bash
git clone https://github.com/roma1231jjj-cpu/Nexus-AI-HARNESS.git
cd Nexus-AI-HARNESS
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

Then `run.bat` (Windows) or:

```bash
.venv\Scripts\python run.py 8848
```

UI: <http://127.0.0.1:8848/>

## Model

Provider and model are picked in the header. Supported:

- **llama.cpp** — a local `llama-server` with an OpenAI-compatible API (`http://127.0.0.1:8080/v1`),
- **Ollama** — `http://127.0.0.1:11434`,
- **OpenAI-compatible APIs** — DeepSeek, OpenRouter, vLLM, LM Studio,
- **mock** — exercise the harness without a model.

## Whose browser

The agent works in **its own** browser: a separate Chrome process with its own profile
`data/browser-profile`, its own cookies and history. It does not open tabs in the owner's
browser and cannot see the owner's sessions.

- `browser_open` `browser_snapshot` `browser_click` `browser_type` `browser_press`
  `browser_eval` `browser_screenshot` `browser_close` — tools of that browser.
- `browser.headless: true` in `data/config.json` — the browser runs without a window.
- Changing `profile_dir`, `headless` or `executable` restarts the browser on the fly.

Separately there is `browse` — an MCP server that drives the **real** browser of the owner
through a browser extension. It is **off** by default and is enabled in
`mcp.servers.browse.enabled` only when someone else's logins are truly needed.

## Tools

| Group | Tools |
|---|---|
| Files | `fs_read` `fs_write` `fs_edit` `fs_list` `fs_glob` `fs_grep` |
| Terminal | `shell` |
| Planning | `todo_write` |
| Desktop | `screen_shot` `gui_click` `gui_move` `gui_drag` `gui_type` `gui_press` `gui_scroll` `gui_windows` `gui_focus` |
| Browser (own profile) | `browser_open` `browser_snapshot` `browser_click` `browser_type` `browser_press` `browser_eval` `browser_screenshot` `browser_close` |
| MCP (optional) | `mcp__browse__execute` `mcp__browse__status` `mcp__browse__tabs` — the owner's browser |

## Hooks

`data/hooks.json`:

```json
{
  "pre_tool": [
    { "name": "guard", "command": "{python} --run-hook \"{root}\\data\\hooks\\guard.py\"", "timeout": 10 }
  ],
  "post_tool": [
    { "name": "audit", "command": "{python} --run-hook \"{root}\\data\\hooks\\audit.py\"", "timeout": 10 }
  ]
}
```

The hook receives on stdin:

```json
{ "event": "pre_tool", "tool": "shell", "args": { "command": "shutdown /s" }, "session": "ses_…" }
```

Exit code `2` blocks the action and `stderr` is passed to the model as the reason. `{root}` expands to the project path, `{python}` to the current interpreter (or to the exe with `--run-hook` in a build), so the config stays portable and works without `python` in `PATH`.

## MCP

```json
"mcp": {
  "servers": {
    "browse": {
      "command": ["C:\\Users\\<you>\\.local\\bin\\browse.exe", "mcp"],
      "class": "browser",
      "enabled": true
    }
  }
}
```

A server starts on demand, goes through `initialize` and `tools/list`, and its tools join the shared registry. Status: `GET /api/state` → `mcp.servers`.

## API

| Method | Purpose |
|---|---|
| `GET /api/state` | config, sessions, models, tools, MCP, hooks, update state |
| `POST /api/sessions` | new session |
| `POST /api/sessions/{id}/message` | send a task |
| `GET /api/sessions/{id}/events` | SSE stream of the turn |
| `POST /api/approve` | allow or deny a tool call |
| `POST /api/update` | `git pull --ff-only` |

## Layout

```
nexus/
  agent.py      agent loop: model → tools → result
  tools.py      tool registry and implementations
  hooks.py      events and blocking
  mcp.py        stdio MCP client
  browser.py    browser control over CDP
  providers.py  model providers and streaming
  training.py   materials and training runs
  update.py     self-update from git
  daemon.py     HTTP daemon, API and SSE
  ui/           build-free UI: HTML, CSS, JS
data/           config, hooks, sessions, snapshots
docs/           screenshots
```

## Security

Tools run with the permissions of the process. Plan mode asks for approval on every call, and hooks provide a second line of defence (for example blocking `shutdown`, `diskpart`, `rm -rf /`). Do not run the harness with someone else's hook or MCP configuration.

## License

MIT. Built by **Nexus × AutSquad**.

![Light theme](docs/screenshots/ru-light.png)
