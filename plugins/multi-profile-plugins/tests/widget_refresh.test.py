"""The widget's snapshot: which figure stands for a limit, and what a failed read leaves behind.

Reports are built as the shapes `report_limits.py --json` prints, except for the end-to-end cases,
which run the shipped report itself over a fixture HOME with no network and no Keychain.
"""
import datetime
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/code-limits/scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


W = load("widget_refresh")
R = load("report_limits")
NOW = datetime.datetime(2026, 12, 20, 12, 0, tzinfo=datetime.timezone.utc)


def at(hours):
    return (NOW + datetime.timedelta(hours=hours)).isoformat()


def record(percent, hours=24, *, kind="current", family="all", source="api", diagnostic=""):
    return {"name": "r", "state": "reported", "kind": kind, "family": family, "window": "weekly",
            "percent": percent, "resets_at": None if hours is None else at(hours),
            "source": source, "diagnostic": diagnostic, "note": ""}


def gap(diagnostic="field-malformed", family="all"):
    return record(None, None, kind="gap", family=family, source="", diagnostic=diagnostic)


def profile(vendor, path, *records, diagnostic=""):
    return {"vendor": vendor, "path": path, "state": "reported", "diagnostic": diagnostic,
            "records": list(records)}


def agy(name, *records):
    return profile("agy", f"/Users/x/{name}/.gemini/antigravity-cli", *records)


def section(vendor, *profiles):
    return W.build_section(vendor, list(profiles))


GEMINI, OTHER = "Gemini Models", "Claude and GPT models"


class WindowTests(unittest.TestCase):
    def percent(self, *records):
        return W.build_cell(list(records))["percent"]

    def test_the_highest_open_window_limits_the_account(self):
        self.assertEqual(self.percent(record(30, 4), record(60, 90)), 60)
        self.assertEqual(self.percent(record(90, 4), record(60, 90)), 90)

    def test_an_ended_window_never_hides_an_open_one(self):
        self.assertEqual(self.percent(record(100, -5, kind="stale", diagnostic="stale-after-reset"),
                                      record(40, 90)), 40)

    def test_an_unopened_window_never_hides_an_open_or_ended_one(self):
        unopened = record(0, None, kind="inactive")
        self.assertEqual(self.percent(unopened, record(12, 90)), 12)
        self.assertEqual(self.percent(unopened, record(70, -1, kind="stale")), 70)
        self.assertEqual(self.percent(unopened), 0)

    def test_two_full_windows_give_the_later_reset(self):
        cell = W.build_cell([record(100, 2), record(99.6, 90)])
        self.assertEqual(cell["resets_at"], at(90))

    def test_full_starts_where_the_figure_rounds_to_100(self):
        self.assertEqual(W.build_cell([record(99.5, 90), record(100, 2)])["resets_at"], at(90))
        self.assertEqual(W.build_cell([record(99.4, 90), record(100, 2)])["resets_at"], at(2))

    def test_equal_windows_give_the_later_reset(self):
        self.assertEqual(W.build_cell([record(40, 2), record(40, 90)])["resets_at"], at(90))

    def test_a_used_up_window_without_a_reset_time_promises_nothing(self):
        cell = W.build_cell([record(100, None, kind="inactive")])
        self.assertEqual((cell["percent"], cell["resets_at"]), (100, None))

    def test_no_window_read_is_an_unknown_figure(self):
        self.assertEqual(W.build_cell([gap()]),
                         {"percent": None, "resets_at": None, "uncertain": True})


class UncertaintyTests(unittest.TestCase):
    def uncertain(self, *records):
        return W.build_cell(list(records))["uncertain"]

    def test_live_sources_are_certain(self):
        for source in ("api", "live", "headers"):
            self.assertFalse(self.uncertain(record(10, source=source)), source)

    def test_a_cache_age_is_not_a_live_source(self):
        self.assertTrue(self.uncertain(record(10, source="2d04h")))
        self.assertTrue(self.uncertain(record(100, source="<1m")))

    def test_an_unread_sibling_window_makes_the_cell_uncertain_even_when_full(self):
        self.assertTrue(self.uncertain(record(40), gap()))
        self.assertTrue(self.uncertain(record(100, 2), gap()))

    def test_a_fuller_window_codex_gave_no_reset_for_makes_the_cell_uncertain(self):
        # Built by the report itself, so that the kind is the one it really gives this shape.
        unknown = R._codex_window_row(
            limit_id="codex", label="codex", slot="secondary", collide=False, freshness="live",
            now=NOW, window={"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": None})
        weekly = record(unknown.percent, None, kind=unknown.kind())
        cell = W.build_cell([record(3, 4), weekly])
        self.assertEqual((cell["percent"], cell["uncertain"]), (3, True))
        self.assertTrue(self.uncertain(record(100, 2), weekly))
        self.assertFalse(self.uncertain(record(0, 4), record(0, None, kind="inactive")))
        self.assertFalse(self.uncertain(weekly))


class SectionTests(unittest.TestCase):
    def test_one_limit_per_account_needs_no_column_names(self):
        got = section("claude", profile("claude", "/Users/x/.claude", record(2)),
                      profile("claude", "/Users/x/.claude2", record(84, family="all (flat)")))
        self.assertEqual((got["title"], got["columns"], got["more_columns"]), ("Claude", [], 0))
        self.assertEqual([(r["name"], r["cells"][0]["percent"]) for r in got["rows"]],
                         [("claude", 2), ("claude2", 84)])

    def test_records_the_reports_table_has_no_row_for_are_left_out(self):
        got = section("claude", profile(
            "claude", "/Users/x/.claude", record(20),
            record(100, family="weekly_scoped"), record(100, family="seven_day_opus (flat)"),
            gap(family="credits")))
        self.assertEqual(got["columns"], [])
        self.assertEqual([c["percent"] for c in got["rows"][0]["cells"]], [20])

    def test_agy_cells_follow_the_limit_name_not_its_position(self):
        got = section("agy", agy(".agy1", record(100, family=GEMINI), record(5, family=OTHER)),
                      agy(".agy2", record(7, family=OTHER), record(60, family=GEMINI)),
                      agy(".agy3", record(9, family=OTHER)))
        self.assertEqual(got["columns"], ["Gemini", "Claude/GPT"])
        self.assertEqual([[c and c["percent"] for c in r["cells"]] for r in got["rows"]],
                         [[100, 5], [60, 7], [None, 9]])
        self.assertIsNone(got["rows"][2]["cells"][0])

    def test_accounts_read_in_part_keep_the_names_of_their_limits(self):
        got = section("agy", agy(".agy1", record(50, family=GEMINI), gap(family=OTHER)),
                      agy(".agy2", gap(family=GEMINI), record(25, family=OTHER)))
        self.assertEqual(got["columns"], ["Gemini", "Claude/GPT"])
        self.assertEqual([[c["percent"] for c in r["cells"]] for r in got["rows"]],
                         [[50, None], [None, 25]])

    def test_a_limit_with_no_name_opens_no_column_but_leaves_doubt(self):
        got = section("agy", agy(".agy1", gap(family="groups[0]"), record(5, family=OTHER)))
        self.assertEqual((got["columns"], got["more_columns"]), (["Claude/GPT"], 0))
        self.assertEqual([(c["percent"], c["uncertain"]) for c in got["rows"][0]["cells"]],
                         [(5, True)])

    def test_a_limit_may_have_brackets_in_its_name(self):
        got = section("agy", agy(".agy1", record(5, family="Gemini [Pro]")))
        self.assertEqual((got["columns"], got["rows"][0]["cells"][0]["uncertain"]),
                         (["Gemini [Pro]"], False))

    def test_a_third_limit_is_counted_not_dropped_in_silence(self):
        got = section("agy", agy(".agy1", *(record(1, family=f) for f in (GEMINI, OTHER, "Third"))))
        self.assertEqual((len(got["columns"]), got["more_columns"]), (2, 1))
        self.assertEqual(len(got["rows"][0]["cells"]), 2)

    def test_an_account_whose_limits_have_no_column_says_so(self):
        got = section("codex", profile("codex", "/x/.codex", record(1, family="codex(primary)"),
                                       record(2, family="codex(secondary)")),
                      profile("codex", "/x/.codex2", record(90, family="codex")))
        self.assertEqual((got["rows"][1]["problem"], got["rows"][1]["cells"]),
                         ("limits do not fit", []))

    def test_an_account_that_was_not_read_says_why(self):
        got = section("claude", profile("claude", "/Users/x/.claude", diagnostic="rate-limited"),
                      profile("claude", "/Users/x/.claude2", gap("field-malformed")),
                      profile("claude", "/Users/x/.claude3"))
        self.assertEqual([(r["problem"], r["cells"]) for r in got["rows"]],
                         [("rate-limited", []), ("field-malformed", []),
                          ("no limits reported", [])])

    def test_resets_keep_their_expiry_without_those_for_one_model(self):
        vouchers = [{"title": "Full reset", "count": 1, "model_only": False, "expires_at": at(60)},
                    {"title": "Fable reset", "count": 5, "model_only": True, "expires_at": at(1)},
                    {"title": "", "count": 2, "model_only": False, "expires_at": None}]
        got = section("claude", {**profile("claude", "/x/.claude"), "reset_vouchers": vouchers},
                      {**profile("claude", "/x/.claude2"), "reset_vouchers": []},
                      {**profile("claude", "/x/.claude3"), "reset_vouchers": None},
                      profile("claude", "/x/.from-an-older-report"))
        self.assertEqual([r["resets"] for r in got["rows"]], [
            [{"count": 1, "expires_at": at(60)}, {"count": 2, "expires_at": None}], [], None, None])

    def test_a_count_swift_cannot_hold_is_unknown_and_costs_nothing_else(self):
        half = {"title": "", "count": sys.maxsize, "model_only": False, "expires_at": None}
        got = section("claude", {**profile("claude", "/x/.claude", record(10)),
                                 "reset_vouchers": [half, half]})["rows"][0]
        self.assertEqual((got["resets"], got["cells"][0]["percent"]), (None, 10))

    def test_account_names_are_the_ones_the_report_prints(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            for account in (home, home / ".agy2", home / ".agy-work"):
                (account / ".gemini" / "antigravity-cli").mkdir(parents=True)
            candidates = R._agy_candidates(home)
            self.assertEqual(len(candidates), 3)
            for candidate in candidates:
                self.assertEqual(W.account_name("agy", str(candidate.path)), candidate.label)
        self.assertEqual(W.account_name("codex", "/Users/x/.codex3"), "codex3")


# Stands in for the report: prints what it is told to and exits as told.
FAKE_REPORT = """import os, sys
sys.stdout.write(os.environ["FAKE_OUT"])
open(os.environ["FAKE_ARGS"], "w").write("\\n".join(sys.argv[1:]))
sys.exit(int(os.environ["FAKE_EXIT"]))
"""
# Stands in for the app: records how it was called and whether the snapshot was there by then.
FAKE_APP = """#!/bin/sh
echo "$@ $(test -s "$FAKE_STATE/snapshot.json" && echo written)" >> "$FAKE_STATE/app-calls"
exit "${FAKE_APP_EXIT:-0}"
"""


class RunTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.app = self.root / "app"
        self.app.write_text(FAKE_APP)
        self.app.chmod(0o755)
        self.report = self.root / "report.py"
        self.report.write_text(FAKE_REPORT)
        self.snapshot = self.state / "snapshot.json"
        self.calls = self.state / "app-calls"

    def run_script(self, *extra, out="", code=0, report=None, **env):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "widget_refresh.py"), "--state", str(self.state),
             "--app", str(self.app), "--report", str(report or self.report), "--", *extra],
            capture_output=True, text=True, timeout=120,
            env={**os.environ, "FAKE_OUT": out, "FAKE_EXIT": str(code),
                 "FAKE_ARGS": str(self.root / "args"), "FAKE_STATE": str(self.state), **env})

    def good(self, percent=10):
        return json.dumps({"schema_version": 1, "observed_at": at(0), "profiles": [
            profile("codex", "/Users/x/.codex", record(percent, source="live"))]})

    def test_exit_1_with_valid_json_is_a_snapshot(self):
        done = self.run_script("--exclude-profile", "/x", out=self.good(), code=1)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(json.loads(self.snapshot.read_text())["sections"][0]["rows"][0]["name"],
                         "codex")
        self.assertEqual((self.root / "args").read_text().split("\n"),
                         ["--json", "--exclude-profile", "/x"])

    def test_times_are_written_in_the_one_format_the_widget_parses(self):
        zone = datetime.timezone(datetime.timedelta(hours=1))
        when = datetime.datetime(2026, 12, 20, 13, 0, 5, 123456, tzinfo=zone).isoformat()
        got = W.build_snapshot({"observed_at": when, "profiles": [profile(
            "codex", "/x/.codex", {**record(1), "resets_at": when})]})
        self.assertEqual((got["observed_at"], got["sections"][0]["rows"][0]["cells"][0]["resets_at"]),
                         ("2026-12-20T12:00:05+00:00",) * 2)

    def test_the_widget_is_redrawn_after_the_snapshot_is_written(self):
        self.run_script(out=self.good())
        self.assertEqual(self.calls.read_text(), "--reload written\n")

    def test_a_bad_report_keeps_the_previous_snapshot_and_says_why(self):
        self.run_script(out=self.good(33))
        before = self.snapshot.read_bytes()
        fine = {"schema_version": 1, "observed_at": at(0), "profiles": []}
        for out in ("", "Traceback", "[]", *(json.dumps({**fine, **wrong}) for wrong in (
                {"schema_version": 2}, {"profiles": {}}, {"profiles": [{}]},
                {"observed_at": None}, {"observed_at": "today"}))):
            done = self.run_script(out=out, code=1)
            self.assertEqual(done.returncode, 1, out)
            self.assertIn("kept the previous snapshot", done.stderr)
            self.assertEqual(self.snapshot.read_bytes(), before)
        self.assertEqual(self.calls.read_text(), "--reload written\n")
        self.assertEqual(sorted(p.name for p in self.state.iterdir()),
                         ["app-calls", "snapshot.json"])

    def test_a_failed_redraw_is_reported_with_the_snapshot_in_place(self):
        done = self.run_script(out=self.good(), FAKE_APP_EXIT="3")
        self.assertEqual(done.returncode, 1)
        self.assertIn("could not redraw", done.stderr)
        self.assertTrue(self.snapshot.exists())

    def shipped(self, home, **scripts):
        """Run the real report over `home`. With no token to send it never opens a connection."""
        stubs = self.root / "bin"
        stubs.mkdir(exist_ok=True)
        for name in ("security", "claude", "codex", "agy"):
            (stubs / name).write_text(scripts.get(name, "#!/bin/sh\nexit 44\n"))
            (stubs / name).chmod(0o755)
        return self.run_script(report=SCRIPTS / "report_limits.py", HOME=str(home),
                               PATH=f"{stubs}{os.pathsep}{os.environ['PATH']}")

    def test_the_shipped_report_reaches_the_snapshot(self):
        home = self.root / "home"
        for account in (home, home / ".agy2"):
            (account / ".gemini" / "antigravity-cli").mkdir(parents=True)
        (home / ".claude2").mkdir()
        (home / ".claude2" / ".claude.json").write_text("{}")
        soon = datetime.datetime.now(datetime.timezone.utc)
        bucket = lambda window, left, hours: {
            "window": window, "remaining_fraction": left,
            "reset_time": (soon + datetime.timedelta(hours=hours)).isoformat()}
        usage = json.dumps({"status": "SUCCESS", "num_turns": 0, "command": {
            "name": "usage", "data": {"groups": [
                {"name": GEMINI, "buckets": [bucket("weekly", 0, 48), bucket("5h", 0.9, 3)]},
                {"name": OTHER, "buckets": [bucket("weekly", 0.25, 48)]}]}}})
        done = self.shipped(home, agy="#!/bin/sh\n"
                            'case "$1" in --version) echo 1.5.20 ;; *) cat <<\'E\'\n'
                            f"{usage}\nE\n;; esac\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        text = self.snapshot.read_text()
        sections = {s["title"]: s for s in json.loads(text)["sections"]}
        self.assertEqual(sections["agy"]["columns"], ["Gemini", "Claude/GPT"])
        self.assertEqual([(r["name"], [(c["percent"], c["uncertain"]) for c in r["cells"]])
                          for r in sections["agy"]["rows"]],
                         [("agy", [(100, False), (75, False)]), ("agy2", [(100, False), (75, False)])])
        claude = next(r for r in sections["Claude"]["rows"] if r["name"] == "claude2")
        self.assertTrue(claude["problem"])
        self.assertNotIn(str(home), text)

    def test_the_shipped_report_over_an_empty_home(self):
        home = self.root / "empty"
        home.mkdir()
        self.assertEqual(self.shipped(home).returncode, 0)
        self.assertEqual(json.loads(self.snapshot.read_text())["sections"], [])


if __name__ == "__main__":
    unittest.main()
