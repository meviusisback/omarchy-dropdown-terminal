<div align="center">

# Drop-down Terminal

**A Quake-style drop-down terminal for Omarchy: press `SUPER + U` and a terminal appears just below your top bar — the session survives every hide, workspace switch and shell restart.**

[![License: MIT](https://img.shields.io/github/license/meviusisback/omarchy-dropdown-terminal)](LICENSE)
![Linux](https://img.shields.io/badge/linux-supported-1793d1)

![Drop-down terminal open below the Omarchy top bar](preview.png)

</div>

## Why

A scratch terminal should be one keypress away, on every workspace, with nothing lost when you dismiss it. This plugin gives you exactly that: press `SUPER + U`, type, press again — the shell, scrollback and running programs are all still there, because hiding the dropdown never kills the session.

## Features

- **Persistent session** — powered by a `foot` terminal *server* (systemd user unit). Hiding the dropdown never kills your session; only logout or an explicit kill does. If the server ever dies, the next toggle self-heals it.
- **In-place reveal, clear of the bar** — the terminal lives on its own special workspace at the top edge; toggling fades the workspace in and out at its final position (`easeOutQuint`) instead of sliding it through the top bar, so the panel's border is never drawn inside the bar's translucent band. The `specialWorkspace` leaves are global, so every special workspace on that monitor (including the Omarchy scratchpad, `SUPER + S`) gets the same fade.
- **Centered geometry** — 80% width, 45% height, with a visible gap below the bar's bottom edge and a rounded 3px border. On hosts with Omarchy's `hyprbars` plugin (>= 1.0), the panel opts out of its titlebar so the gap applies to the terminal frame itself; the `no_bar` key is a hyprbars rule and is generated only when the plugin is reported, so a host without hyprbars gets the same rules without it (there is no titlebar to suppress, and `hyprctl configerrors` stays clean). Geometry is expressed in `monitor_w/H` formulas, so the rule lands relative to whichever monitor the window first maps on. On every open the CLI measures the bar's live layer height and adds the gap, so a themed bar or a larger font never clips the terminal or leaves it glued to the bar; a hidden bar still leaves no gap. After a resolution change, run `omarchy-dropdown-terminal kill` and reopen so a fresh window picks up the new size.
- **Click outside to dismiss** — a focus watcher hides the dropdown the moment it loses focus. It is **event-driven**: it subscribes to Hyprland's event socket (`activewindow` / `activespecial`), so it costs nothing while you work instead of polling the compositor (if the socket is missing or stale it falls back to a 2 s poll). Dismissal is click-based: the plugin sets `input:follow_mouse = 0` and `float_switch_override_focus = 0` so moving the mouse never steals focus, re-asserts `follow_mouse = 0` (repairing the float setting with it) on workspace/monitor/special-workspace events and runtime config refreshes, and `input:special_fallthrough` lets your click reach the window underneath.
- **Bar widget** — shows terminal state at a glance (accent = shown). Left click toggles, right click opens a small menu (show/hide, kill server). The state is event-driven too: the watcher publishes it to a small file the widget watches, so there is no periodic status poll.
- **IPC control** — `omarchy-shell shell toggle meviusisback.dropdown-terminal`, plus `open`, `close`, `kill` and `status` methods.
- **Clean install/uninstall** — one marker-anchored block in your Hyprland config, one line, one systemd unit. Uninstall removes the keybind block, the window rules, the hook line and the systemd unit, and restores the most recently displaced config file; earlier copies stay next to it as numbered `.bak.N` files. The single-instance lock file and the runtime state file are left in place on purpose, because unlinking a lock another process may still hold would let two watchers run at once.

## Install

```bash
omarchy plugin add https://github.com/meviusisback/omarchy-dropdown-terminal
omarchy plugin enable meviusisback.dropdown-terminal   # adds the bar widget
cd ~/.config/omarchy/plugins/meviusisback.dropdown-terminal
./install.sh                                           # keybind + rules + foot server
```

`omarchy plugin add` only puts the files on disk; `./install.sh` is the part a plugin cannot do for itself (writing your Hyprland config and enabling a user unit). It:

1. Installs its own systemd user unit `foot-dropdown-terminal.service` (any differing file is copied aside first; a foreign or shadowed unit is never overwritten — install stops with the preserved path; a later differing owned body is kept as a numbered `.bak.N` before the backup is refreshed) — a persistent `foot` server with a dedicated app-id (`org.omarchy.dropdown-terminal`) and its own socket, so your normal foot setup stays untouched. Upgrading from 0.1.x removes the generic `foot-server@.service` template it used to write, but only when that file carries the plugin's own unit header, and restores any file the old install displaced; a systemd mask left at the unit path by an older uninstall is cleared before install. Uninstall finishes launcher/config cleanup and then exits non-zero if a plugin-owned unit transition or removal failed, so it cannot print a false success.
2. Writes `dropdown-terminal.lua` (window rules) under the Hyprland config dir (`$XDG_CONFIG_HOME/hypr`, or `~/.config/hypr` when unset) and hooks it into `~/.config/hypr/hyprland.lua` (same pattern as the Omarchy workspace-layout plugin).
3. Writes a marker-anchored keybind block to `~/.config/hypr/bindings.lua`: `SUPER + U` → `~/.local/bin/omarchy-dropdown-terminal toggle`. Re-running `install.sh` is safe: it refreshes the block when its contents changed and reports `updated` when it did.
4. Reloads Hyprland. Press **SUPER + U**.

## Usage

| Key / action | Effect |
|---|---|
| `SUPER + U` | Toggle the drop-down terminal |
| Bar icon click | Toggle |
| Bar icon right-click | Menu: show/hide, kill server |
| `omarchy-shell shell toggle meviusisback.dropdown-terminal` | Toggle via IPC |

CLI (`bin/omarchy-dropdown-terminal`, on PATH once enabled as a plugin):

```
toggle   show/hide the drop-down terminal (default)
open     show it if hidden
close    hide it if shown
status   print JSON state (server, window, visibility)
kill     stop the foot server (ends the session)
install  install keybind + rules + systemd unit
uninstall remove everything the plugin installed
```

## Requirements

- **Omarchy** with its Hyprland build — toggling uses the Lua dispatch engine (`hl.dsp.workspace.toggle_special`), not the legacy `dispatch togglespecialworkspace` syntax.
- **hyprbars >= 1.0 (optional)** — where Omarchy loads it, the dropdown suppresses its titlebar so the gap belongs to the terminal frame. Without the plugin the generated rules omit the hyprbars-only key and the panel has no titlebar anyway; `hyprctl configerrors` stays clean either way.
- **foot** — provides `foot` and `footclient` (Arch: `pacman -S foot`). The persistent session is a foot *server*; your own foot config and windows stay untouched, because the dropdown uses its own app-id and socket.
- **systemd user instance** — the session lives in the user unit `foot-dropdown-terminal.service`.
- **python3** and **bash** at their absolute system paths (`/usr/bin/python3`, `/usr/bin/bash`) — standard library only; the backend, the watcher and the CLI use no third-party packages. Every tool the plugin runs is resolved to a validated absolute path, never through `PATH`, so a layout that keeps them elsewhere is not supported.
- **omarchy-shell** — for the bar widget and the `omarchy-shell shell toggle meviusisback.dropdown-terminal` IPC method.

Everything runs in your own user session: no network access, no root, and no systemd service beyond the user unit `foot-dropdown-terminal.service`. The bar widget additionally starts one small `focus_watcher` helper. It publishes the dropdown's visibility to the bar and hides the dropdown when focus leaves it, by calling the CLI's own `close` path; the widget stops it when it is destroyed, so a shell that dies without running its destructor can leave it holding the single-instance lock until you kill it.

## Configuration

- **Keybind** (`~/.config/hypr/bindings.lua`, marker-anchored block): `SUPER + U` calls the CLI by its absolute `~/.local/bin` path. Re-running `./install.sh` refreshes the block when its contents changed.
- **Window rules** (`~/.config/hypr/dropdown-terminal.lua`): `special_fallthrough = true`, `follow_mouse = 0` and `float_switch_override_focus = 0` — `follow_mouse = 0` turns off hover-to-focus **for the whole desktop** (focus changes on click only), and `float_switch_override_focus = 0` stops a float/tile switch from pulling focus to the window under the pointer; together they make dismissal click-based. Omarchy's `workspace-modes` module caches the `follow_mouse` value it sees the first time its watcher runs and writes it back when a workspace's floating state changes, including the direct call behind `SUPER + L`, so the rules re-assert `0` after workspace/monitor/special-workspace events and on `config.props_refreshed` (the signal a runtime `hl.config` produces). A runtime override of either value — `hyprctl eval 'hl.config({ input = { follow_mouse = 1 } })'`; `hyprctl keyword` is rejected by the Lua config parser — is reverted on the next such event, including a user-set `float_switch_override_focus` (such as `2`). A layout cycle while the panel is already open is repaired on the compositor's next idle turn, a millisecond-scale window. Restoring hover-to-focus while the plugin is installed requires editing the generated file — remove only the `follow_mouse` and `float_switch_override_focus` entries from the `hl.config` block (keep `special_fallthrough`) and the `hl.on` block, then run `hyprctl reload` — knowing every `./install.sh` rewrites it; or uninstall. It also sets the `specialWorkspaceIn`/`specialWorkspaceOut` animation leaves to `fade`, so the workspace is revealed in place instead of sliding through the bar — animations are global per leaf, so **every** special workspace on that monitor (including the Omarchy scratchpad, `SUPER + S`) fades once installed. The first-map window rule uses `popin 90%` for the same reason. The `["hyprbars:no_bar"] = true` entry is emitted only when `hyprctl plugin list` reports the `hyprbars` plugin at version 1.0 or newer; on a host without it the generated block omits the key, so an unknown hyprbars rule never shows up in `hyprctl configerrors`, and the panel simply has no titlebar to suppress. If `hyprctl` cannot be resolved or its plugin list cannot be parsed during install, the key is also omitted but install prints `hyprbars: unknown (<reason>), titlebar rule not written` to stderr instead of silently reporting the plugin absent; the JSON results on stdout stay parseable, and a later install adds the key once the query succeeds. Uninstall removes the block; delete the `hl.animation` lines to get Hyprland's default motion back.
- **State and socket** (`$XDG_RUNTIME_DIR`): the watcher publishes visibility to `dropdown-terminal.state` (0600, atomic, only on change) for the bar widget, and the foot server listens on `foot-dropdown-terminal.sock` (systemd's `%t`).

## How it works

`SUPER + U` runs the CLI, which starts the foot server via systemctl when needed, attaches a `footclient` to its dedicated socket, and dispatches Hyprland to toggle the special workspace — so startup is instant and the shell session (scrollback, vim, ssh…) persists as long as the server does. The foot server keeps one long-lived Wayland client alive while a focus watcher subscribes to Hyprland's event socket (degrading to a 2 s poll if the socket is missing or stale) and publishes visibility for the bar widget. `install` never overwrites a config file it cannot read, and test coverage pins the guarantees (`omarchy plugin validate .` plus the suites below).

Verify with:

```bash
python3 tests/test_backend.py        # 119 - config writes, keybind refresh, idempotency, ownership, bar-aware geometry, hyprbars detection
python3 tests/test_proc.py           # 21 - trusted-path resolver, bounded output, timeouts
python3 tests/test_focus_watcher.py  # 41 - event state machine, path validation, state file, socket
```

Host-static and hermetic: no compositor needed, `HOME` is repointed and systemctl calls are recorded, never run.

## Removal

```bash
./install.sh uninstall                               # keybind, rules, unit, server
omarchy plugin remove meviusisback.dropdown-terminal # plugin files + bar entry
```

Stops and disables the server (ordered to defeat the systemd respawn race), then removes the keybind block, the hook lines, the rules file and the plugin-owned unit. The most recently displaced file is restored; earlier copies remain as numbered backups. The old 0.1.x `foot-server@.service` template is removed only when it carries the plugin's own unit header, so a user-owned template is never touched.

## License

MIT — see [LICENSE](LICENSE).
