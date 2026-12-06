#!/usr/bin/python3
"""
Drop-down terminal backend for Omarchy (Hyprland Lua engine).

Installs/uninstalls:
  - ~/.config/hypr/dropdown-terminal.lua       (window rules for the dropdown)
  - hook line in ~/.config/hypr/hyprland.lua   (dofile wrapper, workspace-layout pattern)
  - o.bind line in ~/.config/hypr/bindings.lua (SUPER + U)
  - ~/.config/systemd/user/foot-dropdown-terminal.service (foot server unit)

Design guarantees:
  - Every rewrite is atomic: temp file + os.replace, preserving mode/ownership.
  - All config-file edits are serialized with an flock'd lockfile.
  - Idempotency keys off plugin-owned marker comments, never loose substrings.
  - Only validated values reach written files: the rules/hook/bind bodies are
    fixed constants, and the unit's ExecStart interpolates the foot path that
    proc.resolve() validated (never user input).
  - Subprocess calls are argv arrays only; no shell=True anywhere.
  - Every external tool is resolved to a validated absolute path (never PATH)
    and runs with a minimal environment and bounded output - see proc.py.
"""

import contextlib
import fcntl
import json
import os
import pwd
import re
import stat as stat_module
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import proc  # noqa: E402  (sibling module: trusted plugin code)


def _validated_home():
    """The user's home directory, or None when it cannot be established safely.

    Every path this backend writes derives from HOME, so an empty or relative value
    would scatter config into the filesystem root or the cwd. Accept only an
    absolute, existing directory owned by this user; otherwise fall back to the
    passwd entry. Callers that write must use require_home()/_require_under_home():
    resolving HOME must NOT gate commands that do not touch it (runtime-dir,
    socket-path, state-path - the widget asks for those, and the watcher tolerates
    an unusable HOME, so failing here would make the two disagree).
    """
    candidates = [os.environ.get("HOME", "")]
    try:
        candidates.append(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:  # pragma: no cover
        pass
    for candidate in candidates:
        if not candidate or not os.path.isabs(candidate):
            continue
        try:
            st = os.stat(candidate)
        except OSError:
            continue
        if stat_module.S_ISDIR(st.st_mode) and st.st_uid == os.getuid():
            return candidate.rstrip("/") or "/"
    return None


HOME = _validated_home() or ""


def require_home():
    """The validated home directory, or a loud failure for commands that need it."""
    if not HOME:
        raise SystemExit(
            "cannot determine a safe HOME (unset, relative, missing, or not owned by "
            "this user): refusing to write any config"
        )
    return HOME


def _config_dir_candidate(ancestor_uids=None):
    """The validated XDG_CONFIG_HOME, or None when it is unset/unusable.

    A directory that does not exist yet is acceptable (a first install creates it) as
    long as its parent chain is safe; world-writable or foreign-owned candidates are
    not, because their name could be swapped.
    """
    candidate = os.environ.get("XDG_CONFIG_HOME", "")
    if not candidate or not os.path.isabs(candidate):
        return None
    import focus_watcher  # same ancestor rule the runtime dir uses

    real = os.path.realpath(candidate)
    try:
        st = os.stat(real)
    except FileNotFoundError:
        parent = os.path.dirname(real)
        if not parent or not os.path.isdir(parent):
            return None
        st = os.stat(parent)
        real = parent
    except OSError:
        return None
    if not stat_module.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        return None
    if st.st_mode & 0o022:
        return None      # group/world-writable: its name can be swapped
    if not focus_watcher._ancestors_safe(real, ancestor_uids or (0, os.getuid())):
        return None
    return os.path.realpath(candidate)


def _validated_config_dir(ancestor_uids=None):
    """Where this user's config lives: validated XDG_CONFIG_HOME, else $HOME/.config.

    Hyprland (and the Lua hook) find the config through XDG_CONFIG_HOME, so writing
    to $HOME/.config while that variable points elsewhere would install rules the
    compositor never loads. Callers that WRITE use require_config_dir(), which fails
    loudly instead of silently falling back, so a disagreement cannot be created.
    """
    candidate = _config_dir_candidate(ancestor_uids)
    if candidate:
        return candidate
    return os.path.join(HOME, ".config") if HOME else ""


def require_config_dir(ancestor_uids=None):
    """The config directory for write commands, or a loud failure."""
    if os.environ.get("XDG_CONFIG_HOME"):
        candidate = _config_dir_candidate(ancestor_uids)
        if candidate is None:
            raise SystemExit(
                "XDG_CONFIG_HOME is set but is not an absolute, self-owned directory "
                "with safe ancestors: refusing to install anywhere the compositor "
                "would not read"
            )
        return candidate
    return require_home() and os.path.join(HOME, ".config")


def _require_safe_write_target(path):
    """Guard every write: inside HOME or the validated config directory.

    Compared on RESOLVED paths, so a symlinked directory component cannot smuggle a
    write outside those trees, and the write commands additionally require the config
    directory itself to be the validated one (require_config_dir).
    """
    require_config_dir()
    allowed = [base for base in (HOME, _validated_config_dir()) if base]
    if not allowed:
        raise SystemExit(
            "cannot determine a safe HOME (unset, relative, missing, or not owned by "
            "this user): refusing to write any config"
        )
    real = os.path.realpath(path)
    if os.path.isabs(path) and any(
        real.startswith(os.path.realpath(base) + os.sep) for base in allowed
    ):
        return
    # A symlinked directory component (e.g. ~/.config/hypr -> /mnt/dotfiles/hypr)
    # legitimately resolves outside HOME: accept it when the resolved target is
    # itself safe (ours, no group/other bits, safe ancestors).
    parent = os.path.dirname(real)
    while parent and parent != "/" and not os.path.exists(parent):
        parent = os.path.dirname(parent)
    try:
        st = os.stat(parent or "/")
    except OSError:
        st = None
    if (
        st is not None
        and stat_module.S_ISDIR(st.st_mode)
        and st.st_uid == os.getuid()
        and not (st.st_mode & 0o022)
    ):
        import focus_watcher  # same ancestor rule the runtime dir uses

        if focus_watcher._ancestors_safe(parent or "/", (0, os.getuid())):
            return
    raise SystemExit(f"refusing to write {path!r}: outside {' and '.join(allowed)}")

# Ceiling for reading our own config files; see read_text().
MAX_CONFIG_BYTES = 1 << 20
MARKER = "meviusisback.dropdown-terminal"

# Window addresses are echoed to the bar widget; only the compositor's own shape.
WINDOW_RE = re.compile(r"\A0x[0-9a-fA-F]{1,32}\Z")
# A drop-in that changes what systemd executes is not ours to trust, even when
# it lives in our own config directory.
DROPIN_EXEC_OVERRIDE_RE = re.compile(
    r"(?m)^\s*Exec(?:Start(?:Pre|Post)?|Stop(?:Post)?|Reload|Condition)\s*="
)
# Environment changes can move the server's endpoint without touching ExecStart.
DROPIN_ENV_OVERRIDE_RE = re.compile(r"(?m)^\s*Environment(?:File)?\s*=")

HYPRLAND_DIR = os.path.join(_validated_config_dir(), "hypr")
RULES_PATH = os.path.join(HYPRLAND_DIR, "dropdown-terminal.lua")
HYPRLAND_LUA = os.path.join(HYPRLAND_DIR, "hyprland.lua")
BINDINGS_LUA = os.path.join(HYPRLAND_DIR, "bindings.lua")
LOCK_PATH = os.path.join(HYPRLAND_DIR, ".dropdown-terminal.lock")

SYSTEMD_USER_DIR = os.path.join(_validated_config_dir(), "systemd", "user")
# Plugin-owned unit name. NEVER the generic foot-server@.service template: a file
# with that name in the user config dir shadows every foot-server@<instance> this
# user starts, so writing it would change unrelated foot servers.
UNIT_NAME = "foot-dropdown-terminal.service"
UNIT_DST_PATH = os.path.join(SYSTEMD_USER_DIR, UNIT_NAME)
UNIT_REF = UNIT_NAME
# 0.1.x wrote the generic template name; install migrates (and uninstall removes)
# that file only when it carries our marker. Kept separate so the shared name is
# never written again.
LEGACY_UNIT_SRC_NAME = "foot-server@.service"
LEGACY_UNIT_DST_PATH = os.path.join(SYSTEMD_USER_DIR, LEGACY_UNIT_SRC_NAME)
LEGACY_UNIT_REF = "foot-server@dropdown-terminal.service"
FOOT_SOCKET_NAME = "foot-dropdown-terminal.sock"
# Suffix for copies of foreign files taken before this plugin overwrites them.
BACKUP_SUFFIX = ".pre-dropdown-terminal.bak"

DROPDOWN_APP_ID = "org.omarchy.dropdown-terminal"
DROPDOWN_WS = "dropdown"

# Stock bar height used by the first-map window rule and by the CLI when it cannot
# read the live bar layer. This is Omarchy's stock bar: Style.qml's [bar]
# size-horizontal (26) at the 12px base font. Themes and font scaling change the
# real value, so the CLI reads the bar layer's height on every open and this
# constant is only the fallback - never a promise about the current theme. The
# visible PANEL_TOP_GAP below is added separately (the rule mirrors the sum).
DEFAULT_BAR_HEIGHT = 26

# Visible gap below a live top bar. A bar's bottom edge alone leaves the panel
# flush against the bar, where its rounded top border and shadow read as glued
# to (or part of) the bar. This is a whole number of logical pixels, like the
# geometry rules themselves; the CLI adds it only when a bar layer is actually
# visible at the top edge, so a parked or absent bar still leaves no artificial
# gap at y=0. The first-map rule mirrors the stock fallback sum
# (DEFAULT_BAR_HEIGHT + PANEL_TOP_GAP); the CLI's PANEL_TOP_GAP holds the same
# number and the tests fail if the copies drift.
PANEL_TOP_GAP = 8

RULES_BEGIN = f"-- BEGIN {MARKER} (generated; do not edit)"
RULES_END = f"-- END {MARKER}"
UNIT_BEGIN = f"# BEGIN {MARKER} (foot server unit)"
UNIT_END = f"# END {MARKER}"
# ExecStart socket arguments, per generation. Ownership checks compare the exact
# one the matching body writes, so a 0.1.x body at the legacy name is not
# confused with a foreign unit and the current body is not accepted there.
CURRENT_UNIT_SERVER = f"%t/{FOOT_SOCKET_NAME}"
LEGACY_UNIT_SERVER = "%t/foot-%i.sock"
# Exact ExecStart tails the plugin has shipped. Ownership compares the whole
# command line (resolved executable + one of these tails), never substrings:
# a lookalike with an extra flag must not be accepted.
CURRENT_UNIT_EXEC_TAIL = (
    f" --server={CURRENT_UNIT_SERVER} --app-id={DROPDOWN_APP_ID}"
)
LEGACY_UNIT_EXEC_TAIL = (
    f" --server={LEGACY_UNIT_SERVER} --app-id={DROPDOWN_APP_ID}"
)

def unit_body(foot):
    """The systemd unit, with the RESOLVED foot path substituted in.

    The binary the unit actually executes must be the one that was validated, not
    a hardcoded path that might resolve elsewhere (proc.resolve could legitimately
    have chosen /usr/local/bin/foot).
    """
    return f"""\
{UNIT_BEGIN}
[Unit]
Description=Foot terminal server (drop-down terminal)
PartOf=graphical-session.target
After=graphical-session.target
ConditionEnvironment=WAYLAND_DISPLAY

[Service]
ExecStart={foot}{CURRENT_UNIT_EXEC_TAIL}
Restart=on-failure
NonBlocking=true
UnsetEnvironment=LISTEN_PID LISTEN_FDS LISTEN_FDNAMES

[Install]
WantedBy=graphical-session.target
{UNIT_END}
"""


# The no_bar key is a hyprbars window rule. It is only emitted when
# hyprbars_probe() below reports HYPRBARS_PRESENT: on a host without hyprbars
# an unknown rule key is a permanent hyprctl configerrors entry, and this repo
# treats configerrors as a signal. The block includes its explanatory comment so
# the absence path is exactly the pre-hyprbars rules.
HYPRBARS_PLUGIN = "hyprbars"
HYPRBARS_MIN_VERSION = (1, 0)
HYPRBARS_PRESENT = "present"
HYPRBARS_ABSENT = "absent"
HYPRBARS_UNKNOWN = "unknown"
HYPRBARS_NO_BAR_BLOCK = """\
  -- Omarchy's hyprbars puts a 30px titlebar ABOVE the client on every floating
  -- window. On a drop-down panel that titlebar (and its top border) would stay
  -- inside the bar band even after the client is moved down by the gap, and a
  -- quake panel has no title to show; keep the whole window bare.
  ["hyprbars:no_bar"] = true,
"""

RULES_BODY = f"""\
{RULES_BEGIN}
-- Drop-down terminal: centered floating panel on its own special workspace.
-- Toggling reveals the workspace IN PLACE instead of dropping it from above
-- the screen. A slide (the engine's default, or a "top" direction token) draws
-- the panel's top border through the translucent top bar before it reaches its
-- resting gap; the fade below keeps it at its final position, so the bar's
-- band is never painted over. Float + the workspace assignment keep it out of
-- the tiling flow. NO pin/stay_focused: pin would turn a stray spawn into an
-- always-on-top overlay, and stay_focused would glue keyboard focus to it.
local ddws = "special:{DROPDOWN_WS}"

-- Two global input settings the dropdown needs (both reverted on uninstall):
--
-- special_fallthrough: a floating window on a special workspace otherwise
--   blocks focusing regular windows ("having only floating windows in the
--   special workspace will not block focusing windows in the regular
--   workspace"), so a click outside the terminal would do nothing.
-- follow_mouse = 0 / float_switch_override_focus = 0: make dismissal
--   CLICK-based. With cursor-follows-focus on (the Omarchy default), merely
--   moving the mouse over another window focuses it, so the dropdown would
--   close on hover; with focus moved only by a click, the focus watcher
--   (focus_watcher.py) closes it exactly when you click away.
if hl and hl.config then
  hl.config({{
    input = {{
      special_fallthrough = true,
      follow_mouse = 0,
      float_switch_override_focus = 0,
    }},
  }})
end

-- Keep follow_mouse = 0 from being undone by Omarchy's workspace modes.
--
-- default/hypr/workspace-modes.lua caches the input.follow_mouse it sees the
-- first time its watch() runs (Omarchy's default 1 on a stock config) and
-- writes that cached value back from update_input() whenever a workspace's
-- floating state changes. That includes the direct o.workspace_mode() call
-- behind SUPER + L, which runs via `hyprctl eval` and emits no workspace event.
-- The reset can therefore happen at startup, after a layout cycle, or while the
-- dropdown is already open. Merely moving the pointer out then focuses the
-- window underneath, the focus watcher sees the dropdown lose focus, and the
-- terminal closes on hover instead of on click.
--
-- Re-assert after Omarchy's own listeners: Hyprland invokes hl.on callbacks in
-- registration order, and the installer appends this hook after Omarchy's
-- config in hyprland.lua (later plugin hooks load after it, so this is a
-- registration-order guarantee for these events, not a "loaded last" one).
-- workspace.special_active covers showing/hiding the panel (Hyprland 0.56
-- emits that event, not workspace.active, from setSpecialWorkspace), and
-- config.props_refreshed is the signal a runtime hl.config produces - the only
-- notification the direct SUPER + L path gives.
if hl and hl.on then
  local function keep_click_focus()
    -- A runtime hl.config schedules another prop refresh; write only when a
    -- different writer actually moved a value, so this cannot loop.
    if hl.get_config then
      local follow_ok = hl.get_config("input.follow_mouse") == 0
      local float_ok = hl.get_config("input.float_switch_override_focus") == 0
      if not (follow_ok and float_ok) then
        hl.config({{ input = {{ follow_mouse = 0, float_switch_override_focus = 0 }} }})
      end
    end
  end
  hl.on("workspace.active", keep_click_focus)
  hl.on("monitor.focused", keep_click_focus)
  hl.on("workspace.special_active", keep_click_focus)
  hl.on("config.props_refreshed", keep_click_focus)
end

-- In-place reveal of the special workspace (global per leaf, reverted on uninstall).
--
-- Direction tokens only matter for a slide: Hyprland starts a special workspace
-- a screen BELOW on IN (Monitor.cpp: left = true), and a "top" token starts it
-- a screen ABOVE instead. Either way the panel travels through the top bar
-- before it settles under it. "fade" cross-fades the workspace at its final
-- position, so its top border and text are never drawn inside the bar's band.
--
-- Caution: hl.animation is per LEAF, so this restyles every special workspace
-- on the monitor - the Omarchy scratchpad (SUPER + S) included. The engine has
-- no per-workspace animation override. Setting these two leaves also marks them
-- overridden, so they no longer inherit later changes to Omarchy's
-- `specialWorkspace` line.
--
-- The bezier is Omarchy's own curve (defined in its looknfeel.lua, which loads
-- before this file), so the motion matches the rest of the shell. A curve that
-- fails to resolve is reported by `hyprctl configerrors`.
if hl and hl.animation then
  hl.animation({{ leaf = "specialWorkspaceIn", enabled = true, speed = 3, bezier = "easeOutQuint", style = "fade" }})
  hl.animation({{ leaf = "specialWorkspaceOut", enabled = true, speed = 3, bezier = "easeOutQuint", style = "fade" }})
end

-- The panel geometry below is mirrored by reposition_panel() in the plugin's
-- CLI (PANEL_X_NUM / PANEL_X_DEN / PANEL_TOP_FALLBACK / PANEL_TOP_GAP): this
-- rule only runs at a window's first map, and the foot server keeps that window
-- alive, so the CLI re-applies it on every open. That runtime path reads the
-- bar layer's real height and adds the gap to it; the Y below is only the
-- stock fallback for the first map (bar height + gap).
o.window("{DROPDOWN_APP_ID}", {{
  workspace = ddws,
  float = true,
  size = {{ "(monitor_w*80/100)", "(monitor_h*45/100)" }},
  move = {{ "(monitor_w*10/100)", "{DEFAULT_BAR_HEIGHT + PANEL_TOP_GAP}" }},
{HYPRBARS_NO_BAR_BLOCK}  animation = "popin 90%",
  border_size = 3,
  rounding = 8,
}})
{RULES_END}
"""

# The pre-hyprbars body: the same generated block with the conditional comment
# and key removed. Derived rather than duplicated so the two paths cannot drift.
RULES_BODY_WITHOUT_HYPRBARS = RULES_BODY.replace(HYPRBARS_NO_BAR_BLOCK, "")


def rules_body(hyprbars=False):
    """The generated rules: the no_bar key only when hyprbars can parse it.

    `hyprbars` is what hyprbars_present() measured at install time. The absence
    path is the exact pre-hyprbars body, including its table and marker layout:
    on a host without the plugin there is no titlebar to suppress and no unknown
    rule key for hyprctl configerrors to report.
    """
    return RULES_BODY if hyprbars else RULES_BODY_WITHOUT_HYPRBARS


HOOK_COMMENT = (
    f"-- Added by the {MARKER} plugin: installs the drop-down terminal window rules."
)
HOOK_DO = (
    'do local x = os.getenv("XDG_CONFIG_HOME"); '
    'if not x or x == "" or x:sub(1, 1) ~= "/" then x = os.getenv("HOME") .. "/.config" end; '
    'local path = x .. "/hypr/dropdown-terminal.lua"; local file = io.open(path, "r"); '
    "if file then file:close(); dofile(path) end end"
)
HOOK_LINE = HOOK_COMMENT + "\n" + HOOK_DO + "\n"

BIND_BEGIN = f"-- BEGIN {MARKER}"
BIND_END = f"-- END {MARKER}"
# The keybind must not go through PATH: Omarchy's o.bind turns a string dispatcher
# into hl.dsp.exec_cmd, i.e. a shell command, which would be resolved by the
# compositor's PATH - a writable earlier entry would shadow it. The installer also
# symlinks the CLI into ~/.local/bin, so that absolute path is stable.
SAFE_KEYBIND_PATH_RE = re.compile(r"\A/[A-Za-z0-9._+/-]+\Z")


def _lua_escape(value):
    return value.replace("\\", "\\\\").replace('"', '\\"')


def cli_command():
    """The absolute CLI path for the keybind, shell-quoted then Lua-escaped.

    The path is interpolated into a Lua double-quoted string that Omarchy turns
    into a shell command, so it must survive both parsers: shell-quote first
    (single quotes, handling embedded quotes), then escape for Lua. Only newlines
    and other control characters are refused - spaces and UTF-8 names are valid in
    both languages once quoted.
    """
    if not HOME:
        raise SystemExit("cannot determine a safe HOME: refusing to write the keybind")
    path = os.path.join(HOME, ".local", "bin", "omarchy-dropdown-terminal")
    if not path.startswith("/") or any(c in path for c in ("\n", "\r", "\0")):
        raise SystemExit(
            f"HOME cannot be written into a keybind safely ({HOME!r})"
        )
    if re.match(r"\A[A-Za-z0-9._/+=-]+\Z", path):
        quoted = path
    else:
        quoted = "'" + path.replace("'", "'\\''") + "'"
    return _lua_escape(quoted)


def bind_body():
    return f'o.bind("SUPER + U", "Toggle drop-down terminal", "{cli_command()} toggle")'


def bind_line():
    """The BEGIN/body/END block. A function, not a constant: it must not resolve HOME
    at import time (a session with an unusable HOME must still be able to run
    `runtime-dir`/`socket-path`/`close`)."""
    return f"{BIND_BEGIN}\n{bind_body()}\n{BIND_END}\n"


BIND_TAG = "Toggle drop-down terminal"

# ----------------------------------------------------------------- utilities


# Every _call() argv, recorded so the test suite can assert that no call site
# passes a bare tool name; the suite substitutes proc.run so nothing is executed.
CALLS = []


class _Failed:
    """Stand-in for a subprocess result when a call could not be made at all."""

    def __init__(self, stderr):
        self.returncode = 1
        self.stdout = ""
        self.stderr = stderr


def _tool(name):
    """Absolute path of a trusted system tool, or raise RuntimeError."""
    path = proc.resolve(name)
    if path is None:
        raise RuntimeError(
            f"no trusted {name!r} found in {' or '.join(proc.CANDIDATE_DIRS)} "
            "(root-owned, not group/world-writable)"
        )
    return path


def _call(name, *args, timeout=10):
    """Run a trusted system tool with a minimal environment and bounded output.

    `name` is resolved to a validated absolute path (never through PATH); a tool
    that cannot be resolved fails safely rather than being looked up by the OS.
    The argv is appended to CALLS for the test suite, which substitutes proc.run
    so that a test run never executes systemctl against the developer's session.
    """
    try:
        binary = _tool(name)
    except RuntimeError as exc:
        return _Failed(str(exc))
    argv = [binary, *args]
    CALLS.append(argv)
    try:
        return proc.run(argv, timeout=timeout)
    except (ValueError, OSError, proc.ToolNotFound) as exc:
        return _Failed(f"could not run {name}: {exc}")


_HYPRBARS_VERSION_RE = re.compile(r"\A\s*(\d+)\.(\d+)")


def _plugin_version_tuple(value):
    """(major, minor) from a hyprctl plugin version, or None when unparseable."""
    match = _HYPRBARS_VERSION_RE.match("" if value is None else str(value))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def hyprbars_probe():
    """Return (state, reason) for the running compositor's hyprbars support.

    The three states are deliberately distinct:

    present  hyprctl was resolved and run, its plugin list parsed, and a
             hyprbars >= HYPRBARS_MIN_VERSION entry was found.
    absent   hyprctl was resolved and run, the payload parsed, and no supported
             hyprbars was reported (including one older than the minimum).
    unknown  hyprctl could not be resolved or run, or its payload could not be
             parsed. `reason` is a short phrase for install's warning.

    The previous boolean probe collapsed unknown into absent, so a host where
    the trusted resolver has no hyprctl (for example /usr/bin owned by nobody)
    silently lost the titlebar rule and the panel could paint in the bar band.
    install() now warns and says why instead of treating an unanswered question
    as a negative answer.
    """
    result = _call("hyprctl", "plugin", "list", "-j")
    if isinstance(result, _Failed):
        return HYPRBARS_UNKNOWN, "hyprctl unavailable"
    if result.returncode != 0 or getattr(result, "timed_out", False):
        return HYPRBARS_UNKNOWN, "hyprctl failed"
    if getattr(result, "truncated", False):
        return HYPRBARS_UNKNOWN, "plugin list truncated"
    try:
        plugins = json.loads(result.stdout) if result.stdout.strip() else []
    except (json.JSONDecodeError, TypeError):
        return HYPRBARS_UNKNOWN, "plugin list unreadable"
    if not isinstance(plugins, list):
        return HYPRBARS_UNKNOWN, "plugin list unreadable"
    for plugin in plugins:
        if not isinstance(plugin, dict) or plugin.get("name") != HYPRBARS_PLUGIN:
            continue
        version = _plugin_version_tuple(plugin.get("version"))
        if version is not None and version >= HYPRBARS_MIN_VERSION:
            return HYPRBARS_PRESENT, ""
        # hyprbars answered, just not at a version whose key we can trust.
        return HYPRBARS_ABSENT, ""
    return HYPRBARS_ABSENT, ""


def _run(argv, timeout=10):
    """Legacy argv-array entry point. Unused by the plugin itself: proc.run() is
    the single execution path (kept only so an out-of-tree caller cannot crash on
    a missing symbol)."""
    try:
        return proc.run(argv, timeout=timeout)
    except (ValueError, OSError, proc.ToolNotFound) as exc:
        return _Failed(str(exc))


@contextlib.contextmanager
def _locked(path):
    """Serialise config edits behind an exclusive flock'd lockfile.

    Created 0600 with O_NOFOLLOW (a symlink planted at the lock path would
    otherwise let the plugin open and lock an arbitrary file the user owns) and
    O_CLOEXEC so no spawned child inherits the descriptor. Guarded like every other
    write, so an unusable HOME cannot create a relative lock file in the cwd.
    """
    _require_safe_write_target(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise RuntimeError(f"cannot open the lock file {path}: {exc}") from exc
    handle = os.fdopen(fd, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield handle
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


def atomic_write(path, content, mode=0o644):
    """Write content to path atomically; preserve existing mode/ownership.

    A symlink at `path` is REPLACED, not followed or refused. That is deliberate
    for config files, but callers that need a no-follow guarantee (the unit file)
    use install_unit's O_NOFOLLOW fd instead.
    """
    _require_safe_write_target(path)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".ddterm-")
    try:
        with os.fdopen(tmp_fd, "w") as tmp:
            tmp.write(content)
        try:
            # lstat, not stat: a symlink at the write target must be REPLACED by
            # os.replace, not followed for mode/ownership (following it would chown
            # to the link target's owner and raise EPERM on a foreign-owned link).
            st = os.lstat(path)
        except FileNotFoundError:
            st = None
        try:
            if st is not None and not stat_module.S_ISLNK(st.st_mode):
                os.chmod(tmp_path, stat_module.S_IMODE(st.st_mode))
                os.chown(tmp_path, st.st_uid, st.st_gid)
            elif st is not None and stat_module.S_ISLNK(st.st_mode):
                # A symlink is REPLACED by os.replace below, so keep the target's
                # read permissions (a 0600 dotfiles target must not become 0644),
                # but never chown: the link target may be owned by someone else.
                try:
                    target_mode = stat_module.S_IMODE(os.stat(path).st_mode)
                except OSError:
                    target_mode = mode
                os.chmod(tmp_path, target_mode)
            else:
                os.chmod(tmp_path, mode)
        except OSError:
            # Best effort: the content matters more than preserving a mode we cannot
            # copy (e.g. a target owned by root).
            pass
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _file_mode(path, default=0o600):
    """Permission bits of a regular file (following a dotfiles symlink), else default."""
    try:
        st = os.stat(path)
    except OSError:
        return default
    if not stat_module.S_ISREG(st.st_mode):
        return default
    return stat_module.S_IMODE(st.st_mode) & 0o777


def _backup_existing(path, content=None):
    """Copy a foreign config file aside before this plugin overwrites it.

    The copy carries the SOURCE file's permission bits: a private 0600 unit or
    rules file must not become a 0644 backup readable by every local user. When the
    source mode cannot be read, 0600 is the safe fallback (never wider than the
    original). A symlink planted at the backup path is removed first, so the copy is
    written at the backup path itself and never through someone else's link.

    If a backup already exists, it is kept as-is only when it holds the same
    content; a different file is preserved as a numbered `.bak.N` and the current
    source becomes `.bak`, which is the copy uninstall restores. Nothing that was
    at the live path is overwritten without first being copied somewhere.
    """
    if content is None:
        content = read_text(path)
    if content is None:
        return None
    backup = path + BACKUP_SUFFIX
    if os.path.lexists(backup):
        if os.path.islink(backup):
            os.unlink(backup)
        else:
            previous = read_text(backup)
            if previous == content:
                return backup
            if previous is not None:
                number = 1
                while os.path.lexists(f"{backup}.{number}"):
                    number += 1
                atomic_write(
                    f"{backup}.{number}", previous, mode=_file_mode(backup)
                )
            # The live source (not the older backup) becomes .bak, so uninstall
            # restores the file that was displaced most recently. Remove the old
            # copy first: atomic_write would otherwise keep ITS mode, widening a
            # private source back to the older backup's permissions.
            os.unlink(backup)
    atomic_write(backup, content, mode=_file_mode(path))
    print(f"backed up existing {path} -> {backup}")
    return backup


def _restore_backup(path):
    """Restore `path` from its backup, preserving the backup's mode.

    Returns True when a file was restored. The backup is removed afterwards so the
    next install takes a fresh copy of whatever the user has by then. A symlink at
    the backup path is never followed.
    """
    backup = path + BACKUP_SUFFIX
    if not os.path.exists(backup) or os.path.islink(backup):
        return False
    content = read_text(backup)
    if content is None:
        return False
    atomic_write(path, content, mode=_file_mode(backup))
    os.unlink(backup)
    return True


def _remove_unit_file(path, key, results):
    """Remove a unit file only when it is ours; restore a displaced original.

    A foreign file the user put at this path after install (or one that was never
    ours) is left untouched: uninstall must never delete someone else's unit.
    """
    text = read_text(path)
    if text is None:
        if _restore_backup(path):
            results[key] = "absent; backup restored"
        else:
            results[key] = "absent"
        return True
    if UNIT_BEGIN not in text:
        results[key] = "skipped: not ours, leaving in place"
        return False
    os.unlink(path)
    if _restore_backup(path):
        results[key] = "removed; backup restored"
    else:
        results[key] = "removed"
    return True


def _is_devnull_symlink(path):
    """Whether `path` is a systemd mask (`<unit> -> /dev/null`)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat_module.S_ISLNK(st.st_mode):
        return False
    try:
        return os.path.realpath(path) == os.path.realpath(os.devnull)
    except OSError:      # pragma: no cover - realpath only fails on weird cycles
        return False


def _split_systemd_paths(value):
    """Split a systemd list property without breaking paths that contain spaces.

    systemd prints DropInPaths as space-separated absolute paths. Each following
    path starts at a slash, so split only on whitespace directly before `/`; an
    internal space (a home directory named `My Dropins`) is left intact.
    """
    parts = re.split(r"\s+(?=/)", value.strip()) if value.strip() else []
    return [part[1:-1] if len(part) >= 2 and part[0] == part[-1] == '"' else part
            for part in parts if part]


def _unit_execstart_is_ours(text, tail):
    """Whether the unit has exactly one shipped ExecStart command line.

    `tail` is the full argument string one shipped generation wrote after the
    resolved foot path (CURRENT_UNIT_EXEC_TAIL or LEGACY_UNIT_EXEC_TAIL). The
    whole line must be `<absolute-foot-path><tail>`: a lookalike that merely
    mentions the socket, or appends/prepends another flag, is not ours.
    """
    # A body that adds ExecStartPre=, ExecCondition=, ExecStop=, etc. is not the
    # unit this plugin wrote, matching the drop-in rule below.
    exec_lines = [
        line for line in text.splitlines() if DROPIN_EXEC_OVERRIDE_RE.match(line)
    ]
    if len(exec_lines) != 1 or not exec_lines[0].startswith("ExecStart="):
        return False
    command = exec_lines[0][len("ExecStart="):]
    if not command.endswith(tail):
        return False
    executable = command[:-len(tail)] if tail else command
    # The executable comes from proc.resolve("foot"): an absolute path whose
    # basename is foot, with no whitespace. Requiring that rejects an injected
    # second argument before the known tail as well as a lookalike that points
    # ExecStart at another program but copies the arguments.
    if (
        not executable
        or not os.path.isabs(executable)
        or os.path.basename(executable) != "foot"
        or re.search(r"\s", executable)
    ):
        return False
    return command == executable + tail


def _systemd_reports_our_unit(ref, path):
    """Whether systemd resolves `ref` to exactly `path`, with only our drop-ins.

    A file at our path does not prove systemd uses it: a same-name unit in
    ~/.config/systemd/user (or another XDG config dir) can shadow it. `show`
    reports the file systemd actually loaded.

    The `show` result falls back to the marker+ExecStart proof only when
    systemctl is unreachable (returncode != 0), so there is no answer to
    contradict. An rc=0 answer without a FragmentPath is the absence of proof,
    not proof; it is treated as unowned. It never falls back when systemctl
    names a different unit file.
    """
    result = _call(
        "systemctl",
        "--user",
        "show",
        "--property=FragmentPath",
        "--property=DropInPaths",
        ref,
    )
    if result.returncode != 0:
        # No usable user bus (plain shell, no session): the service state cannot
        # be inspected or changed anyway, but our file must still be removable.
        return True, "systemctl unavailable; using marker+ExecStart proof"
    fragment = ""
    dropins = []
    for line in result.stdout.splitlines():
        if line.startswith("FragmentPath="):
            fragment = line.split("=", 1)[1].strip()
        elif line.startswith("DropInPaths="):
            dropins = _split_systemd_paths(line.split("=", 1)[1])
    owned_dir = os.path.realpath(SYSTEMD_USER_DIR)
    for dropin in dropins:
        real = os.path.realpath(dropin)
        if real != owned_dir and not real.startswith(owned_dir + os.sep):
            return False, f"drop-in {dropin} is outside the plugin config dir"
        try:
            dropin_text = read_text(dropin)
        except ConfigUnreadable as exc:
            return False, f"drop-in {dropin} is unreadable: {exc}"
        if dropin_text is None:
            return False, f"drop-in {dropin} is missing"
        if (
            DROPIN_EXEC_OVERRIDE_RE.search(dropin_text)
            or DROPIN_ENV_OVERRIDE_RE.search(dropin_text)
        ):
            return False, f"drop-in {dropin} overrides an Exec/Environment directive"
    if not fragment:
        return False, "systemd reported no loaded unit file"
    if os.path.realpath(fragment) != os.path.realpath(path):
        return False, f"systemd loads {fragment}, not {path}"
    return True, ""


def _unit_ownership(path, ref, tail):
    """Classify a unit file: absent, foreign, shadowed, or owned.

    Ownership needs the plugin marker AND the exact ExecStart tail for this call
    site's generation AND systemd resolving the name to this file. Any doubt
    means unowned: callers then leave both the file and the service state alone.
    """
    if _is_devnull_symlink(path):
        return "foreign", "not ours, leaving in place"
    text = read_text(path)
    if text is None:
        return "absent", "unit file is absent"
    if UNIT_BEGIN not in text:
        return "foreign", "not ours, leaving in place"
    if not _unit_execstart_is_ours(text, tail):
        return "foreign", "not ours (ExecStart is not this plugin's), leaving in place"
    ok, reason = _systemd_reports_our_unit(ref, path)
    if not ok:
        return "shadowed", f"ownership not proven ({reason}); leaving file and state alone"
    return "owned", "owned"


def _unit_runtime_state(ref):
    """Read the loaded unit state without changing anything.

    Returns (active, enabled, known). `known` is False when systemctl gave no
    usable answer; callers must treat that as unverified, never as stopped.
    """
    active_res = _call("systemctl", "--user", "is-active", ref)
    enabled_res = _call("systemctl", "--user", "is-enabled", ref)
    active = active_res.stdout.strip()
    enabled = enabled_res.stdout.strip()
    known = True
    if getattr(active_res, "timed_out", False) or active in ("", "unknown"):
        known = False
    if getattr(enabled_res, "timed_out", False) or enabled in ("", "unknown"):
        known = False
    if enabled == "not-found":
        enabled = "disabled"
    return active, enabled, known


def _stop_unit(ref):
    """Stop and disable a user unit, waiting out Restart=on-failure.

    Returns (ok, steps): steps records what each systemctl call actually did, and
    ok is False when a transition we needed (disable, reaching a known inactive
    state) failed. A failed/timed-out `is-active` probe is unknown, not stopped.
    The kill is best-effort after the disable, so its result is reported but does
    not by itself fail the uninstall.
    """
    steps = {}
    steps["disable"] = (
        _call("systemctl", "--user", "disable", "--now", ref).returncode == 0
    )
    steps["stopped"] = False
    steps["state"] = "unknown"
    for _ in range(20):
        probe = _call("systemctl", "--user", "is-active", ref)
        state = probe.stdout.strip()
        steps["state"] = state or "unknown"
        if getattr(probe, "timed_out", False) or state in ("", "unknown"):
            break
        if state in ("inactive", "failed"):
            steps["stopped"] = True
            break
        time.sleep(0.25)
    steps["kill"] = (
        _call("systemctl", "--user", "kill", "--kill-whom=main", ref).returncode == 0
    )
    ok = steps["disable"] and steps["stopped"]
    return ok, steps


def _remove_legacy_unit(results):
    """Drop the 0.1.x generic foot-server@.service template, if it is ours.

    A foreign file (no marker) is never touched - it is the user's own template,
    possibly serving other foot instances. When ours is removed, a displaced
    original is restored with its original mode. Ownership is proved before any
    service state changes; an unproven unit is left running and on disk.
    """
    status, reason = _unit_ownership(
        LEGACY_UNIT_DST_PATH, LEGACY_UNIT_REF, LEGACY_UNIT_EXEC_TAIL
    )
    if status == "absent":
        if _restore_backup(LEGACY_UNIT_DST_PATH):
            results["legacy_unit"] = "backup restored"
        return True
    if status != "owned":
        if status == "foreign":
            results["legacy_unit"] = "kept: not ours"
            return True
        # Shadowed/unprovable: a legacy instance may still be running on the same
        # socket, so callers must not treat this as safe to install/enable over.
        results["legacy_unit"] = f"skipped: {reason}"
        return False
    ok, steps = _stop_unit(LEGACY_UNIT_REF)
    if not ok:
        failed = ", ".join(
            name for name, passed in steps.items() if not passed and name != "kill"
        )
        results["legacy_unit"] = f"incomplete: failed to stop ({failed})"
        return False
    os.unlink(LEGACY_UNIT_DST_PATH)
    if _restore_backup(LEGACY_UNIT_DST_PATH):
        results["legacy_unit"] = "removed; backup restored"
    else:
        results["legacy_unit"] = "removed"
    _call("systemctl", "--user", "daemon-reload")
    return True


class ConfigUnreadable(RuntimeError):
    """A config file exists but cannot be read (or is absurdly large).

    Distinct from "absent" on purpose: callers that regenerate a missing file must
    NOT treat "I could not read it" the same way, or a 2 MiB hyprland.lua would be
    replaced by our two hook lines. Every such caller fails loudly instead.
    """


def read_text(path, limit=MAX_CONFIG_BYTES):
    """Read a config file. None = absent (safe to create); raises if unreadable.

    The path must be a regular file (or a symlink TO one): a FIFO or device at a
    config path would otherwise block an automatic install forever, and a byte cap
    only bounds regular files.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigUnreadable(f"cannot inspect {path}: {exc}") from exc
    if not stat_module.S_ISREG(st.st_mode):
        if stat_module.S_ISLNK(st.st_mode):
            try:
                st = os.stat(path)
            except FileNotFoundError:
                return None  # dangling dotfiles link: os.replace handles it
            except OSError as exc:
                raise ConfigUnreadable(f"cannot follow {path}: {exc}") from exc
        if not stat_module.S_ISREG(st.st_mode):
            raise ConfigUnreadable(f"{path} is not a regular file; refusing to read it")
    try:
        with open(path, "rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        raise ConfigUnreadable(f"cannot read {path}: {exc}") from exc
    if len(data) > limit:
        raise ConfigUnreadable(f"{path} is larger than {limit} bytes; refusing to touch it")
    return data.decode("utf-8", "replace")


def append_block(path, begin, body, end):
    """Write the BEGIN/body/END block: append it when absent, refresh it when the
    contents inside the markers no longer match `body`. Serialized.

    Returns True only when the file changed. Refreshing matters because the marker
    alone proves nothing: the line INSIDE it is what Hyprland runs, so a keybind
    written by an older install (a bare command name, say) has to be rewritten by
    the next `install` instead of being reported as already-installed.

    The comparison is on the block's CONTENTS and its canonical layout, so a block
    an older version glued onto one line (`body-- END marker`) is rewritten into
    the canonical three-line shape, and a current body is left strictly alone.
    """
    inner = "\n" + body.rstrip("\n") + "\n"
    block = begin + inner + end + "\n"
    with _locked(LOCK_PATH) as _:
        content = read_text(path) or ""
        start = content.find(begin)
        if start != -1:
            stop = content.find(end, start + len(begin))
            if stop == -1:
                # BEGIN without END: unterminated, and remove_block (not a blind
                # rewrite) owns that error. Leave the file exactly as it is.
                return False
            if content[start + len(begin):stop] == inner:
                return False
            line_end = content.find("\n", stop)
            line_end = len(content) if line_end == -1 else line_end + 1
            atomic_write(path, content[:start] + block + content[line_end:])
            return True
        if content and not content.endswith("\n"):
            content += "\n"
        atomic_write(path, content + block)
        return True


def remove_block(path, begin, end):
    """Remove a BEGIN..END block. Serialized, atomic, refuses to over-strip."""
    with _locked(LOCK_PATH) as _:
        content = read_text(path)
        if content is None:
            return False
        lines = content.splitlines(keepends=True)
        out, inside, changed = [], False, False
        for ln in lines:
            if not inside and begin in ln:
                inside = True
                changed = True
                continue
            if inside and end in ln:
                inside = False
                changed = True
                continue
            if not inside:
                out.append(ln)
        if inside:
            raise ValueError(f"unterminated marker block in {path}")
        if changed:
            atomic_write(path, "".join(out))
        return changed


def line_present(path, needle):
    content = read_text(path) or ""
    return any(ln.rstrip("\r\n") == needle for ln in content.splitlines())


# -------------------------------------------------------------------- install


def check_keybind_conflict():
    """Warn if SUPER + U is claimed by any other o.bind line outside our block."""
    require_home()
    content = read_text(BINDINGS_LUA) or ""
    for ln in content.splitlines():
        s = ln.strip()
        if s.startswith("--"):
            continue
        if "SUPER + U" in ln and BIND_TAG not in ln and "dropdown-terminal" not in ln:
            return ln.strip()[:120]
    return None


def _clear_stale_mask():
    """Best-effort removal of a <=0.1.8 uninstall mask at our unit path.

    Those releases could leave `<unit> -> /dev/null` behind. A mask there makes
    the next `enable --now` fail even after the unit file is written, so clear it
    with `systemctl --user unmask` and require the path to be usable afterwards.
    """
    if not _is_devnull_symlink(UNIT_DST_PATH):
        return
    print(f"clearing stale systemd mask at {UNIT_DST_PATH}", file=sys.stderr)
    _call("systemctl", "--user", "unmask", UNIT_REF)
    if _is_devnull_symlink(UNIT_DST_PATH):
        raise SystemExit(
            f"refusing to install: {UNIT_DST_PATH} is a systemd mask that could "
            "not be cleared; run `systemctl --user unmask "
            f"{UNIT_REF}` and retry"
        )


def _require_installable_unit():
    """Refuse to overwrite a unit this plugin cannot prove it owns.

    A foreign or shadowed file at our path is the user's (or another manager's).
    It is copied aside first, then install stops with the reason; we do not
    replace it.
    """
    status, reason = _unit_ownership(UNIT_DST_PATH, UNIT_REF, CURRENT_UNIT_EXEC_TAIL)
    if status in ("absent", "owned"):
        return
    existing = read_text(UNIT_DST_PATH)
    if existing is not None:
        _backup_existing(UNIT_DST_PATH, existing)
    raise SystemExit(f"refusing to overwrite {UNIT_DST_PATH}: {reason}")


def install_unit(foot=None):
    """Write the plugin-owned foot server unit from one proved inode.

    `install()` proves ownership once, before its first config write; this
    function is reached only after that check. It holds an O_NOFOLLOW fd on the
    existing file, reads and backs up THAT inode, re-proves the path still points
    at it, and only then replaces it. A user-writable unit directory cannot be
    fully race-free against another process of the same user, but a swap between
    the backup and the replace is detected instead of destroying an unbacked file.
    """
    if foot is None:
        foot = proc.resolve("foot")
    if foot is None:
        raise SystemExit("cannot install the foot server unit: no trusted foot binary")
    os.makedirs(SYSTEMD_USER_DIR, exist_ok=True)
    new_text = unit_body(foot)
    fd = None
    source_stat = None
    existing = None
    try:
        try:
            fd = os.open(UNIT_DST_PATH, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise SystemExit(
                f"refusing to replace {UNIT_DST_PATH}: {exc}"
            ) from exc
        if fd is not None:
            source_stat = os.fstat(fd)
            if not stat_module.S_ISREG(source_stat.st_mode):
                raise SystemExit(
                    f"refusing to replace {UNIT_DST_PATH}: not a regular file"
                )
            chunks = []
            total = 0
            while total <= MAX_CONFIG_BYTES:
                chunk = os.read(fd, min(65536, MAX_CONFIG_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > MAX_CONFIG_BYTES:
                raise SystemExit(
                    f"refusing to replace {UNIT_DST_PATH}: file is too large"
                )
            existing = b"".join(chunks).decode("utf-8", "replace")
        if existing is not None and existing != new_text:
            # atomic_write (mkstemp + replace) rather than open(..., "wb"): a
            # plantable symlink at the backup path must be replaced, not followed
            # to a file of someone else's choosing. `existing` came from the fd.
            _backup_existing(UNIT_DST_PATH, existing)
        if source_stat is not None:
            try:
                current = os.lstat(UNIT_DST_PATH)
            except FileNotFoundError as exc:
                raise SystemExit(
                    f"refusing to replace {UNIT_DST_PATH}: file disappeared during install"
                ) from exc
            if (current.st_dev, current.st_ino) != (
                source_stat.st_dev,
                source_stat.st_ino,
            ):
                raise SystemExit(
                    f"refusing to replace {UNIT_DST_PATH}: file changed during install"
                )
        atomic_write(UNIT_DST_PATH, new_text)
    finally:
        if fd is not None:
            os.close(fd)
    result = _call("systemctl", "--user", "daemon-reload")
    if result.returncode != 0:
        raise SystemExit("could not reload systemd after writing the plugin unit")
    return True


def enable_server():
    """Enable + start the dropdown foot server instance, then verify it again.

    Refuse unless systemd resolves the unit name to the file this install just
    wrote and that file is still ours, so a higher-precedence same-name unit or a
    mask is not silently the one started. A user-writable unit directory cannot
    be race-free against another process of the same user; checking before and
    after the enable narrows that window rather than claiming it is safe.
    """
    if _is_devnull_symlink(UNIT_DST_PATH):
        raise SystemExit(
            f"refusing to enable {UNIT_REF}: {UNIT_DST_PATH} is a systemd mask"
        )
    ok, reason = _systemd_reports_our_unit(UNIT_REF, UNIT_DST_PATH)
    if not ok:
        raise SystemExit(f"refusing to enable {UNIT_REF}: {reason}")
    result = _call("systemctl", "--user", "enable", "--now", UNIT_REF)
    if result.returncode != 0:
        raise SystemExit(f"could not enable {UNIT_REF}")
    try:
        after_status, after_reason = _unit_ownership(
            UNIT_DST_PATH, UNIT_REF, CURRENT_UNIT_EXEC_TAIL
        )
    except ConfigUnreadable as exc:
        after_status, after_reason = "shadowed", str(exc)
    if after_status != "owned":
        # This function runs after rules/hook/keybind were written. Do not leave
        # a keybind that starts a unit we just refused.
        try:
            remove_block(BINDINGS_LUA, BIND_BEGIN, BIND_END)
        except (ValueError, ConfigUnreadable, RuntimeError, OSError, SystemExit):
            pass
        stop_ok, _steps = _stop_unit(UNIT_REF)
        if stop_ok:
            raise SystemExit(
                f"refusing to keep {UNIT_REF} enabled: the effective unit changed "
                f"after start ({after_reason})"
            )
        raise SystemExit(
            f"{UNIT_REF} is still enabled: the effective unit changed after start "
            f"({after_reason}) and it could not be stopped"
        )


def install(quiet=False):
    results = {}
    require_home()

    # 0a. Read (and therefore validate) every file we are about to modify BEFORE
    #     writing anything: an unreadable or oversized config aborts the install with
    #     nothing half-applied - including this plugin's own rules file, which used to
    #     be written before the check. The keybind body is built here too, so a HOME
    #     that cannot be written into a keybind aborts before the first write.
    masked_path = _is_devnull_symlink(UNIT_DST_PATH)
    for path in (
        UNIT_DST_PATH,
        LEGACY_UNIT_DST_PATH,
        HYPRLAND_LUA,
        BINDINGS_LUA,
        RULES_PATH,
        UNIT_DST_PATH + BACKUP_SUFFIX,
        LEGACY_UNIT_DST_PATH + BACKUP_SUFFIX,
        RULES_PATH + BACKUP_SUFFIX,
    ):
        if path == UNIT_DST_PATH and masked_path:
            continue
        read_text(path)
    require_config_dir()
    bind_body()

    # 0. The plugin's own executables are pinned by absolute shebang and the
    #    generated unit will use the resolved foot path, so verify those
    #    interpreters/binaries exist at trusted absolute paths before writing
    #    anything: an unsupported layout must fail loudly, not leave a
    #    half-installed plugin.
    tools = {name: proc.resolve(name) for name in ("python3", "bash", "foot")}
    missing = sorted(name for name, path in tools.items() if path is None)
    if missing:
        raise SystemExit(
            "missing trusted tools: "
            + ", ".join(missing)
            + " (looked in /usr/bin, /bin, /usr/local/bin; must be root-owned and"
            " not group/world-writable)"
        )
    results["tools"] = tools

    # Clear a stale <=0.1.8 mask, then prove the unit target is ours before the
    # first config write: a foreign or shadowed same-name unit must abort install
    # without a half-installed config.
    _clear_stale_mask()
    _require_installable_unit()

    # 1. Hyprland rules file (always regenerated, marker-checked). A foreign file
    #    without our marker is backed up first, the same way a foreign unit is.
    existing_rules = read_text(RULES_PATH)
    if existing_rules is not None and RULES_BEGIN not in existing_rules:
        _backup_existing(RULES_PATH, existing_rules)
    hyprbars, hyprbars_reason = hyprbars_probe()
    atomic_write(RULES_PATH, rules_body(hyprbars == HYPRBARS_PRESENT))
    results["rules_file"] = RULES_PATH
    results["hyprbars"] = hyprbars
    if hyprbars == HYPRBARS_UNKNOWN:
        print(
            f"hyprbars: unknown ({hyprbars_reason}), titlebar rule not written",
            file=sys.stderr,
        )

    # 2. Hook line in hyprland.lua (keys off the full hook line).
    hook_anchor = f'"/hypr/dropdown-terminal.lua"'
    if not line_present(HYPRLAND_LUA, HOOK_COMMENT):
        with _locked(LOCK_PATH) as _:
            content = read_text(HYPRLAND_LUA) or ""
            if hook_anchor not in content:
                if content and not content.endswith("\n"):
                    content += "\n"
                content += HOOK_LINE
                atomic_write(HYPRLAND_LUA, content)
                results["hook"] = "added"
            else:
                results["hook"] = "hook-line-present-without-marker"
    else:
        results["hook"] = "already-installed"

    # 3. Keybind block in bindings.lua.
    conflict = check_keybind_conflict()
    if conflict:
        results["keybind"] = f"CONFLICT: SUPER + U already used by: {conflict}"
    else:
        had_block = BIND_BEGIN in (read_text(BINDINGS_LUA) or "")
        changed = append_block(BINDINGS_LUA, BIND_BEGIN, bind_body(), BIND_END)
        results["keybind"] = (
            ("added" if not had_block else "updated") if changed else "already-installed"
        )

    # 4. systemd unit (with the validated foot path) + enable. The 0.1.x shared
    #    template is dropped first so its server (on the same socket) is stopped
    #    before the new unit binds. A failed legacy stop is fatal: enabling the
    #    new unit over a still-running old socket would be a false success.
    if not _remove_legacy_unit(results):
        raise SystemExit(
            "refusing to enable the new unit: the 0.1.x legacy unit was either "
            "not safely stopped/removed, or systemd resolves that name to a "
            "different file this plugin left alone "
            f"({results.get('legacy_unit', 'unknown')})"
        )
    install_unit(tools["foot"])
    enable_server()
    results["unit"] = UNIT_REF

    if not quiet:
        print(json.dumps(results, indent=2))
    return results


def uninstall():
    results = {}
    failures = []
    require_home()

    # Validate the configs AND the config directory BEFORE touching systemd: an
    # unreadable file - or an XDG_CONFIG_HOME that fails validation at write time -
    # must not leave the unit disabled with our blocks still installed.
    require_config_dir()
    masked_path = _is_devnull_symlink(UNIT_DST_PATH)
    for path in (
        UNIT_DST_PATH,
        LEGACY_UNIT_DST_PATH,
        HYPRLAND_LUA,
        BINDINGS_LUA,
        RULES_PATH,
        UNIT_DST_PATH + BACKUP_SUFFIX,
        LEGACY_UNIT_DST_PATH + BACKUP_SUFFIX,
        RULES_PATH + BACKUP_SUFFIX,
    ):
        if path == UNIT_DST_PATH and masked_path:
            continue
        read_text(path)

    # 1. Prove ownership BEFORE any service-state change. A same-name unit the
    #    user manages (a hand-written replacement at our path, or one shadowing
    #    ours from ~/.config/systemd/user) must keep running, stay enabled, and
    #    stay on disk.
    unit_status, unit_reason = _unit_ownership(
        UNIT_DST_PATH, UNIT_REF, CURRENT_UNIT_EXEC_TAIL
    )
    unit_state_ok = True
    if unit_status == "owned":
        # Stop + disable the server (ordered to defeat Restart respawn). Masking
        # is not attempted: a unit cannot be masked while its file occupies the
        # mask path, so the real command fails and would block all cleanup.
        stop_ok, steps = _stop_unit(UNIT_REF)
        unit_state_ok = stop_ok
        if unit_state_ok:
            results["unit"] = "stopped+disabled"
        else:
            failed = [
                name for name, passed in steps.items() if not passed and name != "kill"
            ]
            results["unit"] = "incomplete: failed " + ", ".join(failed)
            failures.append("unit")
    elif unit_status == "absent":
        # The file is gone, but systemd may still have the unit loaded (for
        # example a retry after a failed first uninstall). Ask, without changing
        # or deleting anything: an absent file is not ownership proof.
        active, enabled, known = _unit_runtime_state(UNIT_REF)
        if not known:
            results["unit"] = "unknown: could not verify the loaded unit state"
            failures.append("unit")
        elif active == "active" or enabled in ("enabled", "enabled-runtime"):
            results["unit"] = (
                f"incomplete: loaded unit is {active or 'unknown'} / "
                f"{enabled or 'unknown'}"
            )
            failures.append("unit")
        else:
            results["unit"] = f"absent (loaded state {active}/{enabled})"
    else:
        results["unit"] = (
            f"skipped: {unit_reason}; service state left unchanged"
        )

    try:
        # 2. Remove the keybind block, the hook line, the rules file. Failures are
        #    reported, not fatal: aborting here would leave the unit disabled and
        #    every retry would fail at the same place.
        try:
            results["keybind_removed"] = remove_block(BINDINGS_LUA, BIND_BEGIN, BIND_END)
        except (ValueError, ConfigUnreadable, RuntimeError, OSError, SystemExit) as exc:
            results["keybind_removed"] = f"skipped: {exc}"
        try:
            results["hook_removed"] = _remove_hook_line()
        except (ValueError, ConfigUnreadable, RuntimeError, OSError, SystemExit) as exc:
            results["hook_removed"] = f"skipped: {exc}"
        try:
            rules_text = read_text(RULES_PATH)
            if rules_text is None:
                if _restore_backup(RULES_PATH):
                    results["rules_file"] = "absent; backup restored"
                else:
                    results["rules_file"] = "absent"
            elif RULES_BEGIN not in rules_text:
                # Not ours (a foreign file replaced it after install, or install
                # never wrote it): leave it alone, never delete someone else's config.
                results["rules_file"] = "skipped: not ours, leaving in place"
            else:
                os.unlink(RULES_PATH)
                if _restore_backup(RULES_PATH):
                    results["rules_file"] = "restored from backup"
                else:
                    results["rules_file"] = "removed"
        except FileNotFoundError:
            results["rules_file"] = "absent"
        except (OSError, ValueError, ConfigUnreadable, SystemExit) as exc:
            results["rules_file"] = f"skipped: {exc}"

        # 3. Remove the plugin unit and the 0.1.x shared template, each only when
        #    ownership is proven, restoring any displaced original. An unowned or
        #    shadowed unit file is left in place along with its service state.
        if unit_status in ("owned", "absent"):
            try:
                if not _remove_unit_file(UNIT_DST_PATH, "unit_file", results):
                    failures.append("unit_file")
            except (OSError, ValueError, ConfigUnreadable, SystemExit) as exc:
                results["unit_file"] = f"skipped: {exc}"
                failures.append("unit_file")
        else:
            results["unit_file"] = f"skipped: {unit_reason}"
        try:
            if not _remove_legacy_unit(results):
                failures.append("legacy_unit")
        except (OSError, ValueError, ConfigUnreadable, SystemExit) as exc:
            results["legacy_unit"] = f"skipped: {exc}"
            failures.append("legacy_unit")
    finally:
        if unit_status in ("owned", "absent"):
            if _call("systemctl", "--user", "daemon-reload").returncode != 0:
                failures.append("daemon-reload")

    # The lock file is deliberately NOT removed: unlinking a lock another process
    # may still hold would let a fresh process create a different inode and both
    # proceed, which is the split-brain the lock exists to prevent.

    results["incomplete"] = bool(failures)
    if failures:
        results["errors"] = sorted(set(failures))
    print(json.dumps(results, indent=2))
    return results


def _remove_hook_line():
    """Remove the two exact hook lines install appended from hyprland.lua.

    Matching is line-exact on purpose: a user comment that mentions the plugin or
    the rules-file path is their own content, not this hook, and must survive.
    """
    with _locked(LOCK_PATH) as _:
        content = read_text(HYPRLAND_LUA)
        if content is None:
            return False
        lines = content.splitlines(keepends=True)
        kept, removed, index = [], False, 0
        while index < len(lines):
            pair = lines[index:index + 2]
            if (
                len(pair) == 2
                and pair[0].rstrip("\r\n") == HOOK_COMMENT
                and pair[1].rstrip("\r\n") == HOOK_DO
            ):
                removed = True
                index += 2
                continue
            kept.append(lines[index])
            index += 1
        if not removed:
            return False
        atomic_write(HYPRLAND_LUA, "".join(kept))
        return True


# --------------------------------------------------------------------- status


def _bounded(value, limit=64):
    """Cap a compositor-supplied string before it is echoed to the widget.

    The bar widget reads this JSON as text with no size cap (Quickshell 0.3.1's
    StdioCollector has no maxBufferSize), so a hostile or broken compositor must not
    be able to hand it a megabyte-long "address" or workspace name.
    """
    if value is None:
        return None
    return str(value)[:limit]


def window_address(value):
    """The address, or None - validated, not truncated: only the compositor's shape.

    Truncating first would turn a 4 KB hex string into something that still looks
    like an address, so the length is part of the validation.
    """
    text = "" if value is None else str(value)
    return text if WINDOW_RE.match(text) else None


def status():
    out = {"server": "unknown", "window": None, "workspace": None, "keybind": "SUPER + U"}
    unit = _bounded(_call("systemctl", "--user", "is-active", UNIT_REF).stdout.strip(), 32)
    out["server"] = unit or "unknown"

    clients = _call("hyprctl", "clients", "-j").stdout
    try:
        data = json.loads(clients) if clients else []
        for c in data:
            if c.get("class") == DROPDOWN_APP_ID:
                out["window"] = window_address(c.get("address"))
                out["workspace"] = _bounded((c.get("workspace") or {}).get("name"))
                break
    except (json.JSONDecodeError, AttributeError, TypeError):
        pass  # hyprctl unavailable or malformed output: keep safe fallback

    mons = _call("hyprctl", "monitors", "-j").stdout
    try:
        mdata = json.loads(mons) if mons else []
        for m in mdata:
            ws = (m.get("specialWorkspace") or {}).get("name") or ""
            if ws == f"special:{DROPDOWN_WS}":
                out["visible"] = True
                break
        else:
            out["visible"] = False
    except (json.JSONDecodeError, AttributeError, TypeError):
        out["visible"] = False

    print(json.dumps(out, indent=2))
    return out


def _validated_runtime(ancestor_uids=None, prefer_systemd=False):
    """The runtime directory from the single validator, or a loud failure."""
    import focus_watcher  # sibling module: owns the runtime-dir validation

    runtime = focus_watcher.runtime_dir(ancestor_uids, prefer_systemd)
    if runtime is None:
        raise SystemExit(
            "no safe runtime directory (need an absolute, self-owned dir with no "
            "group/other bits, ancestors not writable by others, and not HOME)"
        )
    return runtime


def runtime_paths(ancestor_uids=None):
    """The validated runtime directory and the state file inside it.

    Single source of truth: the CLI (for the foot client socket) and Panel.qml (for
    the state file the widget watches) both ask here instead of re-implementing the
    rules, so the three consumers cannot disagree about which directory is safe.
    `ancestor_uids` is only for tests (see focus_watcher._ancestors_safe).
    """
    import focus_watcher  # sibling module: owns the runtime-dir validation

    runtime = _validated_runtime(ancestor_uids)
    return runtime, os.path.join(runtime, focus_watcher.STATE_NAME)


def socket_path(ancestor_uids=None):
    """The foot client socket path, in the directory the UNIT actually binds.

    The name must stay in step with the unit's `--server=%t/foot-dropdown-terminal.sock`,
    and the DIRECTORY must be systemd's %t (/run/user/<uid>),
    which does not follow this process's XDG_RUNTIME_DIR. If %t cannot be validated
    the validated XDG_RUNTIME_DIR is used, but loudly: silently dialing a directory
    the unit never bound would make the terminal fail with no explanation.
    """
    import focus_watcher

    systemd_dir = f"/run/user/{os.getuid()}"
    runtime = focus_watcher.runtime_dir(ancestor_uids, prefer_systemd=True)
    if runtime is None:
        raise SystemExit("no safe runtime directory for the foot socket")
    if runtime != systemd_dir:
        print(
            f"warning: foot socket in {runtime}, but the unit binds {systemd_dir} "
            "(systemd %t); if the terminal does not open, XDG_RUNTIME_DIR differs from "
            "the user manager's runtime directory",
            file=sys.stderr,
        )
    return os.path.join(runtime, FOOT_SOCKET_NAME)


# ----------------------------------------------------------------------- main


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    try:
        dispatch(cmd)
    except ConfigUnreadable as exc:
        # A single clean line, not a traceback: this is a user-facing condition.
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


def dispatch(cmd):
    if cmd == "install":
        install()
    elif cmd == "uninstall":
        results = uninstall()
        if results.get("incomplete"):
            sys.exit(1)
    elif cmd == "status":
        status()
    elif cmd == "runtime-dir":
        print(runtime_paths()[0])
    elif cmd == "state-path":
        print(runtime_paths()[1])
    elif cmd == "socket-path":
        print(socket_path())
    elif cmd == "check-conflict":
        conflict = check_keybind_conflict()
        print(conflict or "no conflict")
        sys.exit(1 if conflict else 0)
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
