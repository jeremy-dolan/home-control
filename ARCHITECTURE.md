# Architecture

How home-control is built — reference for human contributors and coding agents
alike.

## What this is

A curses TUI that unifies control of home devices (Philips Hue, Roku, Sonos, a
Verizon Fios router, Yoto, Midea AC) plus a voice-control mode that sends
transcripts to the Claude API for NLU (tool-calling, not a rules grammar).

## Commands

```bash
source .venv/bin/activate      # venv already set up with project + dev deps
pip install -e ".[dev]"        # ruff/pyright/pytest live in the `dev` extra, not the base install
home-control                   # run the TUI (entry point: home_control.app:run)
pytest                         # run the test suite
python3 -m pytest              # from a worktree: `-m` puts cwd first (bare `pytest` hits the main checkout)
pytest tests/test_midea.py     # run a single test file
pytest tests/test_midea.py -k some_test_name
ruff check .                    # lint (line-length 120, extend-select I, UP)
pyright                         # type check (basic mode)
git config core.hooksPath .githooks   # one-time, per clone: enable the hooks
git config push.default upstream      # one-time, per clone: worktree branches push to their upstream
```

## The System contract

Each device integration is a `System` (`home_control/systems/base.py`) — two
halves sharing state:

- **Controller** — discovery, polling, commands. No curses. `poll()` runs on a
  background thread per system (`home_control/poller.py`); it must be
  thread-safe: mutate the cached snapshot, never touch the screen.
- **Panel** — `collapsed_lines()` / `render_expanded()` draw cached state;
  `handle_key()` runs only while focused, on the main thread.

Whether a device is answering is not each panel's own invention: controllers
hold a `base.Reachability` per independently-reachable thing (a bridge, a TV,
each speaker, each AC unit), call `succeeded()` / `failed(reason)` from poll
code, and render from `state` / `message` / `has_values`. It carries the grace
period before a silent device is called unreachable, and the vocabulary all
four panels report through. See its docstring for the state machine.

The `Shell` (`home_control/app.py`) reaches devices only through the `System`
contract (focus, toolbar, help wiring); shared layout lives in `layout.py`,
box-drawing and color in `ui.py`. TAB/Shift-TAB changes focus at the shell
level, never delegated to a panel. Other keys: the focused panel's `handle_key`
gets first crack; unconsumed keys fall through to shell globals (`?` help,
`q`/ESC quit, SPACE voice). Exception: while the focused panel reports
`captures_text()` (text-entry, e.g. Roku's keyboard/search), the shell suspends
SPACE so it reaches the panel as a typed character.

Voice control layers on top: each `System` exposes `voice_actions()` →
`VoiceAction`s (name/description/handler/JSON-schema params); `voice/router.py`
turns these into Claude tool schemas, and a matched tool call dispatches to the
handler off the main thread, returning a short result string to the voice
overlay. `voice/controller.py` drives the push-to-talk state machine (listening
→ thinking → result); `voice/recognizer.py` is the pluggable STT layer.

Systems are registered in display order (top to bottom) in `_DEFAULT_ORDER` in
`home_control/systems/__init__.py`; `build_systems()` instantiates them.

Logging: the root logger writes to a file (`$HOME_CONTROL_LOG`, default
`~/.local/state/home-control/tui.log`), never stderr — library `logger.exception()`
calls (soco/midealocal on network errors) would corrupt the curses screen.

## UI conventions

The panels share one visual language — status badges, a single hex palette with
one base accent per system, `cursor`-plus-optional-`highlight` selection, dim vs
muted, and the shared drawing primitives — kept consistent by drawing only
through `ui.py`. The authoritative rules live in the **UI conventions** block at
the top of `ui.py`; read it before any UI change.

## Directory map

- `home_control/` — the package: `app.py` (shell/main loop), `systems/` (one
  file per device integration), `voice/`, `config.py`, `layout.py`,
  `poller.py`, `ui.py` (curses drawing primitives, colors).
- `tests/` — pytest suite.
- `.githooks/` — hooks; needs `core.hooksPath` set once (see Commands).
- `tools/` — scripts run by hand, not imported and not shipped:
  `roku_query.py`, `ssdp_probe.py`, `mdns_probe.py` probe hardware (target
  as an argument); `slider-test.py` renders the fill-bars outside curses.
- `assets/demo/` — sources for the README's `assets/demo.gif`: hand-made `.ans`
  frames per iteration, and `tools/` scripts that derive frames from them.

## Config

Real config lives outside the repo at `~/.config/home-control/config.toml`
(override `$HOME_CONTROL_CONFIG`), auto-created on first run as a copy of
`home_control/config.example.toml`, which ships as package data. Files the app
writes for itself — log, Hue pairing, Midea tokens — go in
`~/.local/state/home-control/` (see `STATE_DIR` in `config.py`); both
directories honor `$XDG_CONFIG_HOME` / `$XDG_STATE_HOME`.
Credential-bearing files are created with mode no broader than 0600, in
directories created 0700. Existing files are never chmodded; the app warns and continues if group or
other permission bits are present.

**Docs sync**: per-device implementation/config blurbs are mirrored in two
places — `README.md`'s `## Device support` and each system's `help_notes()`
(the in-app `?` help). `tests/test_docs_sync.py` checks that every help
paragraph appears verbatim in the panel's README section.

## Testing

- `pytest` (testpaths = `tests/` per `pyproject.toml`). No network calls in
  the suite.
- Systems that need device fixtures check `HOME_CONTROL_MOCK=1` (set via
  `monkeypatch.setenv`) and load canned data instead of polling real
  hardware — see `_mock_systems()` in `tests/test_voice.py` for the pattern.

## Design constraints

- Built for a 80-column and 45-to-60-row terminal. Design panels to use the
  space, don't minimize for 24 rows.
- No cloud/account requirement except for one-time authentications. For regular
  use and actual control, everything must be local-LAN.
