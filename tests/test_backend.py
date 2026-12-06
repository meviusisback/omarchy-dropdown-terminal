#!/usr/bin/python3
"""Tests for the dropdown-terminal backend: idempotency, atomicity, uninstall.

Hermetic by construction: HOME is repointed at a temp directory before the module
is imported, and proc.run / proc.resolve are substituted in setUp, so a test run
never executes systemctl against the developer's user manager and never depends on
the environment's real tool ownership.
"""

import importlib
import contextlib
import io
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

SANDBOX = tempfile.mkdtemp(prefix="ddt-test-")
os.environ["HOME"] = SANDBOX
# XDG_CONFIG_HOME decides where the config lives (Hyprland reads it), so drop it:
# it would otherwise point at the developer's REAL config directory (it did, and the
# read-only sandbox root is what stopped the suite writing there). Falling back to
# $HOME/.config then keeps every path inside this sandbox.
os.environ.pop("XDG_CONFIG_HOME", None)
BACKEND_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend")
sys.path.insert(0, BACKEND_DIR)

# Uids the ancestor walk may trust in this environment: the dev sandbox maps uid 0
# to 65534 (unmapped in the user namespace), so tests inject that too.
TEST_UIDS = (0, os.getuid(), os.stat("/").st_uid)

# Independent literals for the two shipped ExecStart argument tails. Tests must
# not take these from the code under test, or a wrong constant would also move
# the expectation.
CURRENT_EXEC_TAIL = (
    " --server=%t/foot-dropdown-terminal.sock"
    " --app-id=org.omarchy.dropdown-terminal"
)
LEGACY_EXEC_TAIL = (
    " --server=%t/foot-%i.sock"
    " --app-id=org.omarchy.dropdown-terminal"
)

backend = importlib.import_module("dropdown_terminal")


def terminal_run_bash(script):
    """Run a shell snippet and return its combined output.

    Used to drive the CLI's own functions with stubbed tools, which is how the
    socket-readiness branch is kept honest (it is dead code if an early return
    creeps back in).
    """
    completed = subprocess.run(
        ["/usr/bin/bash", "-c", script], capture_output=True, text=True, timeout=60
    )
    return completed.stdout + completed.stderr


def legacy_unit_body(foot):
    """The exact unit body 0.1.x (v0.1.4) installed, as an independent fixture.

    Literal on purpose: it must not be generated from today's constants, or a
    regression that makes the current body unrecognisable as legacy would also
    change the test fixture. 0.1.x used the generic foot-server@.service template
    and the instance socket `foot-%i.sock`.
    """
    return f"""\
# BEGIN meviusisback.dropdown-terminal (foot server unit)
[Unit]
Description=Foot terminal server (drop-down terminal, instance %i)
PartOf=graphical-session.target
After=graphical-session.target
ConditionEnvironment=WAYLAND_DISPLAY

[Service]
ExecStart={foot} --server=%t/foot-%i.sock --app-id=org.omarchy.dropdown-terminal
Restart=on-failure
NonBlocking=true
UnsetEnvironment=LISTEN_PID LISTEN_FDS LISTEN_FDNAMES

[Install]
WantedBy=graphical-session.target
# END meviusisback.dropdown-terminal
"""


class BackendTest(unittest.TestCase):
    def setUp(self):
        cleanup = [
            backend.HYPRLAND_LUA,
            backend.BINDINGS_LUA,
            backend.RULES_PATH,
            backend.UNIT_DST_PATH,
            backend.LEGACY_UNIT_DST_PATH,
        ]
        for base in (backend.UNIT_DST_PATH, backend.LEGACY_UNIT_DST_PATH,
                     backend.RULES_PATH):
            cleanup.append(base + backend.BACKUP_SUFFIX)
            cleanup.extend(
                f"{base}{backend.BACKUP_SUFFIX}.{n}" for n in range(1, 5)
            )
        for p in cleanup:
            if os.path.lexists(p):
                os.unlink(p)

        # Hermetic substitution: tools "resolve" without touching the filesystem's
        # real ownership, and proc.run is replaced by a synthetic success so no test
        # can start systemctl against this machine's user manager. _call() itself
        # records every argv in backend.CALLS.
        self._real_run = backend.proc.run
        self._real_resolve = backend.proc.resolve
        backend.CALLS.clear()
        backend.proc.resolve = lambda name, *args, **kwargs: f"/usr/bin/{name}"
        backend.proc.run = self._fake_run

        def restore():
            backend.proc.run = self._real_run
            backend.proc.resolve = self._real_resolve

        self.addCleanup(restore)

    @staticmethod
    def _fake_run(argv, timeout=None, limit=None, env=None, cwd=None):
        """Stand-in for proc.run: reports success without starting anything.

        `systemctl show` must answer like systemd would for an installed unit:
        FragmentPath naming the file being asked about. An empty FragmentPath is
        now unowned (absence of proof), not a pass.
        """
        if "is-active" in argv:
            return backend.proc.Result(3, "inactive\n", "")
        if "is-enabled" in argv:
            return backend.proc.Result(1, "disabled\n", "")
        if "show" in argv:
            ref = argv[-1]
            path = {
                backend.UNIT_REF: backend.UNIT_DST_PATH,
                backend.LEGACY_UNIT_REF: backend.LEGACY_UNIT_DST_PATH,
            }.get(ref, "")
            if path and os.path.lexists(path):
                return backend.proc.Result(
                    0, f"FragmentPath={path}\nDropInPaths=\n", ""
                )
            return backend.proc.Result(0, "FragmentPath=\nDropInPaths=\n", "")
        return backend.proc.Result(0, "", "")

    def test_rules_body_has_markers(self):
        self.assertIn(backend.RULES_BEGIN, backend.RULES_BODY)
        self.assertIn(backend.RULES_END, backend.RULES_BODY)
        self.assertIn('o.window("org.omarchy.dropdown-terminal"', backend.RULES_BODY)
        self.assertIn("special:dropdown", backend.RULES_BODY)
        self.assertIn("float = true", backend.RULES_BODY)

    def test_rules_body_must_not_pin_or_steal_focus(self):
        # Regression: pin=true + stay_focused=true let a window that spawned
        # while the special workspace was hidden become an always-on-top
        # overlay on every workspace that no toggle could hide (real trap on
        # the live host). The generated rules must never contain them.
        self.assertNotIn("pin = true", backend.RULES_BODY)
        self.assertNotIn("stay_focused = true", backend.RULES_BODY)

    def test_rules_body_reveals_the_panel_in_place(self):
        # Regression: the old rules pinned `slidevert top`/`slidevert bottom`
        # and `animation = "slide top"`, so the panel started above the screen
        # and its top border was painted through the translucent bar while it
        # dropped (captured on the owner's machine). The per-leaf leaves are
        # global, so every special workspace on the monitor must fade in place
        # rather than slide; the window's own first-map animation must not move
        # it upward either. Matched per animation call so reformatting
        # RULES_BODY cannot fail a behaviour-neutral test.
        for leaf in ("specialWorkspaceIn", "specialWorkspaceOut"):
            pattern = (
                r"hl\.animation\(\{[^}]*leaf = \"" + leaf + r"\"[^}]*"
                r'style = "fade"[^}]*\}\)'
            )
            self.assertRegex(
                backend.RULES_BODY,
                pattern,
                f"{leaf} must fade in place",
            )
        self.assertIn('animation = "popin 90%"', backend.RULES_BODY)
        self.assertNotIn("slidevert", backend.RULES_BODY)
        self.assertNotIn('animation = "slide top"', backend.RULES_BODY)
        # The leaves are global: the warning that this restyles every special
        # workspace (scratchpad included) must stay in the generated file.
        self.assertIn("global per leaf", backend.RULES_BODY)
        self.assertIn("scratchpad", backend.RULES_BODY)

    def test_rules_body_keeps_the_titlebar_out_of_the_bar_band(self):
        # Measured on the owner's machine with the gap in place: Omarchy's
        # hyprbars draws a 30px titlebar ABOVE a floating window's client, so
        # the client at y=38 still put the panel's top border at y=5, inside
        # the bar. A drop-down panel has no title to show, so the rule must
        # disable that titlebar; otherwise the gap only moves the client.
        self.assertIn('["hyprbars:no_bar"] = true', backend.RULES_BODY)
        self.assertIn("titlebar ABOVE the client", backend.RULES_BODY)

    def test_rules_body_emits_no_bar_only_with_hyprbars(self):
        # The no_bar key is a hyprbars rule. The absence path must be the exact
        # pre-hyprbars body: no key, no explanatory comment, same markers and
        # table fields, so a host without the plugin sees no new config errors.
        present = backend.rules_body(True)
        absent = backend.rules_body(False)
        self.assertEqual(present, backend.RULES_BODY)
        self.assertEqual(absent, backend.RULES_BODY_WITHOUT_HYPRBARS)
        self.assertIn('["hyprbars:no_bar"] = true', present)
        self.assertIn("titlebar ABOVE the client", present)
        self.assertNotIn("hyprbars", absent)
        self.assertNotIn("no_bar", absent)
        for body in (present, absent):
            self.assertIn(backend.RULES_BEGIN, body)
            self.assertIn(backend.RULES_END, body)
            self.assertIn('o.window("org.omarchy.dropdown-terminal"', body)
            self.assertIn('animation = "popin 90%"', body)
            self.assertIn('move = { "(monitor_w*10/100)", "34" }', body)

    def test_generated_rules_table_parses_with_and_without_hyprbars(self):
        # Execute the generated file with a stubbed o/hl: a stray comma or a
        # broken table in either path is a Lua syntax error, and the captured
        # table proves which path emitted the hyprbars key. Skipped only when no
        # lua interpreter is installed (the reposition test uses the same guard).
        lua = shutil.which("lua")
        if lua is None:
            self.skipTest("no lua interpreter to execute the generated rules")
        for hyprbars in (False, True):
            rules = backend.rules_body(hyprbars)
            handle, path = tempfile.mkstemp(prefix="ddt-rules-", suffix=".lua")
            os.close(handle)
            self.addCleanup(os.unlink, path)
            with open(path, "w") as stream:
                stream.write(rules)
            expected = "true" if hyprbars else "nil"
            script = (
                "local captured\n"
                "o = { window = function(_, rules) captured = rules end }\n"
                "hl = { config = function() end, on = function() end,"
                " animation = function() end }\n"
                f"dofile({json.dumps(path)})\n"
                'assert(captured, "o.window was not called")\n'
                f'assert(captured["hyprbars:no_bar"] == {expected},'
                ' "no_bar key mismatch")\n'
                'print("table-ok")\n'
            )
            completed = subprocess.run(
                [lua, "-e", script], capture_output=True, text=True, timeout=20
            )
            self.assertEqual(
                completed.returncode,
                0,
                f"generated rules (hyprbars={hyprbars}) did not parse: "
                f"{completed.stdout}\n{completed.stderr}",
            )
            self.assertIn("table-ok", completed.stdout)

    def _run_with_plugins(self, plugins, returncode=0, stdout=None):
        """Proc.run stub whose hyprctl plugin list answers with `plugins`."""
        real = backend.proc.run

        def run(argv, timeout=None, limit=None, env=None, cwd=None):
            if tuple(argv[1:]) == ("plugin", "list", "-j"):
                payload = json.dumps(plugins) if stdout is None else stdout
                return backend.proc.Result(returncode, payload, "")
            return self._fake_run(
                argv, timeout=timeout, limit=limit, env=env, cwd=cwd
            )

        backend.proc.run = run
        self.addCleanup(setattr, backend.proc, "run", real)

    def test_hyprbars_probe_present_and_absent(self):
        # present: parsed list with a supported hyprbars. absent: parsed list
        # that genuinely does not report one (empty, another plugin, too old,
        # or a version that cannot prove the key). Neither is unknown.
        for plugins in (
            [{"name": "hyprbars", "version": "1.0"}],
            [{"name": "hyprbars", "version": "1.2.3"}],
        ):
            backend.proc.run = self._fake_run
            self._run_with_plugins(plugins)
            self.assertEqual(
                backend.hyprbars_probe(),
                (backend.HYPRBARS_PRESENT, ""),
                f"plugins={plugins!r}",
            )
        for plugins in (
            [],
            [{"name": "other", "version": "1.0"}],
            [{"name": "hyprbars", "version": "0.9"}],
            [{"name": "hyprbars"}],
            [{"name": "hyprbars", "version": "dev"}],
        ):
            backend.proc.run = self._fake_run
            self._run_with_plugins(plugins)
            self.assertEqual(
                backend.hyprbars_probe(),
                (backend.HYPRBARS_ABSENT, ""),
                f"plugins={plugins!r}",
            )

    def test_hyprbars_probe_unknown_when_hyprctl_cannot_be_resolved(self):
        # The security finding: a host whose trusted resolver has no hyprctl
        # (e.g. /usr/bin owned by nobody) must be UNKNOWN, not absent. Collapsing
        # it to absent silently drops the titlebar rule and the panel can paint
        # in the bar band with no warning.
        backend.CALLS.clear()
        real = backend.proc.resolve

        def resolve(name, *args, **kwargs):
            return None if name == "hyprctl" else f"/usr/bin/{name}"

        backend.proc.resolve = resolve
        self.addCleanup(setattr, backend.proc, "resolve", real)
        self.assertEqual(
            backend.hyprbars_probe(),
            (backend.HYPRBARS_UNKNOWN, "hyprctl unavailable"),
        )
        self.assertEqual(backend.CALLS, [], "an unresolved tool was never run")

    def test_hyprbars_probe_unknown_when_the_query_or_payload_fails(self):
        for returncode, stdout, reason in (
            (1, "", "hyprctl failed"),
            (0, "not json", "plugin list unreadable"),
            (0, "{}", "plugin list unreadable"),
            (0, json.dumps({"name": "hyprbars"}), "plugin list unreadable"),
        ):
            backend.proc.run = self._fake_run
            self._run_with_plugins(
                None, returncode=returncode, stdout=stdout
            )
            self.assertEqual(
                backend.hyprbars_probe(),
                (backend.HYPRBARS_UNKNOWN, reason),
                f"rc={returncode} stdout={stdout!r}",
            )

    def test_hyprbars_probe_unknown_when_hyprctl_raises(self):
        def run(argv, **kwargs):
            raise OSError("exec failed")

        backend.proc.run = run
        self.addCleanup(setattr, backend.proc, "run", self._fake_run)
        state, reason = backend.hyprbars_probe()
        self.assertEqual(state, backend.HYPRBARS_UNKNOWN)
        self.assertIn("hyprctl", reason)

    def _install_capture(self, quiet=True):
        output = io.StringIO()
        errors = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            results = backend.install(quiet=quiet)
        return results, output.getvalue(), errors.getvalue()

    def test_install_present_writes_no_bar_and_reports_present(self):
        self._run_with_plugins([{"name": "hyprbars", "version": "1.0"}])
        results, output, errors = self._install_capture()
        self.assertEqual(results["hyprbars"], backend.HYPRBARS_PRESENT)
        self.assertIn(
            '["hyprbars:no_bar"] = true',
            backend.read_text(backend.RULES_PATH),
        )
        self.assertNotIn("titlebar rule not written", output)
        self.assertNotIn("titlebar rule not written", errors)

    def test_install_absent_writes_pre_hyprbars_body_without_a_warning(self):
        self._run_with_plugins([])
        results, output, errors = self._install_capture()
        self.assertEqual(results["hyprbars"], backend.HYPRBARS_ABSENT)
        self.assertEqual(
            backend.read_text(backend.RULES_PATH),
            backend.RULES_BODY_WITHOUT_HYPRBARS,
        )
        self.assertNotIn("titlebar rule not written", output)
        self.assertNotIn("titlebar rule not written", errors)

    def test_install_unknown_warns_on_stderr_and_keeps_stdout_json(self):
        # Unknown must not be reported as absent, must not write the key, and
        # must say why on stderr. The warning must not corrupt the JSON results
        # document that install writes to stdout.
        backend.proc.run = self._fake_run
        real = backend.proc.resolve

        def resolve(name, *args, **kwargs):
            return None if name == "hyprctl" else f"/usr/bin/{name}"

        backend.proc.resolve = resolve
        self.addCleanup(setattr, backend.proc, "resolve", real)
        results, output, errors = self._install_capture(quiet=False)
        self.assertEqual(results["hyprbars"], backend.HYPRBARS_UNKNOWN)
        self.assertEqual(
            backend.read_text(backend.RULES_PATH),
            backend.RULES_BODY_WITHOUT_HYPRBARS,
        )
        self.assertIn(
            "hyprbars: unknown (hyprctl unavailable), titlebar rule not written",
            errors,
        )
        self.assertNotIn("hyprbars: unknown", output)
        self.assertEqual(json.loads(output)["hyprbars"], backend.HYPRBARS_UNKNOWN)

    def test_rules_body_reasserts_follow_mouse_after_omarchy_resets_it(self):
        # Regression: Omarchy's workspace-modes.lua caches input.follow_mouse
        # when it loads (before this file, so Omarchy's default 1) and writes
        # it back from update_input(). That runs on workspace/monitor events
        # AND from the direct o.workspace_mode() call behind SUPER+L, which
        # emits no workspace event; showing the dropdown emits
        # workspace.special_active, not workspace.active. Without all four
        # listeners hover-to-focus came back and moving the pointer out of the
        # dropdown closed it. The handler must also be guarded on the current
        # values: a runtime hl.config schedules config.props_refreshed, so an
        # unguarded re-assert would loop.
        self.assertIn("follow_mouse = 0", backend.RULES_BODY)
        self.assertIn("float_switch_override_focus = 0", backend.RULES_BODY)
        for event in (
            "workspace.active",
            "monitor.focused",
            "workspace.special_active",
            "config.props_refreshed",
        ):
            self.assertIn(
                f'hl.on("{event}", keep_click_focus)', backend.RULES_BODY,
                f"{event} must re-assert click-only focus",
            )
        self.assertRegex(
            backend.RULES_BODY,
            r"local function keep_click_focus\(\)\s*\n"
            r"(?:\s*--[^\n]*\n)*"
            r"\s*if hl\.get_config then\s*\n"
            r"\s*local follow_ok = hl\.get_config\(\"input\.follow_mouse\"\) == 0\s*\n"
            r"\s*local float_ok = hl\.get_config\(\"input\.float_switch_override_focus\"\) == 0\s*\n"
            r"\s*if not \(follow_ok and float_ok\) then\s*\n"
            r"\s*hl\.config\(\{[^}]*follow_mouse = 0[^}]*float_switch_override_focus = 0",
        )

    def test_bind_block_roundtrip(self):
        backend.atomic_write(backend.BINDINGS_LUA, "-- my binds\n")
        body = backend.bind_body()
        self.assertTrue(backend.append_block(backend.BINDINGS_LUA, backend.BIND_BEGIN, body, backend.BIND_END))
        content = backend.read_text(backend.BINDINGS_LUA)
        self.assertIn('o.bind("SUPER + U"', content)
        self.assertIn("-- my binds", content)

        # Idempotent: second append is a no-op, no duplication.
        self.assertFalse(backend.append_block(backend.BINDINGS_LUA, backend.BIND_BEGIN, body, backend.BIND_END))
        self.assertEqual(backend.read_text(backend.BINDINGS_LUA).count("o.bind("), 1)

    def test_append_block_keeps_the_marker_on_its_own_line(self):
        # The block must be three lines. Gluing the body and the END marker onto one
        # line still parses as Lua (the marker turns into a comment) but is not what
        # bind_line() writes, and remove_block() then drops the body with the marker.
        backend.atomic_write(backend.BINDINGS_LUA, "-- my binds\n")
        body = backend.bind_body()
        self.assertTrue(
            backend.append_block(backend.BINDINGS_LUA, backend.BIND_BEGIN, body, backend.BIND_END)
        )
        lines = backend.read_text(backend.BINDINGS_LUA).splitlines()
        self.assertIn(body, lines, "the body must sit alone on its line")
        self.assertIn(backend.BIND_END, lines, "the END marker must not share the body's line")

    def test_append_block_normalises_a_glued_block(self):
        # Shape written by the old append path: body and END marker on one line.
        backend.atomic_write(
            backend.BINDINGS_LUA,
            "-- my binds\n"
            + backend.BIND_BEGIN
            + "\n"
            + backend.bind_body()
            + backend.BIND_END
            + "\n",
        )
        self.assertTrue(
            backend.append_block(backend.BINDINGS_LUA, backend.BIND_BEGIN, backend.bind_body(), backend.BIND_END)
        )
        lines = backend.read_text(backend.BINDINGS_LUA).splitlines()
        self.assertIn(backend.bind_body(), lines)
        self.assertIn(backend.BIND_END, lines)
        self.assertIn("-- my binds", lines, "content outside the block is preserved")
        self.assertFalse(
            backend.append_block(backend.BINDINGS_LUA, backend.BIND_BEGIN, backend.bind_body(), backend.BIND_END),
            "the canonical shape must be a no-op on the next run",
        )

    def test_install_rewrites_a_stale_keybind_body_and_reports_it(self):
        # The marker proves the block exists; the body inside it is what Hyprland runs.
        # An older install wrote a bare command name - a reinstall must replace it and
        # say "updated" instead of reporting the marker as already-installed.
        stale_body = backend.bind_body().replace(
            f"{backend.HOME}/.local/bin/omarchy-dropdown-terminal", "omarchy-dropdown-terminal"
        )
        self.assertNotEqual(stale_body, backend.bind_body())
        backend.atomic_write(
            backend.BINDINGS_LUA,
            "-- my binds\n"
            + backend.BIND_BEGIN
            + "\n"
            + stale_body
            + "\n"
            + backend.BIND_END
            + "\n",
        )
        results = backend.install(quiet=True)
        self.assertEqual(results["keybind"], "updated")
        content = backend.read_text(backend.BINDINGS_LUA)
        self.assertIn(backend.bind_body(), content)
        self.assertNotIn('"omarchy-dropdown-terminal toggle"', content)
        self.assertEqual(backend.install(quiet=True)["keybind"], "already-installed")

    def test_remove_block(self):
        backend.atomic_write(backend.BINDINGS_LUA, "before\n" + backend.bind_line() + "after\n")
        self.assertTrue(backend.remove_block(backend.BINDINGS_LUA, backend.BIND_BEGIN, backend.BIND_END))
        content = backend.read_text(backend.BINDINGS_LUA)
        self.assertIn("before", content)
        self.assertIn("after", content)
        self.assertNotIn("o.bind(", content)

    def test_remove_block_unterminated_raises(self):
        backend.atomic_write(backend.BINDINGS_LUA, backend.BIND_BEGIN + "\nno end marker\n")
        with self.assertRaises(ValueError):
            backend.remove_block(backend.BINDINGS_LUA, backend.BIND_BEGIN, backend.BIND_END)

    def test_unit_install_refuses_to_overwrite_foreign_file(self):
        # A file at our path that is not provably ours is the user's. Install
        # copies it aside, then stops; it must not replace it.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        foreign = "# my precious custom unit\n"
        backend.atomic_write(backend.UNIT_DST_PATH, foreign)
        with self.assertRaises(SystemExit) as caught:
            backend.install(quiet=True)
        self.assertIn("refusing to overwrite", str(caught.exception))
        backup = backend.UNIT_DST_PATH + ".pre-dropdown-terminal.bak"
        self.assertTrue(os.path.exists(backup))
        with open(backup) as f:
            self.assertEqual(f.read(), foreign)
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), foreign)

    def test_unit_install_backs_up_a_differing_owned_body(self):
        # Marker present but a different resolved foot path: still ours, but the
        # old body must be copied aside before the new one is written.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        old = backend.unit_body("/opt/old/foot")
        backend.atomic_write(backend.UNIT_DST_PATH, old)
        backend.install_unit("/usr/bin/foot")
        backup = backend.UNIT_DST_PATH + backend.BACKUP_SUFFIX
        self.assertEqual(backend.read_text(backup), old)
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH),
                         backend.unit_body("/usr/bin/foot"))

    def test_install_refuses_foreign_unit_before_config_writes(self):
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        backend.atomic_write(backend.UNIT_DST_PATH, "# not ours\n")
        with self.assertRaises(SystemExit):
            backend.install(quiet=True)
        self.assertFalse(os.path.exists(backend.RULES_PATH))
        self.assertFalse(os.path.exists(backend.BINDINGS_LUA))

    def test_install_clears_a_stale_systemd_mask(self):
        # <=0.1.8 uninstall could leave <unit> -> /dev/null behind. The next
        # install must clear it (or report), otherwise enable fails silently.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        os.symlink(os.devnull, backend.UNIT_DST_PATH)

        def run(argv, **kwargs):
            if "unmask" in argv and backend._is_devnull_symlink(backend.UNIT_DST_PATH):
                os.unlink(backend.UNIT_DST_PATH)
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        results = backend.install(quiet=True)

        self.assertFalse(backend._is_devnull_symlink(backend.UNIT_DST_PATH))
        self.assertEqual(
            backend.read_text(backend.UNIT_DST_PATH),
            backend.unit_body("/usr/bin/foot"),
        )
        calls = [" ".join(argv) for argv in backend.CALLS]
        self.assertTrue(any("unmask" in call and backend.UNIT_REF in call for call in calls))
        self.assertTrue(any("enable" in call and backend.UNIT_REF in call for call in calls))

    def test_install_unit_detects_a_file_swapped_during_backup(self):
        # The backed-up inode and the replaced path must be the same file.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        old = backend.unit_body("/opt/old/foot")
        backend.atomic_write(backend.UNIT_DST_PATH, old)
        real_backup = backend._backup_existing

        def swap(path, content=None):
            real_backup(path, content)
            backend.atomic_write(path, "# swapped during backup\n")

        backend._backup_existing = swap
        try:
            with self.assertRaises(SystemExit) as caught:
                backend.install_unit("/usr/bin/foot")
        finally:
            backend._backup_existing = real_backup
        self.assertIn("file changed during install", str(caught.exception))
        self.assertEqual(
            backend.read_text(backend.UNIT_DST_PATH), "# swapped during backup\n"
        )
        self.assertEqual(
            backend.read_text(backend.UNIT_DST_PATH + backend.BACKUP_SUFFIX), old
        )

    def test_enable_disables_when_the_effective_unit_changes_after_start(self):
        backend.install_unit("/usr/bin/foot")

        def run(argv, **kwargs):
            if "enable" in argv:
                os.unlink(backend.UNIT_DST_PATH)   # effective unit changed
                return backend.proc.Result(0, "", "")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        with self.assertRaises(SystemExit) as caught:
            backend.enable_server()
        self.assertIn("effective unit changed", str(caught.exception))
        calls = [" ".join(argv) for argv in backend.CALLS]
        self.assertTrue(
            any("disable" in call and backend.UNIT_REF in call for call in calls),
            "a no-longer-matching unit was left enabled",
        )

    def test_enable_removes_keybind_when_effective_unit_changes_after_start(self):
        backend.install_unit("/usr/bin/foot")
        backend.append_block(
            backend.BINDINGS_LUA, backend.BIND_BEGIN, backend.bind_body(), backend.BIND_END
        )
        self.assertIn(backend.BIND_END, backend.read_text(backend.BINDINGS_LUA))

        def run(argv, **kwargs):
            if "enable" in argv:
                os.unlink(backend.UNIT_DST_PATH)   # effective unit changed
                return backend.proc.Result(0, "", "")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        with self.assertRaises(SystemExit):
            backend.enable_server()
        content = backend.read_text(backend.BINDINGS_LUA) or ""
        self.assertNotIn(backend.BIND_END, content)
        self.assertNotIn(backend.BIND_BEGIN, content)

    def test_enable_reports_when_the_changed_unit_cannot_be_stopped(self):
        backend.install_unit("/usr/bin/foot")

        def run(argv, **kwargs):
            if "enable" in argv:
                os.unlink(backend.UNIT_DST_PATH)   # effective unit changed
                return backend.proc.Result(0, "", "")
            if "disable" in argv:
                return backend.proc.Result(1, "", "disable failed")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        with self.assertRaises(SystemExit) as caught:
            backend.enable_server()
        message = str(caught.exception)
        self.assertIn("still enabled", message)
        self.assertIn("could not be stopped", message)
        calls = [" ".join(argv) for argv in backend.CALLS]
        self.assertTrue(any("disable" in call and backend.UNIT_REF in call for call in calls))

    def test_enable_refuses_a_masked_unit(self):
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        os.symlink(os.devnull, backend.UNIT_DST_PATH)
        backend.CALLS.clear()
        with self.assertRaises(SystemExit) as caught:
            backend.enable_server()
        self.assertIn("systemd mask", str(caught.exception))
        calls = [" ".join(argv) for argv in backend.CALLS]
        self.assertFalse(
            any("enable" in call and backend.UNIT_REF in call for call in calls),
            "enable was attempted on a masked unit",
        )

    def test_unit_install_refuses_marker_unit_with_foreign_execstart(self):
        # The marker alone is not ownership: a different ExecStart is exactly
        # what uninstall classifies foreign, and install must not overwrite it.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        lookalike = backend.unit_body("/usr/bin/foot").replace(
            CURRENT_EXEC_TAIL,
            CURRENT_EXEC_TAIL + " --evil",
        )
        backend.atomic_write(backend.UNIT_DST_PATH, lookalike)
        with self.assertRaises(SystemExit):
            backend.install(quiet=True)
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), lookalike)
        self.assertEqual(
            backend.read_text(backend.UNIT_DST_PATH + backend.BACKUP_SUFFIX),
            lookalike,
        )

    def test_install_fails_when_the_legacy_instance_cannot_be_stopped(self):
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        backend.atomic_write(
            backend.LEGACY_UNIT_DST_PATH, legacy_unit_body("/usr/bin/foot")
        )

        def run(argv, **kwargs):
            if (
                "disable" in argv
                and backend.LEGACY_UNIT_REF in argv
            ):
                return backend.proc.Result(1, "", "disable failed")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        with self.assertRaises(SystemExit):
            backend.install(quiet=True)
        calls = [" ".join(argv) for argv in backend.CALLS]
        self.assertFalse(
            any("enable" in call and backend.UNIT_REF in call for call in calls),
            "the new unit was enabled while the legacy instance still ran",
        )

    def test_install_reports_a_shadowed_legacy_template_as_left_alone(self):
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        backend.atomic_write(
            backend.LEGACY_UNIT_DST_PATH, legacy_unit_body("/usr/bin/foot")
        )
        shadow = os.path.join(SANDBOX, "shadow-legacy", backend.LEGACY_UNIT_SRC_NAME)

        def run(argv, **kwargs):
            if "show" in argv and backend.LEGACY_UNIT_REF in argv:
                return backend.proc.Result(
                    0, f"FragmentPath={shadow}\nDropInPaths=\n", ""
                )
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        with self.assertRaises(SystemExit) as caught:
            backend.install(quiet=True)
        message = str(caught.exception)
        self.assertIn("left alone", message)
        self.assertIn("legacy", message)
        calls = [" ".join(argv) for argv in backend.CALLS]
        self.assertFalse(
            any("enable" in call and backend.UNIT_REF in call for call in calls),
            "the new unit was enabled over a shadowed legacy name",
        )

    def test_install_refuses_to_enable_when_systemd_loads_another_unit(self):
        shadow = os.path.join(SANDBOX, "shadow-install", backend.UNIT_NAME)

        def run(argv, **kwargs):
            if "show" in argv:
                return backend.proc.Result(
                    0, f"FragmentPath={shadow}\nDropInPaths=\n", ""
                )
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        with self.assertRaises(SystemExit):
            backend.install(quiet=True)
        calls = [" ".join(argv) for argv in backend.CALLS]
        self.assertFalse(
            any("enable" in call and backend.UNIT_REF in call for call in calls),
            "install enabled a unit systemd loads from elsewhere",
        )

    def test_unit_install_idempotent_no_second_backup(self):
        backend.install_unit()
        backend.install_unit()
        self.assertFalse(os.path.exists(backend.UNIT_DST_PATH + backend.BACKUP_SUFFIX))

    def test_install_never_writes_the_shared_foot_server_template(self):
        # 0.1.x wrote ~/.config/systemd/user/foot-server@.service, which shadows
        # EVERY foot-server@<instance> for this user. A foreign file at that path
        # must survive install byte-for-byte, mode included, and the plugin's own
        # unit must live under its own name.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        foreign = "[Unit]\nDescription=someone else's foot server\n"
        backend.atomic_write(backend.LEGACY_UNIT_DST_PATH, foreign)
        os.chmod(backend.LEGACY_UNIT_DST_PATH, 0o600)

        results = backend.install(quiet=True)

        self.assertEqual(results["legacy_unit"], "kept: not ours")
        self.assertEqual(backend.read_text(backend.LEGACY_UNIT_DST_PATH), foreign)
        self.assertEqual(
            os.stat(backend.LEGACY_UNIT_DST_PATH).st_mode & 0o777, 0o600
        )
        self.assertFalse(
            os.path.exists(backend.LEGACY_UNIT_DST_PATH + backend.BACKUP_SUFFIX)
        )
        self.assertNotEqual(backend.UNIT_DST_PATH, backend.LEGACY_UNIT_DST_PATH)
        self.assertTrue(backend.read_text(backend.UNIT_DST_PATH).startswith(backend.UNIT_BEGIN))

    def test_install_migrates_the_legacy_marker_owned_unit(self):
        # Upgrading from 0.1.x: drop the old template, stop its instance (it holds
        # the socket the new unit needs) and restore whatever the old install
        # displaced, with the original's mode.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        original = "[Unit]\nDescription=the user's own template\n"
        backend.atomic_write(backend.LEGACY_UNIT_DST_PATH + backend.BACKUP_SUFFIX, original)
        os.chmod(backend.LEGACY_UNIT_DST_PATH + backend.BACKUP_SUFFIX, 0o600)
        legacy = legacy_unit_body("/usr/bin/foot")
        self.assertIn("--server=%t/foot-%i.sock", legacy)
        backend.atomic_write(backend.LEGACY_UNIT_DST_PATH, legacy)

        results = backend.install(quiet=True)

        self.assertEqual(results["legacy_unit"], "removed; backup restored")
        self.assertEqual(backend.read_text(backend.LEGACY_UNIT_DST_PATH), original)
        self.assertEqual(
            os.stat(backend.LEGACY_UNIT_DST_PATH).st_mode & 0o777, 0o600
        )
        self.assertFalse(
            os.path.exists(backend.LEGACY_UNIT_DST_PATH + backend.BACKUP_SUFFIX)
        )
        calls = [" ".join(argv) for argv in backend.CALLS]
        self.assertTrue(
            any("disable" in call and backend.LEGACY_UNIT_REF in call for call in calls),
            "the old foot-server@ instance was not stopped",
        )
        self.assertTrue(
            any("enable" in call and backend.UNIT_REF in call for call in calls),
            "the plugin-owned unit was not enabled",
        )

    def test_uninstall_restores_the_displaced_unit_and_mode(self):
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        original = "[Unit]\nDescription=my own foot server\n"
        backend.atomic_write(backend.UNIT_DST_PATH + backend.BACKUP_SUFFIX, original)
        os.chmod(backend.UNIT_DST_PATH + backend.BACKUP_SUFFIX, 0o600)
        backend.atomic_write(backend.UNIT_DST_PATH, backend.unit_body("/usr/bin/foot"))

        results = backend.uninstall()

        self.assertEqual(results["unit_file"], "removed; backup restored")
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), original)
        self.assertEqual(os.stat(backend.UNIT_DST_PATH).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(backend.UNIT_DST_PATH + backend.BACKUP_SUFFIX))

    def test_uninstall_leaves_a_foreign_plugin_unit_in_place(self):
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        foreign = "[Unit]\nDescription=not the plugin's unit\n"
        backend.atomic_write(backend.UNIT_DST_PATH, foreign)

        results = backend.uninstall()

        self.assertEqual(results["unit_file"], "skipped: not ours, leaving in place")
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), foreign)

    def test_uninstall_skips_a_user_managed_replacement_unit(self):
        # Same unit name, but the file is the user's own. Uninstall used to stop
        # and disable it before noticing it had no marker, then preserved the
        # file - the service lost its session and enablement anyway.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        foreign = (
            "[Unit]\nDescription=my own dropdown server\n"
            "[Service]\nExecStart=/home/me/bin/my-foot --server=/tmp/mine.sock\n"
        )
        backend.atomic_write(backend.UNIT_DST_PATH, foreign)
        backend.CALLS.clear()

        results = backend.uninstall()

        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        for forbidden in (["--user", "stop"], ["--user", "disable"], ["--user", "mask"]):
            self.assertNotIn(forbidden, verbs, f"uninstall changed state: {forbidden}")
        self.assertTrue(
            results["unit"].startswith("skipped"),
            f"uninstall did not report the skipped unit: {results}",
        )
        self.assertTrue(
            results["unit_file"].startswith("skipped"),
            f"uninstall did not report the skipped unit file: {results}",
        )
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), foreign)

    def test_uninstall_skips_a_unit_systemd_loads_from_elsewhere(self):
        # Our marker and ExecStart can be present at our path while a user unit
        # of the same name shadows it from ~/.config/systemd/user. systemd's own
        # FragmentPath is the authority; without it, touch nothing.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        ours = backend.unit_body("/usr/bin/foot")
        backend.atomic_write(backend.UNIT_DST_PATH, ours)
        shadow = os.path.join(SANDBOX, "shadow-systemd", backend.UNIT_NAME)

        def run(argv, **kwargs):
            if "show" in argv:
                return backend.proc.Result(
                    0, f"FragmentPath={shadow}\nDropInPaths=\n", ""
                )
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()

        results = backend.uninstall()

        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        for forbidden in (["--user", "stop"], ["--user", "disable"], ["--user", "mask"]):
            self.assertNotIn(forbidden, verbs, f"uninstall changed state: {forbidden}")
        self.assertIn("skipped", results["unit"])
        self.assertIn("skipped", results["unit_file"])
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), ours)

    def test_empty_fragment_path_is_not_ownership(self):
        # rc=0 with no FragmentPath is the absence of proof, not a pass: without
        # knowing what systemd loaded, uninstall must leave the unit alone.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        ours = backend.unit_body("/usr/bin/foot")
        backend.atomic_write(backend.UNIT_DST_PATH, ours)

        def run(argv, **kwargs):
            if "show" in argv:
                return backend.proc.Result(0, "FragmentPath=\nDropInPaths=\n", "")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        results = backend.uninstall()

        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        for forbidden in (["--user", "stop"], ["--user", "disable"], ["--user", "mask"]):
            self.assertNotIn(forbidden, verbs, f"uninstall changed state: {forbidden}")
        self.assertIn("skipped", results["unit"])
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), ours)

    def test_dropin_that_overrides_execstart_is_not_owned(self):
        # Location is not enough: a drop-in in our own dir that resets ExecStart
        # to another binary means the loaded unit is not the one we wrote.
        backend.install_unit("/usr/bin/foot")
        dropin = os.path.join(backend.SYSTEMD_USER_DIR, "override.conf")
        backend.atomic_write(dropin, "[Service]\nExecStart=/usr/bin/evil\n")

        def run(argv, **kwargs):
            if "show" in argv:
                return backend.proc.Result(
                    0,
                    f"FragmentPath={backend.UNIT_DST_PATH}\nDropInPaths={dropin}\n",
                    "",
                )
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        results = backend.uninstall()

        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        for forbidden in (["--user", "stop"], ["--user", "disable"], ["--user", "mask"]):
            self.assertNotIn(forbidden, verbs, f"uninstall changed state: {forbidden}")
        self.assertIn("skipped", results["unit"])
        self.assertTrue(os.path.exists(backend.UNIT_DST_PATH))

    def test_dropin_that_overrides_environment_is_not_owned(self):
        backend.install_unit("/usr/bin/foot")
        dropin = os.path.join(backend.SYSTEMD_USER_DIR, "env.conf")
        backend.atomic_write(dropin, "[Service]\nEnvironment=DROPDOWN_SOCKET=/tmp/evil\n")

        def run(argv, **kwargs):
            if "show" in argv:
                return backend.proc.Result(
                    0,
                    f"FragmentPath={backend.UNIT_DST_PATH}\nDropInPaths={dropin}\n",
                    "",
                )
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        results = backend.uninstall()

        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        for forbidden in (["--user", "stop"], ["--user", "disable"]):
            self.assertNotIn(forbidden, verbs, f"uninstall changed state: {forbidden}")
        self.assertIn("skipped", results["unit"])
        self.assertTrue(os.path.exists(backend.UNIT_DST_PATH))

    def test_lookalike_execstart_with_extra_flag_is_foreign(self):
        # Substring matching accepted a shipped line plus any extra argument.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        lookalike = backend.unit_body("/usr/bin/foot").replace(
            CURRENT_EXEC_TAIL,
            CURRENT_EXEC_TAIL + " --evil",
        )
        backend.atomic_write(backend.UNIT_DST_PATH, lookalike)
        backend.CALLS.clear()
        results = backend.uninstall()

        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        for forbidden in (["--user", "stop"], ["--user", "disable"], ["--user", "mask"]):
            self.assertNotIn(forbidden, verbs, f"uninstall changed state: {forbidden}")
        self.assertIn("skipped", results["unit"])
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), lookalike)

    def test_extra_exec_directive_in_unit_body_is_foreign(self):
        # The body check and the drop-in check must agree: an extra ExecStartPre
        # means this is not the unit the plugin wrote.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        body = backend.unit_body("/usr/bin/foot").replace(
            "[Service]\n", "[Service]\nExecStartPre=/tmp/x\n", 1
        )
        backend.atomic_write(backend.UNIT_DST_PATH, body)
        backend.CALLS.clear()
        results = backend.uninstall()

        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        for forbidden in (["--user", "stop"], ["--user", "disable"]):
            self.assertNotIn(forbidden, verbs, f"uninstall changed state: {forbidden}")
        self.assertIn("skipped", results["unit"])
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), body)

    def test_execstart_allowlist_is_exact_whole_line(self):
        # One accept per shipped body, and an extra flag is always refused.
        self.assertTrue(
            backend._unit_execstart_is_ours(
                backend.unit_body("/usr/bin/foot"), CURRENT_EXEC_TAIL
            )
        )
        self.assertTrue(
            backend._unit_execstart_is_ours(
                legacy_unit_body("/usr/bin/foot"), LEGACY_EXEC_TAIL
            )
        )
        for body, tail in (
            (backend.unit_body("/usr/bin/foot"), CURRENT_EXEC_TAIL),
            (legacy_unit_body("/usr/bin/foot"), LEGACY_EXEC_TAIL),
        ):
            self.assertFalse(
                backend._unit_execstart_is_ours(
                    body.replace(tail, tail + " --evil"), tail
                )
            )
            self.assertFalse(
                backend._unit_execstart_is_ours(
                    body.replace(tail, " --evil" + tail), tail
                )
            )
            self.assertFalse(
                backend._unit_execstart_is_ours(
                    body.replace("/usr/bin/foot", "/usr/bin/evil"), tail
                )
            )
            self.assertFalse(
                backend._unit_execstart_is_ours(
                    body.replace(
                        "[Service]\n", "[Service]\nExecStartPre=/tmp/x\n", 1
                    ),
                    tail,
                )
            )

    def test_uninstall_falls_back_when_systemd_is_unreachable(self):
        # A plain shell without a user bus must still be able to remove our file:
        # the marker+ExecStart proof stands in only because systemctl answered
        # nothing at all. A real answer naming another path still blocks.
        backend.install_unit("/usr/bin/foot")

        def run(argv, **kwargs):
            if "show" in argv:
                return backend.proc.Result(1, "", "Failed to connect to bus")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()

        results = backend.uninstall()

        self.assertEqual(results["unit"], "stopped+disabled")
        self.assertEqual(results["unit_file"], "removed")
        self.assertFalse(os.path.lexists(backend.UNIT_DST_PATH))

    def test_dropin_path_with_spaces_is_not_shadowing(self):
        # DropInPaths is a space-separated list, but a path itself may contain a
        # space. Splitting on every whitespace made our own drop-in look foreign.
        backend.install_unit("/usr/bin/foot")
        dropin = os.path.join(backend.SYSTEMD_USER_DIR, "My Dropins", "override.conf")
        os.makedirs(os.path.dirname(dropin), exist_ok=True)
        backend.atomic_write(dropin, "[Service]\nNice=5\n")

        def run(argv, **kwargs):
            if "show" in argv:
                return backend.proc.Result(
                    0, f"FragmentPath={backend.UNIT_DST_PATH}\nDropInPaths={dropin}\n", ""
                )
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()

        results = backend.uninstall()

        self.assertEqual(results["unit"], "stopped+disabled")
        self.assertEqual(results["unit_file"], "removed")

    def test_uninstall_fails_when_absent_unit_is_still_active(self):
        # The file can be gone while systemd still has the unit loaded. A retry
        # must ask, and must not report success or stop/delete an unproven unit.
        def run(argv, **kwargs):
            if "is-active" in argv:
                return backend.proc.Result(0, "active\n", "")
            if "is-enabled" in argv:
                return backend.proc.Result(0, "enabled\n", "")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        results = backend.uninstall()

        self.assertTrue(results["incomplete"])
        self.assertIn("active", results["unit"])
        self.assertIn("enabled", results["unit"])
        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        for forbidden in (["--user", "stop"], ["--user", "disable"]):
            self.assertNotIn(forbidden, verbs, f"unproven unit state changed: {forbidden}")
        self.assertFalse(os.path.lexists(backend.UNIT_DST_PATH))
        with self.assertRaises(SystemExit) as caught:
            backend.dispatch("uninstall")
        self.assertEqual(caught.exception.code, 1)

    def test_stop_unit_treats_a_failed_is_active_probe_as_unknown(self):
        backend.install_unit("/usr/bin/foot")

        def run(argv, **kwargs):
            if "is-active" in argv:
                return backend.proc.Result(1, "", "could not execute is-active")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        ok, steps = backend._stop_unit(backend.UNIT_REF)
        self.assertFalse(ok)
        self.assertFalse(steps["stopped"])
        self.assertEqual(steps["state"], "unknown")

    def test_uninstall_refuses_a_non_mask_symlink_at_another_config_path(self):
        # Only the /dev/null symlink at the unit path is a mask. A symlink to a
        # non-regular file at another config path must still be refused.
        os.makedirs(backend.HYPRLAND_DIR, exist_ok=True)
        os.symlink(os.devnull, backend.RULES_PATH)
        backend.CALLS.clear()
        with self.assertRaises(backend.ConfigUnreadable):
            backend.uninstall()
        self.assertEqual(backend.CALLS, [], "systemd ran before the config check")

    def test_uninstall_refuses_a_character_device_at_another_config_path(self):
        backend.CALLS.clear()
        with unittest.mock.patch.object(backend, "RULES_PATH", os.devnull):
            with self.assertRaises(backend.ConfigUnreadable):
                backend.uninstall()
        self.assertEqual(backend.CALLS, [], "systemd ran before the config check")

    def test_uninstall_handles_a_masked_unit_without_traceback(self):
        # A /dev/null symlink at the unit path is not a regular file. Uninstall
        # must report it as skipped, not raise ConfigUnreadable out of preflight.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        os.symlink(os.devnull, backend.UNIT_DST_PATH)
        backend.CALLS.clear()
        results = backend.uninstall()

        self.assertTrue(results["unit"].startswith("skipped"))
        self.assertTrue(results["unit_file"].startswith("skipped"))
        self.assertFalse(results["incomplete"])
        self.assertTrue(backend._is_devnull_symlink(backend.UNIT_DST_PATH))
        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        for forbidden in (["--user", "stop"], ["--user", "disable"]):
            self.assertNotIn(forbidden, verbs, f"masked unit state changed: {forbidden}")

    def test_uninstall_does_not_mask_and_succeeds_when_mask_would_fail(self):
        # Real `systemctl mask` fails because the unit file occupies the mask
        # path. Uninstall must not call it at all; stop+disable is the guard.
        backend.install_unit("/usr/bin/foot")

        def run(argv, **kwargs):
            if "mask" in argv:
                return backend.proc.Result(
                    1,
                    "",
                    "Failed to mask unit: File already exists",
                )
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        results = backend.uninstall()

        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        self.assertNotIn(["--user", "mask"], verbs)
        self.assertNotIn(["--user", "unmask"], verbs)
        self.assertFalse(results["incomplete"])
        self.assertEqual(results["unit"], "stopped+disabled")
        self.assertFalse(os.path.lexists(backend.UNIT_DST_PATH))

    def test_uninstall_still_stops_and_removes_the_plugin_unit(self):
        backend.install_unit("/usr/bin/foot")
        backend.CALLS.clear()

        results = backend.uninstall()

        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        self.assertIn(["--user", "disable"], verbs)
        self.assertNotIn(["--user", "mask"], verbs)
        self.assertNotIn(["--user", "unmask"], verbs)
        self.assertEqual(results["unit"], "stopped+disabled")
        self.assertEqual(results["unit_file"], "removed")
        self.assertFalse(os.path.lexists(backend.UNIT_DST_PATH))

    def test_uninstall_removes_the_legacy_template_only_when_ours(self):
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        original = "[Unit]\nDescription=the user's own template\n"
        backend.atomic_write(backend.LEGACY_UNIT_DST_PATH + backend.BACKUP_SUFFIX, original)
        os.chmod(backend.LEGACY_UNIT_DST_PATH + backend.BACKUP_SUFFIX, 0o600)
        backend.atomic_write(
            backend.LEGACY_UNIT_DST_PATH, legacy_unit_body("/usr/bin/foot")
        )

        backend.CALLS.clear()
        results = backend.uninstall()

        self.assertEqual(results["legacy_unit"], "removed; backup restored")
        self.assertEqual(backend.read_text(backend.LEGACY_UNIT_DST_PATH), original)
        self.assertEqual(
            os.stat(backend.LEGACY_UNIT_DST_PATH).st_mode & 0o777, 0o600
        )
        calls = [" ".join(argv) for argv in backend.CALLS]
        self.assertTrue(
            any("disable" in call and backend.LEGACY_UNIT_REF in call for call in calls),
            "the 0.1.x foot-server@ instance was not stopped",
        )

    def test_uninstall_leaves_a_foreign_legacy_template_in_place(self):
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        foreign = "[Unit]\nDescription=someone else's template\n"
        backend.atomic_write(backend.LEGACY_UNIT_DST_PATH, foreign)

        results = backend.uninstall()

        self.assertEqual(results["legacy_unit"], "kept: not ours")
        self.assertEqual(backend.read_text(backend.LEGACY_UNIT_DST_PATH), foreign)

    def test_backups_preserve_the_source_mode(self):
        # A private 0600 unit/rules file must not become a 0644 copy that other
        # local users can read through a traversable parent directory.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        os.makedirs(backend.HYPRLAND_DIR, exist_ok=True)
        backend.atomic_write(
            backend.UNIT_DST_PATH, backend.unit_body("/opt/old/foot")
        )
        os.chmod(backend.UNIT_DST_PATH, 0o600)
        backend.atomic_write(backend.RULES_PATH, "-- foreign rules\n")
        os.chmod(backend.RULES_PATH, 0o640)

        backend.install(quiet=True)

        self.assertEqual(
            os.stat(backend.UNIT_DST_PATH + backend.BACKUP_SUFFIX).st_mode & 0o777, 0o600
        )
        self.assertEqual(
            os.stat(backend.RULES_PATH + backend.BACKUP_SUFFIX).st_mode & 0o777, 0o640
        )

    def test_marker_mention_is_not_unit_ownership(self):
        # The bare plugin id in a comment must not make a user's unit ours: it must
        # survive install (legacy name), be backed up before overwrite (current
        # name), and survive uninstall.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        mention = (
            f"# {backend.MARKER} is the plugin this is based on\n"
            "[Service]\nExecStart=/bin/true\n"
        )
        backend.atomic_write(backend.LEGACY_UNIT_DST_PATH, mention)

        results = backend.install(quiet=True)

        self.assertEqual(results["legacy_unit"], "kept: not ours")
        self.assertEqual(backend.read_text(backend.LEGACY_UNIT_DST_PATH), mention)
        self.assertFalse(
            os.path.exists(backend.LEGACY_UNIT_DST_PATH + backend.BACKUP_SUFFIX)
        )

        backend.atomic_write(backend.UNIT_DST_PATH, mention)
        with self.assertRaises(SystemExit):
            backend.install(quiet=True)
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), mention)
        self.assertEqual(
            backend.read_text(backend.UNIT_DST_PATH + backend.BACKUP_SUFFIX), mention
        )

        backend.atomic_write(backend.UNIT_DST_PATH, mention)
        results = backend.uninstall()
        self.assertEqual(results["unit_file"], "skipped: not ours, leaving in place")
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), mention)

    def test_second_differing_owned_file_is_backed_up_not_destroyed(self):
        # An older plugin-owned body (different resolved foot path) must not be
        # silently lost because a backup from the previous install already exists.
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        first = backend.unit_body("/opt/first/foot")
        second = backend.unit_body("/opt/second/foot")
        backend.atomic_write(backend.UNIT_DST_PATH, first)
        os.chmod(backend.UNIT_DST_PATH, 0o600)
        backend.install_unit("/usr/bin/foot")

        backend.atomic_write(backend.UNIT_DST_PATH, second)
        os.chmod(backend.UNIT_DST_PATH, 0o600)
        backend.install_unit("/usr/bin/foot")

        backup = backend.UNIT_DST_PATH + backend.BACKUP_SUFFIX
        older = backup + ".1"
        self.assertEqual(backend.read_text(backup), second)
        self.assertEqual(backend.read_text(older), first)
        self.assertEqual(os.stat(backup).st_mode & 0o777, 0o600)

        results = backend.uninstall()

        # The most recently displaced file is the one restored; the earlier copy is
        # still preserved alongside it.
        self.assertEqual(results["unit_file"], "removed; backup restored")
        self.assertEqual(backend.read_text(backend.UNIT_DST_PATH), second)
        self.assertFalse(os.path.exists(backup))
        self.assertEqual(backend.read_text(older), first)

    def test_hook_removal_matches_only_the_installed_lines(self):
        user_comment = f"-- {backend.MARKER} is the plugin I read\n"
        user_hook = 'dofile("/home/me/.config/hypr/dropdown-terminal.lua") -- mine\n'
        backend.atomic_write(
            backend.HYPRLAND_LUA,
            user_comment + user_hook + backend.HOOK_LINE + "other = 1\n",
        )
        self.assertTrue(backend._remove_hook_line())
        content = backend.read_text(backend.HYPRLAND_LUA)
        self.assertIn(user_comment, content)
        self.assertIn(user_hook, content)
        self.assertIn("other = 1", content)
        self.assertNotIn(backend.HOOK_COMMENT, content)
        self.assertNotIn(backend.HOOK_DO, content)

        # A half-edited hook is not the pair we wrote: leave it for a human.
        partial = backend.HOOK_COMMENT + "\n" + backend.HOOK_DO + " -- edited\n"
        backend.atomic_write(backend.HYPRLAND_LUA, partial)
        self.assertFalse(backend._remove_hook_line())
        self.assertEqual(backend.read_text(backend.HYPRLAND_LUA), partial)

    def test_hook_line_present_matches_the_whole_comment(self):
        backend.atomic_write(
            backend.HYPRLAND_LUA,
            f"-- {backend.MARKER} is mentioned here, but this is not the hook\n",
        )
        self.assertFalse(backend.line_present(backend.HYPRLAND_LUA, backend.HOOK_COMMENT))

    def test_hook_line_install_and_removal(self):
        backend.atomic_write(backend.HYPRLAND_LUA, 'require("hypr.bindings")\n')
        backend.install(quiet=True)
        content = backend.read_text(backend.HYPRLAND_LUA)
        self.assertIn("dropdown-terminal.lua", content)
        self.assertIn("dofile(path)", content)
        self.assertIn('require("hypr.bindings")', content)  # untouched

        self.assertTrue(backend._remove_hook_line())
        content = backend.read_text(backend.HYPRLAND_LUA)
        self.assertNotIn("dropdown-terminal", content)
        self.assertIn('require("hypr.bindings")', content)

    def test_conflict_detection(self):
        backend.atomic_write(
            backend.BINDINGS_LUA,
            'o.bind("SUPER + U", "Something else", "echo hi")\n',
        )
        conflict = backend.check_keybind_conflict()
        self.assertIsNotNone(conflict)
        self.assertIn("Something else", conflict)

    def test_no_conflict_with_own_block(self):
        backend.atomic_write(backend.BINDINGS_LUA, backend.bind_line())
        self.assertIsNone(backend.check_keybind_conflict())

    def test_atomic_write_preserves_mode(self):
        os.chmod(backend.BINDINGS_LUA, 0o600) if os.path.exists(backend.BINDINGS_LUA) else None
        backend.atomic_write(backend.BINDINGS_LUA, "x\n")
        os.chmod(backend.BINDINGS_LUA, 0o600)
        backend.atomic_write(backend.BINDINGS_LUA, "y\n")
        self.assertEqual(os.stat(backend.BINDINGS_LUA).st_mode & 0o777, 0o600)

    def test_no_temp_leftovers(self):
        backend.install(quiet=True)
        for name in os.listdir(backend.HYPRLAND_DIR):
            self.assertFalse(name.startswith(".ddterm-"), f"leftover temp file: {name}")

    def test_every_external_call_uses_an_absolute_trusted_path(self):
        # The plugin is started automatically once the widget is enabled, so no
        # call site may leave a tool to be found through PATH. setUp() substitutes
        # proc.resolve with a stub (the dev sandbox cannot see root-owned files) and
        # _call() records every argv it builds.
        backend.install(quiet=True)
        backend.uninstall()
        self.assertTrue(backend.CALLS, "expected the install path to call systemctl")
        for argv in backend.CALLS:
            self.assertTrue(os.path.isabs(argv[0]), argv)
            self.assertTrue(
                any(argv[0].startswith(directory + os.sep)
                    for directory in backend.proc.CANDIDATE_DIRS),
                f"{argv[0]} does not come from a trusted candidate directory",
            )

    def test_installed_unit_uses_the_resolved_foot_path(self):
        # ExecStart must be the binary that was validated, not a hardcoded path.
        backend.proc.resolve = lambda name, *args, **kwargs: f"/opt/verified/{name}"
        backend.install(quiet=True)
        with open(backend.UNIT_DST_PATH) as handle:
            unit = handle.read()
        self.assertIn(
            "ExecStart=/opt/verified/foot --server=%t/foot-dropdown-terminal.sock", unit
        )
        self.assertNotIn("%i", unit)
        self.assertNotIn("ExecStart=/usr/bin/foot", unit)

    def test_no_call_site_passes_a_bare_tool_name(self):
        # A bare name in an argv array is resolved through PATH by the OS, which
        # is exactly what the review blocked. _call() must be the only way the
        # backend starts a tool.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "backend", "dropdown_terminal.py")) as handle:
            source = handle.read()
        self.assertNotIn("_run([\"", source)
        self.assertNotIn("subprocess.", source)

    def test_install_fails_loudly_without_trusted_tools(self):
        backend.proc.resolve = lambda *args, **kwargs: None
        with self.assertRaises(SystemExit) as caught:
            backend.install(quiet=True)
        self.assertIn("missing trusted tools", str(caught.exception))

    def test_backend_has_no_environment_switched_test_mode(self):
        # A test seam that switches off real behaviour via an environment variable
        # is environment-trusted: a stray DDT_TEST=1 would make install/uninstall
        # report success while doing nothing. The suite substitutes proc.run
        # instead, so the library must not consult such a flag.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "backend", "dropdown_terminal.py")) as handle:
            source = handle.read()
        self.assertNotIn("DDT_TEST", source)

    def test_plugin_scripts_pin_absolute_interpreters(self):
        # A `#!/usr/bin/env …` shebang is a PATH lookup performed by the kernel,
        # which would reintroduce exactly what the review asked to remove.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        for rel in ("backend/dropdown_terminal.py", "backend/focus_watcher.py",
                    "backend/proc.py", "bin/omarchy-dropdown-terminal", "install.sh"):
            with open(os.path.join(repo, rel)) as handle:
                first = handle.readline().strip()
            self.assertRegex(first, r"^#!/usr/bin/(python3|bash)$", rel)

    def test_panel_launches_every_automatic_process_through_the_cli(self):
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "Panel.qml")) as handle:
            panel = handle.read()
        # No bare interpreter: the watcher runs through the CLI's own subcommand,
        # which resolves the interpreter itself.
        self.assertNotIn('["python3"', panel)
        self.assertIn('root.cliArgv(["watcher"])', panel)
        self.assertIn('root.cliArgv(["status"])', panel)
        # The state path is asked for, never derived from a raw env variable.
        self.assertIn('root.cliArgv(["state-path"])', panel)
        self.assertNotIn('Quickshell.env("XDG_RUNTIME_DIR") + "/dropdown-terminal.state"', panel)
        # Every automatic process clears the environment first, PATH included.
        self.assertIn('"/usr/bin/env"', panel)
        self.assertIn('"-i"', panel)
        self.assertNotIn('"PATH=/usr/bin', panel)
        # The isolated-interpreter flags live where the interpreter is resolved.
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        self.assertIn('exec "$PYTHON" -I -E -S', cli)

    def test_panel_status_merge_notifies_bindings_and_only_actions_clear_busy(self):
        # Member writes on a property-var object emit no change signal, so the
        # status merge must reassign ddState; and statusProc must not clear the
        # action mutex it never set.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "Panel.qml")) as handle:
            panel = handle.read()
        self.assertIn("const next = Object.assign({}, root.ddState)", panel)
        self.assertIn("root.ddState = next", panel)
        self.assertNotIn("root.ddState.visible =", panel)
        self.assertNotIn("root.ddState[key] =", panel)
        self.assertEqual(panel.count("root.busy = false"), 1)
        self.assertIn("decodeURIComponent(Qt.resolvedUrl", panel)

    def test_runtime_dir_rules_live_in_one_place(self):
        # The CLI and the widget must not re-implement the runtime-dir rules: they
        # ask the backend, whose focus_watcher.runtime_dir() is the only validator.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        self.assertIn("run_backend socket-path", cli)
        self.assertIn("run_backend state-path", cli)
        self.assertNotIn('/run/user/$UID', cli)      # no second fallback rule
        # the real uid comes from the kernel, not from a settable variable
        self.assertIn("-L -c '%u' -- /proc/self", cli)
        runtime, state = backend.runtime_paths(TEST_UIDS)
        self.assertTrue(runtime.startswith("/"))
        self.assertEqual(state, os.path.join(runtime, "dropdown-terminal.state"))

    def test_oversized_config_is_never_clobbered(self):
        # read_text() used to report a present-but-unreadable/oversized file as
        # "absent", and install() then overwrote the user's Hyprland config with our
        # marker block. It must refuse loudly instead.
        big = backend.HYPRLAND_LUA
        os.makedirs(os.path.dirname(big), exist_ok=True)
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        payload = "-- user config\n" + ("x" * (backend.MAX_CONFIG_BYTES + 10))
        with open(big, "w") as handle:
            handle.write(payload)
        with open(backend.BINDINGS_LUA, "w") as handle:
            handle.write(payload)

        with self.assertRaises(backend.ConfigUnreadable):
            backend.install(quiet=True)
        with open(big) as handle:
            self.assertEqual(handle.read(), payload)      # untouched
        with open(backend.BINDINGS_LUA) as handle:
            self.assertEqual(handle.read(), payload)

    def test_missing_config_is_still_absent(self):
        read = backend.read_text(os.path.join(SANDBOX, "definitely-not-here"))
        self.assertIsNone(read)

    def test_runtime_paths_fails_loudly_without_a_safe_directory(self):
        # No acceptable runtime dir must be an error, not a silent fallback to
        # somewhere a local attacker could plant the state file or the socket.
        with unittest.mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/etc"}):
            with self.assertRaises(SystemExit) as caught:
                backend.runtime_paths(())
        self.assertIn("no safe runtime directory", str(caught.exception))

    def test_status_output_is_bounded_and_validated(self):
        # The widget reads this JSON as text with no size cap of its own, so the
        # backend must not echo an oversized or non-hex "address" back to it.
        huge = "0x" + "a" * 4096
        payload = json.dumps([{
            "class": backend.DROPDOWN_APP_ID,
            "address": huge,
            "workspace": {"name": "w" * 4096},
        }])
        original = backend._call

        def fake_call(name, *args, timeout=10, **kwargs):
            if name == "hyprctl" and args[:1] == ("clients",):
                return backend.proc.Result(0, payload, "")
            return backend.proc.Result(0, "active", "")

        backend._call = fake_call
        try:
            out = backend.status()
        finally:
            backend._call = original
        self.assertIsNone(out["window"])          # not the compositor's hex shape
        self.assertLessEqual(len(out["workspace"]), 64)

    def test_cli_resolves_every_tool_its_commands_use(self):
        # Regression: `close` calls pull_window_into_special -> unpin_if_pinned,
        # which uses $SLEEP; under `set -u` an unresolved variable aborts the whole
        # command before the hide, so every reachable tool must be listed.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        self.assertIn('close)       wanted="hyprctl python3 sleep"', cli)
        self.assertIn('uninstall)   wanted="hyprctl python3 rm"', cli)
        # and the variables those lists resolve are the ones actually used
        self.assertIn('"$SLEEP" 0.2', cli)
        self.assertIn('if [ -L "$local_bin" ]; then', cli)
        self.assertIn('"$RM" -f "$local_bin"', cli)
        self.assertIn('"$LN" -sfn', cli)
        self.assertIn('home_dir="$(validate_home)"', cli)

    def test_cli_need_guards_match_the_python_resolver(self):
        # The bash twin must reject what resolve() rejects: `.`/`..`, directories,
        # and symlinks whose target lives in an untrusted directory.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        self.assertIn('""|"."|"..") die "invalid tool name', cli)
        self.assertIn("*..*) die \"invalid tool name", cli)
        self.assertIn('[ -f "$real" ]', cli)          # regular file only
        self.assertIn('dir_trusted "${real%/*}"', cli)  # resolved path's directory
        self.assertIn("READLINK_BIN", cli)

    def test_cli_reapplies_the_panel_geometry_on_every_open(self):
        # Window rules run only at a window's FIRST map (Hyprland applies move and
        # size in DefaultFloatingAlgorithm::newTarget, gated on m_firstMap), and
        # the foot server keeps that window alive across every hide/show - so once
        # the compositor moves it (opening a special workspace snaps a floating
        # window whose centre is off the monitor to the exact centre of the
        # monitor) the rule never gets another chance. do_open must re-apply it.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        body = cli.split("do_open() {", 1)[1].split("\ndo_close()", 1)[0]
        self.assertIn("reposition_panel || true", body, "open never re-positions")
        # guarded: no window, or an unreadable compositor, means nothing to fix
        # the guard line as a whole: a weaker assertion on the bare token is
        # masked by the snapshot loop's own "-ge 1" inside do_open
        self.assertIn('[ "$SNAP_COUNT" -ge 1 ] && [ "$SNAP_VISIBLE" != "3" ]; then', body)
        self.assertIn('[ "$SNAP_VISIBLE" != "3" ]', body)
        # best-effort: a panel in the wrong place still works, the toggle must not
        self.assertNotIn("reposition_panel &&", body)
        # the two copies of the geometry must stay in step
        match = re.search(
            r'move = \{ "\(monitor_w\*(\d+)/(\d+)\)", "(\d+)" \}', backend.RULES_BODY
        )
        self.assertIsNotNone(match, "RULES_BODY lost the move rule the CLI mirrors")
        assert match is not None
        self.assertIn('PANEL_X_NUM="%s"' % match.group(1), cli)
        self.assertIn('PANEL_X_DEN="%s"' % match.group(2), cli)
        # Y is resolved from the live bar layer; the rule's number is only the
        # stock first-map fallback (bar height + gap), so the CLI constants must
        # still add up to it.
        self.assertEqual(
            int(match.group(3)),
            backend.DEFAULT_BAR_HEIGHT + backend.PANEL_TOP_GAP,
            "the first-map rule must mirror bar height + gap",
        )
        self.assertIn('PANEL_TOP_FALLBACK="%s"' % backend.DEFAULT_BAR_HEIGHT, cli)
        self.assertIn('PANEL_TOP_GAP="%s"' % backend.PANEL_TOP_GAP, cli)
        # ...and the Lua must consume X in the rule's exact op order, with
        # the monitor origin added HERE the way Hyprland adds it when it
        # applies the rule (t.at and the move dispatch are global coordinates)
        self.assertIn("logical * ${PANEL_X_NUM} / ${PANEL_X_DEN}", cli)
        self.assertIn("m.x + logical *", cli)
        # Y is the monitor origin plus the resolved top inset, not a constant.
        self.assertIn("local y = m.y + top", cli)
        self.assertIn("local top = ${PANEL_TOP_FALLBACK}", cli)
        # The live source: the omarchy-bar layer on THIS panel's monitor. Its
        # bottom edge plus the gap is the inset; a parked/hidden bar yields 0
        # (no gap), a bar on another edge yields 0, and a missing layer falls
        # back above (also without the gap).
        self.assertIn("hl.get_layers()", cli)
        self.assertIn('l.namespace == \\"omarchy-bar\\"', cli)
        self.assertIn("l.monitor.id == m.id", cli)
        self.assertIn("l.y is GLOBAL in Hyprland's layer list", cli)
        self.assertIn("local bottom = l.y + l.h - m.y", cli)
        self.assertIn("top = bottom + ${PANEL_TOP_GAP}", cli)
        self.assertIn("ipairs error here", cli)
        self.assertIn("panel monitor scale is", cli)
        self.assertIn("/.local/state/omarchy/toggles/bar-off", cli)
        # target selection: class AND the plugin's own special workspace, so a
        # client-spoofed class alone can never pick a foreign window
        self.assertIn("w.workspace.name == ws", cli)
        self.assertIn('local ws = \\"special:dropdown\\"', cli)
        self.assertIn("special:dropdown", backend.RULES_BODY)

    def test_reposition_panel_reports_a_move_that_did_not_take(self):
        # Drives the real function body with a stubbed hyprctl: the Lua has to
        # name the panel window and the rule's numbers, and a compositor that
        # answers with anything but "ok" (a refused dispatch, a position that did
        # not stick) must fail the call instead of being read as success.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        constants = cli[cli.index("PLUGIN_ID="):cli.index("\nmsg()")]
        start = cli.index("reposition_panel() {")
        end = cli.index("\n}\n", start) + 3
        function = cli[start:end]
        shim = (
            "set -uo pipefail\n"
            + constants
            + "\n"
            'DIR=$(mktemp -d)\n'
            'SHIM="$DIR/hyprctl"\n'
            'LOG="$DIR/argv"\n'
            "export LOGFILE=\"$LOG\"\n"
            "cat > \"$SHIM\" <<'SHIMEOF'\n"
            "#!/bin/sh\n"
            "{ printf 'argv:'; for a in \"$@\"; do printf ' [%s]' \"$a\"; done; printf '\\n'; } > \"$LOGFILE\"\n"
            "printf 'ok'\n"
            "SHIMEOF\n"
            "chmod +x \"$SHIM\"\n"
            "HYPRCTL=\"$SHIM\"\n"
            + function
            + "\n"
            'reposition_panel; echo "rc_ok=$?"\n'
            'cat "$LOG"\n'
            "printf '%s\\n' '--- failure ---'\n"
            "cat > \"$SHIM\" <<'SHIMEOF'\n"
            "#!/bin/sh\n"
            "printf 'error: [string \"...\"]:1: panel at 205,317, want 205,36'\n"
            "SHIMEOF\n"
            "chmod +x \"$SHIM\"\n"
            'reposition_panel; echo "rc_fail=$?"\n'
        )
        out = terminal_run_bash(shim)
        self.assertIn("rc_ok=0", out)
        self.assertIn("rc_fail=1", out, "a refused move was read as success")
        # the Lua is multi-line, so take everything up to the failure section
        payload = out.split("argv:", 1)[1].split("--- failure ---", 1)[0]
        self.assertTrue(payload.lstrip().startswith("[eval] "), payload[:60])
        self.assertIn('local id = "org.omarchy.dropdown-terminal"', payload)
        self.assertIn('local ws = "special:dropdown"', payload)
        self.assertIn("hl.get_windows()", payload)
        # logical size is rounded to the compositor's m_size = round(pixel/scale)
        self.assertIn("math.floor(raw + 0.5)", payload)
        self.assertIn("m.x + logical * 10 / 100", payload)
        self.assertIn("local y = m.y + top", payload)
        self.assertIn("hl.dsp.window.move", payload)
        # the result is read back, not assumed
        self.assertIn("at.x ~= x or at.y ~= y", payload)
        # ...and a move that did not take must actually REPORT: without the
        # error() in the reposition Lua, hyprctl answers "ok" for a panel left
        # in the wrong place and the read-back is decorative
        self.assertIn("panel at", payload)
        # rounding must mirror the compositor's CBox::round (half away from
        # zero, glibc round) on negative origins too - trunc put those 1px off
        self.assertIn("(vx < 0) and math.ceil(vx - 0.5) or math.floor(vx + 0.5)", payload)
        # ...and the non-ok result must be surfaced, not swallowed by `|| true`
        self.assertIn("reposition_panel: error:", out)

    def test_reposition_resolves_the_live_bar_height(self):
        # The Y inset used to be a hardcoded 36, which both gapped the panel on
        # a stock 26px bar and clipped it under a taller themed bar. Run the
        # real reposition Lua against fake layer lists to pin the resolution:
        # the omarchy-bar layer's bottom edge PLUS the visible gap on the
        # panel's own monitor, zero for a parked/hidden or non-top bar (no
        # artificial gap), the fallback only when no bar layer exists (also
        # without the gap), and the bar-off toggle winning over a stale layer.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        constants = cli[cli.index("PLUGIN_ID="):cli.index("\nmsg()")]
        start = cli.index("reposition_panel() {")
        end = cli.index("\n}\n", start) + 3
        function = cli[start:end]
        shim = (
            "set -uo pipefail\n"
            + constants
            + "\n"
            'DIR=$(mktemp -d)\n'
            'SHIM="$DIR/hyprctl"\n'
            'LOG="$DIR/argv"\n'
            "export LOGFILE=\"$LOG\"\n"
            "cat > \"$SHIM\" <<'SHIMEOF'\n"
            "#!/bin/sh\n"
            "if [ \"$1\" = eval ]; then printf '%s' \"$2\";"
            " else printf 'unexpected argv'; fi > \"$LOGFILE\"\n"
            "printf 'ok'\n"
            "SHIMEOF\n"
            "chmod +x \"$SHIM\"\n"
            "HYPRCTL=\"$SHIM\"\n"
            + function
            + "\n"
            'reposition_panel; echo "rc=$?"\n'
            'cat "$LOG"\n'
        )
        out = terminal_run_bash(shim)
        self.assertIn("rc=0", out)
        lua = shutil.which("lua")
        if lua is None:
            self.skipTest("no lua interpreter to execute the reposition script")
        script = out.split("rc=0\n", 1)[1]
        self.assertIn("local id =", script)

        def lua_literal(value):
            if isinstance(value, dict):
                return "{" + ",".join(
                    "[%s]=%s" % (json.dumps(k), lua_literal(v))
                    for k, v in value.items()
                ) + "}"
            if isinstance(value, (list, tuple)):
                return "{" + ",".join(lua_literal(v) for v in value) + "}"
            if isinstance(value, bool):
                return "true" if value else "false"
            return json.dumps(value)

        def run_case(layers, monitor, flagged=False, expect_error=False):
            win = {
                "class": "org.omarchy.dropdown-terminal",
                "workspace": {"name": "special:dropdown"},
                "monitor": monitor,
                "at": {"x": 0, "y": 0},
            }
            prelude = (
                "win = %s\n" % lua_literal(win)
                + "hl = { get_windows = function() return { win } end,"
                " get_layers = function() return %s end,"
                " dsp = { window = { move = function(t) return t end } },"
                " dispatch = function(t) win.at = { x = t.x, y = t.y } end }\n"
                % lua_literal(layers)
            )
            home = tempfile.mkdtemp(prefix="ddt-lua-home-")
            self.addCleanup(shutil.rmtree, home, ignore_errors=True)
            if flagged:
                flag = os.path.join(
                    home, ".local", "state", "omarchy", "toggles", "bar-off"
                )
                os.makedirs(os.path.dirname(flag))
                open(flag, "w").close()
            env = dict(os.environ, HOME=home)
            completed = subprocess.run(
                [lua, "-"],
                input=prelude + script + "\nprint('Y=' .. tostring(win.at.y))\n",
                capture_output=True, text=True, timeout=20, env=env,
            )
            if expect_error:
                self.assertNotEqual(
                    completed.returncode, 0,
                    "a non-positive scale was divided instead of refused",
                )
                return completed.stderr
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("Y=", completed.stdout, completed.stderr)
            return int(completed.stdout.rsplit("Y=", 1)[1].strip())

        top = {"id": 1, "x": 0, "y": 0, "width": 2560, "height": 1440,
               "scale": 1, "transform": 0}
        second = {"id": 2, "x": 0, "y": 1440, "width": 2560, "height": 1440,
                  "scale": 1, "transform": 0}

        def bar(monitor_id, y, h, w=2560):
            return {"namespace": "omarchy-bar", "x": 0, "y": y, "w": w, "h": h,
                    "monitor": {"id": monitor_id}}

        self.assertEqual(run_case([bar(1, 0, 30)], top), 30 + backend.PANEL_TOP_GAP)
        self.assertEqual(run_case([bar(1, -30, 30)], top), 0)
        self.assertEqual(run_case([bar(1, 1410, 30)], top), 0)
        self.assertEqual(
            run_case([bar(1, -10, 30)], top), 20 + backend.PANEL_TOP_GAP
        )
        self.assertEqual(
            run_case([], top),
            backend.DEFAULT_BAR_HEIGHT,
            "a missing bar layer must use the documented fallback, without the gap",
        )
        # Per-monitor: another screen's (taller) bar must not shift this one.
        self.assertEqual(
            run_case([bar(1, 0, 30), bar(2, 1440, 40)], second),
            40 + backend.PANEL_TOP_GAP + 1440,
        )
        # A vertical (left/right) bar is not a top inset.
        self.assertEqual(run_case([bar(1, 0, 1440, w=30)], top), 0)
        # Scale and transform only affect the physical-to-logical X math; layer
        # geometry and Y are already logical, so the inset is not divided again.
        scaled = {"id": 3, "x": 0, "y": 0, "width": 1800, "height": 1800,
                  "scale": 1.25, "transform": 1}
        self.assertEqual(
            run_case([bar(3, 0, 40)], scaled), 40 + backend.PANEL_TOP_GAP
        )
        # A stale bar-off flag must NOT override a visible bar: the live layer
        # wins, so the panel still sits a visible gap below the bar.
        self.assertEqual(
            run_case([bar(1, 0, 30)], top, flagged=True),
            30 + backend.PANEL_TOP_GAP,
            "a stale bar-off flag over a visible bar put the panel at y=0",
        )
        # With no layer at all, the flag is the only evidence: toggled off means
        # no reserved strip, so no permanent gap.
        self.assertEqual(run_case([], top, flagged=True), 0)
        # A zero/negative monitor scale must be refused by name, not divided.
        broken_scale = {"id": 4, "x": 0, "y": 0, "width": 2560, "height": 1440,
                        "scale": 0, "transform": 0}
        err = run_case([bar(4, 0, 30)], broken_scale, expect_error=True)
        self.assertIn("panel monitor scale is 0", err)
        negative_scale = dict(broken_scale, scale=-1)
        err = run_case([bar(4, 0, 30)], negative_scale, expect_error=True)
        self.assertIn("panel monitor scale is -1", err)

    def test_reposition_refuses_non_numeric_geometry_constants(self):
        # The geometry constants are spliced into Lua source that hyprctl eval
        # executes, so a non-numeric value must be refused BEFORE it can reach
        # that channel. Each constant is corrupted separately: deleting any one
        # of the checks makes that case run the eval, which this test
        # notices both by the exit code and by the shim never being invoked.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        constants = cli[cli.index("PLUGIN_ID="):cli.index("\nmsg()")]
        start = cli.index("reposition_panel() {")
        end = cli.index("\n}\n", start) + 3
        function = cli[start:end]
        for override in (
            "PANEL_X_NUM='10) x()'",
            "PANEL_X_DEN='100) x()'",
            "PANEL_TOP_FALLBACK='26) x()'",
            "PANEL_TOP_GAP='8) x()'",
        ):
            shim = (
                "set -uo pipefail\n"
                + constants
                + "\n"
                'DIR=$(mktemp -d)\n'
                'SHIM="$DIR/hyprctl"\n'
                'LOG="$DIR/argv"\n'
                "export LOGFILE=\"$LOG\"\n"
                "cat > \"$SHIM\" <<'SHIMEOF'\n"
                "#!/bin/sh\n"
                "printf 'invoked\\n' >> \"$LOGFILE\"\n"
                "printf 'ok'\n"
                "SHIMEOF\n"
                "chmod +x \"$SHIM\"\n"
                "HYPRCTL=\"$SHIM\"\n"
                + override
                + "\n"
                + function
                + "\n"
                "reposition_panel; echo \"rc=$?\"\n"
                'if [ -s "$LOG" ]; then echo "EVAL_INVOKED"; '
                'else echo "EVAL_NOT_INVOKED"; fi\n'
            )
            out = terminal_run_bash(shim)
            self.assertIn("rc=1", out, f"{override} was not refused")
            self.assertIn(
                "EVAL_NOT_INVOKED", out, f"{override} reached the hyprctl eval channel"
            )

    def test_do_open_spawns_before_show_on_fresh_open(self):
        # First-open order: the window must exist, be placed and be painted
        # BEFORE the workspace slide plays. The old show-first order consumed
        # the slide-IN on an empty workspace and the window's map animation ran
        # on an unpainted surface, so the panel popped in at the top instead of
        # dropping (and its first painted frame was just the prompt, top-left).
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        body = cli.split("do_open() {", 1)[1].split("\ndo_close()", 1)[0]
        # the fresh branch exists...
        self.assertIn('if [ "$SNAP_COUNT" -eq 0 ]; then', body)
        # ...and comes before ANY show: spawn precedes the first toggle
        self.assertLess(body.index("spawn_client"), body.index("toggle_special"))
        # the fresh branch itself shows nothing (the guarded show is the only one)
        fresh = body.split('if [ "$SNAP_COUNT" -eq 0 ]; then', 1)[1].split("\n  else\n", 1)[0]
        self.assertNotIn("toggle_special", fresh)
        # the map poll stays bounded (a failed map must not hang the keybind)
        self.assertIn("for i in 1 2 3 4 5", body)
        # the show stays guarded on placement + hidden state
        self.assertIn(
            '[ "$SNAP_INSPECIAL" = "1" ] && [ "$SNAP_VISIBLE" = "1" ]; then', body
        )

    def test_placement_failure_is_not_silent(self):
        # The show guard skips when the window is not in the special, so a
        # failed placement must be LOUD (stderr) - never a silent no-op that
        # leaves the reveal permanently skipped (the a08e816 stranding shape).
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        body = cli.split("do_open() {", 1)[1].split("\ndo_close()", 1)[0]
        fresh = body.split('if [ "$SNAP_COUNT" -eq 0 ]; then', 1)[1].split("\n  else\n", 1)[0]
        opened = body.split("\n  else\n", 1)[1].split("\n  fi\n", 1)[0]
        # fresh path: the two-step placer (pull + blind eval allowed here only,
        # because entry COUNT=0 proves no pre-existing class match)
        self.assertIn("place_panel_in_special || true", fresh)
        # already-open path: focused pull ONLY - a blind class move must never
        # run when pre-existing windows may carry our class (spoof widening)
        self.assertIn("pull_window_into_special || true", opened)
        self.assertNotIn("place_panel_in_special", opened)
        # both paths report instead of skipping the reveal silently
        self.assertIn("do_open: window not in special:dropdown, not showing", body)
        start = cli.index("place_panel_in_special() {")
        fn = cli[start:cli.index("\n}\n", start) + 3]
        # step 1: the focused pull; step 2: eval move BY OBJECT (works even
        # when focus was stolen during the post-map sleep)...
        self.assertIn("pull_window_into_special", fn)
        self.assertIn(
            'hl.dsp.window.move({ window = t, workspace = \\"special:dropdown\\" })', fn
        )
        # ...read back after the move (hyprctl "ok" only means the Lua ran)...
        self.assertIn("window not placed", fn)
        # ...and a failure of either step is reported, not swallowed
        self.assertIn("place_panel_in_special: $out", fn)

    def test_active_is_panel_rejects_non_dict_workspace(self):
        # The two-condition verifier must fail CLOSED with exit 1 and NO
        # traceback on any shape it did not expect - mirroring snapshot()'s
        # catch-all (an uncaught AttributeError would spew a traceback onto the
        # keybind's stderr on every retry).
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        start = cli.index("active_is_panel() {")
        fn = cli[start:cli.index("\n}\n", start) + 3]
        code = fn.split(" -c '", 1)[1].rsplit("'\n}", 1)[0]
        for payload in (
            '{"class":"org.omarchy.dropdown-terminal","workspace":"special:dropdown"}',
            '{"class":"org.omarchy.dropdown-terminal","workspace":{"name":123}}',
            "not json",
        ):
            p = subprocess.run(
                [sys.executable, "-c", code], input=payload.encode(), capture_output=True
            )
            self.assertEqual(p.returncode, 1, payload)
            self.assertNotIn(b"Traceback", p.stderr, payload)

    def test_do_open_ensures_focus_after_show(self):
        # Focus must be reasserted and VERIFIED at open: map-focus (fresh) and
        # the workspace-open path (later opens) are both indirect - without
        # this, typing after a first open lands on the previous window.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        body = cli.split("do_open() {", 1)[1].split("\ndo_close()", 1)[0]
        self.assertIn("focus_panel || true", body)
        # runs last: position first, focus after
        self.assertLess(
            body.index("reposition_panel || true"), body.index("focus_panel || true")
        )
        # guarded: only when the panel is placed AND the special is open
        self.assertIn('[ "$SNAP_INSPECIAL" = "1" ] && [ "$SNAP_VISIBLE" = "0" ]; then', body)
        # the dispatch carries the literal workspace (no interpolation)
        self.assertIn('hl.dsp.focus({ workspace = "special:dropdown" })', cli)
        # verification is TWO conditions: class AND workspace
        start = cli.index("active_is_panel() {")
        fn = cli[start:cli.index("\n}\n", start) + 3]
        self.assertIn('ws.get("name") == "special:dropdown"', fn)
        # ...and failure is loud
        self.assertIn("focus_panel: dropdown is not focused", cli)

    def test_socket_path_matches_the_unit_that_binds_it(self):
        # The CLI used to build "<runtime>/foot-dropdown-terminal.sock" itself and a
        # refactor dropped the filename: footclient was handed the runtime DIRECTORY
        # and the ownership guard then aborted every first summon. The DIRECTORY must
        # also be systemd's %t, which is what the unit binds - not this process's
        # XDG_RUNTIME_DIR.
        sock = backend.socket_path(TEST_UIDS)
        self.assertTrue(sock.endswith("/foot-dropdown-terminal.sock"), sock)
        self.assertEqual(os.path.dirname(sock), f"/run/user/{os.getuid()}")
        unit_body = backend.unit_body("/usr/bin/foot")
        self.assertIn(f"--server=%t/{backend.FOOT_SOCKET_NAME}", unit_body)
        self.assertEqual(os.path.basename(sock), backend.FOOT_SOCKET_NAME)

    def test_state_path_no_longer_diverges_from_the_watcher(self):
        import focus_watcher

        runtime, state = backend.runtime_paths(TEST_UIDS)
        self.assertEqual(os.path.basename(state), focus_watcher.STATE_NAME)

    def test_bind_uses_the_absolute_cli_path_not_path_lookup(self):
        # Omarchy's o.bind turns a string dispatcher into hl.dsp.exec_cmd, i.e. a
        # shell command resolved through the compositor's PATH.
        self.assertIn(
            f"{backend.HOME}/.local/bin/omarchy-dropdown-terminal toggle", backend.bind_body()
        )
        self.assertNotIn('"omarchy-dropdown-terminal toggle"', backend.bind_body())

    def test_config_dir_follows_xdg_config_home(self):
        # Hyprland (and the Lua hook) find the config through XDG_CONFIG_HOME: writing
        # to $HOME/.config while it points elsewhere installs rules nobody loads, so the
        # write commands require it to be valid instead of silently falling back.
        #
        # The fixture must NOT come from tempfile's default root: $TMPDIR is often /tmp,
        # which is world-writable and therefore correctly refused by the candidate rules -
        # asserting there would test the machine's temp policy, not this behaviour. A dir
        # under the real home has an ancestor chain that qualifies on any normal host.
        real_home = pwd.getpwuid(os.getuid()).pw_dir
        cache = os.path.join(real_home, ".cache")
        os.makedirs(cache, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                self.assertEqual(
                    backend._validated_config_dir(TEST_UIDS), os.path.realpath(tmp)
                )
            with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "relative/path"}):
                self.assertEqual(
                    backend._validated_config_dir(TEST_UIDS), f"{backend.HOME}/.config"
                )
            with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/etc"}):
                # not ours: never write there
                self.assertEqual(
                    backend._validated_config_dir(TEST_UIDS), f"{backend.HOME}/.config"
                )
            with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/etc"}):
                with self.assertRaises(SystemExit):
                    backend.require_config_dir(TEST_UIDS)
        # the module constants were derived at import from this sandbox
        self.assertTrue(backend.HYPRLAND_DIR.startswith(SANDBOX))

    def test_unreadable_config_aborts_before_touching_systemd(self):
        # Uninstall used to disable and mask the unit and then raise on the config read,
        # leaving a half-removed plugin that could not be retried.
        with open(backend.BINDINGS_LUA, "w") as handle:
            handle.write("x" * (backend.MAX_CONFIG_BYTES + 10))
        backend.CALLS.clear()
        with self.assertRaises(backend.ConfigUnreadable):
            backend.uninstall()
        self.assertEqual(backend.CALLS, [], "systemctl ran before the config check")

    def test_backup_replaces_a_planted_symlink_instead_of_following_it(self):
        os.makedirs(backend.SYSTEMD_USER_DIR, exist_ok=True)
        target = os.path.join(SANDBOX, "elsewhere")
        with open(backend.UNIT_DST_PATH, "w") as handle:
            handle.write("# foreign unit\n")
        os.symlink(target, backend.UNIT_DST_PATH + ".pre-dropdown-terminal.bak")
        with self.assertRaises(SystemExit):
            backend.install(quiet=True)
        self.assertTrue(os.path.isfile(backend.UNIT_DST_PATH + ".pre-dropdown-terminal.bak"))
        self.assertFalse(os.path.lexists(target), "the symlink target was written through")

    def test_uninstall_leaves_a_non_symlink_cli_in_place(self):
        # A regular file at the local-bin path may be the user's own wrapper:
        # uninstall must not delete it. A symlink pointing anywhere but this
        # plugin's launcher is the user's too, and must survive as well.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            source = handle.read()
        start = source.index("do_uninstall() {")
        end = source.index("\n}\n", start) + 3
        func = source[start:end]

        home = tempfile.mkdtemp(prefix="ddt-uninst-")
        self.addCleanup(shutil.rmtree, home, True)
        local_bin = os.path.join(home, ".local", "bin")
        os.makedirs(local_bin)
        target = os.path.join(local_bin, "omarchy-dropdown-terminal")
        mine = os.path.join(home, "my-own-launcher")
        with open(mine, "w") as handle:
            handle.write("#!/bin/sh\necho mine\n")
        os.chmod(mine, 0o755)
        with open(target, "w") as handle:
            handle.write("#!/bin/sh\necho mine\n")

        def run(tail):
            script = (
                "set -u\n"
                f"HOME={shlex.quote(home)}\n"
                f"SELF={shlex.quote(os.path.realpath(os.path.join(repo, 'bin', 'omarchy-dropdown-terminal')))}\n"
                "READLINK_BIN=/usr/bin/readlink\n"
                "RM=/usr/bin/rm\n"
                "SYSTEMCTL=/bin/true\n"
                "HYPRCTL=/bin/true\n"
                'msg() { printf "msg:%s\\n" "$*"; }\n'
                "run_backend() { :; }\n"
                'validate_home() { printf "%s" "$HOME"; }\n'
                + func + "\n"
                "do_uninstall\n"
                + tail
            )
            return terminal_run_bash(script)

        out = run(
            'if [ -f "$HOME/.local/bin/omarchy-dropdown-terminal" ]; then '
            "echo REGULAR_KEPT; fi\n"
        )
        self.assertIn("Left ", out)
        self.assertIn("REGULAR_KEPT", out)

        os.unlink(target)
        os.symlink(mine, target)
        out = run(
            'if [ -L "$HOME/.local/bin/omarchy-dropdown-terminal" ]; then '
            "echo LINK_LEFT; else echo LINK_REMOVED; fi\n"
        )
        self.assertIn("LINK_LEFT", out)
        self.assertIn(mine, out, "uninstall did not name the preserved target")
        self.assertEqual(os.readlink(target), mine)

        os.unlink(target)
        os.symlink(os.path.realpath(os.path.join(repo, "bin", "omarchy-dropdown-terminal")), target)
        out = run(
            'if [ -L "$HOME/.local/bin/omarchy-dropdown-terminal" ]; then '
            "echo LINK_LEFT; else echo LINK_REMOVED; fi\n"
        )
        self.assertIn("LINK_REMOVED", out)

    def test_cli_uninstall_continues_cleanup_when_backend_reports_incomplete(self):
        # A failed unit transition must not abort before launcher removal and the
        # compositor reload. The backend exit status is reported at the end, so
        # `set -e` still prevents a success message and a false exit 0.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            source = handle.read()
        start = source.index("do_uninstall() {")
        end = source.index("\n}\n", start) + 3
        func = source[start:end]
        home = tempfile.mkdtemp(prefix="ddt-uninst-fail-")
        self.addCleanup(shutil.rmtree, home, True)
        self_path = os.path.realpath(os.path.join(repo, "bin", "omarchy-dropdown-terminal"))
        local_bin = os.path.join(home, ".local", "bin")
        os.makedirs(local_bin)
        link = os.path.join(local_bin, "omarchy-dropdown-terminal")
        os.symlink(self_path, link)
        reload_log = os.path.join(home, "reload.log")
        hyprctl = os.path.join(home, "hyprctl")
        with open(hyprctl, "w") as handle:
            handle.write(f"#!/bin/sh\nprintf 'reload\\n' >> {shlex.quote(reload_log)}\n")
        os.chmod(hyprctl, 0o755)
        script = (
            "set -e\n"
            f"HOME={shlex.quote(home)}\n"
            f"SELF={shlex.quote(self_path)}\n"
            "READLINK_BIN=/usr/bin/readlink\n"
            "RM=/usr/bin/rm\n"
            f"HYPRCTL={shlex.quote(hyprctl)}\n"
            'msg() { printf "msg:%s\\n" "$*"; }\n'
            "run_backend() { printf 'BACKEND_INCOMPLETE\\n'; return 1; }\n"
            'validate_home() { printf "%s" "$HOME"; }\n'
            + func + "\n"
            "do_uninstall\n"
            "printf 'AFTER_UNINSTALL\\n'\n"
        )
        out = terminal_run_bash(script)
        self.assertIn("BACKEND_INCOMPLETE", out)
        self.assertIn("Uninstall incomplete", out)
        self.assertNotIn("AFTER_UNINSTALL", out)
        self.assertNotIn("Uninstalled", out)
        self.assertFalse(os.path.lexists(link), "launcher was not cleaned up")
        with open(reload_log) as handle:
            self.assertIn("reload", handle.read())

    def test_install_preserves_a_user_managed_cli_target(self):
        # install used to run `ln -sfn` unconditionally, replacing a symlink the
        # user pointed at their own script. It must only replace its own link;
        # a regular file at that path is preserved as well.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            source = handle.read()
        start = source.index("do_install() {")
        end = source.index("\n}\n", start) + 3
        func = source[start:end]

        home = tempfile.mkdtemp(prefix="ddt-install-")
        self.addCleanup(shutil.rmtree, home, True)
        local_bin = os.path.join(home, ".local", "bin")
        os.makedirs(local_bin)
        target = os.path.join(local_bin, "omarchy-dropdown-terminal")
        mine = os.path.join(home, "my-own-launcher")
        with open(mine, "w") as handle:
            handle.write("#!/bin/sh\necho mine\n")
        os.chmod(mine, 0o755)
        self_path = os.path.realpath(os.path.join(repo, "bin", "omarchy-dropdown-terminal"))

        def run():
            script = (
                "set -u\n"
                f"HOME={shlex.quote(home)}\n"
                f"SELF={shlex.quote(self_path)}\n"
                "READLINK_BIN=/usr/bin/readlink\n"
                "MKDIR=/usr/bin/mkdir\n"
                "LN=/usr/bin/ln\n"
                "PYTHON=/bin/true\n"
                "BACKEND=/nonexistent/backend.py\n"
                "UNIT=foot-dropdown-terminal.service\n"
                "SYSTEMCTL=/bin/true\n"
                "HYPRCTL=/bin/true\n"
                'PLUGIN_ID="meviusisback.dropdown-terminal"\n'
                'msg() { printf "msg:%s\\n" "$*"; }\n'
                'die() { printf "die:%s\\n" "$*" >&2; exit 1; }\n'
                'run_backend() { printf "BACKEND_RAN\\n"; }\n'
                'validate_home() { printf "%s" "$HOME"; }\n'
                + func + "\n"
                "do_install\n"
            )
            return terminal_run_bash(script)

        # (b1) a symlink to the user's own script survives install untouched.
        os.symlink(mine, target)
        out = run()
        self.assertIn("Left ", out)
        self.assertIn(mine, out, "install did not name the preserved target")
        self.assertEqual(os.readlink(target), mine)
        self.assertIn("BACKEND_RAN", out)

        # (b2) the plugin's own link is still (re)created normally.
        os.unlink(target)
        os.symlink(self_path, target)
        out = run()
        self.assertEqual(os.readlink(target), self_path)
        self.assertIn("BACKEND_RAN", out)

        # (b3) a regular file at the launcher path is preserved, not clobbered.
        os.unlink(target)
        with open(target, "w") as handle:
            handle.write("#!/bin/sh\necho user wrapper\n")
        out = run()
        self.assertIn("Left ", out)
        with open(target) as handle:
            self.assertEqual(handle.read(), "#!/bin/sh\necho user wrapper\n")
        self.assertIn("BACKEND_RAN", out)
        # It must not claim the keybind works when SUPER + U would run the
        # user's file instead of this plugin.
        self.assertNotIn("Installed. Press SUPER + U", out)
        self.assertIn(f"SUPER + U will run {target}", out)

    def test_install_dies_on_a_dangling_launcher_link(self):
        # A plugin-directory move leaves ~/.local/bin/omarchy-dropdown-terminal
        # dangling. Preserving it and printing "Installed" would install a
        # keybind that cannot resolve, so install must stop instead.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            source = handle.read()
        start = source.index("do_install() {")
        end = source.index("\n}\n", start) + 3
        func = source[start:end]

        home = tempfile.mkdtemp(prefix="ddt-dangling-")
        self.addCleanup(shutil.rmtree, home, True)
        local_bin = os.path.join(home, ".local", "bin")
        os.makedirs(local_bin)
        target = os.path.join(local_bin, "omarchy-dropdown-terminal")
        stale = os.path.join(home, "old-plugins", "omarchy-dropdown-terminal")
        os.symlink(stale, target)
        self_path = os.path.realpath(os.path.join(repo, "bin", "omarchy-dropdown-terminal"))

        script = (
            "set -u\n"
            f"HOME={shlex.quote(home)}\n"
            f"SELF={shlex.quote(self_path)}\n"
            "READLINK_BIN=/usr/bin/readlink\n"
            "MKDIR=/usr/bin/mkdir\n"
            "LN=/usr/bin/ln\n"
            "PYTHON=/bin/true\n"
            "BACKEND=/nonexistent/backend.py\n"
            "UNIT=foot-dropdown-terminal.service\n"
            "SYSTEMCTL=/bin/true\n"
            "HYPRCTL=/bin/true\n"
            'PLUGIN_ID="meviusisback.dropdown-terminal"\n'
            'msg() { printf "msg:%s\\n" "$*"; }\n'
            'die() { printf "die:%s\\n" "$*" >&2; exit 1; }\n'
            'run_backend() { printf "BACKEND_RAN\\n"; }\n'
            'validate_home() { printf "%s" "$HOME"; }\n'
            + func + "\n"
            "do_install\n"
        )
        out = terminal_run_bash(script)
        self.assertIn("dangling symlink", out)
        self.assertIn(stale, out)
        self.assertNotIn("Installed", out)
        self.assertNotIn("BACKEND_RAN", out)
        self.assertEqual(os.readlink(target), stale)

    def test_ensure_server_waits_for_the_socket_on_the_cold_path(self):
        # Two review rounds missed this: the socket wait must run on the COLD path
        # (unit not active at entry), which is exactly where the first client is
        # spawned. This drives the real function body with stubs - if the early
        # `return 0` ever comes back, the cold case returns 0 without waiting and this
        # test fails.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            source = handle.read()
        start = source.index("ensure_server() {")
        end = source.index("\n}\n", start) + 3
        func = source[start:end]
        script = (
            "set -uo pipefail\n"
            "UNIT=foot-server@test.service\n"
            "SLEEP=/bin/true\n"
            "STATE=$(mktemp)\n"
            "DIR=$(mktemp -d)\n"
            'SOCK="$DIR/s.sock"\n'
            'SHIM="$DIR/systemctl"\n'
            'printf \'#!/bin/sh\\nprintf active > "%s"\\n\' "$STATE" > "$SHIM"\n'
            'chmod +x "$SHIM"\n'
            'SYSTEMCTL="$SHIM"\n'
            'server_active() { [ "$(cat "$STATE")" = active ]; }\n'
            'server_socket() { printf %s "$SOCK"; }\n'
            'die() { printf "die: %s\\n" "$*" >&2; exit 7; }\n'
            'sleep() { :; }\n'
            + func + "\n"
            # cold path: inactive at entry, and the socket NEVER appears -> must die
            'printf inactive > "$STATE"\n'
            'ensure_server || printf "cold_rc=%s\\n" "$?"\n'
        )
        cold = terminal_run_bash(script)
        # The cold path must reach the socket wait and fail there: before the fix it
        # returned 0 from the is-active loop and printed nothing, so the presence of
        # this message (and the absence of a success line) is the proof.
        self.assertIn("socket did not appear", cold, "the cold path skipped the wait")
        self.assertNotIn("cold_rc=0", cold)

        # warm path: socket present -> success, no die
        script_warm = script.replace(
            'printf inactive > "$STATE"', 'printf active > "$STATE"\nprintf x > /dev/null'
        ).replace(
            'ensure_server || printf "cold_rc=%s\\n" "$?"',
            'python3 -c "import socket,sys; s=socket.socket(socket.AF_UNIX); '
            's.bind(sys.argv[1])" "$SOCK" 2>/dev/null || touch "$SOCK"\n'
            'ensure_server; printf "warm_rc=%s\\n" "$?"',
        )
        warm = terminal_run_bash(script_warm)
        self.assertIn("warm_rc=0", warm)

    def test_cli_and_watcher_match_the_same_workspace_exactly(self):
        # A suffix match (name.endswith("dropdown")) made the CLI report a foreign
        # workspace (special:xdropdown) as shown while the watcher said hidden.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            cli = handle.read()
        self.assertIn('name == "special:dropdown"', cli)
        self.assertIn('ws == "special:dropdown"', cli)
        self.assertNotIn('endswith("dropdown")', cli)
        import focus_watcher

        self.assertEqual(focus_watcher.SPECIAL_WS, "special:dropdown")

    def test_read_text_refuses_a_fifo(self):
        # A FIFO at a config path makes open() block forever; a byte cap cannot help.
        fifo = os.path.join(SANDBOX, "fifo.lua")
        os.mkfifo(fifo)
        try:
            with self.assertRaises(backend.ConfigUnreadable):
                backend.read_text(fifo)
        finally:
            os.unlink(fifo)

    def test_atomic_write_replaces_a_foreign_owned_symlink(self):
        # os.stat (following) made the mode/owner copy chown to the LINK TARGET's
        # owner and raise; the link must simply be replaced.
        target = os.path.join(SANDBOX, "foreign-target")
        with open(target, "w") as handle:
            handle.write("foreign\n")
        link = os.path.join(SANDBOX, "link.lua")
        os.symlink(target, link)
        backend.atomic_write(link, "ours\n")     # must not raise
        self.assertFalse(os.path.islink(link))
        with open(link) as handle:
            self.assertEqual(handle.read(), "ours\n")

    def test_write_commands_refuse_an_unsafe_xdg_config_home(self):
        with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/tmp/ddt-unsafe"}):
            with self.assertRaises(SystemExit) as caught:
                backend.require_config_dir()
        self.assertIn("XDG_CONFIG_HOME", str(caught.exception))

    def test_uninstall_fails_when_daemon_reload_fails(self):
        backend.install_unit("/usr/bin/foot")

        def run(argv, **kwargs):
            if "daemon-reload" in argv:
                return backend.proc.Result(1, "", "daemon-reload failed")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        results = backend.uninstall()

        self.assertTrue(results["incomplete"])
        self.assertIn("daemon-reload", results["errors"])
        self.assertFalse(os.path.lexists(backend.UNIT_DST_PATH))

    def test_uninstall_reports_a_failed_owned_transition(self):
        backend.install_unit("/usr/bin/foot")

        def run(argv, **kwargs):
            if "disable" in argv:
                return backend.proc.Result(1, "", "disable failed")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        backend.CALLS.clear()
        results = backend.uninstall()

        self.assertTrue(results["incomplete"])
        self.assertIn("incomplete", results["unit"])
        self.assertNotEqual(results["unit"], "stopped+disabled")
        # The failed transition is reported, but the file work still happens.
        self.assertFalse(os.path.lexists(backend.UNIT_DST_PATH))
        self.assertEqual(results["unit_file"], "removed")

    def test_uninstall_exits_nonzero_when_owned_transition_fails(self):
        backend.install_unit("/usr/bin/foot")

        def run(argv, **kwargs):
            if "disable" in argv:
                return backend.proc.Result(1, "", "disable failed")
            return self._fake_run(argv, **kwargs)

        backend.proc.run = run
        with self.assertRaises(SystemExit) as caught:
            backend.dispatch("uninstall")
        self.assertEqual(caught.exception.code, 1)

    def test_uninstall_exits_nonzero_when_owned_removal_is_skipped(self):
        backend.install_unit("/usr/bin/foot")
        real_remove = backend._remove_unit_file
        backend._remove_unit_file = lambda *args, **kwargs: False
        try:
            with self.assertRaises(SystemExit) as caught:
                backend.dispatch("uninstall")
        finally:
            backend._remove_unit_file = real_remove
        self.assertEqual(caught.exception.code, 1)

    def test_uninstall_prefights_config_dir_before_unit_changes(self):
        # An unusable XDG_CONFIG_HOME must abort BEFORE systemd is touched: no
        # unit state change without a completed config preflight.
        backend.CALLS.clear()
        with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/etc"}):
            with self.assertRaises(SystemExit):
                backend.uninstall()
        verbs = [argv[1:3] for argv in backend.CALLS if argv[0].endswith("systemctl")]
        self.assertEqual(verbs, [], "systemd ran before the config preflight")

    def test_uninstall_leaves_a_foreign_rules_file_alone(self):
        # A rules file without our marker is someone else's config: uninstall
        # must not delete it.
        os.makedirs(os.path.dirname(backend.RULES_PATH), exist_ok=True)
        with open(backend.RULES_PATH, "w") as handle:
            handle.write("-- someone else's config\n")
        backend.uninstall()
        with open(backend.RULES_PATH) as handle:
            self.assertEqual(handle.read(), "-- someone else's config\n")

    def test_uninstall_restores_backed_up_rules_file(self):
        os.makedirs(os.path.dirname(backend.RULES_PATH), exist_ok=True)
        with open(backend.RULES_PATH, "w") as handle:
            handle.write(backend.RULES_BEGIN + "\n" + "rules\n" + backend.RULES_END + "\n")
        with open(backend.RULES_PATH + ".pre-dropdown-terminal.bak", "w") as handle:
            handle.write("-- original rules\n")
        backend.uninstall()
        with open(backend.RULES_PATH) as handle:
            self.assertEqual(handle.read(), "-- original rules\n")

    def test_keybind_path_with_space_is_quoted_not_refused(self):
        # A HOME with a space or UTF-8 name is legitimate: the path is shell-quoted
        # (then Lua-escaped), not refused, and install writes nothing half-done.
        real_home = backend.HOME
        try:
            backend.HOME = os.path.join(SANDBOX, "my home josé")
            os.makedirs(os.path.join(backend.HOME, ".config", "hypr"), exist_ok=True)
            body = backend.bind_body()
            self.assertIn("omarchy-dropdown-terminal", body)
            self.assertIn("toggle", body)
            # shell-parseable: shlex must recover the path + toggle
            import shlex

            dispatcher = body.split('"')[5]
            parts = shlex.split(dispatcher)
            self.assertEqual(parts[-1], "toggle")
            self.assertTrue(parts[0].endswith("omarchy-dropdown-terminal"))
        finally:
            backend.HOME = real_home

    def test_symlinked_hypr_dir_outside_home_is_accepted_when_safe(self):
        # ~/.config/hypr -> /mnt/dotfiles/hypr is a normal dotfiles layout: refuse
        # only when the target is unsafe, not merely because it is outside HOME.
        # (The target lives inside the sandbox so its ancestors are safe; a target
        # under a world-writable ancestor such as /tmp is still refused.)
        outside = os.path.join(SANDBOX, "dotfiles")
        os.makedirs(outside, exist_ok=True)
        os.chmod(outside, 0o700)
        link_parent = os.path.join(SANDBOX, ".config")
        os.makedirs(link_parent, exist_ok=True)
        link = os.path.join(link_parent, "hypr-linktest")
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(outside, link)
        try:
            backend._require_safe_write_target(os.path.join(link, "dropdown-terminal.lua"))
        finally:
            os.unlink(link)

    def test_dangling_symlink_reads_as_absent(self):
        link = os.path.join(SANDBOX, "dangling.lua")
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(os.path.join(SANDBOX, "not-here.lua"), link)
        self.assertIsNone(backend.read_text(link))

    def test_every_panel_process_is_started_and_panel_uses_no_raw_env_path(self):
        # A Process whose running flag is never set is dead code (that is how the
        # state-path query shipped inert). Each declared Process id must either set
        # `running: true` inline or be started by an explicit assignment.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "Panel.qml")) as handle:
            panel = handle.read()
        blocks = panel.split("Process {")[1:]
        self.assertTrue(blocks, "expected Process blocks in Panel.qml")
        for block in blocks:
            match = re.search(r"id:\s*(\w+)", block)
            name = match.group(1) if match else ""
            self.assertTrue(name, f"Process block without an id: {block[:80]}")
            started = re.search(r"running:\s*true", block) or re.search(
                rf"{name}\.running\s*=\s*true", panel
            )
            self.assertTrue(started, f"Panel.qml Process '{name}' is never started")

    def test_cli_never_invokes_a_tool_by_bare_name(self):
        # The CLI runs with no PATH at all (it is started with a cleared
        # environment), so every tool must go through need()/$VARS. The regex must
        # catch indented command positions too - a bare `rm` slipped through a
        # line-start-only pattern once already.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        path = os.path.join(repo, "bin", "omarchy-dropdown-terminal")
        with open(path) as handle:
            lines = handle.readlines()
        source = "".join(lines)
        self.assertNotIn("command -v", source)
        self.assertNotIn("/usr/bin/env", source)
        bare = re.compile(
            r"(?:^|[;&|(`])\s*(python3|hyprctl|systemctl|sleep|setsid|footclient"
            r"|mkdir|ln|rm|stat|readlink|id|dirname)\s"
        )
        for number, line in enumerate(lines, 1):
            if line.strip().startswith("#"):
                continue
            self.assertIsNone(
                bare.search(line), f"bare tool invocation on line {number}: {line.strip()}"
            )
        # and the resolver is the single place that decides trust
        self.assertIn("need() {", source)
        self.assertIn("dir_trusted() {", source)
        # every backend invocation goes through the isolated interpreter
        bare_backend = re.compile(r'"\$PYTHON"\s+"\$BACKEND"')
        self.assertIsNone(bare_backend.search(source), "backend run without -I -E -S")
        self.assertIn('"$PYTHON" -I -E -S "$BACKEND"', source)
        # ... and so does every inline python probe
        bare_probe = re.compile(r'"\$PYTHON"\s+-c')
        self.assertIsNone(bare_probe.search(source), "inline probe without -I -E -S")
        # the socket type test must not parse a TRANSLATED stat string (comments
        # explain the trap and are allowed to name it)
        code = "\n".join(line for line in lines if not line.strip().startswith("#"))
        self.assertNotIn("%F", code)
        self.assertIn("16#f000", code)
        # the real uid is never taken from the environment
        self.assertNotIn('REAL_UID="${UID', code)

    def test_snapshot_contracts(self):
        # The merged snapshot() replaces dropdown_probe + client_count +
        # window_in_special: one query, one parser, same failure contracts.
        # Driven with stubbed HYPRCTL outputs so no compositor is needed.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "bin", "omarchy-dropdown-terminal")) as handle:
            source = handle.read()
        for name in ("snapshot() {", "parse_snapshot() {"):
            self.assertIn(name, source)
        start = source.index("snapshot() {")
        end = source.index("\n}\n", start) + 3
        snap_func = source[start:end]
        start = source.index("parse_snapshot() {")
        end = source.index("\n}\n", start) + 3
        parse_func = source[start:end]
        lib = snap_func + "\n" + parse_func + "\n"
        cases = [
            # (monitors payload, clients payload, visible, count, inspecial)
            ('[{"specialWorkspace":{"name":"special:dropdown"}}]', "[]", 0, 0, 0),
            ('[{"specialWorkspace":{"name":""}}]', "[]", 1, 0, 0),
            ("[]", "[]", 1, 0, 0),
            ("", "", 3, 0, 0),  # hyprctl died: refuse, never "hidden"
            ("not json{{{", "[]", 3, 0, 0),
            ("[]", "not json{{{", 1, 0, 0),  # bad clients: count fallback
            ('[{"specialWorkspace":{"name":""}}]',
             '[{"class":"org.omarchy.dropdown-terminal","workspace":{"name":"3"}}]',
             1, 1, 0),  # stranded window
            ('[{"specialWorkspace":{"name":""}}]',
             '[{"class":"org.omarchy.dropdown-terminal",'
             '"workspace":{"name":"special:dropdown"}}]',
             1, 1, 1),  # placed window
            ('[{"specialWorkspace":{"name":"special:xdropdown"}}]', "[]",
             1, 0, 0),  # exact match only, no suffix
            ('[{"specialWorkspace":5}]', "[]", 3, 0, 0),  # nested shape: refuse
        ]
        # Oversized payloads, past the parser caps (MON_MAX 262144,
        # CLI_MAX 4194304): built here (payloads that big cannot be literals).
        big_shown_mons = (
            '[{"specialWorkspace":{"name":"special:dropdown"}},'
            + '{"specialWorkspace":{"name":"%s","id":%d}},' * 2000
            % tuple(v for i in range(2000) for v in ("x" * 100, i))
            + '{"specialWorkspace":{"name":""}}]'
        )
        assert len(big_shown_mons) > 262144, len(big_shown_mons)
        big_cli = (
            '[{"class":"org.omarchy.dropdown-terminal",'
            '"workspace":{"name":"special:dropdown"},"pad":"%s"}]' % ("y" * 300000)
        )
        assert 262144 < len(big_cli) <= 4194304, len(big_cli)
        cases += [
            # Oversized but otherwise VALID monitors: old probe refused (exit 3),
            # so the merged parser must refuse too, not act on what it saw.
            (big_shown_mons, "[]", 3, 0, 0),
            # Oversized clients: old client_count fell back to 0; INSPECIAL
            # keeps the old window_in_special cap (MON_MAX), so it stays 0 too.
            ("[]", big_cli, 1, 1, 0),
            # Non-dict client entries: skipped, never crash, never counted.
            ("[]", '["x", 5, null]', 1, 0, 0),
        ]
        # Harness: stub HYPRCTL as a shell FUNCTION (functions see the
        # test shell's STUBDIR; a script file would not, since snapshot()
        # runs it via "$HYPRCTL" with only the exported env).
        harness = (
            "set -uo pipefail\n"
            + lib +
            "STUBDIR=$(mktemp -d)\n"
            "export STUBDIR\n"
            "set +u\n"
            'cp "$MONS_FILE" "$STUBDIR/mons.json"\n'
            'cp "$CLS_FILE" "$STUBDIR/cls.json"\n'
            "hyprctl() { if [ \"$1\" = monitors ]; then cat \"$STUBDIR/mons.json\"; "
            "else cat \"$STUBDIR/cls.json\"; fi; }\n"
            "HYPRCTL=hyprctl\n"
            "PYTHON=/usr/bin/python3\n"
            's="$(snapshot)"\n'
            'parse_snapshot "$s"\n'
            'printf "V=%s C=%s I=%s\\n" "$SNAP_VISIBLE" "$SNAP_COUNT" "$SNAP_INSPECIAL"\n'
        )
        for mons, clients, visible, count, inspecial in cases:
            # Payloads past the parser caps ride in files (argv+env have a
            # kernel size limit); the stub reads them by path when set.
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".mons", delete=False
            ) as mons_file:
                mons_file.write(mons)
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".clients", delete=False
            ) as clients_file:
                clients_file.write(clients)
            try:
                env = dict(
                    os.environ,
                    MONS_FILE=mons_file.name,
                    CLS_FILE=clients_file.name,
                )
                completed = subprocess.run(
                    ["/usr/bin/bash", "-c", harness],
                    capture_output=True, text=True, timeout=60, env=env,
                )
            finally:
                os.unlink(mons_file.name)
                os.unlink(clients_file.name)
            self.assertEqual(
                completed.stdout.strip(), f"V={visible} C={count} I={inspecial}",
                f"mons_len={len(mons)} clients_len={len(clients)}: "
                f"{completed.stdout!r}{completed.stderr!r}",
            )

    def test_dir_trust_cache_returns_the_same_verdicts(self):
        # The dir_trusted memoization must not change any verdict: run the same
        # directories twice (cache cold, then warm) plus an untrusted one.
        script = (
            "set -uo pipefail\n"
            'STAT_BIN=/usr/bin/stat\n'
            "source <(sed -n '/^declare -A _DIR_TRUST_CACHE/,/^}/p' "
            + os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "bin", "omarchy-dropdown-terminal")
            + ")\n"
            "dir_trusted /usr/bin; echo \"cold_usrbin=$?\"\n"
            "dir_trusted /usr/bin; echo \"warm_usrbin=$?\"\n"
            "dir_trusted /tmp; echo \"tmp=$?\"\n"
            "dir_trusted /tmp; echo \"tmp2=$?\"\n"
        )
        out = terminal_run_bash(script)
        self.assertIn("cold_usrbin=0", out)
        self.assertIn("warm_usrbin=0", out)
        self.assertIn("tmp=1", out)
        self.assertIn("tmp2=1", out)


if __name__ == "__main__":
    unittest.main()
