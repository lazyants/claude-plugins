"""The widget's installer, with every macOS tool replaced by a recording stub.

It runs on any system: what is measured is what lands in HOME, what the agent would execute, and
the few names three languages have to agree on. The macOS job in CI compiles the real thing.
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/code-limits/scripts"
WIDGET = SCRIPTS.parent / "widget"
spec = importlib.util.spec_from_file_location("install_widget", SCRIPTS / "install_widget.py")
I = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = I
spec.loader.exec_module(I)

# Every stub appends its name and arguments to $STUB_LOG. `swiftc` leaves an executable where -o
# points, `codesign` keeps a copy of the entitlements, and `launchctl bootstrap` does what the
# agent's first run would: it leaves a snapshot, or $STUB_LOG/bad-read in the log. A file named
# fail-<tool> holds how many calls of that tool are still to fail.
STUB = r"""#!/bin/sh
tool=$(basename "$0")
echo "$tool $*" >> "$STUB_LOG/calls"
left=$(cat "$STUB_LOG/fail-$tool" 2>/dev/null || echo 0)
if [ "$left" -gt 0 ]; then
  echo $((left - 1)) > "$STUB_LOG/fail-$tool"
  [ "$tool" = pluginkit ] && exit 0
  echo "$tool says no" >&2
  exit 5
fi
previous=
for argument in "$@"; do
  case "$tool $previous" in
    "swiftc -o") printf '#!/bin/sh
echo "app $*" >> "%s/calls"
' "$STUB_LOG" > "$argument"
                 chmod +x "$argument" ;;
    "codesign --entitlements") cp "$argument" "$STUB_LOG/entitlements" ;;
  esac
  previous=$argument
done
state="$HOME/Library/Application Support/code-limit"
case "$tool $1" in
  pluginkit*) echo "     de.lazy-ants.code-limit.widget(1.0)" ;;
  "launchctl bootout") rm -f "$STUB_LOG/loaded" ;;
  "launchctl print") test -e "$STUB_LOG/loaded" || exit 113 ;;
  "launchctl bootstrap") touch "$STUB_LOG/loaded"
                         if [ -e "$STUB_LOG/bad-read" ]; then cp "$STUB_LOG/bad-read" "$state/refresh.log"
                         else echo '{}' > "$state/snapshot.json"; fi ;;
esac
exit 0
"""
REPORT = """import json, sys
if "--help" in sys.argv:
    sys.exit("invalid choice: 'cladue'" if "cladue" in sys.argv else 0)
print(json.dumps({"schema_version": 1, "observed_at": "2026-12-20T12:00:00+00:00",
                  "profiles": []}))
open(__file__ + ".args", "w").write("\\n".join(sys.argv[1:]))
sys.exit(1)
"""


class InstallTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # macOS reaches its temp dir through a symlink, and the working directory is reported resolved.
        self.root = Path(directory.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for tool in ("swiftc", "codesign", "launchctl", "open", "pluginkit", "pkill"):
            (self.bin / tool).write_text(STUB)
            (self.bin / tool).chmod(0o755)
        (self.bin / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        (self.bin / "python3").chmod(0o755)
        self.report = self.root / "report.py"
        self.report.write_text(REPORT)
        self.app = self.home / "Applications" / "Code Limit.app"
        self.state = self.home / I.STATE
        self.plist = self.home / "Library/LaunchAgents/de.lazy-ants.code-limit.refresh.plist"
        for patcher in (
                patch.dict(os.environ, {"HOME": str(self.home), "STUB_LOG": str(self.root),
                                        "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}),
                patch.object(I, "on_macos", lambda: True),
                patch.object(I.time, "sleep", lambda seconds: None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_installer(self, *argv):
        """(exit status, stdout, stderr) of one run, with the fixture report unless told otherwise."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = I.main(["--report", str(self.report), *argv])
        return code, out.getvalue(), err.getvalue()

    def installed(self, *argv):
        code, out, err = self.run_installer(*argv)
        self.assertEqual((code, err), (0, ""))
        return plistlib.loads(self.plist.read_bytes())

    def refused(self, message, *argv):
        code, out, err = self.run_installer(*argv)
        self.assertEqual((code, out), (1, ""))
        self.assertIn(message, err)
        return err

    def calls(self, tool):
        path = self.root / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        return [line for line in lines if line.split()[0] == tool]

    def fail_next(self, tool, times):
        (self.root / f"fail-{tool}").write_text(str(times))

    def test_the_agent_runs_every_30_minutes_at_login_and_on_request(self):
        agent = self.installed()
        self.assertEqual((agent["StartInterval"], agent["RunAtLoad"]), (1800, True))
        self.assertEqual(agent["WatchPaths"], [str(self.home / I.REQUEST)])
        self.assertTrue((self.home / I.REQUEST).exists())
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)

    def test_the_agents_own_command_works_from_the_root_directory(self):
        agent = self.installed("--", "--exclude-profile", "/x y")
        done = subprocess.run(agent["ProgramArguments"], cwd="/", capture_output=True, text=True,
                              env={**agent["EnvironmentVariables"], "HOME": str(self.home)})
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(json.loads((self.state / "snapshot.json").read_text())["sections"], [])
        self.assertEqual(Path(f"{self.report}.args").read_text().split("\n"),
                         ["--json", "--exclude-profile", "/x y"])
        self.assertEqual(self.calls("app"), ["app --reload"])

    def test_a_relative_profile_is_pinned_to_where_it_was_typed(self):
        (self.root / "codex").mkdir()  # a vendor's name is not a path, whatever lies here
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        agent = self.installed("--", "--codex-home", ".codex2", "--claude-profile=.claude2",
                               "--exclude-profile=~/.codex4", "--vendor", "codex")
        arguments = agent["ProgramArguments"]
        self.assertEqual(arguments[arguments.index("--") + 1:], [
            "--codex-home", str(self.root / ".codex2"), f"--claude-profile={self.root}/.claude2",
            f"--exclude-profile={self.home}/.codex4", "--vendor", "codex"])

    def test_the_agent_finds_each_tool_where_the_shell_does(self):
        other = self.root / "other"
        other.mkdir()
        for tool in ("claude", "codex"):
            (other / tool).write_text("#!/bin/sh\n")
            (other / tool).chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{other}/{os.pathsep}{self.bin}{os.pathsep}/nowhere"}):
            path = I.agent_path().split(os.pathsep)
        self.assertEqual(path, [str(other), str(self.bin), *I.SYSTEM_PATH])

    def test_an_old_python_is_refused_before_anything_is_written(self):
        (self.bin / "python3").write_text(
            f'#!/bin/sh\nexec "{sys.executable}" -c '
            '"import sys; sys.version_info = (3, 10, 14); exec(sys.argv[1])" "$2"\n')
        self.refused("3.11 or newer")
        self.assertEqual(list(self.home.iterdir()), [])

    def test_a_first_read_that_fails_is_not_called_installed(self):
        (self.root / "bad-read").write_text(f"2026 {I.KEPT}: the report printed no JSON\n")
        err = self.refused("the first read failed")
        self.assertIn("printed no JSON", err)

    def test_a_wrong_report_argument_is_found_before_anything_changes(self):
        self.installed()
        before = self.plist.read_bytes()
        self.refused("invalid choice: 'cladue'", "--", "--vendor", "cladue")
        self.assertEqual(self.plist.read_bytes(), before)
        self.assertEqual(len(self.calls("swiftc")), 2)

    def test_a_first_read_that_never_ends_is_not_called_installed(self):
        self.installed()  # an older snapshot is there, and it is not the answer
        (self.root / "bad-read").write_text("some tool's harmless chatter\n")
        self.refused("has not finished")

    def test_the_paid_quota_check_is_refused_in_every_spelling(self):
        for options in (["--quota-probe"], ["--quota-p"], ["--quota-model=x"],
                        ["--codex-home", "--quota-probe"]):
            self.refused("paid quota check", "--", *options)
        self.assertFalse(self.app.exists() or self.plist.exists())

    def test_the_bundle_carries_the_button_description_and_the_sandbox(self):
        self.installed()
        widget = self.app / "Contents/PlugIns/CodeLimitWidget.appex/Contents"
        self.assertEqual(
            sorted(p.name for p in (widget / "Resources/Metadata.appintents").iterdir()),
            ["extract.actionsdata", "version.json"])
        version = json.loads(I.MANIFEST.read_text())["version"]
        for plist, identifier in ((self.app / "Contents/Info.plist", I.APP_ID),
                                  (widget / "Info.plist", I.WIDGET_ID)):
            info = plistlib.loads(plist.read_bytes())
            self.assertEqual((info["CFBundleIdentifier"], info["CFBundleVersion"]),
                             (identifier, version))
        allowed = plistlib.loads((self.root / "entitlements").read_bytes())
        self.assertEqual(allowed, {
            "com.apple.security.app-sandbox": True,
            "com.apple.security.temporary-exception.files.home-relative-path.read-only":
                ["/Library/Application Support/code-limit/"],
            "com.apple.security.temporary-exception.files.home-relative-path.read-write":
                ["/Library/Application Support/code-limit/refresh-request"]})

    def test_a_second_install_replaces_the_first_and_leaves_no_scraps(self):
        self.installed()
        (self.app / "old").write_text("x")
        self.installed()
        self.assertFalse((self.app / "old").exists())
        self.assertEqual(sorted(p.name for p in self.state.iterdir()),
                         ["refresh-request", "snapshot.json"])
        self.assertEqual([p.name for p in self.app.parent.iterdir()], ["Code Limit.app"])

    def test_a_failed_build_changes_nothing(self):
        self.installed()
        (self.app / "old").write_text("x")
        before, agent_calls = self.plist.read_bytes(), self.calls("launchctl")
        os.utime(self.home / I.REQUEST, (0, 0))
        self.fail_next("swiftc", 1)
        self.refused("compile the widget: swiftc says no")
        self.assertTrue((self.app / "old").exists())
        self.assertEqual((self.plist.read_bytes(), self.calls("launchctl")), (before, agent_calls))
        # Touching it would make the old agent read again.
        self.assertEqual((self.home / I.REQUEST).stat().st_mtime, 0)

    def test_a_failed_swap_puts_the_old_copy_back(self):
        self.installed()
        (self.app / "old").write_text("x")
        rename = os.rename

        def new_copy_fails(source, target):
            if target == self.app and source.name != "previous.app":
                raise OSError("disk says no")
            rename(source, target)

        with patch.object(I.os, "rename", new_copy_fails):
            self.refused("disk says no")
        self.assertTrue((self.app / "old").exists())

    def test_someone_elses_app_is_left_alone(self):
        contents = self.app / "Contents"
        contents.mkdir(parents=True)
        other = plistlib.dumps({"CFBundleIdentifier": "com.example.other"})
        for info in (other, b"not a plist", other[:200]):
            (contents / "Info.plist").write_bytes(info)
            for argv in ((), ("--uninstall",)):
                self.refused("is not this widget", *argv)
                self.assertEqual((contents / "Info.plist").read_bytes(), info)

    def test_a_link_at_the_apps_name_is_not_ours(self):
        self.installed()
        elsewhere = self.root / "elsewhere.app"
        os.rename(self.app, elsewhere)
        self.app.symlink_to(elsewhere)
        self.refused("is not this widget", "--uninstall")
        self.assertTrue(elsewhere.exists())

    def test_registration_is_checked_and_repeated(self):
        self.fail_next("pluginkit", 2)
        self.installed()
        self.assertEqual(len(self.calls("open")), 3)

    def test_a_widget_macos_never_lists_is_an_error(self):
        self.fail_next("pluginkit", 99)
        self.refused("did not list the widget")

    def test_the_old_agent_is_gone_before_the_app_opens_and_the_new_one_loads(self):
        self.installed()
        (self.root / "calls").unlink()
        self.fail_next("launchctl", 1)
        self.installed()
        steps = [line.split()[:2] for line in (self.root / "calls").read_text().splitlines()]
        steps = [f"{tool} {verb}" if tool == "launchctl" else tool
                 for tool, verb in steps if tool in ("launchctl", "open")]
        self.assertEqual(steps, ["launchctl bootout", "launchctl print", "launchctl bootout",
                                 "launchctl print", "open", "launchctl bootstrap"])

    def test_the_replaced_widget_process_is_ended_before_the_first_redraw(self):
        # macOS keeps the old copy's process and discards what it draws: a widget frozen for good.
        self.installed()
        steps = (self.root / "calls").read_text().splitlines()
        stop = next(n for n, s in enumerate(steps) if s.startswith("pkill "))
        pattern = steps[stop].split(" -f ")[1]
        inside = f"Contents/PlugIns/{I.WIDGET_MODULE}.appex/Contents/MacOS/{I.WIDGET_MODULE}"
        self.assertTrue(re.search(pattern, f"{self.app}/{inside} -LaunchArguments x"))
        self.assertFalse(re.search(pattern, f"{self.root}/other/Code Limit.app/{inside}"))
        self.assertGreater(stop, max(n for n, s in enumerate(steps) if s.startswith("pluginkit")))
        self.assertLess(stop, next(n for n, s in enumerate(steps) if "bootstrap" in s))

    def test_no_old_widget_is_no_error_but_one_that_stays_is(self):
        (self.bin / "pkill").write_text("#!/bin/sh\nexit 1\n")
        self.installed()
        (self.bin / "pkill").write_text("#!/bin/sh\necho not permitted >&2\nexit 3\n")
        self.refused("stop the old widget: not permitted")

    def test_an_agent_that_will_not_stop_keeps_its_files(self):
        self.installed()
        (self.bin / "launchctl").write_text("#!/bin/sh\nexit 0\n")
        self.refused("did not stop the old agent", "--uninstall")
        self.assertTrue(self.app.exists() and self.plist.exists())

    def test_uninstall_removes_everything_it_installed(self):
        self.installed()
        self.assertEqual(self.run_installer("--uninstall")[0], 0)
        self.assertEqual([p for p in (self.app, self.plist, self.state) if p.exists()], [])
        self.assertEqual(self.run_installer("--uninstall")[0], 0)

    def test_uninstall_deletes_only_the_files_it_wrote(self):
        self.state.mkdir(parents=True)
        (self.state / "notes.txt").write_text("mine")
        self.installed()
        (self.state / "refresh.log").write_text("x")
        self.assertEqual(self.run_installer("--uninstall")[0], 0)
        self.assertEqual([p.name for p in self.state.iterdir()], ["notes.txt"])

    def test_build_only_touches_nothing_else_in_the_folder(self):
        out = self.root / "out"
        out.mkdir()
        (out / "widget.entitlements").write_text("mine")
        self.assertEqual(self.run_installer("--build-only", str(out))[0], 0)
        self.assertEqual((out / "widget.entitlements").read_text(), "mine")
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         ["Code Limit.app", "widget.entitlements"])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_it_refuses_a_version_scoped_plugin_cache(self):
        cache = self.root / "plugins/cache/lazyants/mpp/1.9.0/skills/code-limits/scripts"
        cache.mkdir(parents=True)
        (cache / "report_limits.py").write_text(REPORT)
        with patch.object(I, "SCRIPTS", cache):
            self.refused("version-scoped plugin cache")
        (self.root / "link.py").symlink_to(cache / "report_limits.py")
        for report in (cache / "report_limits.py", self.root / "link.py"):
            self.refused("version-scoped plugin cache", "--report", str(report))
        self.assertFalse(self.app.exists())

    def test_it_names_the_missing_compiler_and_the_wrong_system(self):
        with patch.object(I.shutil, "which", lambda tool: None):
            self.refused("xcode-select --install")
        with patch.object(I, "on_macos", lambda: False):
            self.refused("need macOS")


class AgreementTests(unittest.TestCase):
    """Names spelled in more than one language. A mismatch breaks the widget without an error."""

    def setUp(self):
        self.widget = (WIDGET / "CodeLimitWidget.swift").read_text()
        self.app = (WIDGET / "CodeLimitApp.swift").read_text()

    def test_the_button_description_names_the_compiled_type(self):
        intent = re.search(r"struct (\w+): AppIntent", self.widget).group(1)
        actions = json.loads(
            (WIDGET / "Metadata.appintents/extract.actionsdata").read_text())["actions"]
        self.assertEqual(list(actions), [intent])
        module = I.WIDGET_MODULE
        mangled = f"{len(module)}{module}{len(intent)}{intent}V"
        action = actions[intent]
        self.assertEqual(
            (action["identifier"], action["fullyQualifiedTypeName"], action["mangledTypeName"],
             action["mangledTypeNameV2"]), (intent, f"{module}.{intent}", mangled, mangled))

    def test_every_side_uses_the_same_files(self):
        self.assertIn(f'home + "/{I.STATE}"', self.widget)
        self.assertIn('directory + "/snapshot.json"', self.widget)
        self.assertIn('directory + "/refresh-request"', self.widget)
        self.assertIn(f'"/{I.REQUEST}"', self.app)

    def test_the_app_redraws_the_kind_the_widget_declares(self):
        kind = re.search(r'StaticConfiguration\(kind: "([^"]+)"', self.widget).group(1)
        self.assertIn(f'reloadTimelines(ofKind: "{kind}")', self.app)


if __name__ == "__main__":
    unittest.main()
