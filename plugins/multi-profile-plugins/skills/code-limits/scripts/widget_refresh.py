#!/usr/bin/env python3
"""Refresh the macOS widget: run the usage-limit report, write the widget's snapshot, redraw it.

The widget runs in a sandbox. It cannot start python3, read a profile or reach the Keychain, so a
LaunchAgent runs this script outside the sandbox and the widget only reads the file it leaves.

Every choice about WHICH figure to show is made here, where the suite can test it. The widget
draws what it is given and decides only what depends on the clock: how long until a reset, and
whether the snapshot is old.

A run that cannot read the report leaves the previous snapshot alone. The widget prints the age of
what it shows, so an old snapshot is visibly old; an empty one would say less.

Python 3.11+, standard library only. Ships mode 644 -- run it through `python3`.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPORT_SCHEMA = 1
SNAPSHOT_SCHEMA = 1
SNAPSHOT_NAME = "snapshot.json"
REPORT_TIMEOUT_SECONDS = 300
RELOAD_TIMEOUT_SECONDS = 30
KEPT = "kept the previous snapshot"  # install_widget.py looks for it in the log

TITLES = {"claude": "Claude", "codex": "Codex", "agy": "agy"}
# `--report` can name a report older than 1.10.0, whose other sources are ages of an on-disk cache.
LIVE_SOURCES = ("api", "live", "headers")
# Records that are no row of the report's own table, by how their family starts: limits on one Claude
# model, in the two shapes Claude Code emits, and a credit balance that could not be read.
NOT_SHOWN = ("weekly_scoped", "seven_day_", "credits")
# What the report calls a record too malformed to say which limit it is: its place in the payload.
UNNAMED = re.compile(r"\w+\[\d+\]")
# Which reading describes the account NOW, best first. A window that already ended keeps its last
# percentage, so it must never outrank one that is open.
KINDS = ("current", "stale", "inactive")
# The point where the printed figure rounds to 100%.
FULL = 99.5
MAX_COLUMNS = 2
NO_RESET = datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)


class Unreadable(Exception):
    """The report gave nothing a snapshot could be built from."""


def account_name(vendor: str, path: str) -> str:
    """The name the report prints for an account, without the leading dot.

    An agy account is a HOME: its path ends in `.gemini/antigravity-cli` for every account, and
    the report calls the user's own one `agy` and an alternate by its `~/.agy*` directory.
    """
    place = Path(path)
    if vendor == "agy":
        place = place.parent.parent
        if not place.name.startswith(".agy"):
            return "agy"
    return place.name.lstrip(".")


def column_title(family: str) -> str:
    """`Claude and GPT models` -> `Claude/GPT`: the widget has room for about ten characters."""
    title = re.sub(r" (\(flat\)|models)$", "", family, flags=re.IGNORECASE)
    return title.replace(" and ", "/")


def widget_time(value: str) -> str:
    """The one timestamp format the widget parses: whole seconds and a UTC offset."""
    moment = datetime.datetime.fromisoformat(value)
    return moment.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")


def _resets(record: dict) -> datetime.datetime:
    """When the window ends. An unknown end counts as the latest: nothing promises it is sooner."""
    value = record["resets_at"]
    return datetime.datetime.fromisoformat(value) if value else NO_RESET


def binding_window(records: list[dict]) -> dict | None:
    """The one window that limits the account now, or None when no window was read.

    Two full windows both block the account, so the one that ends LAST says when it is usable.
    """
    read = [r for r in records if r["kind"] in KINDS and r["percent"] is not None]
    if not read:
        return None
    best = min((r["kind"] for r in read), key=KINDS.index)
    read = [r for r in read if r["kind"] == best]
    full = [r for r in read if r["percent"] >= FULL]
    if full:
        return max(full, key=_resets)
    return max(read, key=lambda r: (r["percent"], _resets(r)))


def build_cell(records: list[dict]) -> dict:
    """One limit of one account. `percent` is None when none of its windows was read."""
    window = binding_window(records)
    if window is None:
        return {"percent": None, "resets_at": None, "uncertain": True}
    # Codex may send a used window without a reset time, and the report calls that one inactive.
    # It did not win over an open window, but it may still be what stops the account.
    doubtful = any(r["kind"] == "gap"
                   or (r["kind"] == "inactive" and 0 < r["percent"] >= window["percent"])
                   for r in records if r is not window)
    resets = window["resets_at"]
    return {"percent": window["percent"], "resets_at": resets and widget_time(resets),
            "uncertain": doubtful or window["source"] not in LIVE_SOURCES}


def account_limits(profile: dict) -> dict[str, dict]:
    """An account's cells by limit name.

    An unnamed record is no column, but the account is not fully read, so its other cells say so.
    """
    families: dict[str, list[dict]] = {}
    for record in profile["records"]:
        if not record["family"].startswith(NOT_SHOWN):
            families.setdefault(column_title(record["family"]), []).append(record)
    cells = {title: build_cell(records) for title, records in families.items()
             if not UNNAMED.fullmatch(title)}
    if len(cells) < len(families):
        for cell in cells.values():
            cell["uncertain"] = True
    return cells


def reset_vouchers(profile: dict) -> list[dict] | None:
    """The account's one-shot resets, or None when the report has no count for it. A reset for one
    model is left out, as that model's limit is. The widget adds them up itself, because one can
    lapse between two reads."""
    vouchers = profile.get("reset_vouchers")  # absent from a report older than 1.11.0
    if vouchers and sum(v["count"] for v in vouchers) > sys.maxsize:
        return None  # Swift could not read it, and would refuse the whole snapshot
    return vouchers and [{"count": v["count"],
                          "expires_at": v["expires_at"] and widget_time(v["expires_at"])}
                         for v in vouchers if not v["model_only"]]


def build_section(vendor: str, profiles: list[dict]) -> dict:
    """One vendor's accounts. Cells are placed by the limit's NAME, never by its position.

    A vendor whose accounts each have one limit needs no column names, except agy: its accounts
    have two, so a lone figure there must say which one it is. An account with nothing readable
    shows its problem instead of cells, and opens no column.
    """
    rows, accounts = [], []
    for profile in profiles:
        cells = account_limits(profile)
        problem = None
        if all(cell["percent"] is None for cell in cells.values()):
            cells = {}
            problem = (profile["diagnostic"]
                       or next((r["diagnostic"] for r in profile["records"] if r["diagnostic"]), "")
                       or "no limits reported")
        accounts.append(cells)
        rows.append({"name": account_name(vendor, profile["path"]), "problem": problem,
                     "resets": reset_vouchers(profile)})
    single = all(len(cells) <= 1 for cells in accounts) and vendor != "agy"
    titles = [] if single else list(dict.fromkeys(title for cells in accounts for title in cells))
    columns = titles[:MAX_COLUMNS]
    for row, cells in zip(rows, accounts):
        row["cells"] = (list(cells.values()) if single or row["problem"]
                        else [cells.get(title) for title in columns])
        if cells and not any(row["cells"]):
            row.update(problem="limits do not fit", cells=[])
    return {"title": TITLES.get(vendor, vendor), "columns": columns,
            "more_columns": len(titles) - len(columns), "rows": rows}


def build_snapshot(report: dict) -> dict:
    """The widget's whole input. Carries account names, never a path."""
    vendors: dict[str, list[dict]] = {}
    for profile in report["profiles"]:
        vendors.setdefault(profile["vendor"], []).append(profile)
    return {"schema_version": SNAPSHOT_SCHEMA, "observed_at": widget_time(report["observed_at"]),
            "sections": [build_section(vendor, profiles)
                         for vendor, profiles in vendors.items()]}


def read_report(script: str, extra: list[str]) -> dict:
    """The report's JSON. Exit 1 is ordinary -- one account could not be read -- so only what it
    printed decides."""
    try:
        done = subprocess.run([sys.executable, script, "--json", *extra], stdout=subprocess.PIPE,
                              stdin=subprocess.DEVNULL, timeout=REPORT_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unreadable(f"the report did not run: {exc}") from None
    try:
        report = json.loads(done.stdout)
    except ValueError:
        raise Unreadable(f"the report printed no JSON (exit {done.returncode})") from None
    if not (isinstance(report, dict) and report.get("schema_version") == REPORT_SCHEMA
            and isinstance(report.get("profiles"), list)):
        raise Unreadable("the report's JSON is not the version this script reads")
    return report


def write_snapshot(state: Path, snapshot: dict) -> None:
    """In one step: the widget may read at any moment."""
    handle, temporary = tempfile.mkstemp(dir=state, prefix=f".{SNAPSHOT_NAME}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(snapshot, stream)
        os.replace(temporary, state / SNAPSHOT_NAME)
    except BaseException:
        os.unlink(temporary)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh the code-limit widget's snapshot.")
    parser.add_argument("--state", required=True, type=Path, help="directory of the snapshot")
    parser.add_argument("--app", required=True, help="the widget app's executable")
    parser.add_argument("--report", required=True, help="path of report_limits.py")
    parser.add_argument("report_args", nargs="*", metavar="ARG",
                        help="arguments for the report, after --")
    args = parser.parse_args(argv)

    stamp = datetime.datetime.now().isoformat(timespec="seconds")
    try:
        snapshot = build_snapshot(read_report(args.report, args.report_args))
    except (Unreadable, KeyError, TypeError, ValueError, AttributeError) as exc:
        detail = exc if isinstance(exc, Unreadable) else f"unexpected report: {exc!r}"
        print(f"{stamp} {KEPT}: {detail}", file=sys.stderr)
        return 1
    write_snapshot(args.state, snapshot)
    try:
        subprocess.run([args.app, "--reload"], check=True, timeout=RELOAD_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"{stamp} wrote the snapshot but could not redraw the widget: {exc}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
