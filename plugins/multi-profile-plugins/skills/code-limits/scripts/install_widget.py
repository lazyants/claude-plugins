#!/usr/bin/env python3
"""Build and install the macOS widget that shows this plugin's usage-limit report.

What it puts in place, all of it under the user's own account:

  ~/Applications/Code Limit.app                               the widget, built here from widget/
  ~/Library/LaunchAgents/de.lazy-ants.code-limit.refresh.plist
                                                              runs widget_refresh.py every 30
                                                              minutes, at login and on the button
  ~/Library/Application Support/code-limit/                   the snapshot, the request file, a log

The widget is compiled on this Mac with the Command Line Tools and signed ad hoc. No Apple
developer account is involved, and none could help: a signature that travels needs a paid one.

The sandbox. macOS loads a widget only if it is sandboxed. Two narrow exceptions let it read the
folder above and write one file in it, the request that asks launchd for a read.

The background run never sends the paid quota check: `--quota-probe` is refused here, and so is
everything else that starts with `--q`, because argparse would accept `--quota-p` for it.

Python 3.11+, standard library only. Ships mode 644 -- run it through `python3`.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.parsers.expat import ExpatError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from install_code_limit import REPORT_NAME, VERSION_CACHE_REFUSAL, in_version_cache  # noqa: E402
from widget_refresh import KEPT, SNAPSHOT_NAME  # noqa: E402

SCRIPTS = Path(__file__).resolve().parent
SOURCE = SCRIPTS.parent / "widget"
MANIFEST = SCRIPTS.parents[2] / ".claude-plugin" / "plugin.json"

APP_ID = "de.lazy-ants.code-limit"
WIDGET_ID = f"{APP_ID}.widget"
AGENT_ID = f"{APP_ID}.refresh"
APP_NAME = "Code Limit"
APP_EXECUTABLE = "CodeLimit"
# RefreshIntent's entry in widget/Metadata.appintents carries this module name.
WIDGET_MODULE = "CodeLimitWidget"
MINIMUM_MACOS = "14.0"
INTERVAL_SECONDS = 1800
REGISTER_SECONDS = 6

# Relative to the home directory, which is how a sandbox exception names a path.
STATE = "Library/Application Support/code-limit"
REQUEST = f"{STATE}/refresh-request"
LOG_NAME = "refresh.log"

# launchd starts a job with a bare PATH, and the report runs these by name.
TOOLS = ("python3", "claude", "codex", "agy", "node")
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
# Options of the report whose value is a path.
PATH_OPTIONS = ("--claude-profile", "--codex-home", "--exclude-profile")
FIRST_READ_SECONDS = 120


class InstallError(Exception):
    """A step failed. The message names the step and what the tool said."""


def on_macos() -> bool:
    return sys.platform == "darwin"


def run(step: str, *command: object) -> None:
    try:
        done = subprocess.run([str(part) for part in command], capture_output=True, text=True)
    except OSError as exc:
        raise InstallError(f"{step}: {exc}") from None
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip() or f"exit {done.returncode}"
        raise InstallError(f"{step}: {said}")


# --- build --------------------------------------------------------------------------------------


def info_plist(identifier: str, executable: str, version: str, kind: str, **extra) -> dict:
    return {"CFBundleIdentifier": identifier, "CFBundleExecutable": executable,
            "CFBundleName": APP_NAME, "CFBundleDisplayName": APP_NAME,
            "CFBundlePackageType": kind, "CFBundleInfoDictionaryVersion": "6.0",
            "CFBundleShortVersionString": version, "CFBundleVersion": version,
            "CFBundleSupportedPlatforms": ["MacOSX"],
            "LSMinimumSystemVersion": MINIMUM_MACOS, **extra}


ENTITLEMENTS = {
    "com.apple.security.app-sandbox": True,
    "com.apple.security.temporary-exception.files.home-relative-path.read-only": [f"/{STATE}/"],
    "com.apple.security.temporary-exception.files.home-relative-path.read-write": [f"/{REQUEST}"],
}


def build(into: Path) -> Path:
    """Compile and sign the app inside `into`. Returns the bundle."""
    version = json.loads(MANIFEST.read_text(encoding="utf-8"))["version"]
    target = f"{platform.machine()}-apple-macos{MINIMUM_MACOS}"
    app = into / f"{APP_NAME}.app"
    widget = app / "Contents" / "PlugIns" / f"{WIDGET_MODULE}.appex"
    for bundle in (app, widget):
        (bundle / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(
        info_plist(APP_ID, APP_EXECUTABLE, version, "APPL", LSUIElement=True)))
    (widget / "Contents" / "Info.plist").write_bytes(plistlib.dumps(
        info_plist(WIDGET_ID, WIDGET_MODULE, version, "XPC!",
                   NSExtension={"NSExtensionPointIdentifier": "com.apple.widgetkit-extension"})))
    shutil.copytree(SOURCE / "Metadata.appintents",
                    widget / "Contents" / "Resources" / "Metadata.appintents")

    swiftc = ("swiftc", "-O", "-parse-as-library", "-target", target)
    run("compile the widget", *swiftc, "-application-extension", "-module-name", WIDGET_MODULE,
        "-Xlinker", "-e", "-Xlinker", "_NSExtensionMain", SOURCE / "CodeLimitWidget.swift",
        "-o", widget / "Contents" / "MacOS" / WIDGET_MODULE)
    run("compile the app", *swiftc, SOURCE / "CodeLimitApp.swift",
        "-o", app / "Contents" / "MacOS" / APP_EXECUTABLE)

    with tempfile.NamedTemporaryFile(suffix=".entitlements") as entitlements:
        entitlements.write(plistlib.dumps(ENTITLEMENTS))
        entitlements.flush()
        run("sign the widget", "codesign", "--force", "--sign", "-",
            "--entitlements", entitlements.name, widget)
    run("sign the app", "codesign", "--force", "--sign", "-", app)
    run("verify the signature", "codesign", "--verify", "--deep", "--strict", app)
    return app


# --- install ------------------------------------------------------------------------------------


def refuse_foreign(app: Path) -> None:
    """Stop unless `app` is free or is a copy this installer built."""
    if not os.path.lexists(app):
        return
    try:
        if not app.is_symlink():
            info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
            if info.get("CFBundleIdentifier") == APP_ID:
                return
    except (OSError, ValueError, AttributeError, ExpatError):
        pass
    raise InstallError(f"{app} exists and is not this widget -- move it away first")


def swap_in(built: Path, app: Path) -> None:
    """Put the new bundle in place, and the old one back if that fails."""
    old = built.with_name("previous.app")
    if app.exists():
        os.rename(app, old)
    try:
        os.rename(built, app)
    except OSError:
        if old.exists():
            os.rename(old, app)
        raise


def agent_path() -> str:
    """The user's own PATH, in its order, cut down to the directories the tools come from."""
    used = {os.path.dirname(os.path.abspath(place))
            for place in map(shutil.which, TOOLS) if place}
    entries = map(os.path.abspath, os.environ.get("PATH", "").split(os.pathsep))
    mine = [entry for entry in entries if entry in used]
    return os.pathsep.join(dict.fromkeys([*mine, *SYSTEM_PATH]))


def check_python() -> None:
    """The `python3` the agent will find, not the one running this. Apple's own is too old."""
    try:
        run("look for python3", "/usr/bin/env", f"PATH={agent_path()}", "python3", "-c",
            "import sys; sys.exit(sys.version_info < (3, 11))")
    except InstallError:
        raise InstallError("the python3 on your PATH must be 3.11 or newer") from None


def pin_paths(args: list[str]) -> list[str]:
    """Make the report's path options absolute: launchd runs it from `/`, not from here."""
    pinned = []
    for index, arg in enumerate(args):
        option, equals, value = arg.partition("=")
        if equals and option in PATH_OPTIONS:
            arg = f"{option}={os.path.abspath(os.path.expanduser(value))}"
        elif index and args[index - 1] in PATH_OPTIONS:
            arg = os.path.abspath(os.path.expanduser(arg))
        pinned.append(arg)
    return pinned


def agent_plist(home: Path, app: Path, report: Path, report_args: list[str]) -> dict:
    state = home / STATE
    return {
        "Label": AGENT_ID,
        # So that Login Items names the widget rather than `env`.
        "AssociatedBundleIdentifiers": [APP_ID],
        "ProgramArguments": [
            "/usr/bin/env", "python3", str(SCRIPTS / "widget_refresh.py"),
            "--state", str(state), "--app", str(app / "Contents" / "MacOS" / APP_EXECUTABLE),
            "--report", str(report), "--", *report_args],
        "EnvironmentVariables": {"PATH": agent_path()},
        "RunAtLoad": True,
        "StartInterval": INTERVAL_SECONDS,
        "WatchPaths": [str(home / REQUEST)],
        "StandardErrorPath": str(state / LOG_NAME),
    }


def unload_agent() -> None:
    """Stop the agent if there is one, and wait until launchd has let go of it: `bootout` returns
    earlier than that, and a new agent of the same name is refused until then."""
    agent = f"gui/{os.getuid()}/{AGENT_ID}"
    for _ in range(20):
        subprocess.run(["launchctl", "bootout", agent], capture_output=True)
        if subprocess.run(["launchctl", "print", agent], capture_output=True).returncode != 0:
            return
        time.sleep(0.5)
    raise InstallError("launchd did not stop the old agent -- run this again")


def register(app: Path) -> None:
    """Opening the app is what makes macOS list its widget. A copy removed moments earlier can
    take the new entry with it a few seconds later, so look after that and open it again."""
    for _ in range(4):
        run("open the app", "open", "-g", app)
        time.sleep(REGISTER_SECONDS)
        listed = subprocess.run(["pluginkit", "-m", "-i", WIDGET_ID], capture_output=True, text=True)
        if WIDGET_ID in listed.stdout:
            return
    raise InstallError("macOS did not list the widget -- run this again")


def stop_old_widget(app: Path) -> None:
    """End the widget process of the copy just replaced. macOS keeps it running, asks it for every
    redraw and discards what it draws, so the widget would stay frozen for as long as it lives.
    macOS starts the new copy by itself. Exit 1 only says that none was running."""
    # By the path it was started from, which it keeps after the bundle is moved: a copy built with
    # --build-only has the same name.
    widget = app / "Contents" / "PlugIns" / f"{WIDGET_MODULE}.appex" / "Contents" / "MacOS"
    done = subprocess.run(["pkill", "-U", str(os.getuid()), "-f", f"^{re.escape(str(widget))}/"],
                          capture_output=True, text=True)
    if done.returncode > 1:
        raise InstallError(f"stop the old widget: {done.stderr.strip() or done.returncode}")


def first_read(state: Path, before: float) -> None:
    """Wait for the agent's own first run, the only test of what it can reach under launchd."""
    log = state / LOG_NAME
    for _ in range(FIRST_READ_SECONDS):
        if snapshot_time(state) != before:
            return
        said = log.read_text(encoding="utf-8", errors="replace").strip() if log.exists() else ""
        if KEPT in said:
            raise InstallError(f"installed, but the first read failed:\n{said}")
        time.sleep(1)
    raise InstallError(f"installed, but the first read has not finished; see {log}")


def snapshot_time(state: Path) -> float:
    try:
        return (state / SNAPSHOT_NAME).stat().st_mtime
    except OSError:
        return 0.0


def install(home: Path, app: Path, plist: Path, report: Path, report_args: list[str]) -> None:
    refuse_foreign(app)
    check_python()
    # argparse reads --help last, so this fails on a wrong argument and otherwise does nothing.
    run("check the report's arguments", sys.executable, report, *report_args, "--help")
    state = home / STATE
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    app.parent.mkdir(exist_ok=True)
    # Not in ~/Applications: macOS lists apps it sees there, and would list the unfinished one.
    with tempfile.TemporaryDirectory(dir=state, prefix="build-") as scratch:
        swap_in(build(Path(scratch)), app)
    # Before the request file is touched, here or by the app: the old agent would start a read.
    unload_agent()
    (home / REQUEST).touch()
    register(app)
    stop_old_widget(app)

    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps(agent_plist(home, app, report, report_args)))
    (state / LOG_NAME).unlink(missing_ok=True)
    before = snapshot_time(state)
    run("start the agent", "launchctl", "bootstrap", f"gui/{os.getuid()}", plist)
    first_read(state, before)


def uninstall(home: Path, app: Path, plist: Path) -> None:
    refuse_foreign(app)
    unload_agent()
    plist.unlink(missing_ok=True)
    if app.exists():
        shutil.rmtree(app)
    # Only the files this wrote. The directory goes too when nothing else is in it.
    for path in (home / STATE / SNAPSHOT_NAME, home / STATE / LOG_NAME, home / REQUEST):
        path.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        (home / STATE).rmdir()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build and install the macOS widget for this plugin's usage-limit report.")
    parser.add_argument("--report", type=Path, default=SCRIPTS / REPORT_NAME, metavar="PATH",
                        help="report_limits.py to run (default: the one beside this script)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--build-only", type=Path, metavar="DIR",
                      help="build and sign the app into DIR, install nothing")
    mode.add_argument("--uninstall", action="store_true", help="remove everything it installed")
    parser.add_argument("report_args", nargs="*", metavar="ARG",
                        help="arguments for the report, after -- (for example --vendor claude)")
    args = parser.parse_args(argv)

    home = Path.home()
    app = home / "Applications" / f"{APP_NAME}.app"
    plist = home / "Library" / "LaunchAgents" / f"{AGENT_ID}.plist"
    report = Path(os.path.abspath(args.report))
    try:
        if not on_macos():
            raise InstallError("widgets need macOS")
        if args.uninstall:
            uninstall(home, app, plist)
            print(f"Removed the widget. macOS keeps its empty sandbox folder,\n"
                  f"  {home}/Library/Containers/{WIDGET_ID}")
            return 0
        for tool in ("swiftc", "codesign"):
            if shutil.which(tool) is None:
                raise InstallError(f"{tool} is missing -- run `xcode-select --install` first")
        if args.build_only:
            args.build_only.mkdir(parents=True, exist_ok=True)
            print(build(args.build_only.resolve()))
            return 0
        for script in (SCRIPTS / REPORT_NAME, report.resolve()):
            if in_version_cache(script):
                print(VERSION_CACHE_REFUSAL.format(report=script), file=sys.stderr)
                return 1
        if not report.is_file():
            raise InstallError(f"{report} is not a file")
        if any(arg.startswith("--q") for arg in args.report_args):
            raise InstallError("the widget never sends the paid quota check -- drop the --quota "
                               "option")
        install(home, app, plist, report, pin_paths(args.report_args))
    except (InstallError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"Installed {app}\n"
          "The first read worked. The next ones run every 30 minutes.\n"
          "Add the widget: click the clock in the menu bar, then Edit Widgets, then Code Limit.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
