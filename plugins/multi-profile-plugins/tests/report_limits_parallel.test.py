#!/usr/bin/env python3
"""Concurrency contracts for the report, using fake readers and no live credentials or network."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPT = Path(__file__).resolve().parent.parent / "skills/code-limits/scripts/report_limits.py"
SPEC = importlib.util.spec_from_file_location("report_limits_parallel", SCRIPT)
R = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = R
SPEC.loader.exec_module(R)
REAL_POPEN = subprocess.Popen

INTERRUPT_HARNESS = r'''
import importlib.util, os, socket, subprocess, sys, threading
from pathlib import Path

spec = importlib.util.spec_from_file_location("cancel_report", sys.argv[1])
R = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = R
spec.loader.exec_module(R)
root = Path(sys.argv[3])
kind = sys.argv[2]

def mark(name, value):
    with (root / name).open("a") as handle:
        handle.write(str(value) + "\n")

class Response:
    status = 200
    def __init__(self, sock):
        self.sock = sock
    def read(self):
        return self.sock.recv(1)

class Connection:
    def __init__(self, *_args, **_kwargs):
        self.sock = self.original = self.peer = None
    def request(self, *_args, **_kwargs):
        if kind == "connect":
            mark("started", "request")
            threading.Event().wait(60)  # no socket exposed yet: DNS/connect/TLS stand-in
        self.sock, self.peer = socket.socketpair()
        self.original = self.sock
        self.sock.settimeout(60)
        mark("started", "request")
    def getresponse(self):
        if kind == "headers":
            self.sock.recv(1)
        response = Response(self.sock)
        if kind == "body":
            self.sock = None  # Connection: close detaches it before the body finishes
        return response
    def close(self):
        for sock in (self.original, self.peer):
            if sock is not None:
                sock.close()
        mark("closed", "connection")

R._claude_user_agent = lambda: ""
R.HTTPSConnection = Connection
# This harness runs under the real HOME; the operator's own agy account is not a fixture.
R._agy_candidates = lambda _home: []
if kind == "refresh":
    def expired(*_args, **_kwargs):
        raise R.Malformed("token-expired")
    R._claude_token = expired
    R._refresh_targets = lambda _home: {p: root for p in paths}
elif kind not in ("codex", "keychain"):
    R._claude_token = lambda _path: "DUMMY-SECRET-MUST-NOT-APPEAR"
aliases = sys.argv[4] == "aliases"
paths = [root / ("same-home" if aliases and i < 8 else str(i)) for i in range(12)]
def discover(_root, prefix, *_args, **_kwargs):
    chosen = ".codex" if kind == "codex" else ".claude"
    return [R.Candidate(path) for path in paths] if prefix == chosen else []
R._discover = discover
try:
    R.main(["--live"])
except KeyboardInterrupt:
    sys.exit(130)
sys.exit(1)  # interrupted runs must not quietly finish their queued work
'''

STALLED_HELPER = '''#!/usr/bin/env python3
import os, time
from pathlib import Path
with (Path(os.environ["CANCEL_FIXTURE_ROOT"]) / "started").open("a") as handle:
    handle.write(str(os.getpid()) + "\\n")
while True:
    time.sleep(1)
'''


def record(path):
    return [R.Record(path.name, R.REPORTED, percent=12)]


class ParallelReportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        for name in ("CODE_LIMITS_CLAUDE_REFRESH_DIR", "CODE_LIMITS_CLAUDE_REFRESH_PROFILES"):
            os.environ.pop(name, None)
        self.agent = self.enterContext(patch.object(R, "_claude_user_agent", return_value="test"))
        self.enterContext(patch.object(R, "HTTPSConnection", side_effect=AssertionError("live HTTP")))
        self.enterContext(patch.object(R.subprocess, "Popen", side_effect=AssertionError("live CLI")))
        # main() runs in-process under the real HOME, so a machine with agy installed would hand
        # its real ~/.gemini/antigravity-cli to the reader. Absent here, exactly as on CI.
        self.enterContext(patch.object(R, "_agy_candidates", return_value=[]))

    def report(self, claude, codex, producer, *, live=False):
        def discover(_root, prefix, *_args, **_kwargs):
            return claude if prefix == ".claude" else codex

        with (patch.object(R, "_discover", side_effect=discover),
              patch.object(R, "_claude_live", producer),
              patch.object(R, "_codex_records", producer),
              patch.object(R, "_render") as render,
              contextlib.redirect_stdout(io.StringIO()) as output):
            status = R.main(["--live"] if live else [])
        return status, render.call_args.args, output.getvalue()

    def test_seven_profiles_overlap_across_vendors_and_keep_report_order(self):
        paths = [Path("/fixtures") / name for name in
                 [".claude", ".claude2", ".claude3", ".codex", ".codex2", ".codex3", ".codex4"]]
        candidates = [R.Candidate(path) for path in paths]
        barrier = threading.Barrier(len(paths))
        release = [threading.Event() for _ in paths]
        completed = []

        def producer(path):
            self.assertEqual(self.agent.call_count, 1)
            index = paths.index(path)
            barrier.wait(timeout=5)
            release[-1].set()
            if not release[index].wait(timeout=5):
                raise RuntimeError("a concurrent read never completed")
            completed.append(index)
            if index:
                release[index - 1].set()
            return record(path)

        status, (groups, notes, *_), output = self.report(
            candidates[:3], candidates[3:], producer, live=True)
        self.assertEqual(status, 0, output)
        self.assertEqual(completed, list(reversed(range(7))))
        self.assertEqual([group[1] for group in groups], [str(path) for path in paths])
        # The only note is the one an agy-less machine always gets, and it is a note, not a
        # warning: the status above is still 0.
        self.assertEqual(notes, [f"{R.AGY_GROUP}: agy has never run here"
                                 " (no ~/.gemini/antigravity-cli) -- not checked"])
        self.agent.assert_called_once_with()

    def test_worker_count_is_bounded_at_eight(self):
        barrier = threading.Barrier(8)

        def producer(path):
            barrier.wait(timeout=5)
            return record(path)

        jobs = [(R.Candidate(Path("/fixtures") / str(index)), producer) for index in range(16)]
        with patch.object(R, "Thread", wraps=threading.Thread) as threads:
            outcomes = R._parallel_examine(jobs)
        self.assertEqual(threads.call_count, 8)
        self.assertTrue(all(call.kwargs["daemon"] for call in threads.call_args_list))
        self.assertTrue(all(state == R.REPORTED for state, _, _ in outcomes))
        self.assertEqual([rows[0].name for _, rows, _ in outcomes], [str(i) for i in range(16)])
        self.agent.assert_not_called()

    def test_aliases_of_one_home_do_not_overlap_or_change_reader_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".codex"
            home.mkdir()
            alias = Path(tmp) / ".codex-alias"
            alias.symlink_to(home, target_is_directory=True)
            guard = threading.Lock()
            active = 0
            peak = 0
            seen = []

            def producer(path):
                nonlocal active, peak
                with guard:
                    active += 1
                    peak = max(peak, active)
                    seen.append(path)
                # Stand in for blocking I/O while another worker tries the same home.
                threading.Event().wait(0.02)
                with guard:
                    active -= 1
                return record(path)

            paths = [home, alias, home, alias]
            outcomes = R._parallel_examine([(R.Candidate(path), producer) for path in paths])
        self.assertEqual(peak, 1)
        self.assertCountEqual(seen, paths)
        self.assertEqual([rows[0].name for _, rows, _ in outcomes], [p.name for p in paths])

    def test_failed_workers_report_live_diagnostics_with_or_without_legacy_flag(self):
        claude = [R.Candidate(Path("/fixtures/.claude")),
                  R.Candidate(Path("/fixtures/.claude2"))]
        codex = [R.Candidate(Path("/fixtures/.codex"))]
        secret = "MUST-NOT-APPEAR-IN-A-DIAGNOSTIC"

        def producer(path):
            if path == claude[0].path:
                raise R.Malformed("http-error")
            if path == claude[1].path:
                raise RuntimeError(secret)
            return record(path)

        for live in (False, True):
            with self.subTest(live=live):
                status, (groups, notes, *_), output = self.report(claude, codex, producer, live=live)
                self.assertEqual(status, 1)
                self.assertEqual([len(group[3]) for group in groups], [0, 0, 1])
                self.assertIn(".claude [http-error]", notes)
                self.assertIn(".claude2 [internal-error]", notes)
                self.assertIn("NOT checked", output)
                self.assertNotIn(secret, output + str(notes))

    @unittest.skipUnless(os.name == "posix", "private terminal requires POSIX")
    def test_refresh_drains_shutdown_output_and_drops_parent_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "claude"
            cli.write_text("""#!/usr/bin/env python3
import os, signal, time
from pathlib import Path
def shutdown(*_args):
    print("x" * 262144, flush=True)  # fills an undrained terminal
    Path("finished").touch()
    raise SystemExit(0)
signal.signal(signal.SIGTERM, shutdown)
if any(value == "PARENT-ONLY" for value in os.environ.values()):
    Path("inherited").touch()
time.sleep(30)
""")
            cli.chmod(0o755)
            session = {key: "PARENT-ONLY" for key in ("CLAUDE_CODE_MESSAGING_TOKEN",
                       "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_PID",
                       "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_PLUGIN_CACHE_DIR")}
            with (patch.dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], **session),
                  patch.object(R.subprocess, "Popen", REAL_POPEN),
                  patch.object(R, "_claude_token", return_value="ready")):
                self.assertEqual(R._refresh_claude(root / ".claude2", root), "ready")
            self.assertTrue((root / "finished").exists())
            self.assertFalse((root / "inherited").exists())

    @unittest.skipUnless(os.name == "posix", "private terminal requires POSIX")
    def test_stalled_refresh_respects_timeout_and_reaps_the_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "claude"
            cli.write_text(STALLED_HELPER.replace("import os, time",
                           "import os, time, signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                           "os.fork()  # a hook that outlives the grace period"))
            cli.chmod(0o755)
            profile = root / ".claude2"
            profile.mkdir()
            with (patch.dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"],
                             CANCEL_FIXTURE_ROOT=tmp),
                  patch.object(R.subprocess, "Popen", REAL_POPEN),
                  patch.object(R, "REFRESH_TIMEOUT", 1.0),
                  patch.object(R, "REFRESH_GRACE", 0.3),
                  patch.object(R, "_claude_token", side_effect=R.Malformed("token-expired"))):
                before = time.monotonic()
                with self.assertRaisesRegex(R.Malformed, "refresh-timeout"):
                    R._claude_live(profile, refresh_targets={profile: root})
                self.assertLess(time.monotonic() - before, 4)
                pids = (root / "started").read_text().splitlines()
                self.assertEqual(len(pids), 2)
                for pid in map(int, pids):
                    self.assert_gone(pid)

    def assert_gone(self, pid):
        # An orphan stays visible until init reaps it.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.02)
        os.kill(pid, signal.SIGKILL)
        self.fail(f"process {pid} survived")

    @unittest.skipUnless(os.name == "posix", "private terminal requires POSIX")
    def test_refresh_waits_out_a_half_written_credential_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "claude"
            cli.write_text(STALLED_HELPER)
            cli.chmod(0o755)
            with (patch.dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"],
                             CANCEL_FIXTURE_ROOT=tmp),
                  patch.object(R.subprocess, "Popen", REAL_POPEN),
                  patch.object(R, "_claude_token",
                               side_effect=[R.Malformed("response-malformed"), "ready"])):
                self.assertEqual(R._refresh_claude(root / ".claude2", root), "ready")
            # A login saved after the last periodic check still counts.
            with (patch.object(R, "REFRESH_TIMEOUT", 0.2),
                  patch.object(R, "_claude_token", return_value="ready"),
                  R.selectors.DefaultSelector() as terminal):
                self.assertEqual(R._await_refresh(Mock(**{"poll.return_value": None}), terminal, root),
                                 "ready")

    @unittest.skipUnless(os.name == "posix", "private terminal requires POSIX")
    def test_a_cancelled_refresh_gets_one_sigterm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "claude"
            cli.write_text("""#!/usr/bin/env python3
import signal, time
from pathlib import Path
def shutdown(*_args):
    with Path("signals").open("a") as handle:
        handle.write("TERM\\n")
    time.sleep(0.4)  # saving the renewed login
    raise SystemExit(0)
signal.signal(signal.SIGTERM, shutdown)
Path("ready").touch()
time.sleep(30)
""")
            cli.chmod(0o755)
            cancellation = R._ReadCancellation()

            def cancel_once_started(*_args, **_kwargs):
                deadline = time.monotonic() + 8
                while not (root / "ready").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                cancellation.cancel()
                raise R.Malformed("token-expired")

            R._reader_context.cancellation = cancellation
            try:
                with (patch.dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"]),
                      patch.object(R.subprocess, "Popen", REAL_POPEN),
                      patch.object(R, "_claude_token", side_effect=cancel_once_started),
                      self.assertRaises(R._ReadCancelled)):
                    R._refresh_claude(root / ".claude2", root)
            finally:
                del R._reader_context.cancellation
            self.assertEqual((root / "signals").read_text().splitlines(), ["TERM"])

    @unittest.skipUnless(os.name == "posix", "POSIX signal integration fixture")
    def test_closing_the_terminal_or_ending_the_report_stops_the_refresh(self):
        for number in (signal.SIGHUP, signal.SIGTERM):
            with self.subTest(signal=number.name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                profile = root / ".claude2"
                profile.mkdir()
                (profile / ".claude.json").write_text("{}")
                (profile / ".credentials.json").write_text(
                    '{"claudeAiOauth": {"accessToken": "DUMMY-SECRET", "expiresAt": 1}}')
                bin_dir = root / "bin"
                bin_dir.mkdir()
                # The report asks for the version first; only the refresh session stalls.
                claude = STALLED_HELPER.replace("with (Path", "import sys\nif sys.argv[1:]:\n"
                                                "    sys.exit()\nwith (Path", 1)
                for name, body in (("claude", claude), ("security", "#!/bin/sh\nexit 1\n")):
                    (bin_dir / name).write_text(body)
                    (bin_dir / name).chmod(0o755)
                env = dict(os.environ, HOME=str(root), CANCEL_FIXTURE_ROOT=str(root),
                           PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                           CODE_LIMITS_CLAUDE_REFRESH_DIR=str(root),
                           CODE_LIMITS_CLAUDE_REFRESH_PROFILES=str(profile))
                child = REAL_POPEN([sys.executable, str(SCRIPT), "--vendor", "claude"], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   start_new_session=True)
                try:
                    started = root / "started"
                    deadline = time.monotonic() + 8
                    while not (started.exists() and started.read_text().endswith("\n")):
                        if time.monotonic() >= deadline or child.poll() is not None:
                            self.fail("the refresh did not start")
                        time.sleep(0.01)
                    child.send_signal(number)
                    child.communicate(timeout=8)
                    self.assertEqual(child.returncode, 128 + number)
                    self.assert_gone(int(started.read_text()))
                finally:
                    child.kill()
                    child.communicate(timeout=5)
                    if started.exists():
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(int(started.read_text()), signal.SIGKILL)

    @unittest.skipUnless(os.name == "posix", "POSIX SIGINT integration fixture")
    def test_interrupt_stops_the_refresh_session(self):
        self.interrupt_case("refresh", aliases=True)

    def interrupt_case(self, kind, *, aliases=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            for binary in ("codex", "security", "claude"):
                path = bin_dir / binary
                path.write_text(STALLED_HELPER)
                path.chmod(0o755)
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                       CANCEL_FIXTURE_ROOT=str(root), CODE_LIMITS_APPSERVER_TIMEOUT="60")
            child = REAL_POPEN(
                [sys.executable, "-c", INTERRUPT_HARNESS, str(SCRIPT), kind, str(root),
                 "aliases" if aliases else "distinct"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                start_new_session=True,
            )
            expected = 1 if aliases else 8

            def markers(name):
                path = root / name
                return path.read_text().splitlines() if path.exists() else []

            try:
                deadline = time.monotonic() + 8
                while len(markers("started")) < expected and child.poll() is None:
                    if time.monotonic() >= deadline:
                        self.fail("fixture readers did not start")
                    time.sleep(0.01)
                self.assertIsNone(child.poll(), "fixture exited before interruption")
                started = markers("started")
                self.assertEqual(len(started), expected)
                before = time.monotonic()
                child.send_signal(signal.SIGINT)
                try:
                    stdout, stderr = child.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    self.fail("Ctrl+C kept waiting for stalled readers")
                self.assertLess(time.monotonic() - before, 3)
                self.assertEqual(child.returncode, 130, stdout + stderr)
                self.assertNotIn("DUMMY-SECRET", stdout + stderr)
                self.assertEqual(markers("started"), started, "queued profiles started after Ctrl+C")
                if kind in ("headers", "body"):
                    self.assertEqual(len(markers("closed")), expected)
                if kind in ("codex", "keychain", "refresh"):
                    for pid in map(int, started):
                        with self.assertRaises(ProcessLookupError, msg=f"helper {pid} survived"):
                            os.kill(pid, 0)
            finally:
                # This process group belongs only to this newly created fixture session.
                # Also clean its stubs if a broken implementation orphaned one of them.
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.communicate(timeout=5)
                if kind == "refresh":  # the refresh session has a process group of its own
                    for pid in map(int, markers("started")):
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(pid, signal.SIGKILL)

    @unittest.skipUnless(os.name == "posix", "POSIX SIGINT integration fixture")
    def test_interrupt_closes_active_http_readers_and_cancels_queued_profiles(self):
        for kind in ("headers", "body", "connect"):
            with self.subTest(phase=kind):
                self.interrupt_case(kind)

    @unittest.skipUnless(os.name == "posix", "POSIX SIGINT integration fixture")
    def test_interrupt_does_not_start_alias_waiters_or_queued_profiles(self):
        self.interrupt_case("body", aliases=True)

    @unittest.skipUnless(os.name == "posix", "POSIX SIGINT integration fixture")
    def test_interrupt_kills_and_reaps_owned_codex_and_keychain_helpers(self):
        for kind in ("codex", "keychain"):
            with self.subTest(helper=kind):
                self.interrupt_case(kind)


if __name__ == "__main__":
    unittest.main()
