"""Cases for contracts-test, which starts this file with an empty folder of its own."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
WORK = Path(sys.argv[1])
sys.path.insert(0, str(ROOT / "lib"))

from vscode_exts import reconciler  # noqa: E402

for name in ("XDG_CONFIG_HOME", "VSCODE_EXTS_TIMEOUT_SECONDS", "VSCODE_EXTS_WINDOWS_HOME"):
    os.environ.pop(name, None)

# A fake editor, steered by files in its folder. `list` and `list-status` answer a
# listing. `wait` names an extension whose install waits until `go` exists.
# `install` is a script that every install runs first.
EDITOR = r"""#!/usr/bin/env bash
state='%s'
printf '%%s\n' "$*" >>"$state/calls"
case "$*" in
  *--list-extensions*)
    [ ! -e "$state/list" ] || cat "$state/list"
    [ ! -e "$state/list-status" ] || exit "$(cat "$state/list-status")"
    ;;
  *--install-extension*)
    extension=${*: -1}
    if [ -e "$state/install" ]; then
      . "$state/install"
    fi
    if [ -e "$state/wait" ] && [ "$extension" = "$(cat "$state/wait")" ]; then
      : >"$state/started"
      for _ in {1..600}; do
        [ -e "$state/go" ] && break
        sleep 0.05
      done
    fi
    printf '%%s\n' "$extension" >>"$state/installed"
    ;;
esac
"""


def manifest(*extensions: str, scope: str = "local", channel: str = "stable") -> str:
    """Return a manifest with one profile for the given extensions."""

    return (
        f"[bundle.common]\nextensions = {json.dumps(extensions)}\n"
        f'[profile.one]\neditor = "vscode"\nchannel = "{channel}"\nscope = "{scope}"\n'
        'include = ["common"]\n'
    )


def profile(channel: str = "stable", scope: str = "local") -> reconciler.Profile:
    return reconciler.Profile("one", "vscode", channel, scope, ())


class Home:
    """A home folder with a fake local editor and a manifest."""

    def __init__(self, name: str, *extensions: str, scope: str = "local") -> None:
        self.path = WORK / name
        self.path.mkdir()
        self.editor(self.path / "bin" / "code")
        self.manifest = self.path / "extensions.toml"
        self.manifest.write_text(manifest(*extensions, scope=scope), encoding="utf-8")

    def editor(self, path: Path, text: str | None = None) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(EDITOR % self.path if text is None else text, encoding="utf-8")
        path.chmod(0o755)
        return path

    def start(self, manifest_path: Path | None = None) -> subprocess.Popen[str]:
        """Start the tool; the cache, and so the locks, are shared by all homes."""

        return subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "bin" / "vscode-exts"),
                "--home",
                str(self.path),
                "--manifest",
                str(manifest_path or self.manifest),
            ],
            env={
                **os.environ,
                "HOME": str(self.path),
                "PATH": f"{self.path / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "XDG_CACHE_HOME": str(WORK / "cache"),
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )

    def run(self, manifest_path: Path | None = None) -> tuple[int, str]:
        """Run the tool to its end and return its status and warnings."""

        with self.start(manifest_path) as process:
            try:
                _, warnings = process.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()
                raise
        return process.returncode, warnings

    def lines(self, name: str) -> list[str]:
        path = self.path / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


class Installs(unittest.TestCase):
    def test_nothing_happens_when_everything_is_installed(self) -> None:
        # VS Code prints names in the publisher's own spelling.
        home = Home("satisfied", "Pub.One", "pub.two@2.0.0")
        (home.path / "list").write_text("Pub.One@1.0.0\npub.two@2.0.0\nother.mine@3.0.0\n")
        self.assertEqual(home.run(), (0, ""))
        options = {line.split(" ", 2)[2] for line in home.lines("calls")}
        self.assertEqual(options, {"--list-extensions --show-versions"})

    def test_a_listing_that_fails_midway_installs_nothing(self) -> None:
        home = Home("partial", "pub.one")
        (home.path / "list").write_text("other.mine@3.0.0\n")
        (home.path / "list-status").write_text("1")
        status, warnings = home.run()
        self.assertEqual((status, home.lines("installed")), (0, []))
        self.assertIn("failed to list extensions", warnings)

    def test_only_one_run_at_a_time_uses_an_extension_folder(self) -> None:
        home = Home("busy", "pub.wait", "pub.next")
        other = Home("free", "pub.other")
        (home.path / "wait").write_text("pub.wait")
        first = home.start()
        try:
            deadline = time.monotonic() + 60
            while not (home.path / "started").exists():
                self.assertLess(time.monotonic(), deadline, "the first run started no install")
                time.sleep(0.02)
            calls = home.lines("calls")
            status, warnings = home.run()
            self.assertEqual(status, 0)
            self.assertIn("locked", warnings)
            self.assertNotIn("--install-extension", "".join(home.lines("calls")[len(calls) :]))
            self.assertEqual(other.run(), (0, ""))
            self.assertEqual(other.lines("installed"), ["pub.other"])
        finally:
            (home.path / "go").touch()
            _, warnings = first.communicate(timeout=60)
        self.assertEqual((first.returncode, warnings), (0, ""))
        self.assertEqual(sorted(home.lines("installed")), ["pub.next", "pub.wait"])

    def test_the_time_limit_falls_back_to_the_default(self) -> None:
        for value, expected in ((None, 300), ("0", 300), ("-1", 300), ("5m", 300), ("7", 7)):
            setting = {} if value is None else {"VSCODE_EXTS_TIMEOUT_SECONDS": value}
            with self.subTest(value), mock.patch.dict(os.environ, setting):
                self.assertEqual(reconciler._cli_timeout_seconds(), expected)

    def test_a_server_with_everything_installed_is_asked_once(self) -> None:
        home = Home("once", "pub.one", scope="remote")
        server = home.path / ".vscode-server" / "cli" / "servers" / "Stable-one" / "server"
        home.editor(server / "bin" / "code-server")
        (server / "product.json").write_text('{"version":"1.100.0"}')
        (home.path / "list").write_text("pub.one@1.0.0\n")
        self.assertEqual(home.run(), (0, ""))
        self.assertEqual(len(home.lines("calls")), 1)
        # What was seen without the lock can be old by the time of an install.
        (home.path / "list").write_text("other.mine@1.0.0\n")
        self.assertEqual(home.run(), (0, ""))
        self.assertEqual(
            [line.split()[4] for line in home.lines("calls")[1:]],
            ["--list-extensions", "--list-extensions", "--install-extension"],
        )

    def test_a_server_command_leaves_no_logs(self) -> None:
        home = Home("logs", "pub.one", scope="remote")
        server = home.path / ".vscode-server" / "cli" / "servers" / "Stable-one" / "server"
        # Like the real one: logs go into a new folder of its own unless told otherwise.
        text = EDITOR % home.path + (
            'logs="$HOME/.vscode-server/data/logs/$$"\n'
            'while [ "$#" -gt 0 ]; do [ "$1" != --logsPath ] || logs=$2; shift; done\n'
            'mkdir -p "$logs"\n: >"$logs/remoteCLI.log"\nprintf "%s\\n" "$logs" >>"$HOME/logs"\n'
        )
        home.editor(server / "bin" / "code-server", text)
        (server / "product.json").write_text('{"version":"1.100.0"}')
        self.assertEqual(home.run(), (0, ""))
        self.assertEqual(home.lines("installed"), ["pub.one"])
        folders = home.lines("logs")
        self.assertEqual(len(folders), 3)  # Two listings and one install.
        self.assertEqual([folder for folder in folders if Path(folder).exists()], [])
        self.assertFalse((home.path / ".vscode-server" / "data").exists())

    def test_a_server_is_used_without_a_folder_for_its_logs(self) -> None:
        target = reconciler.Target(profile(scope="remote"), ("true",), WORK / "no-logs")
        with mock.patch.object(reconciler.tempfile, "mkdtemp", side_effect=OSError):
            result = reconciler._run_code(target, ["--version"])
        assert result is not None
        self.assertNotIn("--logsPath", result.args)

    def test_a_local_editor_keeps_its_logs(self) -> None:
        home = Home("local-logs", "pub.one")
        self.assertEqual(home.run(), (0, ""))
        self.assertNotIn("--logsPath", " ".join(home.lines("calls")))

    def test_a_crash_of_node_shows_its_error(self) -> None:
        output = (
            "node:internal/modules/cjs/loader:1386\n  throw err;\n  ^\n\n"
            "Error: Cannot find module '/server/out/server-main.js'\n"
            "    at Function._resolveFilename (node:internal/modules/cjs/loader:1383:15)\n"
            "    at node:internal/main/run_main_module:36:49 {\n"
            "  code: 'MODULE_NOT_FOUND',\n  requireStack: []\n}\n\nNode.js v22.15.1\n"
        )
        result = subprocess.CompletedProcess([], 1, "", output)
        self.assertEqual(
            reconciler._stderr_summary(result),
            "Error: Cannot find module '/server/out/server-main.js'",
        )

    def test_equal_failures_are_one_warning(self) -> None:
        home = Home("equal", "Pub.One", "pub.two@2.0.0", "pub.three", "pub.four")
        (home.path / "install").write_text(
            """case "$extension" in
  pub.three) echo "Extension 'pub.three' not found." >&2 ;;
  *) echo "Error while installing extension ${extension%@*}: no network" >&2 ;;
esac
exit 1
"""
        )
        status, warnings = home.run()
        self.assertEqual(status, 0)
        self.assertEqual(
            sorted(warnings.splitlines()),
            [
                "warning: one: failed to install Pub.One, pub.four, pub.two@2.0.0: "
                "Error while installing extension *: no network",
                "warning: one: failed to install pub.three: Extension 'pub.three' not found.",
            ],
        )


class StuckCommands(unittest.TestCase):
    """The editor's command is a script; its child does the work, as in VS Code."""

    def reconcile(self, home: Home, **settings: float) -> str:
        """Run in this process with other limits; return the warnings."""

        limits = [mock.patch.object(reconciler, name, value) for name, value in settings.items()]
        environment = {
            "PATH": f"{home.path / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "XDG_CACHE_HOME": str(WORK / "cache"),
        }
        with contextlib.ExitStack() as stack, contextlib.redirect_stderr(io.StringIO()) as warnings:
            stack.enter_context(mock.patch.dict(os.environ, environment))
            for limit in limits:
                stack.enter_context(limit)
            self.assertEqual(reconciler.run([home.manifest], home.path), 0)
        return warnings.getvalue()

    def children(self, home: Home) -> list[int]:
        pids = [int(line) for line in home.lines("children")]
        return [pid for pid in pids if reconciler._is_running(pid)]

    def test_a_timed_out_install_ends_whole_and_the_others_go_on(self) -> None:
        for name, reaction in (("obeys", ""), ("ignores-term", 'trap "" TERM;')):
            with self.subTest(name):
                home = Home(f"stuck-{name}", "pub.stuck", "pub.next")
                # The child has a child of its own, like an extension host.
                (home.path / "install").write_text(
                    f"""if [ "$extension" = pub.stuck ]; then
  bash -c '{reaction} sleep 300 & echo $$ $! | tr " " "\\n" >>"$0"; wait; wait' \
    "$state/children"
  exit 0
fi
"""
                )
                warnings = self.reconcile(home, DEFAULT_CLI_TIMEOUT_SECONDS=3, END_SECONDS=0.5)
                self.assertIn("timed out", warnings)
                self.assertEqual(home.lines("installed"), ["pub.next"])
                self.assertEqual(len(home.lines("children")), 2)
                deadline = time.monotonic() + 10
                while self.children(home) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(self.children(home), [])

    def test_a_timed_out_server_command_leaves_no_logs(self) -> None:
        home = Home("stuck-server", "pub.one", scope="remote")
        server = home.path / ".vscode-server" / "cli" / "servers" / "Stable-one" / "server"
        # The third and fourth argument name the folder for the logs.
        text = (
            '#!/usr/bin/env bash\n: >"$4/log"\nprintf "%s\\n" "$3" "$4" >"$HOME/logs"\nsleep 300\n'
        )
        home.editor(server / "bin" / "code-server", text)
        (server / "product.json").write_text('{"version":"1.100.0"}')
        with mock.patch.dict(os.environ, {"HOME": str(home.path)}):
            warnings = self.reconcile(home, DEFAULT_CLI_TIMEOUT_SECONDS=1, END_SECONDS=0.5)
        self.assertIn("timed out", warnings)
        option, folder = home.lines("logs")
        self.assertEqual((option, Path(folder).exists()), ("--logsPath", False))

    def test_one_slow_install_does_not_use_up_the_patience(self) -> None:
        self.assertGreater(
            reconciler.NO_PROGRESS_SECONDS, reconciler.DEFAULT_CLI_TIMEOUT_SECONDS * 1.5
        )

    def test_a_run_without_progress_stops(self) -> None:
        home = Home("no-progress", *(f"pub.n{number}" for number in range(9)))
        (home.path / "install").write_text("sleep 0.3; exit 1\n")
        with home.manifest.open("a", encoding="utf-8") as handle:
            handle.write(manifest("pub.n1").split("\n", 2)[2].replace(".one]", ".two]"))
        warnings = self.reconcile(home, NO_PROGRESS_SECONDS=0.5)
        installs = [line for line in home.lines("calls") if "--install-extension" in line]
        self.assertLessEqual(len(installs), 4)
        # The other profile, for the same editor here, still gets its own chance.
        self.assertEqual(warnings.count("one: nothing could be installed"), 1)
        self.assertIn("two: failed to install", warnings)

    def test_working_installs_are_never_cut_off(self) -> None:
        extensions = [f"pub.n{number}" for number in range(6)]
        home = Home("slow", *extensions)
        (home.path / "install").write_text("sleep 0.5\n")
        self.assertEqual(self.reconcile(home, NO_PROGRESS_SECONDS=2.5), "")
        self.assertEqual(sorted(home.lines("installed")), extensions)

    def test_the_order_of_the_installs_is_random(self) -> None:
        home = Home("order", "pub.a", "pub.b", "pub.c")
        with mock.patch.object(reconciler.random, "shuffle", lambda items: items.reverse()):
            self.assertEqual(self.reconcile(home), "")
        self.assertEqual(home.lines("installed"), ["pub.c", "pub.b", "pub.a"])

    def test_the_command_stays_in_our_process_group(self) -> None:
        # Ctrl-C, a hangup and the cleanup of a caller go to the whole group.
        home = Home("group", "pub.one")
        (home.path / "install").write_text(
            """python3 -c 'import os; print(os.getpgrp(), os.getsid(0))' >"$state/group"\n"""
        )
        self.assertEqual(self.reconcile(home), "")
        self.assertEqual(home.lines("group"), [f"{os.getpgrp()} {os.getsid(0)}"])

    def test_an_interrupt_ends_the_command(self) -> None:
        for name, place, target in (
            ("while-it-works", "communicate", subprocess.Popen),
            ("after-a-timeout", "_end_with_descendants", reconciler),
        ):
            with self.subTest(name):
                home = Home(f"interrupt-{name}", "pub.one")
                home.editor(
                    home.path / "bin" / "code",
                    f'#!/usr/bin/env bash\necho $$ >"{home.path}/children"\nexec sleep 300\n',
                )
                started = time.monotonic()

                def interrupt(
                    *_: object, home: Home = home, end: float = started + 60, **__: object
                ) -> None:
                    while not home.lines("children") and time.monotonic() < end:
                        time.sleep(0.02)
                    raise KeyboardInterrupt

                with (
                    mock.patch.object(target, place, interrupt),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    self.reconcile(home, DEFAULT_CLI_TIMEOUT_SECONDS=1)
                self.assertLess(time.monotonic() - started, 100)
                self.assertEqual(self.children(home), [])

    def test_a_question_gets_no_answer_and_no_wait(self) -> None:
        home = Home("question", "pub.one")
        (home.path / "install").write_text('read -r _ && exit 0\necho "no answer" >&2; exit 1\n')
        read_end, write_end = os.pipe()
        saved = os.dup(0)
        try:
            os.dup2(read_end, 0)
            warnings = self.reconcile(home, DEFAULT_CLI_TIMEOUT_SECONDS=20)
        finally:
            os.dup2(saved, 0)
            for descriptor in (saved, read_end, write_end):
                os.close(descriptor)
        self.assertIn("no answer", warnings)

    def test_descendants_are_found_with_and_without_proc(self) -> None:
        command = "sleep 300 & echo $!; wait"
        with subprocess.Popen(
            ["bash", "-c", command],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        ) as shell:
            assert shell.stdout is not None
            child = int(shell.stdout.readline())
            try:
                self.assertEqual(reconciler._descendants(shell.pid), {child})
                listing = f"    1     0\n{shell.pid:5}     1\n{child:5} {shell.pid:5}\n"
                answer = subprocess.CompletedProcess([], 0, listing, "")
                with (
                    mock.patch.object(reconciler.os, "listdir", side_effect=FileNotFoundError),
                    mock.patch.object(reconciler.subprocess, "run", return_value=answer) as run,
                ):
                    self.assertEqual(reconciler._descendants(shell.pid), {child})
                    run.side_effect = FileNotFoundError
                    self.assertEqual(reconciler._descendants(shell.pid), set())
            finally:
                os.kill(child, signal.SIGKILL)

    def test_an_ended_process_that_nobody_collects_is_not_running(self) -> None:
        with subprocess.Popen(["true"]) as process:
            deadline = time.monotonic() + 10
            # On macOS nothing tells it apart, and orphans are always collected there.
            if not Path("/proc/self/stat").exists():
                self.skipTest("no /proc")
            while reconciler._is_running(process.pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(reconciler._is_running(process.pid))
            os.kill(process.pid, 0)
        self.assertTrue(reconciler._is_running(os.getpid()))


class Targets(unittest.TestCase):
    def test_the_newest_working_server_of_the_channel_is_used(self) -> None:
        home = Home("servers")
        servers = home.path / ".vscode-server" / "cli" / "servers"
        for name, product in (
            ("Stable-older", '{"version":"1.99.0"}'),
            ("Stable-working", '{"version":"1.100.0"}'),
            ("Stable-broken", '{"version":"1.101.0"}'),
            ("Stable-cut-off", '{"vers'),
            ("Insiders-newest", '{"version":"1.200.0"}'),
        ):
            home.editor(servers / name / "server" / "bin" / "code-server")
            (servers / name / "server" / "product.json").write_text(product)
        broken = servers / "Stable-broken" / "server" / "bin" / "code-server"
        home.editor(broken, "#!/usr/bin/env bash\nexit 3\n")
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            target = reconciler.resolve_target(profile(scope="remote"), home.path)
        working = servers / "Stable-working" / "server" / "bin" / "code-server"
        self.assertEqual(target and target.command, (str(working),))
        self.assertIn(str(broken), warnings.getvalue())

    def test_a_link_to_the_remote_window_command_is_no_local_editor(self) -> None:
        home = Home("shim")
        command = home.path / "bin" / "code"
        command.unlink()
        command.symlink_to(home.editor(home.path / ".vscode-server/bin/c/bin/remote-cli/code"))
        with (
            mock.patch.object(reconciler.shutil, "which", return_value=str(command)),
            mock.patch.object(reconciler.platform, "system", return_value="Linux"),
        ):
            self.assertIsNone(reconciler.resolve_target(profile(), home.path))

    def test_the_mac_application_is_found_without_a_command(self) -> None:
        for channel, name, command in (
            ("stable", "Visual Studio Code.app", "code"),
            ("insiders", "Visual Studio Code - Insiders.app", "code-insiders"),
        ):
            path = f"/Applications/{name}/Contents/Resources/app/bin/{command}"
            with (
                self.subTest(channel),
                mock.patch.dict(os.environ, {"VSCODE_EXTS_TEST_MODE": "0"}),
                mock.patch.object(reconciler.platform, "system", return_value="Darwin"),
                mock.patch.object(reconciler.shutil, "which", return_value=None),
                mock.patch.object(Path, "is_file", lambda self, path=path: str(self) == path),
                mock.patch.object(reconciler.os, "access", return_value=True),
            ):
                target = reconciler.resolve_target(profile(channel), WORK)
                self.assertEqual(target and target.command, (path,))
                # Suites set the test mode, and never start the application of this Mac.
                os.environ["VSCODE_EXTS_TEST_MODE"] = "1"
                self.assertIsNone(reconciler.resolve_target(profile(channel), WORK))


class Windows(unittest.TestCase):
    """Windows from WSL, as far as it shows without Windows."""

    def test_installs_for_all_users_and_insiders_are_found(self) -> None:
        user = "/mnt/c/Users/u"
        for channel, root, program, folder in (
            ("stable", "/mnt/c/Program Files/Microsoft VS Code", "Code.exe", ".vscode"),
            (
                "insiders",
                f"{user}/AppData/Local/Programs/Microsoft VS Code Insiders",
                "Code - Insiders.exe",
                ".vscode-insiders",
            ),
        ):
            files = {f"{root}/{program}", f"{root}/resources/app/out/cli.js"}
            environment = {"WSL_DISTRO_NAME": "test", "VSCODE_EXTS_WINDOWS_HOME": user}
            with (
                self.subTest(channel),
                mock.patch.dict(os.environ, environment),
                mock.patch.object(Path, "is_file", lambda self, files=files: str(self) in files),
                mock.patch.object(reconciler, "_windows_cmd_exe", return_value=Path("/cmd")),
                mock.patch.object(
                    reconciler, "_write_windows_cli_wrapper", return_value="wrapper"
                ) as wrapper,
                mock.patch.object(
                    reconciler,
                    "_run_code",
                    return_value=subprocess.CompletedProcess([], 0, "a.b@1\n", ""),
                ),
            ):
                target = reconciler.resolve_target(profile(channel), WORK)
            assert target is not None
            self.assertEqual(str(wrapper.call_args.args[2]), f"{root}/{program}")
            self.assertEqual(target.extensions_dir_arg, f"C:\\Users\\u\\{folder}\\extensions")

    def test_a_damaged_profile_name_is_not_used(self) -> None:
        # The answer of cmd.exe for a name with a letter outside its code page.
        answer = subprocess.CompletedProcess([], 0, "USERPROFILE=C:\\Users\\J\ufffdrg\r\n", "")
        for name, expected in (("J\ufffdrg", None), ("user", WORK / "user")):
            (WORK / "user").mkdir(exist_ok=True)
            with (
                self.subTest(name),
                mock.patch.object(reconciler, "_windows_cmd_exe", return_value=Path("/cmd")),
                mock.patch.object(reconciler, "_windows_cmd_cwd", return_value=None),
                mock.patch.object(reconciler, "_wslpath", return_value=WORK / name),
                mock.patch.object(reconciler.subprocess, "run", return_value=answer),
            ):
                self.assertEqual(reconciler._windows_env_path("USERPROFILE"), expected)

    def test_the_newest_version_folder_is_used(self) -> None:
        root = WORK / "version-folders"
        for name, changed in (("aaa", 2000), ("bbb", 1000)):
            script = root / name / "resources" / "app" / "out" / "cli.js"
            script.parent.mkdir(parents=True)
            script.touch()
            os.utime(script, (changed, changed))
        self.assertEqual(
            reconciler._windows_vscode_cli(root), root / "aaa/resources/app/out/cli.js"
        )

    def test_the_wrapper_passes_all_arguments_to_node(self) -> None:
        home = WORK / "windows-home"
        home.mkdir()
        program, script = Path("/mnt/c/app/Code.exe"), Path("/mnt/c/app/cli.js")
        self.assertIsNotNone(
            reconciler._write_windows_cli_wrapper(profile(), home, program, script)
        )
        self.assertEqual(
            (home / ".vscode" / "vscode-exts-code-cli.cmd").read_bytes().split(b"\r\n"),
            [
                b"@echo off",
                b'set "ELECTRON_RUN_AS_NODE=1"',
                b'"C:\\app\\Code.exe" "C:\\app\\cli.js" %*',
                b"",
            ],
        )

    def test_a_wrapper_that_cannot_be_written_is_a_warning(self) -> None:
        home = WORK / "windows-home-blocked"
        home.mkdir()
        (home / ".vscode").touch()
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            written = reconciler._write_windows_cli_wrapper(
                profile(), home, Path("/mnt/c/a"), Path("/mnt/c/b")
            )
        self.assertIsNone(written)
        self.assertIn("wrapper", warnings.getvalue())


class Manifests(unittest.TestCase):
    def test_mistakes_are_errors_and_not_silent_skips(self) -> None:
        home = Home("mistakes")
        good = manifest("pub.one")
        for text, message in (
            (good.replace('["common"]', '["common", "typo"]'), "unknown bundle: typo"),
            (good + "[profiles.two]\n", "unknown key: profiles"),
            (good.replace('"stable"', '"beta"'), "channel is unsupported: beta"),
            (manifest("pub.one@1 & echo"), "invalid extension spec"),
        ):
            with self.subTest(message):
                home.manifest.write_text(text, encoding="utf-8")
                status, warnings = home.run()
                self.assertEqual(status, 2)
                self.assertIn(message, warnings)
        status, warnings = home.run(home.path / "missing.toml")
        self.assertEqual(status, 2)
        self.assertIn("warning: ", warnings)
        self.assertIn("missing.toml", warnings)
        self.assertEqual(home.lines("calls"), [])

    def test_a_pin_stays_when_a_later_entry_has_none(self) -> None:
        path = WORK / "pin.toml"
        path.write_text(manifest("pub.one@2.0.0", "pub.one"), encoding="utf-8")
        (loaded,) = reconciler.load_manifests([path])
        self.assertEqual([item.raw for item in loaded.extensions], ["pub.one@2.0.0"])

    def test_only_toml_files_are_fragments(self) -> None:
        folder = WORK / "config" / "vscode-exts" / "extensions.d"
        folder.mkdir(parents=True)
        for name in ("10-one.toml", "10-one.toml~", "README.md"):
            (folder / name).touch()
        self.assertEqual(
            reconciler.default_manifests({"XDG_CONFIG_HOME": str(WORK / "config")}),
            [folder / "10-one.toml"],
        )

    def test_the_schema_accepts_what_the_code_accepts(self) -> None:
        path = ROOT / "share" / "vscode-exts" / "schemas" / "extensions.schema.json"
        schema = json.loads(path.read_text(encoding="utf-8"))
        bundle, target = schema["$defs"]["bundle"], schema["$defs"]["profile"]
        self.assertEqual(
            [set(target["properties"][name]["enum"]) for name in ("editor", "channel", "scope")],
            [
                reconciler.SUPPORTED_EDITORS,
                reconciler.SUPPORTED_CHANNELS,
                reconciler.SUPPORTED_SCOPES,
            ],
        )
        self.assertEqual(
            schema["$defs"]["extensionSpec"]["pattern"], reconciler.EXTENSION_RE.pattern
        )
        for part in (schema, bundle, target):
            self.assertIs(part["additionalProperties"], False)


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1])
