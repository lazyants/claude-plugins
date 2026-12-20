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

TITLES = {"claude": "Claude", "codex": "Codex", "agy": "agy"}
# Everything else `source` can say is the age of an on-disk cache.
LIVE_SOURCES = ("api", "live", "headers")
# Limits on one Claude model, in the two shapes Claude Code emits. The report's own table leaves
# them out and its JSON keeps them.
MODEL_SCOPED = ("weekly_scoped", "seven_day_")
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
    best = min(KINDS.index(r["kind"]) for r in read)
    read = [r for r in read if KINDS.index(r["kind"]) == best]
    full = [r for r in read if r["percent"] >= FULL]
    if full:
        return max(full, key=_resets)
    return max(read, key=lambda r: (r["percent"], _resets(r)))


def build_cell(records: list[dict]) -> dict | None:
    window = binding_window(records)
    if window is None:
        return None
    return {"percent": window["percent"], "resets_at": window["resets_at"],
            "uncertain": (window["source"] not in LIVE_SOURCES
                          or any(r["kind"] == "gap" for r in records))}


def _limits(profile: dict) -> tuple[dict[str, dict], list[dict]]:
    """An account's readable limits by column title, and the records of those that were not read."""
    families: dict[str, list[dict]] = {}
    for record in profile["records"]:
        if not record["family"].startswith(MODEL_SCOPED):
            families.setdefault(column_title(record["family"]), []).append(record)
    readable, unread = {}, []
    for title, records in families.items():
        cell = build_cell(records)
        if cell is None:
            unread += records
        else:
            readable[title] = cell
    return readable, unread


def build_section(vendor: str, profiles: list[dict]) -> dict:
    """One vendor's accounts. Cells are placed by the limit's NAME, never by its position.

    A vendor whose accounts each carry one limit needs no column names. Only a limit that was read
    opens a column: a malformed one is named after its place in the payload, and a column for that
    would push a real one out.
    """
    accounts = [(profile, *_limits(profile)) for profile in profiles]
    titles = list(dict.fromkeys(title for _, readable, _ in accounts for title in readable))
    single = all(len(readable) <= 1 for _, readable, _ in accounts)
    columns = [] if single else titles[:MAX_COLUMNS]
    rows = []
    for profile, readable, unread in accounts:
        problem = None
        if not readable:
            problem = (profile["diagnostic"]
                       or next((r["diagnostic"] for r in unread if r["diagnostic"]), "")
                       or "no limits reported")
        # A limit that failed to read is a question mark; one the account does not have is blank.
        absent = {"percent": None, "resets_at": None, "uncertain": True} if unread else None
        cells = (list(readable.values()) if single
                 else [readable.get(title, absent) for title in columns])
        rows.append({"name": account_name(vendor, profile["path"]), "problem": problem,
                     "cells": [] if problem else cells})
    return {"title": TITLES.get(vendor, vendor), "columns": columns,
            "more_columns": 0 if single else len(titles) - len(columns), "rows": rows}


def build_snapshot(report: dict) -> dict:
    """The widget's whole input. Carries account names, never a path."""
    vendors: dict[str, list[dict]] = {}
    for profile in report["profiles"]:
        vendors.setdefault(profile["vendor"], []).append(profile)
    return {"schema_version": SNAPSHOT_SCHEMA, "observed_at": report["observed_at"],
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
    if not isinstance(report, dict) or report.get("schema_version") != REPORT_SCHEMA:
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
        print(f"{stamp} kept the previous snapshot: {detail}", file=sys.stderr)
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
