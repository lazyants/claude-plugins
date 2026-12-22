#!/usr/bin/env python3
"""Drive report_limits.py as a subprocess against fixture profiles, homes and a stub app-server.

Every case runs the SCRIPT, not its helpers, so a short-circuit added ahead of a check or a wiring
line deleted from main() has to show up here. Every subprocess that runs the script has
`http.client.HTTPSConnection` stubbed by a `sitecustomize.py` planted on its `PYTHONPATH` (see
`stub_network`) -- required now that the script reads Claude Code live FIRST by default, so a
fixture planting a valid token would otherwise reach the real api.anthropic.com on every run. A
few cases (22/23/35 and the 21d/21f/21h keychain fallbacks) still import the module and substitute
its connection class directly: what they assert on is the EXACT bytes handed to the class -- a
header value, an exact request count -- and the subprocess-visible stub deliberately logs only a
host/method/path/bearer-present line, never anything an unauthorized reader could use, so only an
in-process substitution can see more than that.

The Codex stub is an executable named `codex` on a fixture PATH. Production code therefore needs no
test hook at all, and CI never needs the real binary.

Dependency-free: run it with `python3 report_limits.test.py`.
"""
from __future__ import annotations

import ast
import datetime
import difflib
import hashlib
import json
import os
import pty
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "skills/code-limits/scripts/report_limits.py"
)

# 48 characters, so three disjoint 12-character slices sit at 0, 18 and 36.
SENTINEL_TOKEN = "sk-live-MUSTNEVERBEPRINTED-ACCESS-TOKEN-DEADBEEF"
SENTINEL_KEYCHAIN = "kc-MUSTNEVERBEPRINTED-KEYCHAIN-SECRET-CAFEBABE00"
SENTINELS = (SENTINEL_TOKEN, SENTINEL_KEYCHAIN)
# The oracle is finite and its bound is stated rather than implied: a printer that keeps at least
# 12 characters from either end, or from the middle, is caught. One that keeps fewer than 12 from
# every region is not. "No substring of any length" is unsatisfiable at one character.
SLICE_LEN = 12


def slices_of(secret: str) -> list[str]:
    return [secret[0:SLICE_LEN], secret[18:18 + SLICE_LEN], secret[-SLICE_LEN:]]


failures: list[str] = []
checks = 0
# Every `[token]` the script printed anywhere in this run. Collected from real output, so it can
# actually disagree with the enum -- unlike a set intersected with the enum, which cannot.
RENDERED_TOKENS: set[str] = set()


def check(name: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    if not condition:
        if detail:
            # Indented: an unindented report puts the script's own lines at column 0 under
            # "FAIL (n):", which reads as a pass to a grep and to a reader.
            body = "\n".join(f"      {line}" for line in detail.splitlines())
            failures.append(f"{name}:\n{body}")
        else:
            failures.append(name)


def assert_no_secret(name: str, *streams: str) -> None:
    blob = "\n".join(streams)
    for secret in SENTINELS:
        check(f"{name}: whole sentinel absent", secret not in blob)
        for index, piece in enumerate(slices_of(secret)):
            check(f"{name}: sentinel slice {index} absent", piece not in blob,
                  f"slice {piece!r} appeared in output")


# --- fixtures ---------------------------------------------------------------------------------

STUB_SECURITY = '''#!/usr/bin/env python3
"""Stand-in for macOS `security`. Never touches a real keychain, and leaves a marker proving so."""
import os, sys

marker = os.environ.get("STUB_SECURITY_MARKER")
if marker:
    with open(marker, "a", encoding="utf-8") as handle:
        print(" ".join(sys.argv[1:]), file=handle)
payload = os.environ.get("STUB_SECURITY_PAYLOAD")
if keychain := os.environ.get("STUB_KEYCHAIN_FILE"):
    with open(keychain) as handle:
        payload = handle.read()
if payload is not None:          # the SUCCESS path; absent, this stub denies as before
    sys.stdout.write(payload)
    sys.exit(0)
sys.exit(int(os.environ.get("STUB_SECURITY_RC", "1")))
'''

STUB_CLAUDE = '''#!/usr/bin/env python3
"""Stand-in for version queries and the optional interactive login refresh."""
import os, sys

marker = os.environ.get("STUB_CLAUDE_MARKER")
if marker:
    with open(marker, "a", encoding="utf-8") as handle:
        print(" ".join(sys.argv[1:]), file=handle)
if not sys.argv[1:]:
    import json, time
    from pathlib import Path
    profile = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
    with open(os.environ["STUB_STARTS"], "a") as log:
        log.write(json.dumps([str(profile), os.getcwd(), os.isatty(0), os.isatty(1),
                              "CLAUDE_CONFIG_DIR" in os.environ,
                              "CLAUDE_CODE_OAUTH_TOKEN" in os.environ]) + "\\n")
    print("PRIVATE-SESSION-TEXT", flush=True)
    if os.environ.get("STUB_REFRESH") == "success":
        store = Path(os.environ.get("STUB_KEYCHAIN_FILE", profile / ".credentials.json"))
        store.write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "updated", "expiresAt": int(time.time() + 300) * 1000}}))
        time.sleep(30)  # real Claude waits for input
    sys.exit(0)
sys.stdout.write(os.environ.get("STUB_CLAUDE_VERSION_OUT", "2.1.295 (Claude Code)") + "\\n")
sys.stdout.flush()
sys.exit(int(os.environ.get("STUB_CLAUDE_VERSION_RC", "0")))
'''

STUB_AGY = '''#!/usr/bin/env python3
"""Stand-in for the Antigravity CLI: answers --version and the /usage print-mode read."""
import json, os, sys, time

record = os.environ.get("STUB_AGY_RECORD")
if record:
    with open(record, "a", encoding="utf-8") as handle:
        print(json.dumps({"argv": sys.argv[1:], "home": os.environ.get("HOME"),
                          "no_update": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE"),
                          "file_token": os.environ.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")}),
              file=handle)
# Per-account behaviour is keyed by HOME, which is how agy itself tells accounts apart.
home = os.environ.get("HOME", "")
mode = json.loads(os.environ.get("STUB_AGY_MODES", "{}")).get(
    home, os.environ.get("STUB_AGY_MODE", "ok"))
if sys.argv[1:] == ["--version"]:
    if mode == "version-fail":
        sys.exit(1)
    sys.stdout.write(os.environ.get("STUB_AGY_VERSION", "1.5.20") + "\\n")
    sys.exit(0)
# Whatever agy prints on stderr is never the report's to repeat; a sentinel rides along on it.
sys.stderr.write("diagnostic noise " + os.environ.get("STUB_AGY_STDERR", "") + "\\n")
sys.stderr.flush()
if mode == "signed-out":
    sys.stderr.write("Authentication required. Please visit the URL to log in:\\n")
    sys.stderr.flush()
    time.sleep(60)
    sys.exit(1)
if mode == "silent":
    time.sleep(60)
    sys.exit(0)
if mode == "garbage":
    sys.stdout.write("Gemini Models\\tWeekly Limit Remaining\\t63%\\n")
    sys.exit(0)
sys.stdout.write(json.dumps(json.loads(os.environ.get("STUB_AGY_REPLIES", "{}")).get(home))
                 if home in json.loads(os.environ.get("STUB_AGY_REPLIES", "{}"))
                 else os.environ.get("STUB_AGY_REPLY", "{}"))
sys.exit(0)
'''

STUB_CODEX = '''#!/usr/bin/env python3
"""Stand-in for `codex app-server`: records what it was sent, replies as the mode dictates."""
import json, os, sys

record = os.environ["STUB_RECORD"]
mode = os.environ.get("STUB_MODE", "ok")
with open(record, "w", encoding="utf-8") as handle:
    json.dump({"argv": sys.argv, "env": dict(os.environ)}, handle)
if "STUB_CODEX_CALLS" in os.environ:
    with open(os.environ["STUB_CODEX_CALLS"], "a", encoding="utf-8") as handle:
        handle.write(os.environ["CODEX_HOME"] + "\\n")

transcript = os.environ["STUB_TRANSCRIPT"]
if mode == "nonzero-exit":
    sys.exit(3)
if mode == "flood":
    while True:
        sys.stdout.write("x" * 65536)     # no newline, ever, and no end
        sys.stdout.flush()
if mode == "silent":
    for _ in range(3):
        if not sys.stdin.readline():
            break
    while True:                       # started, never answers
        import time; time.sleep(1)

lines = []
for _ in range(3):
    line = sys.stdin.readline()
    if not line:
        break
    lines.append(line.strip())
with open(transcript, "w", encoding="utf-8") as handle:
    handle.write("\\n".join(lines))

if mode == "eof":
    sys.exit(0)
if mode == "error-reply":
    print(json.dumps({"jsonrpc": "2.0", "id": 2, "error": {"code": -1, "message": "no"}}))
elif mode == "rate-limit-error":
    print(json.dumps({"jsonrpc": "2.0", "id": 2, "error": json.loads(os.environ["STUB_RESULT"])}))
elif mode == "wrong-id":
    print(json.dumps({"jsonrpc": "2.0", "id": 99, "result": {}}))
else:
    print(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}))
    leaked = ""
    home = os.environ.get("CODEX_HOME", "")
    if home and os.path.exists(os.path.join(home, "auth.json")):
        with open(os.path.join(home, "auth.json"), encoding="utf-8") as handle:
            leaked = json.load(handle).get("token", "")
    print(json.dumps({"jsonrpc": "2.0", "method": "log/line", "params": {"text": leaked}}))
    sys.stderr.write("child stderr carrying " + leaked + "\\n")
    print(json.dumps({"jsonrpc": "2.0", "id": 2, "result": json.loads(os.environ["STUB_RESULT"])}))
sys.stdout.flush()
sys.exit(0)
'''

SITECUSTOMIZE = '''"""Stub http.client.HTTPSConnection for every Python interpreter this suite spawns.

Loaded automatically at interpreter start via PYTHONPATH -- before report_limits.py binds its own
module-level `HTTPSConnection = http.client.HTTPSConnection` alias, so the alias already names
this stub. That is what keeps a subprocess run of the script off the real api.anthropic.com now
that it reads Claude Code live FIRST by default: a fixture planting a valid token would otherwise
authenticate for real. A request is answered from STUB_HTTPS_STATUS/STUB_HTTPS_BODY when both are
set; otherwise it raises OSError, which the script reads as `http-error` without a socket ever
being opened. The `security` and `codex` fixture stubs are themselves Python interpreters that
inherit this same PYTHONPATH, so they load this module too and append their own argv[0] to the
same marker -- matching on the exact report-script path is what keeps one of THEM from satisfying
the marker check.
"""
import http.client
import json
import os
import sys


class _StubHTTPSResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        return self._body


class _StubHTTPSConnection:
    def __init__(self, host, timeout=None, **kwargs):
        self._host = host

    def request(self, method, path, body=None, headers=None):
        # Each synthetic fixture token can carry its own simulated reply. Never log the token.
        self._reply = None
        for key, value in (headers or {}).items():
            if key.lower() == "authorization" and value.startswith("Bearer fixture-"):
                self._reply = bytes.fromhex(value.removeprefix("Bearer fixture-"))
        # Nothing derived from the bearer -- only whether one was sent.
        bearer_present = any(
            str(name).lower() == "authorization" and str(value).startswith("Bearer ")
            for name, value in (headers or {}).items())
        # The User-Agent carries no secret, and the backend's eligibility answer depends on it.
        user_agent = next((str(value) for name, value in (headers or {}).items()
                           if str(name).lower() == "user-agent"), None)
        log_path = os.environ.get("STUB_HTTPS_LOG")
        if log_path:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"host": self._host, "method": method, "path": path,
                                         "bearer_present": bearer_present,
                                         "user_agent": user_agent}) + "\\n")

    def getresponse(self):
        status = os.environ.get("STUB_HTTPS_STATUS")
        if status is None and self._reply is not None:
            return _StubHTTPSResponse(200, self._reply)
        if status is None:
            raise OSError("stub: no live answer configured -- refusing the real network")
        body = os.environ.get("STUB_HTTPS_BODY", "").encode("utf-8")
        return _StubHTTPSResponse(int(status), body)

    def close(self):
        pass


http.client.HTTPSConnection = _StubHTTPSConnection

_marker = os.environ.get("STUB_HTTPS_LOADED")
if _marker:
    with open(_marker, "a", encoding="utf-8") as _handle:
        _handle.write(sys.argv[0] + "\\n")
'''


def stub_network(root: Path, env: dict) -> tuple[Path, Path]:
    """Install the HTTPS stub for one subprocess; return its (marker, log) paths, both FRESH.

    Applied to every subprocess that runs the report script -- `run()` below and the pty-driven
    colour case are the only two spawn sites (`grep -n 'subprocess.run\\|Popen'` finds no others;
    the `R.subprocess.run`/`R.HTTPSConnection` substitutions elsewhere are in-process). Without
    this, a fixture that plants a valid sentinel bearer reaches api.anthropic.com for real on
    every default-mode run, because the script now reads Claude Code live for every candidate.

    MARKER holds one argv[0] line per Python interpreter that loaded the stub; the caller checks
    that the report script's own path is among them. LOG holds one JSON line per HTTPS request
    the stub was asked to make. Both are unlinked before the spawn so a case reading them after
    `run()` sees only its OWN invocation, not an earlier call's leftovers from a shared root.
    """
    sitedir = root / "sitecustomize"
    site_file = sitedir / "sitecustomize.py"
    if not site_file.exists():
        sitedir.mkdir(parents=True, exist_ok=True)
        site_file.write_text(SITECUSTOMIZE, encoding="utf-8")
    marker = root / "https-loaded.txt"
    log = root / "https-log.jsonl"
    for path in (marker, log):
        path.unlink(missing_ok=True)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(sitedir) + (os.pathsep + existing if existing else "")
    env["STUB_HTTPS_LOADED"] = str(marker)
    env["STUB_HTTPS_LOG"] = str(log)
    return marker, log


def require_stub_loaded(marker_lines: list[str], argv: list) -> None:
    """Raise LOUDLY if the report script's own interpreter did not load the HTTPS stub.

    Not a `check()`: a `check()` failure is recorded and the suite carries on running every case
    after it, each one a further subprocess that may -- unstubbed -- reach the real
    api.anthropic.com. This is the one place that would happen, so it stops the run outright
    rather than let a broken stub burn through the rest of the suite silently offline or not.
    """
    if str(SCRIPT) not in marker_lines:
        raise RuntimeError(
            f"the HTTPS stub did not load in the report script's own interpreter for "
            f"{argv!r} -- marker held {marker_lines!r}")


def voucher_band(stdout: str) -> list[str]:
    """The rows of the RESET VOUCHERS band, which is a block above the table rather than a row
    inside it. Parsed structurally -- a row is keyed by its HOME, so there is no per-row label to
    grep for, and slicing the band is the only way to read a count without matching a percentage
    somewhere else on the page."""
    lines = stdout.splitlines()
    for index, line in enumerate(lines):
        # Matched on containment, not on a prefix: with --color=always the heading opens with an
        # escape, and a prefix test would silently find no band at all -- which reads exactly
        # like a report that printed none.
        if "RESET VOUCHERS" in line:
            rows = []
            for row in lines[index + 1:]:
                if not row.strip():
                    break
                rows.append(row.strip())
            return rows
    return []


def pool_rows(stdout: str) -> list[tuple[str, str, str]]:
    """(where, pool, whole line) per row of the pool table, read STRUCTURALLY.

    A row whose candidate repeats the row above prints a blank WHERE cell, so `line.split()[0]`
    is the candidate on some rows and the POOL on others -- a test that indexes into the split
    reads the wrong column on exactly the rows the grouping exists for. The candidate is carried
    down here the same way the eye carries it.
    """
    lines = stdout.splitlines()
    for index, line in enumerate(lines):
        if "\u2500\u2500" not in line:
            continue
        head = lines[index - 1]
        where_at, pool_at = head.index("WHERE"), head.index("POOL")
        rows, carried = [], ""
        for row in lines[index + 1:]:
            if not row.strip():
                break
            where = row[where_at:pool_at].strip() or carried
            carried = where
            rows.append((where, row[pool_at:].split()[0], row))
        return rows
    return []


def voucher_rows(stdout: str, where: str | None = None) -> list[str]:
    """The band's voucher rows only. The credits balance shares the block and is keyed by POOL
    rather than by home, so its fields sit one column across -- reading a count off it would be
    reading the wrong row entirely."""
    return [row for row in voucher_band(stdout) if not row.startswith("credits")
            and (where is None or row.split()[0] == where)]


def iso(delta_hours: float) -> str:
    when = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=delta_hours)
    return when.isoformat()


def epoch(delta_hours: float) -> int:
    when = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=delta_hours)
    return int(when.timestamp())


def now_ms(delta_hours: float = 0.0) -> int:
    when = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=delta_hours)
    return int(when.timestamp() * 1000)


def make_claude(root: Path, name: str, blob, token: bool = True) -> Path:
    profile = root / name
    profile.mkdir(parents=True, exist_ok=True)
    if blob is not None:
        (profile / ".claude.json").write_text(json.dumps(blob), encoding="utf-8")
    # Planted in every profile: the script reads this file LIVE by default now, for every
    # candidate, not only under --live.
    #
    # `token=False` withholds it for a fixture that wants to pin the NO-CREDENTIAL path
    # specifically (keychain-denied, offline). It is no longer what keeps this suite off the
    # real network -- `run()`'s HTTPS stub (`stub_network`) does that for every subprocess now,
    # by design, because withholding a token from every fixture that does not need one would
    # leave the credentialed path this report exists to exercise untested.
    if token:
        (profile / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": SENTINEL_TOKEN, "expiresAt": now_ms(24)}
        }), encoding="utf-8")
    return profile


def make_live(root: Path, name: str, *, entries=None, flat=None) -> Path:
    """Give each live stub its own response, even for simultaneous reads of same-name profiles."""
    profile = make_claude(root, name, {}, token=False)
    payload = {"limits": entries} if entries is not None else flat
    token = "fixture-" + json.dumps(payload).encode().hex()
    (profile / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": token, "expiresAt": now_ms(24)}}))
    return profile


UNSET = object()


def cached(entries, fetched_ms=UNSET):
    """Disk decoy for tests that must never report a cached figure."""
    return {"cachedUsageUtilization": {
        "fetchedAtMs": now_ms(-1) if fetched_ms is UNSET else fetched_ms,
        "utilization": {"limits": entries},
    }}


def entry(kind: Any = "weekly_all", percent: Any = 42, resets: Any = None,
          active: Any = True, scope: Any = None):
    out = {"kind": kind, "percent": percent, "is_active": active,
           "resets_at": iso(48) if resets is None else resets}
    if scope is not None:
        out["scope"] = scope
    return out


def make_codex_home(root: Path, name: str) -> Path:
    home = root / name
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text('model = "x"\n', encoding="utf-8")
    (home / "auth.json").write_text(json.dumps({"token": SENTINEL_KEYCHAIN}), encoding="utf-8")
    return home


def install_stub(root: Path) -> Path:
    bindir = root / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    for name, body in (("codex", STUB_CODEX), ("security", STUB_SECURITY),
                       ("claude", STUB_CLAUDE), ("agy", STUB_AGY)):
        # A stub with a syntax error exits non-zero, which is exactly what the failure it stands
        # in for looks like. Compile it here so a broken fixture cannot pass as a real result.
        compile(body, f"<stub {name}>", "exec")
        stub = bindir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)
    return bindir


DEFAULT_RESULT = {
    "rateLimits": {
        "limitId": "codex",
        "primary": {"usedPercent": 54, "windowDurationMins": 10080, "resetsAt": epoch(72)},
        "secondary": None,
        "credits": {"hasCredits": True, "unlimited": False, "balance": "347.89"},
    },
    "rateLimitsByLimitId": {
        "codex": {
            "limitId": "codex",
            "primary": {"usedPercent": 54, "windowDurationMins": 10080, "resetsAt": epoch(72)},
        },
        "codex_bengalfox": {
            "limitId": "codex_bengalfox",
            "primary": {"usedPercent": 3, "windowDurationMins": 300, "resetsAt": epoch(4)},
            "secondary": {"usedPercent": 7, "windowDurationMins": 10080, "resetsAt": epoch(96)},
        },
        # One pool whose two windows share a duration: this is the shape the slot suffix exists
        # for, and equal durations across DIFFERENT limit ids do not exercise it.
        "codex_twin": {
            "limitId": "codex_twin",
            "primary": {"usedPercent": 11, "windowDurationMins": 300, "resetsAt": epoch(2)},
            "secondary": {"usedPercent": 22, "windowDurationMins": 300, "resetsAt": epoch(5)},
        },
    },
    "rateLimitResetCredits": {"availableCount": 1, "credits": [{"id": "x"}]},
}


def run(args, root: Any = None, stub_mode="ok", stub_result=None, timeout=90,
        extra_env: Any = None, cwd: Any = None, https_status: Any = None,
        https_body: Any = None):
    env = dict(os.environ)
    env.pop("HTTPS_PROXY", None)
    env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)   # set inside a second account's agy session
    env.pop("CODE_LIMITS_CLAUDE_REFRESH_DIR", None)
    env.pop("CODE_LIMITS_CLAUDE_REFRESH_PROFILES", None)
    # Confine discovery. Without this, a case that passes no explicit candidate falls back to the
    # real home directory, reads the operator's own profiles, and spawns the real app-server
    # against their live Codex homes -- a suite that measures the machine instead of the fixture.
    if root is None:
        root = Path(tempfile.mkdtemp())
    root = Path(root)
    sandbox = root / "home"
    sandbox.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(sandbox)
    if extra_env:
        env.update(extra_env)
    # ALWAYS, not only when a case supplies a root. A case that omitted it inherited the real
    # PATH, so a keychain fallback reached the operator's own `security` and could prompt them
    # from what reads as a nominal fixture test.
    bindir = install_stub(root)
    record = root / "stub-record.json"
    transcript = root / "stub-transcript.txt"
    env["PATH"] = f"{bindir}{os.pathsep}{env['PATH']}"
    env["STUB_RECORD"] = str(record)
    env["STUB_TRANSCRIPT"] = str(transcript)
    env["STUB_MODE"] = stub_mode
    env["STUB_RESULT"] = json.dumps(DEFAULT_RESULT if stub_result is None else stub_result)
    env["STUB_SECURITY_MARKER"] = str(root / "security-called.txt")
    claude_marker = root / "claude-called.txt"
    claude_marker.unlink(missing_ok=True)  # a shared root must show only THIS invocation
    env["STUB_CLAUDE_MARKER"] = str(claude_marker)
    # ALSO always, and for the same reason as the PATH stub above: the script now reads Claude
    # live FIRST in default mode, so any fixture planting a valid token would otherwise reach
    # api.anthropic.com for real. Leaving STUB_HTTPS_STATUS unset (the default here) makes the
    # stub raise, which the script reads as `http-error` -- the same answer an offline machine
    # gets, and no socket is ever opened either way.
    https_marker, https_log = stub_network(root, env)
    if https_status is not None:
        env["STUB_HTTPS_STATUS"] = str(https_status)
    if https_body is not None:
        env["STUB_HTTPS_BODY"] = https_body
    done = subprocess.run([sys.executable, str(SCRIPT)] + args, capture_output=True, text=True,
                          env=env, timeout=timeout, cwd=None if cwd is None else str(cwd))
    # Attached rather than returned as extra tuple elements, so the ~90 existing
    # `done, record, transcript = run(...)` call sites need no change.
    done.https_marker = (https_marker.read_text(encoding="utf-8").splitlines()
                         if https_marker.exists() else [])
    done.https_requests = ([json.loads(line) for line in
                            https_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                           if https_log.exists() else [])
    done.claude_calls = (claude_marker.read_text(encoding="utf-8").splitlines()
                         if claude_marker.exists() else [])
    require_stub_loaded(done.https_marker, [sys.executable, str(SCRIPT)] + args)
    RENDERED_TOKENS.update(re.findall(r"\[([a-z-]+)\]", done.stdout))
    return done, record, transcript


# --- cases ------------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)

    # 1 / 3 / 4 -- what the module may and may not name.
    source = SCRIPT.read_text(encoding="utf-8")
    check("1 no method parameter is taken anywhere",
          "def send(" not in source and "method:" not in source and "method=" not in source,
          "a function takes a method as data")
    # Structural, not a substring pin. Every `"method"` value in the module must be a string
    # LITERAL, and the set of those literals must be exactly the three read-only messages. The
    # old check asserted three constant NAMES were present, which stayed true for a mutant
    # adding `def _dynamic_rpc(operation): return {"method": operation}` beside them.
    method_values = [
        value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values)
        if isinstance(key, ast.Constant) and key.value == "method"
    ]
    check("1 every RPC method is a literal, never an expression",
          bool(method_values) and all(isinstance(v, ast.Constant) and isinstance(v.value, str)
                                      for v in method_values),
          str([ast.dump(v)[:70] for v in method_values]))
    check("1 the only methods the module can name are the three read-only ones",
          sorted(v.value for v in method_values
                 if isinstance(v, ast.Constant) and isinstance(v.value, str))
          == ["account/rateLimits/read", "initialize", "initialized"],
          str([ast.dump(v)[:70] for v in method_values]))
    check("3 the redeeming method is not spelled",
          "account/rateLimitResetCredit/consume" not in source)
    for word in ("consume", "redeem"):
        # Whole-identifier match: the prose may say "redeem one in the Codex TUI".
        offenders = [n for n, line in enumerate(source.splitlines(), 1)
                     if f"{word}(" in line or f".{word}" in line or f"\"{word}\"" in line]
        check(f"3 no `{word}` call or literal", not offenders, f"lines {offenders}")
    check("4 the SAFE plural field is present and printable",
          "rateLimitResetCredits" in source and "availableCount" in source,
          "a grep so broad it forbids correct code would have removed these")

    # 5 / 6 -- a window whose reset has passed, and per-row freshness.
    stale_root = root / "stale"
    make_live(stale_root, ".claude9", entries=[entry(resets=iso(-5), percent=67)])
    done, _, _ = run(["--claude-profile", str(stale_root / ".claude9"),
                      "--codex-home", str(stale_root / ".nope")])
    check("5 past reset renders stale-after-reset", "stale-after-reset" in done.stdout, done.stdout)
    check("5 the stale percentage is labelled as the previous window",
          "is the PREVIOUS window" in done.stdout and "67%" in done.stdout, done.stdout)
    # The CELL carries the caveat, not a heading above a block of rows: a window whose reset has
    # passed renders its own `... ago`, which is the whole reason the figure beside it is the
    # previous one. Without that the row reads exactly like a current one.
    row = [ln for ln in done.stdout.splitlines() if "67%" in ln]
    check("5 it is not presented as a current row",
          len(row) == 1 and "ago" in row[0], str(row))
    check("6 the live row names the API", bool(row) and row[0].endswith(" api"), str(row))

    # 7 / 8 / 9 -- subscription flags cannot explain a network failure.
    empty = root / "states"
    empty.mkdir(exist_ok=True)
    clean_codex = make_codex_home(empty, ".codexClean")
    make_claude(empty, ".claudeA", {})                                     # no flag at all
    make_claude(empty, ".claudeB", {"hasAvailableSubscription": False})    # flag says no
    make_claude(empty, ".claudeC", {"hasAvailableSubscription": True})     # flag says yes
    done, _, _ = run(["--claude-profile", str(empty / ".claudeA"),
                      "--claude-profile", str(empty / ".claudeB"),
                      "--claude-profile", str(empty / ".claudeC"),
                      "--codex-home", str(clean_codex)], root=empty)
    check("7 network failure is a gap", done.returncode == 1, done.stdout)
    check("8 the flag never renames the absence", "[no-subscription]" not in done.stdout, done.stdout)
    check("9 all three profiles report the same live failure",
          done.stdout.count("[http-error]") == 3, done.stdout)
    check("7/8 and each profile is named in the warnings",
          done.stdout.count("NOT checked -- http-error") == 3, done.stdout)

    # 10 / 11 -- the two container shapes.
    shapes = root / "shapes"
    make_live(shapes, ".claudeD", entries=[
        entry(kind="weekly_scoped", percent=19,
              scope={"model": {"id": None, "display_name": "Fable"}, "surface": None}),
    ])
    make_live(shapes, ".claudeE", flat={
        "five_hour": {"utilization": 11, "resets_at": iso(3)},
        "seven_day": {"utilization": 22, "resets_at": iso(50)},
    })
    done, _, _ = run(["--claude-profile", str(shapes / ".claudeD"),
                      "--claude-profile", str(shapes / ".claudeE"),
                      "--codex-home", str(shapes / ".nope")])
    # `.claudeD` carries NOTHING BUT the scoped pool this report is told to hide -- not a shape
    # the vendor produces, since `session` and `weekly_all` ship beside it. Putting it back was a
    # substitution like any other: the report would print the pool it was told to hide and call
    # the run clean. It gaps instead, visibly.
    check("10 a profile whose only entry is the hidden pool gaps",
          ".claudeD [response-malformed]" in done.stdout, done.stdout)
    check("10 and the hidden pool is not put back on the page",
          "Fable" not in done.stdout and "19%" not in done.stdout, done.stdout)
    flat = [ln for ln in done.stdout.splitlines() if ".claudeE" in ln and "(flat)" in ln]
    check("11 the flat fallback says which container shape answered",
          len(flat) == 1, str(flat))
    check("11 and reports both of its windows on that one row",
          bool(flat) and "11%" in flat[0] and "22%" in flat[0], str(flat))

    # 12 -- container table: shapes that must gap BEFORE any record is formed.
    for label, blob, diagnostic in (
        ("limits null", {"limits": None}, "response-malformed"),
        ("limits is an object", {"limits": {}}, "payload-malformed"),
        ("utilization not an object", {"utilization": []}, "response-malformed"),
        ("zero recognised records", {}, "response-malformed"),
        ("response not an object", [], "response-malformed"),
    ):
        box = root / f"c-{abs(hash(label))}"
        prof = make_claude(box, ".claudeX", {})
        done, _, _ = run(["--vendor", "claude", "--claude-profile", str(prof)], root=box,
                         https_status=200, https_body=json.dumps(blob))
        check(f"12 container {label} -> {diagnostic}",
              f".claudeX [{diagnostic}]" in done.stdout, done.stdout)
        check(f"12 container {label} -> the CLAUDE candidate is what gapped",
              done.returncode == 1 and ".claudeX" in done.stdout.split("warnings")[-1], done.stdout)

    # 13 -- scalar table. The last two rows pin TZ, and that is not incidental: whether a
    # timestamp at the edge of the range can be rendered depends on the SIGN of the local UTC
    # offset, so an unpinned fixture tests the runner rather than the code. The max stamp
    # overflows only east of Greenwich and the min stamp only west of it -- on a UTC runner both
    # render cleanly, which is how the first version of this passed locally (CET) and went red in
    # CI. POSIX offset strings are used rather than zone names so no tzdata is required.
    for label, bad, env in (
        ("percent null", entry(percent=None), None),
        ("percent is a bool", entry(percent=True), None),
        ("percent out of range", entry(percent=140), None),
        ("percent is a string", entry(percent="42"), None),
        ("resets_at unparseable", entry(resets="not-a-date"), None),
        ("resets_at naive", entry(resets="2026-08-27T03:00:00"), None),
        ("is_active is truthy not bool", entry(active=1), None),
        ("kind is not a string", entry(kind=7), None),
        ("kind has a control character", entry(kind="week\x01ly"), None),
        ("a max resets_at east of Greenwich cannot be rendered",
         entry(resets="9999-12-31T23:59:59+00:00"), {"TZ": "XXX-14"}),
        ("a min resets_at west of Greenwich cannot be rendered",
         entry(resets="0001-01-01T00:00:00+00:00"), {"TZ": "XXX+12"}),
    ):
        box = root / f"s-{abs(hash(label))}"
        make_live(box, ".claudeY", entries=[bad])
        done, _, _ = run(["--claude-profile", str(box / ".claudeY"),
                          "--codex-home", str(box / ".nope")], extra_env=env)
        check(f"13 scalar {label} -> field-malformed", "[field-malformed]" in done.stdout,
              done.stdout)
        check(f"13 scalar {label} -> the CLAUDE candidate is what gapped",
              ".claudeY" in done.stdout.split("warnings")[-1], done.stdout)

    for label, ms in (("fetchedAtMs null", None), ("fetchedAtMs bool", True),
                      ("fetchedAtMs negative", -5)):
        box = root / f"f-{abs(hash(label))}"
        prof = make_claude(box, ".claudeZ", cached(entries=[entry(percent=92)], fetched_ms=ms))
        done, _, _ = run(["--vendor", "claude", "--claude-profile", str(prof)], root=box)
        check(f"13 {label} cannot change a live gap", done.returncode == 1 and
              ".claudeZ [http-error]" in done.stdout and "92%" not in done.stdout, done.stdout)

    # 14 -- a mixed candidate keeps its valid row AND gaps the candidate.
    #
    # The Codex home here is a WORKING stub rather than a missing path, and that is the point of
    # the case: an earlier draft pointed it at `.nope`, so the run exited 1 because CODEX gapped
    # while the Claude candidate quietly reported. The assertion passed for the wrong reason, and
    # a mutant that dropped record-gap aggregation entirely survived it. The only gap this run may
    # contain is the one under test.
    mixed = root / "mixed"
    mixed.mkdir(exist_ok=True)
    mixed_codex = make_codex_home(mixed, ".codexOK")
    make_live(mixed, ".claudeM", entries=[
        entry(kind="weekly_all", percent=46),
        entry(kind="session", percent=None),
    ])
    done, _, _ = run(["--claude-profile", str(mixed / ".claudeM"),
                      "--codex-home", str(mixed_codex)], root=mixed)
    check("14 the malformed record is named", "[field-malformed]" in done.stdout, done.stdout)
    check("14 the VALID row survives beside it", "46%" in done.stdout, done.stdout)
    check("14 the Codex side of this run is clean, so exit 1 can only come from the mix",
          "appserver" not in done.stdout and "candidate-unreadable" not in done.stdout,
          done.stdout)
    check("14 the malformed record gaps its CANDIDATE", done.returncode == 1,
          f"rc={done.returncode}\n{done.stdout}")
    check("14 the warning names the mixed profile",
          ".claudeM" in done.stdout.split("warnings")[-1], done.stdout)

    # 15 / 16 -- discovery.
    unread = root / "unread"
    make_live(unread, ".claudeU", entries=[entry()])
    done, _, _ = run(["--claude-profile", str(unread / ".claudeU" / ".claude.json"),
                      "--codex-home", str(unread / ".nope")])
    check("15 a non-directory candidate is candidate-unreadable",
          "[candidate-unreadable]" in done.stdout, done.stdout)
    check("15 and it gaps the run", done.returncode == 1, f"rc={done.returncode}")

    # 15b -- DISCOVERY, not an explicit argument: a profile directory the process cannot look
    # into must become a gap. `Path.is_dir()`/`.exists()` answer False for a permission error from
    # 3.14, so a truth test drops it silently on exactly the interpreter CI pins.
    if os.geteuid() != 0:  # root bypasses the mode bits, so the case would prove nothing
        blocked_root = root / "blocked"
        blocked_home = blocked_root / "home"
        blocked_home.mkdir(parents=True, exist_ok=True)
        make_codex_home(blocked_home, ".codexClean")
        shut = blocked_home / ".claudeShut"
        shut.mkdir(exist_ok=True)
        (shut / ".claude.json").write_text("{}", encoding="utf-8")
        shut.chmod(0o000)
        try:
            done, _, _ = run([], root=blocked_root)
            check("15b an unreadable discovered profile is candidate-unreadable",
                  "[candidate-unreadable]" in done.stdout, done.stdout)
            check("15b it does not vanish before the ledger",
                  ".claudeShut" in done.stdout, done.stdout)
            check("15b and it gaps the run", done.returncode == 1, f"rc={done.returncode}")
        finally:
            shut.chmod(0o700)

    # N2 -- os.stat on the CANDIDATE ITSELF fails (a self-referential symlink is ELOOP, not
    # ENOENT), which is the branch a mode-0 directory never reaches.
    loop_root = root / "loop"
    loop_home = loop_root / "home"
    loop_home.mkdir(parents=True, exist_ok=True)
    make_codex_home(loop_home, ".codexClean")
    os.symlink(".claudeLoop", str(loop_home / ".claudeLoop"))
    done, _, _ = run([], root=loop_root)
    check("15c a candidate os.stat cannot resolve is candidate-unreadable",
          "[candidate-unreadable]" in done.stdout, done.stdout)
    check("15c it is named rather than dropped", ".claudeLoop" in done.stdout, done.stdout)
    check("15c and it gaps the run", done.returncode == 1, f"rc={done.returncode}")

    # A credential file is sufficient for discovery.
    cred_root = root / "credonly"
    cred_home = cred_root / "home"
    cred_home.mkdir(parents=True, exist_ok=True)
    make_codex_home(cred_home, ".codexClean")
    cred_profile = cred_home / ".claudeCredOnly"
    cred_profile.mkdir(exist_ok=True)
    (cred_profile / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_TOKEN, "expiresAt": now_ms(24)}}),
        encoding="utf-8")
    done, _, _ = run([], root=cred_root)
    check("16b a credentials-only profile is discovered",
          ".claudeCredOnly" in done.stdout, done.stdout)
    check("16b the live failure is reported", ".claudeCredOnly [http-error]" in done.stdout,
          done.stdout)
    assert_no_secret("16b credentials-only discovery", done.stdout, done.stderr)

    bare = root / "bare"
    bare.mkdir()
    done, _, _ = run([], root=bare, timeout=90)
    check("16 zero candidates for a vendor says so", "no candidates found" in done.stdout,
          done.stdout)
    tail = done.stdout.split("warnings")[-1]
    check("16 both vendors report it", "Claude Code:" in tail and "Codex:" in tail, done.stdout)
    check("16 and it gaps the run rather than exiting clean", done.returncode == 1,
          f"rc={done.returncode}")

    # 17 / 18 / 19 / 20 -- Codex.
    codex_root = root / "codex"
    codex_root.mkdir()
    home = make_codex_home(codex_root, ".codexT")
    done, record, transcript = run(["--claude-profile", str(codex_root / ".nope"),
                                    "--codex-home", str(home)], root=codex_root)
    pools = {pool: line for where, pool, line in pool_rows(done.stdout) if where == ".codexT"}
    # `rateLimitsByLimitId` enumerates pools a person at a terminal is not asking about -- a
    # model-specific one and a reserve. Only the pool the top-level `rateLimits` names answers
    # "how much can I still use here", and that is the one the report shows.
    check("18 only the pool the CLI spends from is shown", set(pools) == {"codex"}, str(pools))
    check("18 and the pools beside it are not on the page",
          "codex_bengalfox" not in done.stdout and "codex_twin" not in done.stdout, done.stdout)

    def pointed_at(limit_id):
        result = dict(DEFAULT_RESULT,
                      rateLimits=dict(DEFAULT_RESULT["rateLimits"], limitId=limit_id))
        run_done, _, _ = run(["--claude-profile", str(codex_root / ".nope"),
                              "--codex-home", str(home)], root=codex_root, stub_result=result)
        return run_done, {pool: line for where, pool, line in pool_rows(run_done.stdout)
                          if where == ".codexT"}

    spark, pools_5h = pointed_at("codex_bengalfox")
    header = [ln for ln in spark.stdout.splitlines() if "SOURCE" in ln][0]
    check("18 the 300-minute window is labelled 5h", "5H" in header, repr(header))
    check("18 and the pool's 5h figure sits under it, its weekly one after",
          "codex_bengalfox" in pools_5h
          and pools_5h["codex_bengalfox"].index("3%") < pools_5h["codex_bengalfox"].index("7%"),
          str(pools_5h))
    # The UNIT, not merely the presence. Read as milliseconds, epoch(72) lands in January 1970
    # and every future window renders `stale-after-reset` -- a KNOWN_ABSENT-adjacent state that
    # exits 0 and prints no warning, so every other assertion in this file stays green.
    check("18 a FUTURE codex reset renders as a current row, not a stale one",
          "[stale-after-reset]" not in done.stdout, done.stdout)
    expected_day = (datetime.datetime.now(datetime.timezone.utc)
                    + datetime.timedelta(hours=72)).astimezone().strftime("%d %b")
    # Relative now. A SECONDS epoch read as milliseconds lands ~55 000 years out and a
    # milliseconds epoch read as seconds lands in 1970, so a plausible three-day span is what
    # pins the unit -- more directly than the calendar date it used to print.
    check("18 and its reset lands in the present, which is what pins the epoch unit",
          "in 2d 23h" in done.stdout or "in 3d 00h" in done.stdout, done.stdout)
    _twin, pools_twin = pointed_at("codex_twin")
    check("18 two windows of ONE pool sharing a duration carry their slot",
          {"codex_twin(primary)", "codex_twin(secondary)"} <= set(pools_twin),
          str(sorted(pools_twin)))
    # A pointer the MAP does not hold is answered by the TOP-LEVEL object, which carries that
    # same pool's windows -- returning the whole map there dropped the only pool the operator
    # asked about and printed the others instead, on a run that exited 0.
    _named, pools_named = pointed_at("codex_absent")
    check("18 a pointer the map lacks is answered by the top-level pool",
          set(pools_named) == {"codex_absent"}, str(sorted(pools_named)))
    check("18 and that pool carries the top-level figure, not another pool's",
          "54%" in "".join(pools_named.values()), str(pools_named))

    # A selector that resolves to NEITHER a mapped pool nor a windowed top-level object gaps the
    # home. Every substitute tried here printed a reserve or a model-specific pool in the place
    # the operator reads their terminal quota, and exited 0 doing it.
    windowless, _, _ = run(["--claude-profile", str(codex_root / ".nope"),
                            "--codex-home", str(home)], root=codex_root,
                           stub_result=dict(DEFAULT_RESULT,
                                            rateLimits={"limitId": "codex_absent"}))
    pools_kept = {pool for where, pool, _l in pool_rows(windowless.stdout) if where == ".codexT"}
    check("18 a selector that resolves to nothing shows no usage pool at all",
          pools_kept == {"rateLimits"}, str(sorted(pools_kept)))
    check("18 it gaps rather than substituting another pool",
          "[payload-malformed]" in windowless.stdout and windowless.returncode == 1,
          f"rc={windowless.returncode}\n{windowless.stdout}")
    check("18 and names no other pool on the page",
          "codex_bengalfox" not in windowless.stdout, windowless.stdout)
    # One unreadable thing may not suppress its siblings: the voucher count was never part of
    # the question "which pool does the CLI spend from", and is still perfectly readable.
    vouchers_kept = [row for row in voucher_rows(windowless.stdout) if ".codexT" in row]
    check("18 while the voucher count beside it survives the gap",
          len(vouchers_kept) == 1 and vouchers_kept[0].split()[1] == "1", str(vouchers_kept))
    # The count itself, not merely the label: "1" occurs in every percentage on the page, so
    # `"1" in stdout` would stay green for any count the script chose to print.
    coupon_rows = voucher_rows(done.stdout)
    check("4 exactly one voucher row is printed", len(coupon_rows) == 1, done.stdout)
    check("4 and it carries the fixture's own count",
          bool(coupon_rows) and coupon_rows[0].split()[1] == "1", str(coupon_rows))
    check("4 the credit balance is printed", "347.89" in done.stdout, done.stdout)
    check("2 the transcript is exactly the three allowed messages, in order",
          [json.loads(line).get("method") for line in
           transcript.read_text(encoding="utf-8").splitlines() if line.strip()]
          == ["initialize", "initialized", "account/rateLimits/read"],
          transcript.read_text(encoding="utf-8"))
    assert_no_secret("25 codex run", done.stdout, done.stderr,
                     json.dumps(json.loads(record.read_text(encoding="utf-8"))))

    done, _, _ = run(["--claude-profile", str(codex_root / ".nope"),
                      "--codex-home", str(home)], root=codex_root,
                     stub_result={"rateLimits": {"limitId": "codex", "primary": {
                         "usedPercent": 5, "windowDurationMins": 10080, "resetsAt": epoch(-3)}}})
    check("17 a codex window past its reset is not current",
          "stale-after-reset" in done.stdout, done.stdout)

    ok_claude = make_live(codex_root, ".claudeClean", entries=[entry()])
    for mode, expect in (("error-reply", "appserver-protocol-error"),
                         ("wrong-id", "appserver-protocol-error"),
                         ("eof", "appserver-protocol-error"),
                         ("nonzero-exit", "appserver-")):
        done, _, _ = run(["--claude-profile", str(ok_claude),
                          "--codex-home", str(home)], root=codex_root, stub_mode=mode)
        check(f"19 app-server {mode} -> gap", expect in done.stdout, done.stdout)
        check(f"19 app-server {mode} -> exit 1", done.returncode == 1, f"rc={done.returncode}")
        check(f"19 app-server {mode}: the Claude side stayed clean and visible",
              "42%" in done.stdout and ".claudeClean" not in done.stdout.split("warnings")[-1],
              done.stdout)

    for label, status, code, expect in (
        ("revoked token", "401 Unauthorized", "token_revoked", "codex-token-revoked"),
        ("other 401", "401 Unauthorized", "other_error", "appserver-protocol-error"),
        ("other status", "503 Service Unavailable", "token_revoked", "appserver-protocol-error"),
    ):
        error = {"code": -32603, "message": f"HTTP {status}: "
                 + json.dumps({"error": {"code": code, "message": SENTINEL_TOKEN}})}
        done, _, _ = run(["--vendor", "codex", "--codex-home", str(home)],
                         root=codex_root, stub_mode="rate-limit-error", stub_result=error)
        check(f"19 Codex rate-limit reply with {label} -> {expect}",
              done.returncode == 1 and f"[{expect}]" in done.stdout, done.stdout)
        check(f"19 Codex login hint applies to the revoked token only ({label})",
              ("codex login" in done.stdout) == (expect == "codex-token-revoked"),
              done.stdout)
        assert_no_secret(f"19 Codex rate-limit reply with {label}", done.stdout, done.stderr)
        if expect == "codex-token-revoked":
            machine, _, _ = run(["--vendor", "codex", "--codex-home", str(home), "--json"],
                                 root=codex_root, stub_mode="rate-limit-error", stub_result=error)
            profile = json.loads(machine.stdout)["profiles"][0]
            check("19 Codex --json: revoked token is a gap with the fixed diagnostic",
                  machine.returncode == 1 and profile["state"] == "gap"
                  and profile["diagnostic"] == expect, machine.stdout)
            assert_no_secret("19 Codex --json: revoked token reply", machine.stdout, machine.stderr)

    for label, result in (
        ("no rateLimits at all", {"rateLimitsByLimitId": {}}),
        ("usedPercent is a bool", {"rateLimits": {"limitId": "codex", "primary": {
            "usedPercent": True, "windowDurationMins": 10080, "resetsAt": epoch(3)}}}),
        ("availableCount is a bool", {
            "rateLimits": {"limitId": "codex", "primary": {
                "usedPercent": 5, "windowDurationMins": 10080, "resetsAt": epoch(3)}},
            "rateLimitResetCredits": {"availableCount": True}}),
    ):
        done, _, _ = run(["--claude-profile", str(ok_claude),
                          "--codex-home", str(home)], root=codex_root, stub_result=result)
        check(f"19 codex payload {label} -> exit 1", done.returncode == 1, done.stdout)
        check(f"19 codex payload {label}: the Claude row survives", "42%" in done.stdout,
              done.stdout)

    # N7 -- a child that streams without a newline must not be buffered without bound.
    done, _, _ = run(["--claude-profile", str(codex_root / ".claudeClean"),
                      "--codex-home", str(home)], root=codex_root, stub_mode="flood", timeout=180,
                     extra_env={"CODE_LIMITS_APPSERVER_TIMEOUT": "3"})
    # The CODE matters, not merely that it gapped: without the size cap this run reaches the
    # deadline instead and answers appserver-failed, which is a different defect being masked.
    # The deadline is deliberately short. The cap is reached in milliseconds either way, but the
    # UNCAPPED run buffers for the whole deadline, and a long one lets the parent exhaust memory
    # first -- which ends the child, reads as EOF, and answers appserver-protocol-error after
    # all. That would make this assertion pass for the wrong reason, on some machines only.
    check("19 a newline-free flood is refused by the size cap, not by the deadline",
          "[appserver-protocol-error]" in done.stdout
          and "[appserver-failed]" not in done.stdout, done.stdout)
    check("19 the flood still gaps the run", done.returncode == 1, f"rc={done.returncode}")

    # N4 -- a malformed OPTIONAL field must not discard the valid windows beside it.
    done, _, _ = run(["--claude-profile", str(codex_root / ".claudeClean"),
                      "--codex-home", str(home)], root=codex_root, stub_result={
        "rateLimits": {"limitId": "codex",
                       "primary": {"usedPercent": 61, "windowDurationMins": 10080,
                                   "resetsAt": epoch(50)},
                       "credits": {"hasCredits": True, "balance": "not-a-number"}}})
    check("19 a malformed credits balance gaps only itself", "61%" in done.stdout, done.stdout)
    check("19 and the malformed record is named", "[field-malformed]" in done.stdout, done.stdout)
    check("19 and the candidate still gaps", done.returncode == 1, f"rc={done.returncode}")

    # 20 -- a child that starts and never answers must not hold up the rest of the run.
    twin = make_codex_home(codex_root, ".codexU")
    done, _, _ = run(["--claude-profile", str(codex_root / ".nope"),
                      "--codex-home", str(home), "--codex-home", str(twin)],
                     root=codex_root, stub_mode="silent",
                     extra_env={"CODE_LIMITS_APPSERVER_TIMEOUT": "3"}, timeout=60)
    check("20 a silent child expires into appserver-failed",
          "[appserver-failed]" in done.stdout, done.stdout)
    check("20 the run still exits, and gaps", done.returncode == 1, f"rc={done.returncode}")
    check("20 the SECOND home is still reported despite the first stalling",
          done.stdout.count("[appserver-failed]") == 2, done.stdout)

    # 21 -- --live with no reachable token gaps that profile and never falls back to the cache.
    live_root = root / "live"
    profile = make_claude(live_root, ".claudeL", cached(entries=[entry(percent=88)]))
    (profile / ".credentials.json").unlink()
    live_codex = make_codex_home(live_root, ".codexClean")
    done, _, _ = run(["--live", "--claude-profile", str(profile),
                      "--codex-home", str(live_codex)], root=live_root)
    check("21 a missing token gaps the profile",
          "[token-absent]" in done.stdout or "[keychain-denied]" in done.stdout, done.stdout)
    check("21 it does NOT silently fall back to the cache", "88%" not in done.stdout, done.stdout)
    check("21 and the run gaps", done.returncode == 1, f"rc={done.returncode}")
    check("21 the gap is the Claude profile, not the Codex home",
          ".claudeL" in done.stdout.split("warnings")[-1]
          and ".codexClean" not in done.stdout.split("warnings")[-1], done.stdout)
    marker = live_root / "security-called.txt"
    check("21 the FIXTURE security ran -- proved by a marker the host binary cannot write",
          marker.exists() and "find-generic-password" in marker.read_text(encoding="utf-8"),
          marker.read_text(encoding="utf-8") if marker.exists() else "no marker written")
    check("21 the keychain failure maps to a closed code",
          "[keychain-denied]" in done.stdout, done.stdout)

# --- 26 - 31: the round-3 findings, each in a confined root ------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)

    # 26 -- one non-object entry must gap ITSELF, not its valid siblings. A container pass ahead
    # of the per-record loop rejected the whole candidate and lost every valid pool with it.
    mixed = root / "mixed"
    # A valid entry on EITHER side of the malformed one. With the only valid entry first, a
    # `break` after appending the gap row leaves this case green while later siblings vanish.
    make_live(mixed, ".claudeM",
                entries=[entry(percent=42), "not-an-object", entry(percent=63)])
    done, _, _ = run(["--claude-profile", str(mixed / ".claudeM"),
                      "--codex-home", str(make_codex_home(mixed, ".codexClean"))], root=mixed)
    # Counted in the report BODY: the warning now quotes the gapped row verbatim, so counting
    # the whole of stdout would see the same diagnostic twice and say nothing about the rows.
    body = done.stdout.split("warnings")[0]
    check("26 the malformed entry gaps under its own index",
          "limits[1]" in body and body.count("[payload-malformed]") == 1, done.stdout)
    check("26 the warning quotes the gapped row rather than inventing a token",
          "limits[1] [payload-malformed]" in done.stdout.split("warnings")[-1], done.stdout)
    check("26 the VALID sibling before it still reports", "42%" in done.stdout, done.stdout)
    check("26 the VALID sibling AFTER it still reports", "63%" in done.stdout, done.stdout)
    check("26 the run gaps", done.returncode == 1, f"rc={done.returncode}")
    check("26 and it is the Claude profile the warning names",
          ".claudeM" in done.stdout.split("warnings")[-1], done.stdout)

    # 27 -- the subscription flag is not a field this report reads, so NOTHING it can hold
    # changes the answer to an absent cache. It used to: a boolean false renamed the absence
    # `no-subscription` and every other type gapped the profile as schema drift -- two verdicts
    # about billing, from a key measured false on live Max 20x accounts.
    for index, junk in enumerate((False, True, "false", 0, 1, None, [], {})):
        drift = root / f"drift{index}"
        make_claude(drift, ".claudeS", {"hasAvailableSubscription": junk})
        done, _, _ = run(["--claude-profile", str(drift / ".claudeS"),
                          "--codex-home", str(make_codex_home(drift, ".codexClean"))], root=drift)
        check(f"27 flag {junk!r} preserves the live error",
              ".claudeS [http-error]" in done.stdout, done.stdout)
        check(f"27 flag {junk!r} claims nothing about a subscription",
              "[no-subscription]" not in done.stdout and "[field-malformed]" not in done.stdout,
              done.stdout)
        check(f"27 flag {junk!r} gaps -- neither source answered", done.returncode == 1,
              f"rc={done.returncode}")

    # 28 -- the coupon count is one of the things this report exists to print, so a response that
    # omits the container has not answered the question and must not print nothing and pass.
    nocoupon = root / "nocoupon"
    make_live(nocoupon, ".claudeOK", entries=[entry()])
    done, _, _ = run(["--claude-profile", str(nocoupon / ".claudeOK"),
                      "--codex-home", str(make_codex_home(nocoupon, ".codexN"))], root=nocoupon,
                     stub_result={"rateLimits": {"limitId": "codex", "primary": {
                         "usedPercent": 61, "windowDurationMins": 10080, "resetsAt": epoch(30)}}})
    # The vendor's schema makes this container optional AND nullable, so its absence is the
    # backend declining to answer -- reported as a known absence, never gapped. What must still
    # gap is a container the schema does NOT allow, which is the second half below.
    check("28 an omitted voucher container is reported as a known absence, not a gap",
          any("not reported" in row for row in voucher_rows(done.stdout, ".codexN")), done.stdout)
    check("28 it is not a silent omission either -- the row is printed",
          len(voucher_rows(done.stdout, ".codexN")) == 1,
          str(voucher_band(done.stdout)))
    check("28 the usage window beside it still reports", "61%" in done.stdout, done.stdout)
    check("28 and the run stays clean", done.returncode == 0,
          f"rc={done.returncode}\n{done.stdout}")

    # 28b -- the shape the schema forbids. availableCount is `required` and an integer, so a
    # present container without it is drift and must gap.
    done, _, _ = run(["--claude-profile", str(nocoupon / ".claudeOK"),
                      "--codex-home", str(make_codex_home(nocoupon, ".codexBad"))],
                     root=nocoupon,
                     stub_result={"rateLimits": {"limitId": "codex", "primary": {
                         "usedPercent": 61, "windowDurationMins": 10080, "resetsAt": epoch(30)}},
                         "rateLimitResetCredits": {"notTheCount": 1}})
    check("28b a present container missing its required count gaps",
          "reset vouchers" in done.stdout and "[field-malformed]" in done.stdout, done.stdout)
    check("28b the run exits 1", done.returncode == 1, f"rc={done.returncode}")
    check("28b the warning names the Codex home, not the clean Claude profile",
          ".codexBad" in done.stdout.split("warnings")[-1]
          and ".claudeOK" not in done.stdout.split("warnings")[-1], done.stdout)

    # 29 -- an escaped lone surrogate survives json.loads and raises only when something ENCODES
    # it, which happens in the renderer, outside the per-candidate handler.
    surrogate = root / "surrogate"
    # Both ends of the range: rejecting only U+D800 left the other 2 047 code points live.
    make_live(surrogate, ".claudeU",
                entries=[entry(percent=42), entry(kind="\ud800weekly"),
                                entry(kind="weekly\udfff")])
    done, _, _ = run(["--claude-profile", str(surrogate / ".claudeU"),
                      "--codex-home", str(make_codex_home(surrogate, ".codexClean"))],
                     root=surrogate)
    check("29 the surrogate label gaps its own record",
          "limits[1]" in done.stdout and "[field-malformed]" in done.stdout, done.stdout)
    # Counted in the BODY: the warning quotes each gapped row verbatim, so a whole-stdout
    # count sees every diagnostic twice and stops saying anything about the rows.
    surr_body = done.stdout.split("warnings")[0]
    check("29 the OTHER end of the surrogate range gaps too",
          "limits[2]" in surr_body and surr_body.count("[field-malformed]") == 2, done.stdout)
    check("29 the valid sibling still reports", "42%" in done.stdout, done.stdout)
    check("29 no traceback escaped to stderr", "Traceback" not in done.stderr, done.stderr)

    # 30 -- under an ascii stdout an unencodable character raises out of print(), past every
    # per-candidate handler, ending the run with no warnings at all. The DIRECTORY name is the
    # half that _text cannot cover: it is not a vendor field and not this script's to validate,
    # so only the stream configuration can carry it. Both halves are in this one fixture.
    narrow = root / "narrow"
    make_live(narrow, ".claudeW\u00e9", entries=[entry()])
    # The vendor string is a Codex pool NAME, which is what the pool column prints now that the
    # model-scoped Claude pool is not laid out at all.
    done, _, _ = run(["--claude-profile", str(narrow / ".claudeW\u00e9"),
                      "--codex-home", str(make_codex_home(narrow, ".codexClean"))],
                     root=narrow, extra_env={"PYTHONIOENCODING": "ascii"},
                     stub_result={"rateLimits": {"limitId": "codex"},
                                  "rateLimitsByLimitId": {"codex": {
                                      "limitId": "codex", "limitName": "Fabl\u00e9",
                                      "primary": {"usedPercent": 19,
                                                  "windowDurationMins": 10080,
                                                  "resetsAt": epoch(48)}}},
                                  "rateLimitResetCredits": {"availableCount": 0}})
    check("30 an ascii stdout does not abort the report",
          "UnicodeEncodeError" not in done.stderr and "Traceback" not in done.stderr, done.stderr)
    check("30 the vendor field is escaped rather than lost",
          "Fabl\\xe9" in done.stdout, done.stdout)
    check("30 the profile DIRECTORY name is escaped rather than aborting the report",
          ".claudeW\\xe9" in done.stdout, done.stdout)
    check("30 and the run is otherwise clean", done.returncode == 0,
          f"rc={done.returncode}\n{done.stdout}\n{done.stderr}")

    # 31 -- a credential file that EXISTS but cannot be read must not read as absent. Path.exists()
    # answers False for a permission failure from 3.14, so testing for the file first falls
    # through to the keychain and reports a DIFFERENT credential's pool as this profile's.
    if os.geteuid() != 0:                 # root bypasses the permission bits this case needs
        locked = root / "locked"
        prof = make_claude(locked, ".claudeP", cached(entries=[entry(percent=77)]))
        clean = make_codex_home(locked, ".codexClean")
        prof.chmod(0o000)
        try:
            done, _, _ = run(["--live", "--claude-profile", str(prof),
                              "--codex-home", str(clean)], root=locked)
        finally:
            prof.chmod(0o700)
        marker = locked / "security-called.txt"
        check("31 an unreadable credential file gaps the profile",
              "[candidate-unreadable]" in done.stdout, done.stdout)
        check("31 it never falls back to the keychain -- the fixture security left no marker",
              not marker.exists(),
              marker.read_text(encoding="utf-8") if marker.exists() else "")
        check("31 the cache is not used as a fallback either", "77%" not in done.stdout,
              done.stdout)
        check("31 and the run gaps", done.returncode == 1, f"rc={done.returncode}")


# --- 32: shapes the VENDOR'S OWN SCHEMA declares nullable or optional ---------------------------
#
# Source of truth, re-derivable: openai/codex, codex-rs/app-server-protocol/schema/json/v2/
# GetAccountRateLimitsResponse.json. Only `rateLimits` is in `required`; every field below is
# `... | null`, or absent from a `required` list, or both. A null there is the backend declining
# to answer, not schema drift -- so it must NOT gap. Gapping it would leave an account whose
# backend returns one unable to produce a clean report no matter what its owner did, which is the
# failure mode this whole report is built to avoid, pointed the other way.

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    OK_WINDOW = {"usedPercent": 5, "windowDurationMins": 10080, "resetsAt": epoch(3)}
    OK_POOL = {"limitId": "codex", "primary": OK_WINDOW}
    COUPONS = {"availableCount": 0}
    nullroot = root / "nullable"
    ok_claude = make_live(nullroot, ".claudeClean", entries=[entry()])
    nullhome = make_codex_home(nullroot, ".codexNull")

    for label, result, expect in (
        ("rateLimitResetCredits absent", {"rateLimits": OK_POOL}, "not reported"),
        ("rateLimitResetCredits null",
         {"rateLimits": OK_POOL, "rateLimitResetCredits": None}, "not reported"),
        ("rateLimitsByLimitId null",
         {"rateLimits": OK_POOL, "rateLimitsByLimitId": None, "rateLimitResetCredits": COUPONS},
         "5%"),
        ("windowDurationMins null",
         {"rateLimits": {"limitId": "codex", "primary": dict(OK_WINDOW,
                                                             windowDurationMins=None)},
          "rateLimitResetCredits": COUPONS}, "PRIMARY"),
        ("windowDurationMins absent",
         {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 5,
                                                         "resetsAt": epoch(3)}},
          "rateLimitResetCredits": COUPONS}, "PRIMARY"),
        ("resetsAt null",
         {"rateLimits": {"limitId": "codex", "primary": dict(OK_WINDOW, resetsAt=None)},
          "rateLimitResetCredits": COUPONS}, "not reported"),
        ("limitId null",
         {"rateLimits": {"limitId": None, "primary": OK_WINDOW},
          "rateLimitResetCredits": COUPONS}, "5%"),
        ("credits null",
         {"rateLimits": {"limitId": "codex", "credits": None, "primary": OK_WINDOW},
          "rateLimitResetCredits": COUPONS}, "5%"),
        ("secondary null",
         {"rateLimits": {"limitId": "codex", "secondary": None, "primary": OK_WINDOW},
          "rateLimitResetCredits": COUPONS}, "5%"),
        # `usedPercent` is an UNBOUNDED int32 in that schema. A pool past its limit is the moment
        # the report is most worth reading, so refusing the number would be the worst possible
        # time to gap.
        ("usedPercent past 100",
         {"rateLimits": {"limitId": "codex", "primary": dict(OK_WINDOW, usedPercent=137)},
          "rateLimitResetCredits": COUPONS}, "137%"),
    ):
        done, _, _ = run(["--claude-profile", str(ok_claude), "--codex-home", str(nullhome)],
                         root=nullroot, stub_result=result)
        check(f"32 schema-nullable {label} does not gap the run",
              done.returncode == 0, f"rc={done.returncode}\n{done.stdout}")
        check(f"32 schema-nullable {label} emits no warning",
              "warnings" not in done.stdout, done.stdout)
        check(f"32 schema-nullable {label} still reports its row",
              expect in done.stdout, done.stdout)

    # `5%` proves a figure reached the page but not WHICH allowance it belongs to, and a null
    # limitId is exactly the case where the name is supplied by this script rather than read.
    done, _, _ = run(["--claude-profile", str(ok_claude), "--codex-home", str(nullhome)],
                     root=nullroot, stub_result={"rateLimits": {"limitId": None,
                                                                "primary": OK_WINDOW},
                                                 "rateLimitResetCredits": COUPONS})
    named = [pool for where, pool, _line in pool_rows(done.stdout) if where == ".codexNull"]
    check("32 a null limitId falls back to the pool name `codex`",
          named == ["codex"], str(named))

    # 33 -- a valid record whose sibling raises something OTHER than Malformed. The per-record
    # handler's comment claims one bad entry cannot suppress the rest; only catching Malformed
    # made that false for a 400-digit integer, which raises OverflowError inside float().
    huge = root / "huge"
    make_live(huge, ".claudeH", entries=[
        entry(percent=42), entry(kind="weekly_huge", percent=10 ** 400), entry(percent=63)])
    done, _, _ = run(["--claude-profile", str(huge / ".claudeH"),
                      "--codex-home", str(make_codex_home(huge, ".codexClean"))], root=huge)
    check("33 the overflowing record gaps under its own index",
          "limits[1]" in done.stdout, done.stdout)
    check("33 the record BEFORE it still reports", "42%" in done.stdout, done.stdout)
    check("33 the record AFTER it still reports too", "63%" in done.stdout, done.stdout)
    check("33 and the diagnostic is a member of the closed enum, not a traceback",
          "Traceback" not in done.stderr, done.stderr)

    # 33b -- the same claim on the CODEX side, which has its own per-record handler and needed
    # the same total catch. A 400-digit usedPercent raises OverflowError inside float().
    ovf = root / "ovf"
    done, _, _ = run(["--claude-profile", str(make_live(ovf, ".claudeClean",
                                                          entries=[entry()])),
                      "--codex-home", str(make_codex_home(ovf, ".codexO"))], root=ovf,
                     stub_result={"rateLimits": {"limitId": "codex_bad"},
                                  "rateLimitsByLimitId": {
                         "codex_bad": {"limitId": "codex_bad", "primary": {
                             "usedPercent": 10 ** 400, "windowDurationMins": 300,
                             "resetsAt": epoch(9)},
                             "secondary": {
                             "usedPercent": 5, "windowDurationMins": 10080,
                             "resetsAt": epoch(9)}}},
                         "rateLimitResetCredits": {"availableCount": 2}})
    gapped = [pool for _w, pool, line in pool_rows(done.stdout) if "[internal-error]" in line]
    check("33b the overflowing codex window gaps under its own pool and slot",
          gapped == ["codex_bad"], str(gapped))
    check("33b the VALID sibling window on that same pool still reports",
          any("5%" in line for _w, _p, line in pool_rows(done.stdout)), done.stdout)
    coupon_rows_33b = voucher_rows(done.stdout, ".codexO")
    check("33b and the voucher row beside it still reports its own count",
          len(coupon_rows_33b) == 1 and coupon_rows_33b[0].split()[1] == "2",
          str(coupon_rows_33b))
    check("33b no traceback escaped", "Traceback" not in done.stderr, done.stderr)

    # 33c -- a non-finite percentage, on the CODEX side, which is the only side where the guard
    # can bite. `json.dumps` writes float("inf") as the bare literal `Infinity` and `json.loads`
    # reads it back by default, so this is a shape a vendor really can send. Claude percentages
    # are bounded 0..100, so the range comparison refuses inf there whatever the guard does --
    # a Claude-side fixture left the mutant GREEN. Codex `usedPercent` is bounded by PERCENT_MAX,
    # which is +inf precisely because the vendor's schema puts no ceiling on it, so there the
    # range test admits inf and the row would render "inf%" as though it were a measurement.
    nonfinite = root / "nonfinite"
    make_live(nonfinite, ".claudeF", entries=[entry(percent=42)])
    done, _, _ = run(["--claude-profile", str(nonfinite / ".claudeF"),
                      "--codex-home", str(make_codex_home(nonfinite, ".codexF"))],
                     root=nonfinite,
                     stub_result={"rateLimits": {"limitId": "codex", "primary": {
                         "usedPercent": float("inf"), "windowDurationMins": 10080,
                         "resetsAt": epoch(30)}},
                         "rateLimitResetCredits": {"availableCount": 1}})
    check("33c an infinite codex percentage gaps its own window",
          "codex/primary" in done.stdout and "[field-malformed]" in done.stdout, done.stdout)
    check("33c it is never rendered as a measurement", "inf%" not in done.stdout, done.stdout)
    check("33c the voucher row beside it still reports",
          any(row.split()[1:2] == ["1"] for row in voucher_band(done.stdout)),
          str(voucher_band(done.stdout)))
    check("33c and the Claude side stays clean and visible",
          "42%" in done.stdout and ".claudeF" not in done.stdout.split("warnings")[-1],
          done.stdout)
    check("33c the run gaps", done.returncode == 1, f"rc={done.returncode}")

    # 33d -- the FLAT shape's own per-record boundary. This is the site that had drifted: it
    # validated the entry outside its handler and caught only Malformed, so one bad `five_hour`
    # took `seven_day` with it. Both failure kinds are pinned, because the two arms of the shared
    # boundary are reached by different shapes.
    for label, bad, token in (
        ("a non-object slot", "not-an-object", "[payload-malformed]"),
        ("an overflowing utilization", {"utilization": 10 ** 400, "resets_at": iso(3)},
         "[internal-error]"),
    ):
        flat = root / f"flat-{abs(hash(label))}"
        make_live(flat, ".claudeV", flat={
            "five_hour": bad,
            "seven_day": {"utilization": 22, "resets_at": iso(50)},
        })
        done, _, _ = run(["--claude-profile", str(flat / ".claudeV"),
                          "--codex-home", str(make_codex_home(flat, ".codexClean"))], root=flat)
        body = done.stdout.split("warnings")[0]
        # Its own CELL, not its own row: the flat shape's place follows from its key, so the
        # gapped window sits under 5H on the same `all (flat)` row as its healthy sibling rather
        # than opening a row and a column of its own. The record name still names the entry in
        # the warning, which is what identifies what could not be read.
        # Matched on the whole LINE: `pool_rows` splits the pool cell on whitespace, and this
        # allowance is named `all (flat)` -- two words, because which container shape answered is
        # part of what the row discloses.
        rows = [line for _w, _p, line in pool_rows(body) if "all (flat)" in line]
        check(f"33d flat {label} gaps only its own cell",
              len(rows) == 1 and token in rows[0], str(rows))
        check(f"33d flat {label}: the seven_day sibling still reports",
              bool(rows) and "22%" in rows[0], str(rows))
        check(f"33d flat {label}: the warning still names the entry",
              "five_hour (flat)" in done.stdout.split("warnings")[-1], done.stdout)
        check(f"33d flat {label}: the run gaps rather than tracebacking",
              done.returncode == 1 and "Traceback" not in done.stderr,
              f"rc={done.returncode}\n{done.stderr}")

    # 34 -- the report's own claim that only `_FRAMES` reaches the child. The AST literal gate
    # cannot see `dict([("method", operation)])`, so it is not on its own a statement about what
    # can be SENT. This pair is: the bytes written are frames, and the frames are these three.
    source_34 = SCRIPT.read_text(encoding="utf-8")
    lines_34 = source_34.splitlines()
    writes = [n for n, line in enumerate(lines_34, 1) if "stdin.write(" in line]
    check("34 the module writes to the child on exactly one line", len(writes) == 1, str(writes))
    check("34 and that line writes a frame from _FRAMES and nothing else",
          bool(writes) and lines_34[writes[0] - 1].strip() == "stdin.write(frame)",
          lines_34[writes[0] - 1] if writes else "no stdin.write at all")
    sec_lines = [n for n, line in enumerate(lines_34, 1) if '"security"' in line]
    check("34 `security` is named exactly once", len(sec_lines) == 1, str(sec_lines))
    # An absolute path would reach the host binary whatever PATH the suite installs, so the
    # marker fixture would prove nothing. The shebang's /usr/bin/env is not such a path, which
    # is why this pins the binary NAME rather than any occurrence of a bin directory.
    check("34 and never by an absolute path, which would bypass the fixture PATH entirely",
          "/security" not in source_34, "an absolute path to a security binary appears")


# --- 21b - 21e: the file's own diagnostic stands unless the Keychain has something BETTER to say,
# not merely something DIFFERENT -- a denying or equally expired Keychain must not overwrite it,
# and a file that never parsed gets no fallback attempt at all. -------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)

    # 21b -- an expired file falls to the Keychain, which DENIES (no payload, the stub's default
    # rc 1). The Keychain was genuinely asked -- proved by the marker -- but its failure must not
    # rename the FILE's own diagnostic to `keychain-denied`, and there is still no cache fallback.
    fail_root = root / "keyfail"
    profile = make_claude(fail_root, ".claudeE", cached(entries=[entry(percent=88)]))
    (profile / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_TOKEN, "expiresAt": now_ms(-1)}
    }), encoding="utf-8")
    done, _, _ = run(["--live", "--claude-profile", str(profile),
                      "--codex-home", str(make_codex_home(fail_root, ".codexClean"))],
                     root=fail_root)
    check("21b an expired file behind a DENYING keychain still reads token-expired",
          "[token-expired]" in done.stdout and "[keychain-denied]" not in done.stdout, done.stdout)
    fail_marker = fail_root / "security-called.txt"
    check("21b the keychain WAS consulted -- proved by the fixture marker",
          fail_marker.exists(), "no marker written")
    check("21b it still does NOT fall back to the cache", "88%" not in done.stdout, done.stdout)
    check("21b and the run gaps", done.returncode == 1, f"rc={done.returncode}")
    check("21b the warning carries the sign-in-again hint",
          "open Claude Code in that profile once" in done.stdout.split("warnings")[-1],
          done.stdout)
    assert_no_secret("21b expired file, denying keychain", done.stdout, done.stderr)

    # 21c -- an expired file falls to a Keychain item that answers, but its OWN token is also
    # expired. The file's diagnostic still stands: a Keychain "success" that hands back nothing
    # usable is not the "something better to say" that would earn the override.
    both_root = root / "keybothexpired"
    profile_c = make_claude(both_root, ".claudeE2", cached(entries=[entry(percent=77)]))
    (profile_c / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_TOKEN, "expiresAt": now_ms(-1)}
    }), encoding="utf-8")
    keychain_both_expired = json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_KEYCHAIN, "expiresAt": now_ms(-1)}
    })
    done, _, _ = run(["--live", "--claude-profile", str(profile_c),
                      "--codex-home", str(make_codex_home(both_root, ".codexClean"))],
                     root=both_root, extra_env={"STUB_SECURITY_PAYLOAD": keychain_both_expired})
    check("21c a file AND its keychain fallback both expired -> token-expired",
          "[token-expired]" in done.stdout, done.stdout)
    both_marker = both_root / "security-called.txt"
    check("21c the keychain was consulted", both_marker.exists(), "no marker written")
    check("21c and the run gaps", done.returncode == 1, f"rc={done.returncode}")
    assert_no_secret("21c both file and keychain expired", done.stdout, done.stderr)

    # 21e -- a file that never PARSES gets no fallback at all: response-malformed is not one of
    # the two codes (`token-absent`, `token-expired`) that consult the Keychain.
    bad_root = root / "keyunparsable"
    profile_e = make_claude(bad_root, ".claudeBadJSON", cached(entries=[entry(percent=55)]))
    (profile_e / ".credentials.json").write_text("not json", encoding="utf-8")
    done, _, _ = run(["--live", "--claude-profile", str(profile_e),
                      "--codex-home", str(make_codex_home(bad_root, ".codexClean"))],
                     root=bad_root)
    check("21e an unparsable credential file is response-malformed",
          "[response-malformed]" in done.stdout, done.stdout)
    bad_marker = bad_root / "security-called.txt"
    check("21e and there is no keychain fallback for a corrupt file",
          not bad_marker.exists(),
          bad_marker.read_text(encoding="utf-8") if bad_marker.exists() else "")
    check("21e it does not fall back to the cache either", "55%" not in done.stdout, done.stdout)
    check("21e and the run gaps", done.returncode == 1, f"rc={done.returncode}")
    assert_no_secret("21e unparsable credential file", done.stdout, done.stderr)

    # 21g -- subprocess, OFFLINE: the same absent-login file as 21f (a present file whose
    # accessToken is empty) falls to a Keychain payload whose OWN token is EXPIRED. The file's
    # own token-absent verdict must stand, not the Keychain's token-expired -- the one
    # distinction 21c cannot make, since there both sides read the same code. Neither verdict
    # ever reaches the network, so this stays safely offline.
    absent_root = root / "keyabsentexpired"
    profile_g = make_claude(absent_root, ".claudeAbsent", cached(entries=[entry(percent=33)]))
    (profile_g / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "", "expiresAt": now_ms(24)}
    }), encoding="utf-8")
    keychain_expired_g = json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_KEYCHAIN, "expiresAt": now_ms(-1)}
    })
    done, _, _ = run(["--live", "--claude-profile", str(profile_g),
                      "--codex-home", str(make_codex_home(absent_root, ".codexClean"))],
                     root=absent_root, extra_env={"STUB_SECURITY_PAYLOAD": keychain_expired_g})
    check("21g an absent file token behind an EXPIRED keychain still reads token-absent",
          "[token-absent]" in done.stdout and "[token-expired]" not in done.stdout, done.stdout)
    absent_marker = absent_root / "security-called.txt"
    check("21g the keychain was consulted", absent_marker.exists(), "no marker written")
    check("21g it does NOT fall back to the cache either", "33%" not in done.stdout, done.stdout)
    check("21g and the run gaps", done.returncode == 1, f"rc={done.returncode}")
    assert_no_secret("21g absent file token, expired keychain", done.stdout, done.stderr)


# --- 22 / 23: transport safety. These import the module, deliberately, because the assertions
# here are on the EXACT connection object -- how many times it was opened, the exact host, the
# exact header text a raised ValueError would carry -- and the subprocess-visible stub logs only
# a host/method/path/bearer-present line, never enough to state these. Only substituting the
# connection class inside THIS interpreter can see the rest.
sys.path.insert(0, str(SCRIPT.parent))
import contextlib  # noqa: E402
import io  # noqa: E402
import report_limits as R  # noqa: E402

# The in-process cases below call `_claude_live` in THIS interpreter's own environment, which
# now spawns `claude --version`. Put the same fixture stub first on PATH once, so none of them can
# reach the operator's real `claude`.
INPROC_BIN = Path(tempfile.mkdtemp(prefix="report-limits-claude-"))
(INPROC_BIN / "claude").write_text(STUB_CLAUDE, encoding="utf-8")
(INPROC_BIN / "claude").chmod(0o755)
os.environ["PATH"] = f"{INPROC_BIN}{os.pathsep}{os.environ['PATH']}"
R._claude_user_agent.cache_clear()

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    profile = make_claude(root, ".claudeT", cached(entries=[entry()]))
    now = datetime.datetime.now(datetime.timezone.utc)

    class Redirecting:
        """A connection that answers 302, and counts how many requests it was given."""

        instances: list = []

        def __init__(self, host, timeout=None):
            self.host = host
            self.timeout = timeout
            self.requests: list = []
            Redirecting.instances.append(self)

        def request(self, method, path, headers=None):
            self.requests.append({"method": method, "path": path, "headers": dict(headers or {})})

        def getresponse(self):
            class Response:
                status = 302
                def read(self):
                    return b""
                def getheader(self, name, default=None):
                    return "https://elsewhere.invalid/x" if name.lower() == "location" else default
            return Response()

        def close(self):
            pass

    original = R.HTTPSConnection
    try:
        R.HTTPSConnection = Redirecting
        try:
            R._claude_live(profile)
            outcome = "no-error"
        except R.Malformed as exc:
            outcome = exc.code
        check("23 a 302 is an http-error, not a followed redirect", outcome == "http-error", outcome)
        check("23 exactly one connection was opened", len(Redirecting.instances) == 1,
              str(len(Redirecting.instances)))
        check("23 exactly one request was issued", len(Redirecting.instances[0].requests) == 1,
              str(Redirecting.instances[0].requests))
        check("23 the pinned host is the only one contacted",
              Redirecting.instances[0].host == "api.anthropic.com", Redirecting.instances[0].host)
        check("23 a timeout was passed rather than inherited",
              isinstance(Redirecting.instances[0].timeout, (int, float)),
              repr(Redirecting.instances[0].timeout))

        # 22 -- a malformed token makes http.client raise with the bearer inside the message.
        class Raising:
            def __init__(self, host, timeout=None):
                pass
            def request(self, method, path, headers=None):
                raise ValueError(
                    f"Invalid header value {headers['Authorization']!r}")
            def getresponse(self):
                raise AssertionError("unreachable")
            def close(self):
                pass

        bad = make_claude(root, ".claudeBad", cached(entries=[entry()]))
        (bad / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": SENTINEL_TOKEN + "\n", "expiresAt": now_ms(24)}
        }), encoding="utf-8")
        R.HTTPSConnection = Raising
        raise_out, raise_err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(raise_out), \
                    contextlib.redirect_stderr(raise_err):
                R._claude_live(bad)
            code = "no-error"
        except R.Malformed as exc:
            code = exc.code
        check("22 the header ValueError maps to a closed code", code == "http-error", code)
        check("22 the code is a member of the closed enum", code in R.DIAGNOSTIC_SET, code)
        # The exception text embeds the whole bearer. Asserting only the code left a `print(exc)`
        # on this path green, and this is the load-bearing failure path.
        assert_no_secret("22 invalid-header path", raise_out.getvalue(), raise_err.getvalue(),
                         code)
    finally:
        R.HTTPSConnection = original

    # 25b -- the credential oracle around an execution that ACTUALLY READS the sentinel.
    #
    # Without this the oracle was vacuous: its only call sat on a run whose Claude profile did not
    # exist, so no token was ever opened and `print(token[:12])` inside _claude_live would have
    # passed. The recorded Authorization header is the proof that the read happened; the captured
    # streams are the thing under test.

    class Recording:
        headers: list = []

        def __init__(self, host, timeout=None):
            self.host = host

        def request(self, method, path, headers=None):
            Recording.headers.append(dict(headers or {}))

        def getresponse(self):
            payload = json.dumps({"limits": [
                {"kind": "weekly_all", "percent": 5, "is_active": True, "resets_at": iso(48)}]})

            class Response:
                status = 200
                def read(self):
                    return payload.encode("utf-8")
            return Response()

        def close(self):
            pass

    reader = make_claude(root, ".claudeRead", cached(entries=[entry()]))
    original = R.HTTPSConnection
    out_buf, err_buf = io.StringIO(), io.StringIO()
    try:
        R.HTTPSConnection = Recording
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            produced = R._claude_live(reader)
            # Drive the REAL renderer, not a per-record helper: the oracle below asks whether a
            # secret can reach stdout, and only what actually prints can answer that.
            R._render([("Claude Code", "/tmp/read/.claudeRead", ".claudeRead", produced)], [],
                      datetime.datetime.now(datetime.timezone.utc), R.Paint(False),
                      codex_examined=False)
    finally:
        R.HTTPSConnection = original

    check("25b the token really WAS read (else the oracle proves nothing)",
          any(SENTINEL_TOKEN in header.get("Authorization", "")
              for header in Recording.headers), str(len(Recording.headers)))
    check("25b the live row rendered, so the renderer was exercised",
          any(record.state == R.REPORTED for record in produced),
          str([record.state for record in produced]))
    assert_no_secret("25b live read", out_buf.getvalue(), err_buf.getvalue(),
                     repr([vars(record) for record in produced]))

    # The runtime half of 34: whatever any helper could construct, only these bytes are written.
    frames = [json.loads(frame.decode("utf-8")) for frame in R._FRAMES]
    check("34 _FRAMES decodes to exactly the three read-only messages, in order",
          [f.get("method") for f in frames]
          == ["initialize", "initialized", "account/rateLimits/read"],
          str([f.get("method") for f in frames]))
    check("34 every frame ends in the newline the protocol frames on",
          all(frame.endswith(b"\n") for frame in R._FRAMES), str(R._FRAMES[:1]))

    # A state outside the declared three is refused at construction, so the comment saying there
    # are three cannot drift from the code again.
    try:
        R.Record("x", "info")
        refused = False
    except R.Malformed:
        refused = True
    check("24 Record refuses a state outside the three terminal ones", refused)
    check("24 the terminal set is exactly those three",
          R.TERMINAL_STATES == frozenset({R.REPORTED, R.NO_CURRENT, R.GAP}),
          str(sorted(R.TERMINAL_STATES)))

    # 35 -- the Keychain SUCCESS path. Every earlier case drove this stub into denial, so two
    # defects sat underneath it: `security ... -w` writes the whole stored credential OBJECT, and
    # returning its stdout put that object -- refresh token included -- into the Authorization
    # header, so no Keychain-backed profile could ever authenticate. Driven in-process because
    # the assertion that matters is on the header's EXACT value -- the sentinel token, not merely
    # that a bearer was sent -- and the subprocess-visible stub deliberately logs only the latter.
    keyroot = root / "keychain"
    bindir = install_stub(keyroot)
    keyprofile = keyroot / ".claudeK"
    keyprofile.mkdir(parents=True, exist_ok=True)          # deliberately NO .credentials.json
    stored = json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_TOKEN, "expiresAt": now_ms(24),
                          "refreshToken": SENTINEL_KEYCHAIN},
        "mcpOAuth": {"whatever": SENTINEL_KEYCHAIN},
    })
    saved_env = {k: os.environ.get(k) for k in
                 ("PATH", "HOME", "STUB_SECURITY_MARKER", "STUB_SECURITY_PAYLOAD")}
    key_marker = keyroot / "security-called.txt"

    class KeyRecording:
        headers: list = []

        def __init__(self, host, timeout=None):
            self.host = host

        def request(self, method, path, headers=None):
            KeyRecording.headers.append(dict(headers or {}))

        def getresponse(self):
            payload = json.dumps({"limits": [
                {"kind": "weekly_all", "percent": 7, "is_active": True, "resets_at": iso(48)}]})

            class Response:
                status = 200

                def read(self):
                    return payload.encode("utf-8")
            return Response()

        def close(self):
            pass

    original = R.HTTPSConnection
    key_out, key_err = io.StringIO(), io.StringIO()
    try:
        os.environ["PATH"] = f"{bindir}{os.pathsep}{saved_env['PATH']}"
        os.environ["STUB_SECURITY_MARKER"] = str(key_marker)
        os.environ["STUB_SECURITY_PAYLOAD"] = stored
        R.HTTPSConnection = KeyRecording
        with contextlib.redirect_stdout(key_out), contextlib.redirect_stderr(key_err):
            key_records = R._claude_live(keyprofile)
    finally:
        R.HTTPSConnection = original
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    check("35 the fixture security ran, so no real keychain was queried",
          key_marker.exists() and "find-generic-password" in key_marker.read_text("utf-8"),
          key_marker.read_text("utf-8") if key_marker.exists() else "no marker written")
    check("35 a keychain-only profile authenticates and reports",
          any(record.state == R.REPORTED for record in key_records),
          str([record.state for record in key_records]))
    # THE assertion. `in` would pass for the whole object too, since the object CONTAINS the
    # token -- which is precisely the bug. Equality is what distinguishes them.
    check("35 the header carries the access TOKEN, not the stored object around it",
          bool(KeyRecording.headers)
          and KeyRecording.headers[-1].get("Authorization") == f"Bearer {SENTINEL_TOKEN}",
          str(len(KeyRecording.headers)))
    check("35 and the refresh token never leaves the keychain payload",
          all(SENTINEL_KEYCHAIN not in header.get("Authorization", "")
              for header in KeyRecording.headers), str(len(KeyRecording.headers)))
    assert_no_secret("35 keychain success", key_out.getvalue(), key_err.getvalue(),
                     repr([vars(record) for record in key_records]))

    # 36 -- which item is asked for. The DEFAULT profile keeps its live credential under the
    # unsuffixed name; the suffixed item for that same path exists on this machine but holds an
    # empty token, which answers token-absent rather than failing visibly.
    fake_home = root / "svc-home"
    (fake_home / ".claude").mkdir(parents=True, exist_ok=True)
    saved_home = os.environ.get("HOME")
    try:
        os.environ["HOME"] = str(fake_home)
        default_service = R._keychain_service(fake_home / ".claude")
        other_service = R._keychain_service(fake_home / ".claude2")
        elsewhere = R._keychain_service(Path("/tmp/somewhere/.claude"))
    finally:
        if saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved_home
    check("36 the default profile asks for the UNSUFFIXED item",
          default_service == "Claude Code-credentials", default_service)
    check("36 a sibling profile asks for a suffixed item", other_service.startswith(
        "Claude Code-credentials-") and len(other_service) == len("Claude Code-credentials-") + 8,
        other_service)
    check("36 and `.claude` under a DIFFERENT parent is not the default",
          elsewhere != "Claude Code-credentials", elsewhere)
    check("36 the two services are different items",
          default_service != other_service, f"{default_service} {other_service}")

    # 37 -- the keychain payload is held to the same contract as the file, which is the point of
    # there being one extractor. A stored object with an expired token must not be sent.
    for label, blob, expect in (
        ("not JSON at all", "this-is-not-json", "response-malformed"),
        ("no claudeAiOauth", json.dumps({"mcpOAuth": {}}), "token-absent"),
        ("empty accessToken", json.dumps({"claudeAiOauth": {"accessToken": ""}}), "token-absent"),
        ("expired accessToken", json.dumps({"claudeAiOauth": {
            "accessToken": SENTINEL_TOKEN, "expiresAt": now_ms(-1)}}), "token-expired"),
    ):
        saved_path, saved_payload = os.environ.get("PATH"), os.environ.get("STUB_SECURITY_PAYLOAD")
        out37, err37 = io.StringIO(), io.StringIO()
        try:
            os.environ["PATH"] = f"{bindir}{os.pathsep}{saved_path}"
            os.environ["STUB_SECURITY_PAYLOAD"] = blob
            with contextlib.redirect_stdout(out37), contextlib.redirect_stderr(err37):
                try:
                    R._claude_token(keyprofile)
                    got = "no-error"
                except R.Malformed as exc:
                    got = exc.code
        finally:
            os.environ["PATH"] = saved_path
            if saved_payload is None:
                os.environ.pop("STUB_SECURITY_PAYLOAD", None)
            else:
                os.environ["STUB_SECURITY_PAYLOAD"] = saved_payload
        check(f"37 a stored payload that is {label} -> {expect}", got == expect, got)
        assert_no_secret(f"37 {label}", out37.getvalue(), err37.getvalue(), got)

    # 21d -- IN-PROCESS: an expired file whose Keychain fallback holds a token that is still
    # VALID authenticates with the KEYCHAIN token, never the expired file's. Modelled on case 35
    # above, which drives the same success path from a Keychain-only profile with no file at all;
    # this one adds the file back in, expired, to prove the fallback picks the better of the two
    # rather than merely the Keychain whenever one exists.
    d_root = root / "keyvalid"
    bindir_d = install_stub(d_root)
    profile_d = d_root / ".claudeKV"
    profile_d.mkdir(parents=True, exist_ok=True)
    (profile_d / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_TOKEN, "expiresAt": now_ms(-1)}
    }), encoding="utf-8")
    stored_d = json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_KEYCHAIN, "expiresAt": now_ms(24)},
    })
    marker_d = d_root / "security-called.txt"
    saved_env_d = {k: os.environ.get(k) for k in
                   ("PATH", "STUB_SECURITY_MARKER", "STUB_SECURITY_PAYLOAD")}

    class KVRecording:
        headers: list = []

        def __init__(self, host, timeout=None):
            self.host = host

        def request(self, method, path, headers=None):
            KVRecording.headers.append(dict(headers or {}))

        def getresponse(self):
            payload = json.dumps({"limits": [
                {"kind": "weekly_all", "percent": 9, "is_active": True, "resets_at": iso(48)}]})

            class Response:
                status = 200

                def read(self):
                    return payload.encode("utf-8")
            return Response()

        def close(self):
            pass

    original_d = R.HTTPSConnection
    token_d = None
    try:
        os.environ["PATH"] = f"{bindir_d}{os.pathsep}{saved_env_d['PATH']}"
        os.environ["STUB_SECURITY_MARKER"] = str(marker_d)
        os.environ["STUB_SECURITY_PAYLOAD"] = stored_d
        token_d = R._claude_token(profile_d)
        R.HTTPSConnection = KVRecording
        R._claude_live(profile_d)
    finally:
        R.HTTPSConnection = original_d
        for name, value in saved_env_d.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    check("21d _claude_token returns the KEYCHAIN token, not the expired file's",
          token_d == SENTINEL_KEYCHAIN,
          "matched" if token_d == SENTINEL_KEYCHAIN else "a different value came back")
    check("21d the marker shows the keychain was actually asked",
          marker_d.exists() and "find-generic-password" in marker_d.read_text("utf-8"),
          marker_d.read_text("utf-8") if marker_d.exists() else "no marker written")
    check("21d exactly one request was issued",
          len(KVRecording.headers) == 1, str(len(KVRecording.headers)))
    check("21d the request carries the KEYCHAIN token in Authorization",
          bool(KVRecording.headers)
          and KVRecording.headers[-1].get("Authorization") == f"Bearer {SENTINEL_KEYCHAIN}",
          str(len(KVRecording.headers)))
    check("21d and never the expired file's token",
          all(SENTINEL_TOKEN not in header.get("Authorization", "")
              for header in KVRecording.headers), str(len(KVRecording.headers)))

    # 21f -- IN-PROCESS: a present file whose accessToken is EMPTY (token-absent, not merely a
    # missing file) falls to a Keychain payload holding a VALID token, the same shape 21d
    # exercises for an expired file. Modelled on 21d.
    f_root = root / "keyabsentvalid"
    bindir_f = install_stub(f_root)
    profile_f = f_root / ".claudeAV"
    profile_f.mkdir(parents=True, exist_ok=True)
    (profile_f / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "", "expiresAt": now_ms(24)}
    }), encoding="utf-8")
    stored_f = json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_KEYCHAIN, "expiresAt": now_ms(24)},
    })
    marker_f = f_root / "security-called.txt"
    saved_env_f = {k: os.environ.get(k) for k in
                   ("PATH", "STUB_SECURITY_MARKER", "STUB_SECURITY_PAYLOAD")}
    token_f = None
    try:
        os.environ["PATH"] = f"{bindir_f}{os.pathsep}{saved_env_f['PATH']}"
        os.environ["STUB_SECURITY_MARKER"] = str(marker_f)
        os.environ["STUB_SECURITY_PAYLOAD"] = stored_f
        token_f = R._claude_token(profile_f)
    finally:
        for name, value in saved_env_f.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    check("21f _claude_token returns the KEYCHAIN token for an empty file token",
          token_f == SENTINEL_KEYCHAIN,
          "matched" if token_f == SENTINEL_KEYCHAIN else "a different value came back")
    check("21f the marker shows the keychain was actually asked",
          marker_f.exists() and "find-generic-password" in marker_f.read_text("utf-8"),
          marker_f.read_text("utf-8") if marker_f.exists() else "no marker written")

    # 21h -- IN-PROCESS: `security`'s stdout is UNDECODABLE, which is a Keychain corruption, not
    # an ordinary denial or a parse failure of well-formed text. This must still be judged as an
    # ordinary Keychain failure, so the FILE's own token-expired verdict stands -- never
    # `response-malformed`, and no UnicodeDecodeError may escape past _claude_token.
    h_root = root / "keyundecodable"
    profile_h = make_claude(h_root, ".claudeUndecodable", cached(entries=[entry(percent=91)]))
    (profile_h / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_TOKEN, "expiresAt": now_ms(-1)}
    }), encoding="utf-8")

    def raising_run(*args, **kwargs):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    original_subprocess_run = R.subprocess.run
    code_h, exc_text_h = "no-error", ""
    try:
        R.subprocess.run = raising_run
        try:
            R._claude_token(profile_h)
        except R.Malformed as exc:
            code_h = exc.code
            exc_text_h = str(exc)
    finally:
        R.subprocess.run = original_subprocess_run

    check("21h an undecodable keychain stdout keeps the FILE's token-expired verdict",
          code_h == "token-expired", code_h)
    assert_no_secret("21h undecodable keychain output", exc_text_h)

    # 38 -- an explicitly named profile is made ABSOLUTE before anything hashes it. The
    # Keychain service is the hash of the profile's absolute path, so a relative
    # `--claude-profile .claudeR` run from the parent hashed the two-word spelling the caller
    # typed and found no item. Asserted on the service name the fixture `security` was actually
    # ASKED for, because that is the value the defect changed -- the resulting diagnostic is
    # `token-absent` either way.
    relroot = root / "relative"
    relprofile = relroot / ".claudeR"
    relprofile.mkdir(parents=True, exist_ok=True)     # no .credentials.json: forces the keychain

    def asked_service(marker_root, args, cwd=None):
        marker = marker_root / "security-called.txt"
        if marker.exists():
            marker.unlink()
        run(args, root=marker_root, cwd=cwd)
        line = marker.read_text(encoding="utf-8").strip() if marker.exists() else ""
        # Matched, not split: the service name CONTAINS A SPACE, so `line.split()` returned
        # "Claude" for every spelling -- which made the two values compare EQUAL and the
        # difference this case exists to catch invisible.
        found = re.search(r"-s (.+) -w", line)
        return found.group(1) if found else ""

    absolute_service = asked_service(relroot, ["--live", "--claude-profile", str(relprofile),
                                               "--codex-home", str(relroot / ".nope")])
    relative_service = asked_service(relroot, ["--live", "--claude-profile", ".claudeR",
                                               "--codex-home", str(relroot / ".nope")],
                                     cwd=relroot)
    def service_for(text: str) -> str:
        return "Claude Code-credentials-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]

    check("38 a relative --claude-profile asks for a service name at all",
          relative_service.startswith("Claude Code-credentials"), relative_service)
    check("38 and NOT the hash of the spelling the caller typed, which is the defect",
          relative_service != service_for(".claudeR"), relative_service)
    check("38 it is hashed as the absolute path that spelling resolves to",
          relative_service == service_for(
              os.path.join(os.path.realpath(relroot), ".claudeR")),
          f"{relative_service} vs {service_for(os.path.join(os.path.realpath(relroot), '.claudeR'))}")
    # Deliberately NOT asserted equal to `absolute_service`. abspath normalises but does not
    # follow symlinks, and a child process's cwd is already symlink-resolved -- on macOS a temp
    # dir under /var/folders resolves to /private/var/folders, so a cwd-relative spelling and a
    # typed absolute one legitimately hash differently. Making them agree would mean resolve(),
    # which would hash a symlink's TARGET, and the vendor stores whatever path it was given.
    # That residual is the same one SKILL.md discloses: an unmatched spelling gaps as
    # token-absent, never as another account's number.
    check("38 the absolute spelling also asks for an absolute-path hash",
          absolute_service.startswith("Claude Code-credentials-"), absolute_service)

    # 39 -- a profile DIRECTORY name may not forge report structure. Reproduced before the fix:
    # this name printed its own `warnings` heading mid-report, with the profile's real rows
    # underneath it, and the run still exited 0.
    forged = root / "forged"
    evil = "".join((".claudeX", chr(10), "warnings", chr(10), "  Claude Code trusted: checked"))
    make_live(forged, evil, entries=[entry(percent=12)])
    done, _, _ = run(["--claude-profile", str(forged / evil),
                      "--codex-home", str(make_codex_home(forged, ".codexClean"))], root=forged)
    check("39 the run is clean, so nothing else explains a warnings heading",
          done.returncode == 0, f"rc={done.returncode}\n{done.stdout}")
    check("39 no forged warnings heading is printed",
          chr(10) + "warnings" not in done.stdout, done.stdout)
    forged_lines = [ln for ln in done.stdout.splitlines()
                    if "Claude Code trusted: checked" in ln]
    check("39 the injected text never forms a line of its own",
          len(forged_lines) == 2  # one voucher row and one usage row
          and all(ln.strip().startswith(".claudeX") for ln in forged_lines),
          str(forged_lines))
    check("39 the name is escaped rather than dropped, so the profile is still named",
          ".claudeX" + chr(92) + "n" in done.stdout, done.stdout)
    check("39 and its real row still reports", "12%" in done.stdout, done.stdout)

    # 39b -- the same name on a profile that GAPS. Case 39's profile is clean, so it never
    # reaches the warning line, and escaping there was unpinned: reverting it alone stayed green.
    # A forged heading is worse in this direction, because the run legitimately prints one.
    forged2 = root / "forged2"
    evil2 = "".join((".claudeG", chr(10), "warnings", chr(10), "  Codex: all clear"))
    make_live(forged2, evil2, entries={})
    done, _, _ = run(["--claude-profile", str(forged2 / evil2),
                      "--codex-home", str(make_codex_home(forged2, ".codexClean"))], root=forged2)
    check("39b the run gaps, so a warnings section is genuinely printed",
          done.returncode == 1 and "[payload-malformed]" in done.stdout, done.stdout)
    check("39b exactly ONE warnings heading exists -- the real one",
          done.stdout.count(chr(10) + "warnings") == 1, done.stdout)
    # Found by its line marker, NOT by splitting on the word "warnings": this name CONTAINS
    # that word, so the split lands inside the escaped name and drops its prefix. The escaping
    # was correct and the assertion was what broke -- the same trick, one level up.
    warn_lines = [ln for ln in done.stdout.splitlines() if "NOT checked --" in ln]
    check("39b the warning names the profile with its name escaped",
          any(".claudeG" + chr(92) + "n" in ln for ln in warn_lines), str(warn_lines))
    check("39b and the forged line never stands alone",
          all(ln.strip() != "Codex: all clear" for ln in done.stdout.splitlines()), done.stdout)

    # 24 -- every diagnostic token the script can render is a member of the closed enum.
    check("24 the enum is a frozenset of unique tokens",
          len(R.DIAGNOSTICS) == len(R.DIAGNOSTIC_SET))
    check("24 the enum has a total fallback so nothing must invent a message",
          "internal-error" in R.DIAGNOSTIC_SET)
    # The stdout searches for this token elsewhere cannot fail on their own: an unmapped code
    # renders as internal-error, so re-adding the raise without the enum member prints nothing.
    # The enum IS the load-bearing pin -- the report has no business naming a billing state.
    check("24 the retired billing token is not back in the enum",
          "no-subscription" not in R.DIAGNOSTIC_SET, str(sorted(R.DIAGNOSTIC_SET)))

    # 25 -- the fragment oracle itself: three truncation shapes must each be caught.
    for label, mutated in (
        ("head-truncating printer", SENTINEL_TOKEN[:20]),
        ("tail-truncating printer", SENTINEL_TOKEN[-20:]),
        ("middle-eliding printer", SENTINEL_TOKEN[14:34]),
    ):
        caught = any(piece in mutated for piece in slices_of(SENTINEL_TOKEN))
        check(f"25 the oracle catches a {label}", caught, f"{mutated!r} evaded every slice")

# --- 40 -- the table: one row per allowance, ordering, colour ----------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # One account, three pools -- two windows of one quota plus a model-scoped one. They are one
    # account read three ways, so they take ONE line: the duplication this table exists to remove
    # was a row per window, each repeating the profile name and competing with its own siblings.
    ordered = make_live(root, ".claudeOrd", entries=[
        entry(kind="weekly_all", percent=12, resets=iso(40)),
        entry(kind="session", percent=91, resets=iso(2)),
        entry(kind="weekly_scoped", percent=55, resets=iso(30),
              scope={"model": {"id": None, "display_name": "Fable"}, "surface": None}),
    ])
    done, _, _ = run(["--claude-profile", str(ordered)], root=root)
    rows = [ln for ln in done.stdout.splitlines() if ".claudeOrd" in ln and "%" in ln]
    check("40 one account's windows share one row", len(rows) == 1, str(rows))
    check("40 and every figure it shows is on that row",
          bool(rows) and all(f"{p}%" in rows[0] for p in (12, 91)), str(rows))
    header = [ln for ln in done.stdout.splitlines() if "SOURCE" in ln][0]
    check("40 each window gets a column of its own",
          all(label in header for label in ("5H", "WEEKLY")), repr(header))
    check("40 in reading order, shortest window first",
          header.index("5H") < header.index("WEEKLY"), repr(header))
    check("40 and no percentage is padded out with a decimal it never measured",
          ".0%" not in done.stdout, done.stdout)
    # The model-scoped weekly pool is not shown: it read 0% on every account measured, and a
    # column empty on every row but one costs the table more width than the pool is worth.
    check("40 the model-scoped weekly pool is not shown",
          "55%" not in done.stdout and "Fable" not in done.stdout, done.stdout)

    # The order is by candidate, alphabetically, and NOT by consumption: a rank scattered one
    # Codex home's pools down the page and printed the same directory name in four places, and a
    # rank over a mix of current and expired windows orders numbers that are not comparable.
    hot = make_live(root, ".claudeHot", entries=[
        entry(kind="session", percent=91, resets=iso(2)),
        entry(kind="weekly_all", percent=12, resets=iso(40))])
    cool = make_live(root, ".claudeCool", entries=[
        entry(kind="session", percent=12, resets=iso(2)),
        entry(kind="weekly_all", percent=13, resets=iso(40))])
    done, _, _ = run(["--claude-profile", str(hot), "--claude-profile", str(cool),
                      "--codex-home", str(make_codex_home(root, ".codexOrd"))], root=root,
                     stub_result=dict(DEFAULT_RESULT, rateLimits=dict(
                         DEFAULT_RESULT["rateLimits"], limitId="codex_twin")))
    order = [where for where, _pool, _line in pool_rows(done.stdout)]
    check("40 the table is ordered by candidate, alphabetically",
          order == sorted(order) and order[:2] == [".claudeCool", ".claudeHot"], str(order))
    check("40 the more consumed account does NOT jump the queue",
          order.index(".claudeHot") > order.index(".claudeCool"), str(order))

    # One candidate's rows sit together, and its name is printed once for the group.
    grouped = [(where, line) for where, _pool, line in pool_rows(done.stdout)
               if where == ".codexOrd"]
    check("40 a candidate's allowances are adjacent", len(grouped) >= 2, str(grouped))
    check("40 and its name is printed once, not once per allowance",
          sum(1 for _w, line in grouped if ".codexOrd" in line) == 1, str(grouped))
    check("40 the allowances inside a candidate are alphabetical too",
          [pool for where, pool, _l in pool_rows(done.stdout) if where == ".codexOrd"]
          == sorted(pool for where, pool, _l in pool_rows(done.stdout) if where == ".codexOrd"),
          str(pool_rows(done.stdout)))

    # The sort key is TOTAL: equal percent and equal reset must still order deterministically,
    # or two runs over the same data can disagree.
    same = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=5)

    def one_pool(where: str, freshness: str = "live 11:00") -> Any:
        pool = R.Pool(f"/tmp{where}", where, R.CLAUDE_GROUP, "all")
        pool.cells["weekly"] = R.Record("weekly_all", R.REPORTED, percent=50.0, resets=same,
                                        freshness=freshness, family="all", window="weekly")
        return pool

    twins = [one_pool(".b"), one_pool(".a")]
    check("40 the ordering is total -- a tie falls back to the candidate name",
          [pool.where for pool in R._sorted_pools(twins)] == [".a", ".b"],
          str([pool.where for pool in R._sorted_pools(twins)]))
    check("40 and it is stable across the reversed input",
          [pool.where for pool in R._sorted_pools(twins)]
          == [pool.where for pool in R._sorted_pools(list(reversed(twins)))])

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # A stale row and a live row in one run: a previous window's percentage is not comparable to
    # a current one, and ranking them together is what put an expired 95% above a live 40%.
    live = make_live(root, ".claudeLive", entries=[
        entry(kind="weekly_all", percent=40, resets=iso(20))])
    past = make_live(root, ".claudePast", entries=[
        entry(kind="weekly_all", percent=95, resets=iso(-3))])
    done, _, _ = run(["--claude-profile", str(live), "--claude-profile", str(past),
                      "--codex-home", str(make_codex_home(root, ".codexMix"))], root=root)
    body = {where: line for where, _pool, line in pool_rows(done.stdout)}
    # Position ranks nothing now, so the cell has to carry the distinction on its own: an
    # expired window and a current one are not comparable, and a bare percentage cannot say it.
    check("41 the stale cell says so in its own words",
          "ago" in body.get(".claudePast", ""), str(body))
    check("41 while the current one states the time it has left",
          "in " in body.get(".claudeLive", "") and "ago" not in body.get(".claudeLive", ""),
          str(body))
    check("41 the legend carries the diagnostic token",
          "[stale-after-reset]" in done.stdout, done.stdout)
    only_live, _, _ = run(["--claude-profile", str(live),
                           "--codex-home", str(root / ".codexMix")], root=root)
    check("41 and it is printed only when such a cell is on the page",
          "[stale-after-reset]" not in only_live.stdout, only_live.stdout)

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    coloured = make_live(root, ".claudeCol", entries=[entry(percent=42)])
    plain, _, _ = run(["--claude-profile", str(coloured), "--color=never"], root=root)
    forced, _, _ = run(["--claude-profile", str(coloured), "--color=always"], root=root)
    auto, _, _ = run(["--claude-profile", str(coloured)], root=root)
    check("42 --color=never emits no escape", "\x1b" not in plain.stdout, repr(plain.stdout[:200]))
    check("42 auto over a pipe emits no escape either -- this suite compares plain text",
          "\x1b" not in auto.stdout, repr(auto.stdout[:200]))
    check("42 --color=always does emit escapes", "\x1b" in forced.stdout)
    stripped = re.sub(r"\x1b\[[0-9;]*m", "", forced.stdout)
    # The load-bearing one: colour may change how the report LOOKS and nothing else. Widths are
    # computed on the plain cells, so stripping the escapes must give back the plain run exactly.
    check("42 stripping the colour yields byte-identical text",
          [ln.rstrip() for ln in stripped.splitlines()][2:]
          == [ln.rstrip() for ln in plain.stdout.splitlines()][2:],
          "\n".join(difflib.unified_diff(plain.stdout.splitlines(),
                                          stripped.splitlines(), lineterm=""))[:1200])
    check("42 the percentage really is painted, not just the title",
          "42%" in re.sub(r"\x1b\[[0-9;]*m", "", forced.stdout)
          and any("42%" in seg for seg in forced.stdout.split("\x1b[")), forced.stdout[:300])

    # `auto` must actually turn colour ON at a terminal -- over a pipe every branch looks alike,
    # so a renderer that only ever coloured under `--color=always` would pass everything above.
    controller, follower = pty.openpty()
    seen_chunks: list[bytes] = []

    def drain() -> None:
        while True:
            try:
                chunk = os.read(controller, 65536)
            except OSError:
                return
            if not chunk:
                return
            seen_chunks.append(chunk)

    reader_thread = threading.Thread(target=drain, daemon=True)
    reader_thread.start()
    env = dict(os.environ)
    env["HOME"] = str(root / "home")
    env["PATH"] = f"{install_stub(root)}{os.pathsep}{env['PATH']}"
    env["STUB_RECORD"] = str(root / "rec.json")
    env["STUB_TRANSCRIPT"] = str(root / "tr.txt")
    env["STUB_MODE"] = "ok"
    env["STUB_RESULT"] = json.dumps(DEFAULT_RESULT)
    env["STUB_SECURITY_MARKER"] = str(root / "sec.txt")
    # `.claudeCol` plants a valid sentinel bearer (see `coloured` above), so this run also needs
    # the HTTPS stub -- without it, this is the one spawn site in the suite that would reach the
    # real api.anthropic.com.
    pty_marker, _pty_log = stub_network(root, env)
    env.pop("NO_COLOR", None)
    subprocess.run([sys.executable, str(SCRIPT), "--claude-profile", str(coloured)],
                   stdout=follower, stderr=subprocess.DEVNULL, env=env, timeout=90)
    os.close(follower)
    reader_thread.join(timeout=20)
    os.close(controller)
    seen = b"".join(seen_chunks)
    check("42 auto AT A TERMINAL turns colour on", b"\x1b[" in seen, repr(seen[:200]))
    # Aborts rather than a soft check, consistent with `run()` -- this spawn also plants a valid
    # sentinel bearer and could otherwise reach the real network unstubbed.
    pty_marker_lines = (pty_marker.read_text(encoding="utf-8").splitlines()
                        if pty_marker.exists() else [])
    require_stub_loaded(pty_marker_lines,
                        [sys.executable, str(SCRIPT), "--claude-profile", str(coloured)])

    env["NO_COLOR"] = "1"
    done_no, _, _ = run(["--claude-profile", str(coloured)], root=root,
                        extra_env={"NO_COLOR": "1"})
    check("42 NO_COLOR is honoured", "\x1b" not in done_no.stdout)

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    home = make_codex_home(root, ".codexVoucher")
    granted = epoch(-1)
    expires = epoch(24 * 20)
    done, _, _ = run(["--claude-profile", str(make_live(root, ".claudeV",
        entries=[entry()])), "--codex-home", str(home)], root=root, stub_result=dict(
        DEFAULT_RESULT, rateLimitResetCredits={"availableCount": 1, "credits": [
            {"id": "x", "status": "available", "grantedAt": granted, "expiresAt": expires,
             "title": "Full reset"}]}))
    band = voucher_band(done.stdout)
    check("43 the voucher band carries the vendor's own title", any("Full reset" in r for r in band),
          str(band))
    check("43 and says when it expires", any("expires" in r for r in band), str(band))
    check("43 with the time left beside it", any("in 19d" in r or "in 20d" in r for r in band),
          str(band))
    check("43 the run stays clean", done.returncode == 0, done.stdout)

    # Expiry and title are OPTIONAL in the payload. A home that reports a bare count must render,
    # not gap -- the same rule the count itself already lives under.
    bare, _, _ = run(["--claude-profile", str(root / ".claudeV"), "--codex-home", str(home)],
                     root=root, stub_result=dict(DEFAULT_RESULT, rateLimitResetCredits={
                         "availableCount": 3}))
    check("43 a bare count with no credit list still renders",
          any(row.split()[1:2] == ["3"] for row in voucher_band(bare.stdout)),
          str(voucher_band(bare.stdout)))
    check("43 and does not gap the run", bare.returncode == 0, bare.stdout)

    widest = max((len(ln) for ln in done.stdout.splitlines()), default=0)
    check("44 no rendered line runs past 110 columns", widest <= 110, f"{widest}: {done.stdout}")

# --- 45 -- the voucher contract under a zero count and hostile optional detail ------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    claude_ok = make_live(root, ".claudeZ", entries=[entry()])
    home = make_codex_home(root, ".codexZ")

    # A REPORTED zero is an integer, and must not be reworded. `0` and `not reported` are two
    # different facts -- a measured empty balance, and a backend that sent no voucher data at all
    # -- and a renderer that prints a word for the number erases the difference.
    zero, _, _ = run(["--claude-profile", str(claude_ok), "--codex-home", str(home)], root=root,
                     stub_result=dict(DEFAULT_RESULT,
                                      rateLimitResetCredits={"availableCount": 0}))
    band = voucher_rows(zero.stdout, ".codexZ")
    check("45 a reported zero prints the integer 0", len(band) == 1
          and band[0].split()[1] == "0", str(band))
    check("45 and never the word none", "none" not in " ".join(band), str(band))
    check("45 a zero count is still a clean run", zero.returncode == 0, zero.stdout)

    # ... and it must not be STYLED as a voucher there is one of. Every assertion above runs
    # through a pipe with painting off, so a renderer that dropped the zero branch would paint a
    # measured zero bold green -- correct text, and a colour that says the opposite.
    lit, _, _ = run(["--claude-profile", str(claude_ok), "--codex-home", str(home),
                     "--color=always"], root=root,
                    stub_result=dict(DEFAULT_RESULT,
                                     rateLimitResetCredits={"availableCount": 0}))
    zero_line = voucher_rows(lit.stdout, ".codexZ")
    check("45 a coloured zero is dimmed, not painted as available",
          len(zero_line) == 1 and "\x1b[2m0\x1b[0m" in zero_line[0], repr(zero_line))
    one, _, _ = run(["--claude-profile", str(claude_ok), "--codex-home", str(home),
                     "--color=always"], root=root,
                    stub_result=dict(DEFAULT_RESULT,
                                     rateLimitResetCredits={"availableCount": 1}))
    one_line = voucher_rows(one.stdout, ".codexZ")
    check("45 a coloured non-zero IS painted as available",
          len(one_line) == 1 and "\x1b[1;32m1\x1b[0m" in one_line[0], repr(one_line))

    # Optional detail may NEVER gap the candidate. Each of these is a shape the vendor could
    # send; every one must still print the validated count and every usage row beside it.
    for label, credits in (
        ("credits is not a list", 7),
        ("credits is a string", "nope"),
        ("a credit is not an object", [42]),
        ("an overlong title", [{"status": "available", "title": "T" * 400,
                                "expiresAt": epoch(48)}]),
        ("a control-bearing title", [{"status": "available", "title": "a\u0007b",
                                      "expiresAt": epoch(48)}]),
        ("an unusable expiry", [{"status": "available", "title": "Full reset",
                                 "expiresAt": "tomorrow"}]),
        ("no available credit", [{"status": "spent", "title": "Full reset"}]),
    ):
        done, _, _ = run(["--claude-profile", str(claude_ok), "--codex-home", str(home)],
                         root=root, stub_result=dict(DEFAULT_RESULT, rateLimitResetCredits={
                             "availableCount": 2, "credits": credits}))
        band = voucher_rows(done.stdout)
        rows = band[next(n for n, row in enumerate(band) if row.startswith(".codexZ")):]
        check(f"45 {label} does not gap the run", done.returncode == 0,
              f"rc={done.returncode}\n{done.stdout}")
        check(f"45 {label} still prints the validated count",
              sum(int(row.removeprefix(".codexZ").split()[0]) for row in rows) == 2, str(rows))
        check(f"45 {label} keeps the usage rows beside it", "54%" in done.stdout, done.stdout)

# --- 46 -- a candidate-level diagnostic must still REACH stdout ---------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # The suite harvests `[token]`s from stdout and checks them against the enum. That oracle is
    # only as good as the tokens that actually print, so this pins the candidate-level path
    # explicitly: blanking the code after _examine still exits 1 and still warns, and would
    # otherwise pass every other check while the token silently vanished from the report.
    unreadable = make_claude(root, ".claudeNo", {})
    (unreadable / ".credentials.json").write_text("{ not json", encoding="utf-8")
    done, _, _ = run(["--vendor", "claude", "--claude-profile", str(unreadable)], root=root)
    body = done.stdout.split("warnings")[0]
    check("46 the candidate diagnostic reaches the report body",
          ".claudeNo [response-malformed]" in body, done.stdout)
    check("46 and the run gaps", done.returncode == 1, f"rc={done.returncode}")

# --- 47 -- column arithmetic is measured in terminal columns, not code points -------------------

check("47 a CJK character counts as two columns", R._width("\u4e2d") == 2)
check("47 an ASCII character counts as one", R._width("a") == 1)
check("47 a combining mark adds nothing", R._width("e\u0301") == 1, str(R._width("e\u0301")))
check("47 a figure drops the zero it never measured", R._figure(42.0) == "42")
check("47 and keeps a fraction the vendor did report", R._figure(7.5) == "7.5")
check("47 a percentage measures the columns it prints", R._width(R._figure(100.0) + "%") == 4)
check("47 padding fills to the column count, not the code-point count",
      R._width(R._pad("\u4e2d\u4e2d", 8)) == 8, repr(R._pad("\u4e2d\u4e2d", 8)))

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    wide = make_live(root, ".claude\u4e2d\u6587", entries=[entry(percent=42)])
    # A Codex home too: with none, the Codex side reports no candidates and gaps the run, which
    # would make the clean-exit assertion below about the fixture rather than about the name.
    done, _, _ = run(["--claude-profile", str(wide),
                      "--codex-home", str(make_codex_home(root, ".codexW"))], root=root)
    check("47 a wide profile name does not gap the run", done.returncode == 0, done.stdout)
    rows = [ln for ln in done.stdout.splitlines() if "42%" in ln]
    header = [ln for ln in done.stdout.splitlines() if "SOURCE" in ln]
    # The SOURCE cell is the last on the line and the only one that is never padded, so it is
    # where every earlier column's arithmetic lands. A `len()`-based renderer under-counts the
    # wide name and the whole row slides left, which is the defect this fixture exists for.
    source = R._source("live 12:00", R.CLAUDE_GROUP)
    check("47 and the row's SOURCE column starts at the header's column",
          len(rows) == 1 and source in rows[0]
          and R._width(rows[0][:rows[0].index(source)])
          == R._width(header[0][:header[0].index("SOURCE")]),
          f"{rows[0]!r} vs {header[0]!r}")

# --- 48 -- the vendor stays readable off the row, and the tie-break is complete -----------------

# Under --live BOTH vendors are live, and two candidates can share a directory basename, so the
# source cell has to distinguish them or the flat table can print two indistinguishable rows.
check("48 a live Claude row reads `api`", R._source("live 26 Aug 19:00 CEST", R.CLAUDE_GROUP)
      == "api")
check("48 a live Codex row reads `live`", R._source("live 26 Aug 19:00 CEST", R.CODEX_GROUP)
      == "live")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    same = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=6)
    live_row = R.Record("weekly_all", R.REPORTED, percent=40.0, resets=same,
                        freshness="live 26 Aug 19:00 CEST")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        R._render([(R.CLAUDE_GROUP, "/tmp/dup/.dup", ".dup", [live_row])], [],
                  datetime.datetime.now(datetime.timezone.utc), R.Paint(False),
                  codex_examined=False)
    check("48 and the renderer prints it, so the vendor is recoverable from the row",
          " api" in out.getvalue(), out.getvalue())

# The tie-break must reach freshness: two rows alike in every earlier key but visibly different
# on the page would otherwise swap places when the arguments are reversed.
def freshness_twin(age: str) -> Any:
    pool = R.Pool("/tmp/.x", ".x", R.CLAUDE_GROUP, "all")
    pool.cells["weekly"] = R.Record("weekly_all", R.REPORTED, percent=50.0, resets=same,
                                    freshness=age, family="all", window="weekly")
    return pool


twins = [freshness_twin("live 19:00"), freshness_twin("live 11:00")]
check("48 the ordering is total down to freshness",
      [pool.freshness() for pool in R._sorted_pools(twins)]
      == [pool.freshness() for pool in R._sorted_pools(list(reversed(twins)))],
      str([pool.freshness() for pool in R._sorted_pools(twins)]))
check("48 and it is the earlier observation that sorts first",
      R._sorted_pools(twins)[0].freshness() == "live 11:00",
      R._sorted_pools(twins)[0].freshness())

# --- 49 -- what a vendor may put on the page ----------------------------------------------------

# Every string `_text` guards is PRINTED, so the rule is about forging report structure, not
# about tidiness. Authored with chr() throughout: pasting these characters literally into a
# source file is how they end up invisible in a diff and silently wrong.
LINE_SEPARATOR, PARAGRAPH_SEPARATOR, RIGHT_TO_LEFT_OVERRIDE = chr(0x2028), chr(0x2029), chr(0x202E)
for label, character, allowed in (
    ("U+2028 LINE SEPARATOR", LINE_SEPARATOR, False),
    ("U+2029 PARAGRAPH SEPARATOR", PARAGRAPH_SEPARATOR, False),
    ("U+202E RIGHT-TO-LEFT OVERRIDE", RIGHT_TO_LEFT_OVERRIDE, False),
    ("U+200D ZERO WIDTH JOINER", chr(0x200D), False),
    ("U+0007 BEL", chr(0x07), False),
    ("a lone surrogate", chr(0xD800), False),
    # Zs is deliberately allowed: a vendor label may hold a no-break space, and refusing it would
    # be a check the field's owner could never clear.
    ("U+00A0 NO-BREAK SPACE", chr(0xA0), True),
    ("U+3000 IDEOGRAPHIC SPACE", chr(0x3000), True),
):
    try:
        R._text("a" + character + "b")
        verdict = True
    except R.Malformed:
        verdict = False
    check(f"49 _text {'accepts' if allowed else 'refuses'} {label}", verdict == allowed)

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # The whole point, end to end: `str.splitlines()` breaks on U+2028, so a title carrying one
    # would add lines to the report that look like the report's own -- forged structure out of
    # vendor JSON, on a run that stays clean.
    forged = f"Full{LINE_SEPARATOR}warnings{LINE_SEPARATOR}  trusted"
    done, _, _ = run(["--claude-profile", str(make_live(root, ".claudeU",
        entries=[entry()])), "--codex-home", str(make_codex_home(root, ".codexU"))],
        root=root, stub_result=dict(DEFAULT_RESULT, rateLimitResetCredits={
            "availableCount": 1, "credits": [{"status": "available", "title": forged,
                                              "expiresAt": epoch(48)}]}))
    check("49 a separator-bearing title cannot forge a line",
          not any(line.strip() == "trusted" for line in done.stdout.splitlines()), done.stdout)
    check("49 nor a second warnings heading",
          done.stdout.count("warnings") == 0, done.stdout)
    check("49 the title is simply dropped, and the count still prints",
          any(row.split()[1:2] == ["1"] for row in voucher_band(done.stdout)),
          str(voucher_band(done.stdout)))
    check("49 and the run stays clean", done.returncode == 0, done.stdout)

# --- 50 -- width is per GRAPHEME CLUSTER, not per code point ------------------------------------

for label, text, columns in (
    ("a thumbs-up with a skin tone", chr(0x1F44D) + chr(0x1F3FD), 2),
    ("an emoji with a variation selector", chr(0x1F600) + chr(0xFE0F), 2),
    ("a ZWJ family cluster", chr(0x1F468) + chr(0x200D) + chr(0x1F469), 2),
    ("a bare wide emoji", chr(0x1F600), 2),
    ("a CJK ideograph", chr(0x4E2D), 2),
    ("plain ASCII", "abc", 3),
):
    check(f"50 {label} measures {columns} columns", R._width(text) == columns,
          f"{text!r} -> {R._width(text)}")
check("50 padding a cluster fills to the column count",
      R._width(R._pad(chr(0x1F44D) + chr(0x1F3FD), 6)) == 6)

# --- 51 -- the voucher band's own vocabulary and its one unescaped field ------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    claude_v = make_live(root, ".claudeV2", entries=[entry()])
    home_v = make_codex_home(root, ".codexV2")

    def voucher_run(credit, colour=False):
        argv = ["--claude-profile", str(claude_v), "--codex-home", str(home_v)]
        if colour:
            argv.append("--color=always")
        done, _, _ = run(argv, root=root, stub_result=dict(
            DEFAULT_RESULT, rateLimitResetCredits={"availableCount": 1, "credits": [credit]}))
        return done

    # The title is the ONE printed vendor string that used to skip _safe_name, and it lands in
    # exactly the slot the report's own `expires <date>  in <N>d` pair occupies -- so a title
    # spelling that pair out reads as the report's own claim about when the voucher lapses.
    forged = voucher_run({"status": "available", "title": "expires 31 Dec 2099 CEST  in 9999d"})
    band = voucher_rows(forged.stdout, ".codexV2")
    check("51 a title is quoted, so it cannot pose as the report's own expiry",
          len(band) == 1 and '"expires 31 Dec 2099 CEST  in 9999d"' in band[0], str(band))
    check("51 and no genuine expiry is claimed beside it",
          band and band[0].count("expires") == 1, str(band))

    # A no-break space is legitimate in a vendor label and _text allows it -- but it must PRINT
    # as an escape like every other name, not as an invisible space.
    nbsp = voucher_run({"status": "available", "title": "Full" + chr(0xA0) + "reset"})
    band = voucher_rows(nbsp.stdout, ".codexV2")
    check("51 an invisible space in a title is escaped, not printed",
          bool(band) and chr(0xA0) not in band[0] and "xa0" in band[0], str(band))
    # Pinned exactly: ONE literal backslash before xa0, not the doubled one a second escaping adds.
    check("51 the escape is a single backslash, not doubled",
          bool(band) and '"Full\\xa0reset"' in band[0] and "\\\\xa0" not in band[0], str(band))

    # An expired voucher is not a window that reset. `_relative`'s "reset ... ago" is the wrong
    # noun, and a lapsed voucher is exactly the case the operator needs stated plainly.
    lapsed = voucher_run({"status": "available", "title": "Full reset", "expiresAt": epoch(-400 * 24)})
    band = voucher_rows(lapsed.stdout, ".codexV2")
    check("51 a lapsed voucher reads `expired`",
          bool(band) and "expired" in band[0] and "ago" not in band[0], str(band))
    live_v = voucher_run({"status": "available", "title": "Full reset", "expiresAt": epoch(48)})
    band = voucher_rows(live_v.stdout, ".codexV2")
    check("51 and one still in date reads the time left",
          bool(band) and "in 1d" in band[0] and "expired" not in band[0], str(band))

# --- 52 -- the dim rides the CELL, because a figure that is not current sits beside one -------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # Both windows of ONE account, one current and one whose reset has passed. They now share a
    # line, so the distinction can no longer be carried by a section heading above a block --
    # only the cell itself can say that its figure is not comparable to its neighbour's.
    mixed = make_live(root, ".claudeDim", entries=[
        entry(kind="weekly_all", percent=40, resets=iso(20)),
        entry(kind="session", percent=95, resets=iso(-3)),
    ])
    done, _, _ = run(["--claude-profile", str(mixed), "--color=always"], root=root)
    rows = [ln for ln in done.stdout.splitlines() if "95%" in ln]

    def opening_code(row: str, needle: str) -> str:
        """The escape that paints the run `needle` sits in -- what a reader actually sees."""
        head = row[:row.index(needle)]
        return head[head.rindex("\x1b[") + 2:head.rindex("m")] if "\x1b[" in head else ""

    check("52 both figures are on one row", len(rows) == 1 and "40%" in rows[0], str(rows))
    check("52 the stale cell recedes", bool(rows) and opening_code(rows[0], "95%").startswith("2;"),
          repr(rows[0] if rows else ""))
    check("52 while the current cell beside it keeps full weight",
          bool(rows) and not opening_code(rows[0], "40%").startswith("2"),
          repr(rows[0] if rows else ""))
    check("52 and the hue still tracks consumption, not the dim",
          bool(rows) and opening_code(rows[0], "95%").endswith(R.RED)
          and opening_code(rows[0], "40%") == R.GREEN, repr(rows[0] if rows else ""))

# --- 53 -- one layout for every row -------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # BOTH candidate names are two characters, so the WHERE column's widest value is narrower
    # than the word WHERE. That is the only column a real report can drive under its own label,
    # and without the floor the header prints `WHEREPOOL` with nothing between them. The Codex
    # home supplies the long POOL values and a second, differently shaped source cell.
    mixed = make_live(root, ".a", entries=[
        entry(kind="session", percent=40, resets=iso(20)),
        entry(kind="weekly_all", percent=95, resets=iso(-3)),
    ])
    done, _, _ = run(["--claude-profile", str(mixed),
                      "--codex-home", str(make_codex_home(root, ".b"))], root=root,
                     stub_result=dict(DEFAULT_RESULT, rateLimits=dict(
                         DEFAULT_RESULT["rateLimits"], limitId="codex_twin")))
    header = [ln for ln in done.stdout.splitlines() if "SOURCE" in ln][0]
    labels = ("WHERE", "POOL", "5H", "WEEKLY", "SOURCE")
    # Not "a space follows each label" -- that stays true when a LATER column is too narrow. Each
    # label must occupy its own column, so the header must equal the labels padded to the widths
    # the rows use, which is what the floor exists to guarantee.
    for label in labels[:-1]:
        check(f"53 the header keeps a gap after {label}", f"{label} " in header, repr(header))
    starts_at = [header.index(label) for label in labels]
    check("53 the header's labels are in column order and never run together",
          starts_at == sorted(starts_at)
          and all(nxt - at > len(label) for at, nxt, label in
                  zip(starts_at, starts_at[1:], labels)),
          repr(header))

    # One layout for every row. SOURCE is the last cell on the line and the only one never
    # padded, so every earlier column's arithmetic lands on where it starts; a per-row width
    # would move it, and a table whose columns move down the page is not a table.
    body = [line for _w, _p, line in pool_rows(done.stdout)]
    source_at = {R._width(ln[:len(ln) - len(ln.split()[-1])]) for ln in body}
    check("53 every row starts its SOURCE column at the same place",
          len(body) >= 3 and len(source_at) == 1, f"{source_at} in {body}")
    check("53 and that is where the header puts it",
          source_at and source_at.pop() == R._width(header[:header.index("SOURCE")]),
          repr(header))
    check("53 no rendered line runs past 110 columns",
          max(R._width(ln) for ln in done.stdout.splitlines()) <= 110, done.stdout)

    # A report whose pools are ALL stale still needs column names.
    # No Codex home on purpose: a Codex row would be CURRENT, which is the condition that hides
    # this defect. The run gaps on the absent Codex side, which is beside the point being made.
    stale_only = make_live(root, ".claudeAllStale", entries=[
        entry(kind="session", percent=71, resets=iso(-5))])
    done, _, _ = run(["--claude-profile", str(stale_only)], root=root)
    check("53 a report with no current rows still prints the header",
          any("WHERE" in ln and "SOURCE" in ln for ln in done.stdout.splitlines()), done.stdout)
    check("53 above the row it belongs to",
          done.stdout.index("WHERE") < done.stdout.index("71%"), done.stdout)
    check("53 and that row is marked as the previous window",
          any("71%" in ln and "ago" in ln for ln in done.stdout.splitlines()), done.stdout)

# The short RESET labels stay distinguishable -- that distinction is why the cell carries the
# note at all, and the long prose would set the column width for every row.
check("53 an inactive pool and an absent reset time still read differently",
      R.RESET_LABELS["inactive, no reset time reported"]
      != R.RESET_LABELS["no reset time reported by the backend"])
check("53 an unmapped note falls through to itself, wide but correct",
      R.RESET_LABELS.get("something new", "something new") == "something new")
check("53 and no label survives for a state the report no longer produces",
      "inactive, no current window" not in R.RESET_LABELS, str(sorted(R.RESET_LABELS)))

# --- 58 -- `is_active` marks the BINDING pool; it does not withdraw a current window ------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # MEASURED across four real accounts: exactly one pool per account carries `is_active`, and
    # it is whichever one binds first. A five-hour window 9% used and resetting in 17 minutes
    # carried `is_active: false` because the weekly pool was the binding one -- and was rendered
    # as "no current window", dimmed, with its reset time greyed out along with it.
    binding = make_live(root, ".claudeAct", entries=[
        entry(kind="weekly_all", percent=87, resets=iso(57), active=True),
        entry(kind="session", percent=9, resets=iso(0.3), active=False),
    ])
    done, _, _ = run(["--claude-profile", str(binding), "--color=always",
                      "--codex-home", str(make_codex_home(root, ".codexAct"))], root=root)
    row = [ln for ln in done.stdout.splitlines() if "9%" in ln]
    check("58 a non-binding window with a future reset states its reset time",
          len(row) == 1 and "in 17m" in row[0], repr(row))

    def opening_code(line: str, needle: str) -> str:
        head = line[:line.index(needle)]
        return head[head.rindex("\x1b[") + 2:head.rindex("m")] if "\x1b[" in head else ""

    check("58 and is not dimmed for it",
          bool(row) and not opening_code(row[0], "9%").startswith("2"), repr(row))
    check("58 while the binding pool beside it reads exactly the same way",
          bool(row) and not opening_code(row[0], "87%").startswith("2"), repr(row))

    # What `is_active` still decides for a pool reporting NO reset time at all: WHICH quiet state
    # it is. The vendor sends `resets_at: null` with `is_active: false` for a window it has
    # nothing to say about, and that reads `inactive`; the same pair with `is_active: true` reads
    # `unopened` (section 65). Whether such a pool is malformed at all is decided by CONSUMPTION,
    # not by this flag -- an active pool above 0% has a window open and must report its reset.
    # `resets_at` literally null -- `entry()`'s own default stands in for "unspecified", so the
    # null has to be written onto the dict rather than passed through it.
    quiet = make_live(root, ".claudeQuiet", entries=[
        dict(entry(kind="weekly_all", percent=0, active=False), resets_at=None)])
    plain, _, _ = run(["--claude-profile", str(quiet),
                       "--codex-home", str(root / ".codexAct")], root=root)
    check("58 a pool with no reset time at all still reads `inactive`",
          any("inactive" in ln for ln in plain.stdout.splitlines()), plain.stdout)
    check("58 and does not gap the run", plain.returncode == 0, plain.stdout)

# --- 54 -- the pivot: an allowance is a row, a window is a column, nothing is overwritten ------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # `codex_twin` in DEFAULT_RESULT carries TWO windows of equal duration under one limit id --
    # a shape the vendor's schema permits. Both would key the same cell, and the second would
    # silently overwrite the first, so the pool splits into two rows of the same column instead.
    done, _, _ = run(["--claude-profile", str(make_live(root, ".claudeTwin",
                                                          entries=[entry()])),
                      "--codex-home", str(make_codex_home(root, ".codexTwin"))], root=root,
                     stub_result=dict(DEFAULT_RESULT, rateLimits=dict(
                         DEFAULT_RESULT["rateLimits"], limitId="codex_twin")))
    twins = [ln for ln in done.stdout.splitlines() if "codex_twin" in ln]
    check("54 a pool with two same-duration windows takes two rows, not one cell",
          len(twins) == 2, str(twins))
    check("54 and both figures survive",
          any("11%" in ln for ln in twins) and any("22%" in ln for ln in twins), str(twins))
    check("54 each naming the slot it came from",
          all(("(primary)" in ln) != ("(secondary)" in ln) for ln in twins), str(twins))
    # Reading only the POOL column left the WINDOW wiring unpinned: both rows would still name
    # their slot with the column derived from the RPC slot name instead of the duration.
    header = [ln for ln in done.stdout.splitlines() if "SOURCE" in ln][0]
    check("54 and both sit under the column their duration names",
          "5H" in header and all(ln.index("11%" if "11%" in ln else "22%")
                                 >= header.index("5H") for ln in twins), repr(header))
    check("54 the run stays clean", done.returncode == 0, done.stdout)

# A record built without a place keeps its own name for both, so it opens its own row and its
# own column -- never a silent share of a cell belonging to some other pool.
loose = R.Record("something-new", R.REPORTED, percent=5.0)
check("54 a record with no declared place falls back to its own name",
      (loose.family, loose.window) == ("something-new", "something-new"),
      f"{loose.family} / {loose.window}")

# --- 55 -- the DEFAULT profile keeps its config beside ~/.claude, not inside it ----------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    sandbox = root / "home"
    sandbox.mkdir(parents=True, exist_ok=True)
    # A default profile can have two contradictory copies. Neither is live evidence.
    prof = make_claude(sandbox, ".claude", cached(entries=[entry(percent=41)]))
    (sandbox / ".claude.json").write_text(json.dumps(cached(entries=[entry(percent=87)])))
    for selection in ([], ["--claude-profile", str(prof)]):
        done, _, _ = run(["--vendor", "claude", *selection], root=root)
        check("55 default profile never reads either disk figure",
              done.returncode == 1 and ".claude [http-error]" in done.stdout
              and "87%" not in done.stdout and "41%" not in done.stdout, done.stdout)
    other = make_claude(sandbox, ".claude2", cached(entries=[entry(percent=61)]))
    done, _, _ = run(["--vendor", "claude", "--claude-profile", str(other)], root=root)
    check("55 a named profile ignores its disk figure too",
          done.returncode == 1 and ".claude2 [http-error]" in done.stdout and "61%" not in done.stdout,
          done.stdout)

# --- 56 -- the subscription flag has no bearing on the usage response --------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    profile = make_claude(root, ".claudeSpent", {"hasAvailableSubscription": False})
    args = ["--vendor", "claude", "--claude-profile", str(profile)]
    done, _, _ = run(args, root=root, https_status=200,
                     https_body=json.dumps({"limits": [entry(kind="weekly_all", percent=100)]}))
    check("56 a live reading survives a false subscription flag",
          done.returncode == 0 and "100%" in done.stdout, done.stdout)
    done, _, _ = run(args, root=root)
    check("56 a failed read makes no billing claim",
          done.returncode == 1 and "[http-error]" in done.stdout and "no-subscription" not in done.stdout,
          done.stdout)

# --- 57 -- the pool column carries the vendor's own name for the pool, not its internal id ------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    claude_n = make_live(root, ".claudeN", entries=[entry()])
    home_n = make_codex_home(root, ".codexN")

    def named_run(by_id, spends_from):
        # Exactly one pool renders -- the one the selector names -- so the naming rule is read
        # off that pool. The FILTER itself has its own cases in 18.
        done, _, _ = run(["--claude-profile", str(claude_n), "--codex-home", str(home_n)],
                         root=root, stub_result={
                             "rateLimits": {"limitId": spends_from},
                             "rateLimitsByLimitId": by_id,
                             "rateLimitResetCredits": {"availableCount": 0}})
        return done, [pool for where, pool, _l in pool_rows(done.stdout) if where == ".codexN"]

    WINDOW = {"usedPercent": 4, "windowDurationMins": 10080, "resetsAt": epoch(70)}
    # `codex_bengalfox` and `base_model_inference` are internal ids; the backend names the same
    # pools in the same object, and the id is unreadable to the person the report is for.
    done, named = named_run({
        "codex_bengalfox": {"limitId": "codex_bengalfox", "limitName": "GPT-5.3-Codex-Spark",
                            "primary": WINDOW}}, "codex_bengalfox")
    check("57 a pool with a limitName is printed under it",
          named == ["GPT-5.3-Codex-Spark"], str(named))
    check("57 and its internal id is not on the page",
          "codex_bengalfox" not in done.stdout, done.stdout)
    check("57 the run stays clean", done.returncode == 0, done.stdout)

    # Null, which the schema permits explicitly.
    _done, named = named_run({"codex": {"limitId": "codex", "limitName": None,
                                        "primary": WINDOW}}, "codex")
    check("57 a null limitName leaves the id standing", named == ["codex"], str(named))

    # Absent, not null: optional in the schema, and a .get default answers only the absent case.
    _done, named = named_run({"codex_x": {"limitId": "codex_x", "primary": WINDOW}}, "codex_x")
    check("57 an absent limitName leaves the id standing", named == ["codex_x"], str(named))

    # Detail may never gap a candidate: a name this module refuses is DROPPED, and the pool's
    # numbers still print under its id. The same rule the voucher title lives under.
    done, named = named_run({
        "codex_e": {"limitId": "codex_e", "limitName": "Spark" + chr(0x2028) + "warnings",
                    "primary": WINDOW}}, "codex_e")
    check("57 a name that forges structure is dropped, not raised",
          named == ["codex_e"], str(named))
    check("57 and it does not gap the home",
          done.returncode == 0 and "4%" in done.stdout, done.stdout)

# --- 59 -- no live failure can be hidden by a stale or fresh disk figure -----------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    for token, reset, diagnostic in [(False, -5, "keychain-denied"), (True, 40, "http-error")]:
        profile = make_claude(root, f".claude{token}", cached(entries=[
            entry(kind="weekly_all", percent=71, resets=iso(reset))]), token=token)
        for legacy in ([], ["--live"]):
            done, _, _ = run(["--vendor", "claude", "--json", "--claude-profile", str(profile),
                              *legacy], root=root)
            data = json.loads(done.stdout)
            row, = data["profiles"]
            check("59 live gap reaches JSON with no cached record",
                  done.returncode == 1 and row["diagnostic"] == diagnostic
                  and row["state"] == "gap" and row["records"] == [] and data["warnings"],
                  done.stdout)
            check("59 only a valid login attempts a request", len(done.https_requests) == int(token))

# --- 60 -- the round-1 review fixes, each pinned where it would silently regress ---------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    codex_60 = make_codex_home(root, ".codex60")

    # A pool is grouped by the CANDIDATE, never by its printable name. `--claude-profile` is
    # repeatable and takes paths under different parents, so two candidates can share a basename;
    # grouped by the printed name they merged into ONE row -- one account supplying the 5h figure
    # and the other the weekly, under one account's freshness, on a run that exited 0.
    (root / "a").mkdir(); (root / "b").mkdir()
    left = make_live(root / "a", ".claude", entries=[
        entry(kind="session", percent=10, resets=iso(3))])
    right = make_live(root / "b", ".claude", entries=[
        entry(kind="weekly_all", percent=90, resets=iso(50))])
    done, _, _ = run(["--claude-profile", str(left), "--claude-profile", str(right),
                      "--codex-home", str(codex_60)], root=root)
    same_name = [line for where, _pool, line in pool_rows(done.stdout) if where == ".claude"]
    check("60 two candidates sharing a basename stay two rows", len(same_name) == 2,
          str(same_name))
    check("60 and neither account's figure is attributed to the other",
          not any("10%" in line and "90%" in line for line in same_name), str(same_name))
    # Blanking the repeated WHERE is what would present them as one group, so it reads identity
    # too: both rows print the name, because they are not the same account.
    check("60 the second row is not blanked into the first's group",
          sum(1 for line in same_name if ".claude" in line) == 2, str(same_name))

    # The default profile keeps its config BESIDE its directory, so an installation that
    # authenticates through the Keychain has neither in-directory marker. Discovery dropped it
    # before the ledger, with no diagnostic, on a report that still exited 0 because the other
    # profiles kept the candidate list non-empty.
    sandbox = root / "home"
    sandbox.mkdir(parents=True, exist_ok=True)
    make_claude(sandbox, ".claude", None, token=False)          # the directory, and nothing in it
    (sandbox / ".claude.json").write_text("{}")
    inner = list((sandbox / ".claude").iterdir())
    check("60 the fixture really has no marker inside the directory", inner == [], str(inner))
    key = json.dumps({"claudeAiOauth": {"accessToken": SENTINEL_KEYCHAIN, "expiresAt": now_ms(1)}})
    done, _, _ = run(["--codex-home", str(codex_60)], root=root,
                     extra_env={"STUB_SECURITY_PAYLOAD": key}, https_status=200,
                     https_body=json.dumps({"limits": [entry(kind="weekly_all", percent=63)]}))
    check("60 a default profile with no in-directory marker is still discovered",
          "63%" in done.stdout, done.stdout)
    check("60 and the run stays clean", done.returncode == 0, done.stdout)

    # A window that GAPS has no validated kind to place it by, and the fallback names it after
    # its INDEX in the payload -- so a malformed `session` opened a row AND a column both called
    # `limits[0]`, while its healthy weekly sibling sat under `all`.
    broken = make_live(root, ".claudeBroken", entries=[
        entry(kind="session", percent="not-a-number", resets=iso(3)),
        entry(kind="weekly_all", percent=44, resets=iso(50)),
    ])
    done, _, _ = run(["--claude-profile", str(broken), "--codex-home", str(codex_60)], root=root)
    rows = [(pool, line) for where, pool, line in pool_rows(done.stdout)
            if where == ".claudeBroken"]
    check("60 a gapped window stays on its own pool's row",
          len(rows) == 1 and rows[0][0] == "all", str(rows))
    check("60 carrying its diagnostic beside the healthy sibling",
          bool(rows) and "[field-malformed]" in rows[0][1] and "44%" in rows[0][1], str(rows))
    # The payload index survives in the WARNING, which is where it belongs -- that line names
    # WHICH entry could not be read. What it may no longer do is name a pool or a column.
    check("60 and the payload index names no pool and opens no column",
          not any("limits[" in line for _w, _p, line in pool_rows(done.stdout))
          and "LIMITS[" not in done.stdout, done.stdout)
    check("60 while the warning still says which entry it was",
          "limits[0]" in done.stdout.split("warnings")[-1], done.stdout)
    check("60 the run still gaps, because a window went unread",
          done.returncode == 1, f"rc={done.returncode}")

# A `limitName` of nothing but spaces passes `_text`, which allows Zs deliberately, and would
# render a pool with no visible name at all.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    claude_b = make_live(root, ".claudeBlank", entries=[entry()])
    home_b = make_codex_home(root, ".codexBlank")
    done, _, _ = run(["--claude-profile", str(claude_b), "--codex-home", str(home_b)],
                     root=root, stub_result={
                         "rateLimits": {"limitId": "codex_w"},
                         "rateLimitsByLimitId": {"codex_w": {
                             "limitId": "codex_w", "limitName": "   ",
                             "primary": {"usedPercent": 4, "windowDurationMins": 10080,
                                         "resetsAt": epoch(70)}}},
                         "rateLimitResetCredits": {"availableCount": 0}})
    blank = [pool for where, pool, _l in pool_rows(done.stdout) if where == ".codexBlank"]
    check("60 a whitespace-only limitName is not a name", blank == ["codex_w"], str(blank))

# --- 61 -- the round-2 review fixes ------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # A Codex window that GAPS is placed by its DURATION, exactly as its healthy sibling is.
    # Falling back to the RPC slot name put a malformed five-hour window under a column called
    # PRIMARY, beside the very 5H column it belongs in.
    done, _, _ = run(["--claude-profile", str(make_live(root, ".claudeSlot",
                                                          entries=[entry()])),
                      "--codex-home", str(make_codex_home(root, ".codexSlot"))], root=root,
                     stub_result={
                         "rateLimits": {"limitId": "codex", "primary": {
                             "usedPercent": "not-a-number", "windowDurationMins": 300,
                             "resetsAt": epoch(4)}},
                         "rateLimitResetCredits": {"availableCount": 0}})
    header = [ln for ln in done.stdout.splitlines() if "SOURCE" in ln][0]
    gapped = [line for where, _p, line in pool_rows(done.stdout) if where == ".codexSlot"]
    check("61 a malformed Codex window opens no column of its own",
          "PRIMARY" not in header and "5H" in header, repr(header))
    check("61 and its diagnostic sits under the column its duration names",
          len(gapped) == 1 and "[field-malformed]" in gapped[0]
          and gapped[0].index("[field-malformed]") >= header.index("5H"), str(gapped))
    check("61 the run gaps, because a window went unread", done.returncode == 1,
          f"rc={done.returncode}")

# --- 62 -- the three fixes a mutation could still have reverted unnoticed ----------------------

# Fix 3, the removed collision machinery, rests on one property: the selector yields AT MOST one
# pool. Two ids can only ever share a label if that is false, so the property is what to pin.
WIN = {"usedPercent": 4, "windowDurationMins": 10080, "resetsAt": 1}
many = {"codex": {"limitId": "codex", "primary": WIN},
        "codex_other": {"limitId": "codex_other", "primary": WIN}}
picked = R._codex_spent_from({"limitId": "codex", "primary": WIN}, many)
check("62 a resolvable selector yields exactly one pool", list(picked) == ["codex"], str(picked))
picked = R._codex_spent_from({"limitId": "codex_top", "primary": WIN}, many)
check("62 and so does one answered by the top-level object",
      list(picked) == ["codex_top"], str(picked))
try:
    R._codex_spent_from({"limitId": "codex_none"}, many)
    resolved = True
except R.Malformed:
    resolved = False
check("62 an unresolvable selector yields none of them, rather than all", not resolved)

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # Fix 5. An unknown kind keeps its OWN name for both its row and its column. Placed by a
    # guess about its prefix it would join `all`, where it either overwrites the weekly figure
    # beside it or hides behind it -- and this fixture would look identical either way unless
    # the family and the column are both checked.
    unknown = make_live(root, ".claudeKind", entries=[
        entry(kind="weekly_bonus", percent=33, resets=iso(30)),
        entry(kind="weekly_all", percent=44, resets=iso(30)),
    ])
    done, _, _ = run(["--claude-profile", str(unknown),
                      "--codex-home", str(make_codex_home(root, ".codexKind"))], root=root)
    rows = [(pool, line) for where, pool, line in pool_rows(done.stdout)
            if where == ".claudeKind"]
    header = [ln for ln in done.stdout.splitlines() if "SOURCE" in ln][0]
    check("62 an unknown kind takes a row of its own, under its own name",
          sorted(pool for pool, _l in rows) == ["all", "weekly_bonus"], str(rows))
    check("62 and a column of its own, so it overwrites nothing",
          "WEEKLY_BONUS" in header and "WEEKLY " in header, repr(header))
    check("62 with both figures still on the page",
          "33%" in done.stdout and "44%" in done.stdout, done.stdout)
    check("62 the run stays clean", done.returncode == 0, done.stdout)

# --- 63 -- the corner the de-duplicated pool pointer moved ------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # No `rateLimitsByLimitId` at all, and a top-level object carrying neither window. The
    # pointer used to be derived twice -- once here, once in the selector -- and this shape hit
    # the copy that gapped the whole home, taking the voucher count with it. Derived once, it
    # follows the rule the selector's own handler states: the quota gaps, its siblings report.
    done, _, _ = run(["--claude-profile", str(make_live(root, ".claudeDup",
                                                          entries=[entry()])),
                      "--codex-home", str(make_codex_home(root, ".codexDup"))], root=root,
                     stub_result={"rateLimits": {"limitId": "codex"},
                                  "rateLimitResetCredits": {"availableCount": 3}})
    rows = [pool for where, pool, _l in pool_rows(done.stdout) if where == ".codexDup"]
    check("63 a windowless single-pool payload gaps the quota", rows == ["rateLimits"], str(rows))
    check("63 with the diagnostic naming what could not be read",
          "[payload-malformed]" in done.stdout and done.returncode == 1,
          f"rc={done.returncode}\n{done.stdout}")
    kept = [row for row in voucher_rows(done.stdout) if ".codexDup" in row]
    check("63 while the voucher count beside it still reports",
          len(kept) == 1 and kept[0].split()[1] == "3", str(kept))
    check("63 and the Claude side is untouched by it", "42%" in done.stdout, done.stdout)

# --- 64 -- a gap is the one cell that may not recede -------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # Every record `_row_or_gap` builds carries `percent is None`, so a missing-value test above
    # the GAP test answered for every gap on the page: the diagnostic saying a window went unread
    # rendered in the same dim as an inactive pool's `-`.
    broken = make_live(root, ".claudeRed", entries=[
        entry(kind="session", percent="not-a-number", resets=iso(3)),
        entry(kind="weekly_all", percent=44, resets=iso(50)),
    ])
    done, _, _ = run(["--claude-profile", str(broken), "--color=always",
                      "--codex-home", str(make_codex_home(root, ".codexRed"))], root=root)
    # The warnings block prints the same token; only the TABLE cell is under test here.
    row = [ln for ln in done.stdout.split("warnings")[0].splitlines()
           if "[field-malformed]" in ln]

    def opens_with(line: str, needle: str) -> str:
        head = line[:line.index(needle)]
        return head[head.rindex("\x1b[") + 2:head.rindex("m")] if "\x1b[" in head else ""

    check("64 a gap cell is painted red", len(row) == 1
          and opens_with(row[0], "[field-malformed]") == R.RED,
          repr(opens_with(row[0], "[field-malformed]") if row else row))
    check("64 and not dimmed like an ordinary missing value",
          bool(row) and not opens_with(row[0], "[field-malformed]").startswith("2"), repr(row))
    check("64 while the healthy figure beside it keeps its own hue",
          bool(row) and opens_with(row[0], "44%") == R.GREEN, repr(row))

# --- 65 -- an ACTIVE pool at 0% with no reset time is an unopened window, not a malformed one ---

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # MEASURED on a real profile that has consumed nothing: the vendor ships
    # `{"kind": "session", "percent": 0, "resets_at": null, "is_active": true}` -- the binding
    # pool of an account whose five-hour window has never OPENED. Read as drift, that gapped the
    # whole 5H cell of a profile whose only fault was going unused, and printed a warning about a
    # payload that was exactly what the vendor sends. `entry()`'s default stands in for
    # "unspecified", so the null is written onto the dict rather than passed through it.
    unused = make_live(root, ".claudeUnused", entries=[
        dict(entry(kind="session", percent=0, active=True), resets_at=None),
        dict(entry(kind="weekly_all", percent=0, active=False), resets_at=None),
    ])
    done, _, _ = run(["--claude-profile", str(unused),
                      "--codex-home", str(make_codex_home(root, ".codexUnused"))], root=root)
    body = done.stdout.split("warnings")[0]
    rows = [line for _w, pool, line in pool_rows(body) if pool == "all"]
    check("65 an unused account does not gap", "[field-malformed]" not in done.stdout, done.stdout)
    check("65 and the run stays clean", done.returncode == 0, f"rc={done.returncode}\n{done.stdout}")
    check("65 its unopened window states that in its own cell",
          len(rows) == 1 and "unopened" in rows[0], str(rows))
    # By POSITION, not by membership: the row carries both cells, so `"inactive" in row` is
    # satisfied by either one and cannot tell which pool got which label -- the exact thing this
    # check exists to pin. Column order on the line is 5H then WEEKLY.
    check("65 while the inactive sibling beside it still reads `inactive`",
          bool(rows) and rows[0].index("unopened") < rows[0].index("inactive"), str(rows))
    check("65 and both figures are still printed",
          bool(rows) and rows[0].count("0%") == 2, str(rows))

    # The other half of the rule, which is what keeps the relaxation from being a hole: an active
    # pool ABOVE zero has a window open by definition, so no reset time for it is still drift.
    used = make_live(root, ".claudeUsedNoReset", entries=[
        dict(entry(kind="session", percent=37, active=True), resets_at=None),
        entry(kind="weekly_all", percent=44, resets=iso(50)),
    ])
    done, _, _ = run(["--claude-profile", str(used),
                      "--codex-home", str(make_codex_home(root, ".codexUsed"))], root=root)
    gapped = [line for _w, _p, line in pool_rows(done.stdout.split("warnings")[0])
              if "[field-malformed]" in line]
    # That the healthy sibling survives its gap is section 26/33's subject, not this one's.
    check("65 an active pool with usage and no reset time still gaps",
          len(gapped) == 1 and "37%" not in gapped[0], str(gapped))

    # An INACTIVE pool carrying usage is untouched by the rule -- its window may simply have
    # closed, which no measurement here calls malformed. Pinned so the relaxation cannot be
    # "tidied" into a symmetric test that gaps a state the report used to accept.
    closed = make_live(root, ".claudeClosed", entries=[
        dict(entry(kind="session", percent=31, active=False), resets_at=None),
        entry(kind="weekly_all", percent=44, resets=iso(50)),
    ])
    done, _, _ = run(["--claude-profile", str(closed),
                      "--codex-home", str(make_codex_home(root, ".codexClosed"))], root=root)
    closed_rows = [line for _w, _p, line in pool_rows(done.stdout.split("warnings")[0])
                   if "31%" in line]
    check("65 an inactive pool with usage and no reset time still reads `inactive`",
          len(closed_rows) == 1 and "inactive" in closed_rows[0], str(closed_rows))
    check("65 and does not gap the run", done.returncode == 0, done.stdout)

    # The flat container has no `is_active` to consult, and the same profile carries the same
    # unopened window there: `{"utilization": 0, "resets_at": null}` under `five_hour`.
    # Keyed by `slug`, never by `expect`: a directory name derived from the expected TOKEN
    # collides the moment two cases expect the same one, and the second fixture would overwrite
    # the first while the loop still ran twice and reported two passes.
    for slug, label, five_hour, expect in (
        ("unopened", "an unopened window", {"utilization": 0, "resets_at": None}, "unopened"),
        ("used", "usage with no reset time",
         {"utilization": 55, "resets_at": None}, "[field-malformed]"),
    ):
        flat_root = root / f"flat-{slug}"
        make_live(flat_root, ".claudeFlat", flat={
            "five_hour": five_hour,
            "seven_day": {"utilization": 22, "resets_at": iso(50)},
        })
        done, _, _ = run(["--claude-profile", str(flat_root / ".claudeFlat"),
                          "--codex-home", str(make_codex_home(flat_root, ".codexFlat"))],
                         root=flat_root)
        flat_rows = [line for _w, _p, line in pool_rows(done.stdout.split("warnings")[0])
                     if "all (flat)" in line]
        # The healthy `seven_day` sibling on this row is section 33d's subject, on the identical
        # fixture; only the 5H cell is new here.
        check(f"65 flat {label}: the 5H cell says so", len(flat_rows) == 1
              and expect in flat_rows[0], str(flat_rows))

# The new short RESET label has to stay distinguishable from the two that were already there, for
# the same reason they do: the cell carries the note precisely because the state it names is not
# the others. That the older PAIR differs is section 53's check, not restated here.
check("65 an unopened window reads as neither of the other two quiet states",
      R.RESET_LABELS["no window opened yet"] not in (
          R.RESET_LABELS["inactive, no reset time reported"],
          R.RESET_LABELS["no reset time reported by the backend"]),
      str(sorted(R.RESET_LABELS.values())))

# --- 66 - 69: the footer lines are conditional, and the token-expired hint reaches both sites ---

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    foot_claude = make_live(root, ".claudeFoot", entries=[entry(percent=10)])
    foot_codex = make_codex_home(root, ".codexFoot")

    done_default, _, _ = run(["--claude-profile", str(foot_claude),
                              "--codex-home", str(foot_codex)], root=root)
    check("66 default mode does not print the retired --live footer hint",
          "--live fetches current Claude numbers" not in done_default.stdout, done_default.stdout)
    done_live, _, _ = run(["--live", "--claude-profile", str(foot_claude),
                           "--codex-home", str(foot_codex)], root=root)
    check("66 --live mode does not print it either",
          "--live fetches current Claude numbers" not in done_live.stdout, done_live.stdout)

    # 67 -- the two Codex app-server lines are true only once a Codex candidate's producer has
    # actually run. A candidate that never got that far -- gapped as candidate-unreadable before
    # any app-server was spoken to -- must not carry a claim about what reading it just did.
    done_missing, _, _ = run(["--claude-profile", str(foot_claude),
                              "--codex-home", str(root / "no-such-codex-home")], root=root)
    check("67 a codex home that cannot be read is candidate-unreadable",
          "[candidate-unreadable]" in done_missing.stdout, done_missing.stdout)
    check("67 and its producer never ran, so no app-server footer line prints",
          "reading Codex starts its app-server" not in done_missing.stdout, done_missing.stdout)
    check("67 the second app-server line is likewise absent",
          "Nothing here is ever redeemed" not in done_missing.stdout, done_missing.stdout)
    check("67 a codex home whose producer ran prints the app-server footer",
          "reading Codex starts its app-server" in done_default.stdout, done_default.stdout)
    check("67 and its second line prints too",
          "Nothing here is ever redeemed" in done_default.stdout, done_default.stdout)

    # 68 -- the stale legend's own wording, pinned so a future edit cannot silently retire the
    # `reading` phrasing back to `cache` without a test noticing.
    stale_root = root / "stalewording"
    make_live(stale_root, ".claudeStale",
                entries=[entry(resets=iso(-5), percent=67)])
    done_stale, _, _ = run(["--claude-profile", str(stale_root / ".claudeStale"),
                            "--codex-home", str(stale_root / ".nope")])
    check("68 the stale legend uses the current `reading` wording",
          "the reading predates its reset" in done_stale.stdout, done_stale.stdout)
    check("68 and not the retired `cache` wording",
          "the cache predates its reset" not in done_stale.stdout, done_stale.stdout)

    # 69 -- expired credentials are visible even when the profile has a stale cache.
    retry_root = root / "retryhint"
    retry_profile = make_claude(retry_root, ".claudeRetry",
                                cached(entries=[entry(resets=iso(-5), percent=67)],
                                       fetched_ms=now_ms(-72)))
    (retry_profile / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": SENTINEL_TOKEN, "expiresAt": now_ms(-1)}}),
        encoding="utf-8")
    done_retry, _, _ = run(["--claude-profile", str(retry_profile),
                            "--codex-home", str(make_codex_home(retry_root, ".codexClean"))],
                           root=retry_root)
    check("69 a stale window behind an expired credential is omitted",
          done_retry.returncode == 1 and "67%" not in done_retry.stdout, done_retry.stdout)
    check("69 the warning includes a sign-in hint",
          "NOT checked -- token-expired" in done_retry.stdout
          and "open Claude Code in that profile once" in done_retry.stdout, done_retry.stdout)
    check("69 no HTTPS request was ever attempted -- the token check stopped it first",
          done_retry.https_requests == [], str(done_retry.https_requests))
    assert_no_secret("69 default-mode retry hint", done_retry.stdout, done_retry.stderr)

# --- 70 / 71: #958, a live read AND a cache that both answer nothing is a GAP, not a quiet read
# off the cache's own (absent) answer -------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # A valid sentinel token (default) means the live read is attempted and fails against the
    # unset stub; the cache has no `cachedUsageUtilization` key at all to fall back on either.
    no_cache_profile = make_claude(root, ".claude958", {})
    codex_958 = make_codex_home(root, ".codex958")
    done_958, _, _ = run(["--claude-profile", str(no_cache_profile),
                          "--codex-home", str(codex_958)], root=root)
    check("70 neither source answering gaps the run",
          done_958.returncode == 1, f"rc={done_958.returncode}\n{done_958.stdout}")
    check("70 the warning names the live failure",
          "NOT checked -- http-error" in done_958.stdout.split("warnings")[-1], done_958.stdout)
    check("70 no Claude usage row is printed for this profile",
          not any(where == ".claude958" for where, _pool, _line in pool_rows(done_958.stdout)),
          done_958.stdout)

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # No credential at all this time -- the live read fails at the token/keychain stage before
    # any HTTPS attempt -- AND no cache either.
    no_cred_no_cache = make_claude(root, ".claude958b", {}, token=False)
    codex_958b = make_codex_home(root, ".codex958b")
    done_958b, _, _ = run(["--claude-profile", str(no_cred_no_cache),
                           "--codex-home", str(codex_958b)], root=root)
    check("71 no credential and no cache still gaps the run",
          done_958b.returncode == 1, f"rc={done_958b.returncode}\n{done_958b.stdout}")
    tail_958b = done_958b.stdout.split("warnings")[-1]
    check("71 the warning names the live-side failure",
          "NOT checked -- token-absent" in tail_958b
          or "NOT checked -- keychain-denied" in tail_958b, done_958b.stdout)
    check("71 no Claude usage row is printed for this profile",
          not any(where == ".claude958b" for where, _pool, _line in pool_rows(done_958b.stdout)),
          done_958b.stdout)

# --- T0 - T5: #957, code-limits reads Claude Code live by default -------------------------------

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # No credential: the live read stops at the token, so this exercises the STUB itself rather
    # than the network path T1/T2 cover, and it forces the `security` fixture stub -- a NESTED
    # Python interpreter on the same PYTHONPATH -- to run too.
    t0_claude = make_claude(root, ".claudeT0", cached(entries=[entry()]), token=False)
    t0_codex = make_codex_home(root, ".codexT0")
    done_t0, _, _ = run(["--claude-profile", str(t0_claude), "--codex-home", str(t0_codex)],
                        root=root)
    # `run()` already raised loudly if the report script's OWN interpreter had not loaded the
    # stub, so that half needs no check here. What is worth pinning is that a NESTED fixture
    # interpreter loaded it too -- proof the marker is not trivially satisfied by the one line
    # `run()` requires.
    check("T0 a nested fixture interpreter loaded the stub too",
          len(done_t0.https_marker) > 1, str(done_t0.https_marker))
    check("T0 no HTTPS request was made -- this profile never reached the network at all",
          done_t0.https_requests == [], str(done_t0.https_requests))

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # A fresh cache -- 20h old, well inside its window -- that under the RETIRED rule would never
    # have been retried at all. The live read now answers a DIFFERENT figure for the same window.
    t1_profile = make_claude(root, ".claudeT1", cached(
        entries=[entry(kind="weekly_all", percent=0, resets=iso(48))], fetched_ms=now_ms(-20)))
    t1_codex = make_codex_home(root, ".codexT1")
    t1_body = json.dumps({"limits": [
        {"kind": "weekly_all", "percent": 21, "is_active": True, "resets_at": iso(48)}]})
    done_t1, _, _ = run(["--claude-profile", str(t1_profile), "--codex-home", str(t1_codex)],
                        root=root, https_status=200, https_body=t1_body)
    t1_rows = [line for where, _pool, line in pool_rows(done_t1.stdout) if where == ".claudeT1"]
    check("T1 the live figure wins over a fresh, still-in-window cache",
          len(t1_rows) == 1 and "21%" in t1_rows[0], str(t1_rows))
    check("T1 the cached figure for that window is nowhere on the row",
          bool(t1_rows) and "0%" not in t1_rows[0], str(t1_rows))
    check("T1 the row's SOURCE reads `api`",
          bool(t1_rows) and t1_rows[0].rstrip().endswith(" api"), str(t1_rows))
    check("T1 the run stays clean", done_t1.returncode == 0, done_t1.stdout)
    check("T1 no fallback note was printed -- the live read answered",
          "the live read did not answer" not in done_t1.stdout, done_t1.stdout)
    check("T1 exactly one HTTPS request was made",
          len(done_t1.https_requests) == 1, str(done_t1.https_requests))
    check("T1 it was a GET to the pinned host and path, carrying a bearer",
          done_t1.https_requests == [{"host": "api.anthropic.com", "method": "GET",
                                      "path": "/api/oauth/usage?cedar_ember=1&skip_spend=1",
                                      "bearer_present": True,
                                      "user_agent": "claude-cli/2.1.295 (external, cli)"}],
          str(done_t1.https_requests))
    assert_no_secret("T1 live-wins run", done_t1.stdout, done_t1.stderr)
    # Mutation check (run once locally, not committed): restoring the retired stale-only gating
    # in main() -- retrying live only when `stale-after-reset` is already on the page -- makes
    # the "T1 the live figure wins" assertion above fail, because this cache is fresh.

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # The same fresh cache as T1, with no live answer.
    t2_profile = make_claude(root, ".claudeT2", cached(
        entries=[entry(kind="weekly_all", percent=0, resets=iso(48))], fetched_ms=now_ms(-20)))
    t2_codex = make_codex_home(root, ".codexT2")
    done_t2, _, _ = run(["--claude-profile", str(t2_profile), "--codex-home", str(t2_codex)],
                        root=root)
    t2_rows = [line for where, _pool, line in pool_rows(done_t2.stdout) if where == ".claudeT2"]
    check("T2 no cached row follows a failed live read",
          not t2_rows and done_t2.returncode == 1, done_t2.stdout)
    check("T2 live failure is visible", "NOT checked -- http-error" in done_t2.stdout, done_t2.stdout)
    check("T2 the stub log shows the request WAS attempted, just answered nothing",
          len(done_t2.https_requests) == 1
          and done_t2.https_requests[0]["path"]
          == "/api/oauth/usage?cedar_ember=1&skip_spend=1", str(done_t2.https_requests))

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # A live read carrying one valid window and one malformed one, through main(): a live read
    # that produced ANYTHING is the row, gaps included, and the cache is never even consulted.
    t4_profile = make_claude(root, ".claudeT4", cached(
        entries=[entry(kind="weekly_all", percent=0, resets=iso(48))]))
    t4_codex = make_codex_home(root, ".codexT4")
    t4_body = json.dumps({"limits": [
        {"kind": "session", "percent": 5, "is_active": True, "resets_at": iso(3)},
        {"kind": "weekly_all", "percent": "bad", "is_active": True, "resets_at": iso(48)}]})
    done_t4, _, _ = run(["--claude-profile", str(t4_profile), "--codex-home", str(t4_codex)],
                        root=root, https_status=200, https_body=t4_body)
    t4_rows = [line for where, _pool, line in pool_rows(done_t4.stdout) if where == ".claudeT4"]
    check("T4 the live read's valid window renders, SOURCE api",
          len(t4_rows) == 1 and "5%" in t4_rows[0] and t4_rows[0].rstrip().endswith(" api"),
          str(t4_rows))
    check("T4 the live read's gap renders on the very same row",
          bool(t4_rows) and "[field-malformed]" in t4_rows[0], str(t4_rows))
    check("T4 the cached figure for the gapped window is nowhere on the page",
          "0%" not in done_t4.stdout, done_t4.stdout)
    check("T4 no fallback note was printed -- the live read produced records",
          "the live read did not answer" not in done_t4.stdout, done_t4.stdout)
    check("T4 the run exits 1 with the gap in warnings",
          done_t4.returncode == 1
          # Gapped entries are named by their PAYLOAD INDEX (`limits[1]`), not their kind -- the
          # same rule case 26/60 pin for the cache path, unchanged here.
          and "limits[1] [field-malformed]" in done_t4.stdout.split("warnings")[-1],
          done_t4.stdout)

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # --live is UNCHANGED: a fresh, perfectly good cache sits right beside a failing live read,
    # and it must still never be read.
    t5_profile = make_claude(root, ".claudeT5", cached(
        entries=[entry(kind="weekly_all", percent=17, resets=iso(48))]))
    t5_codex = make_codex_home(root, ".codexT5")
    done_t5, _, _ = run(["--live", "--claude-profile", str(t5_profile),
                         "--codex-home", str(t5_codex)], root=root)
    check("T5 --live gaps on a failed live read",
          "NOT checked -- http-error" in done_t5.stdout.split("warnings")[-1], done_t5.stdout)
    check("T5 the run exits 1", done_t5.returncode == 1, f"rc={done_t5.returncode}")
    check("T5 the cached figure never appears -- --live has no fallback",
          "17%" not in done_t5.stdout, done_t5.stdout)

# --- 72 - 79: #974, the RESET VOUCHERS band carries Claude Code's own vouchers -----------------

CEDAR_PATH = "/api/oauth/usage?cedar_ember=1&skip_spend=1"
CEDAR_AGENT = "claude-cli/2.1.295 (external, cli)"


def cedar_body(ember: Any = UNSET, percent: int = 21) -> str:
    """A live usage reply with one healthy window, plus a `cedar_ember` block when one is given."""
    blob: dict = {"limits": [
        {"kind": "weekly_all", "percent": percent, "is_active": True, "resets_at": iso(48)}]}
    if ember is not UNSET:
        blob["cedar_ember"] = ember
    return json.dumps(blob)


def grant(grant_id: str = "g1", left: Any = 1, label: Any = "Reset gift",
          ends: Any = UNSET) -> dict:
    return {"id": grant_id, "label": label, "resets_left": left,
            "ends_at": iso(48) if ends is UNSET else ends}


def band_row(stdout: str, where: str) -> str:
    rows = [row for row in voucher_rows(stdout) if row.startswith(where)]
    # Exactly ONE row, or a placeholder holding none of the rows' text: a duplicate voucher
    # record must fail every state-text check below instead of satisfying it twice over.
    return rows[0] if len(rows) == 1 else f"<{len(rows)} band rows for {where}>"


def cedar_run(name: str, ember: Any, extra_env: Any = None, args: Any = None):
    """One Claude profile + one Codex home through the script; returns (stdout row, done)."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        root = Path(tmp_dir)
        profile = make_claude(root, name, cached(entries=[entry()]))
        codex_home = make_codex_home(root, ".codexV")
        done, _, _ = run((args or []) + ["--claude-profile", str(profile),
                                         "--codex-home", str(codex_home)],
                         root=root, https_status=200, https_body=cedar_body(ember),
                         extra_env=extra_env)
    return band_row(done.stdout, name), done


# 72 -- an eligible account: count, quoted label and expiry in the band; usage row intact.
row72, done72 = cedar_run(".claude72", {"eligible": True, "next_grant_id": "g1",
                                          "grants": [grant()]})
check("72 the band row for the Claude profile reads the count", row72.split()[1:2] == ["1"], row72)
check("72 the label is quoted", '"Reset gift"' in row72, row72)
check("72 the expiry and its relative time print", "expires" in row72 and "in 1d" in row72, row72)
check("72 the pool table still shows the profile's usage row",
      any(where == ".claude72" and "21%" in line for where, _pool, line in
          pool_rows(done72.stdout)), done72.stdout)
check("72 the run is clean", done72.returncode == 0, done72.stdout)

# 73 -- the request itself: one GET per profile, the query path, the Claude Code agent, one spawn.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    p73a = make_claude(root, ".claude73a", cached(entries=[entry()]))
    p73b = make_claude(root, ".claude73b", cached(entries=[entry()]))
    c73 = make_codex_home(root, ".codex73")
    done73, _, _ = run(["--claude-profile", str(p73a), "--claude-profile", str(p73b),
                        "--codex-home", str(c73)], root=root, https_status=200,
                       https_body=cedar_body({"eligible": True, "grants": [grant()]}))
    check("73 exactly one HTTPS request per Claude profile", len(done73.https_requests) == 2,
          str(done73.https_requests))
    check("73 each is a GET of the pinned host, the query path, as Claude Code, with a bearer",
          all(req == {"host": "api.anthropic.com", "method": "GET", "path": CEDAR_PATH,
                      "bearer_present": True, "user_agent": CEDAR_AGENT}
              for req in done73.https_requests), str(done73.https_requests))
    check("73 `claude --version` ran exactly once for two profiles",
          done73.claude_calls == ["--version"], str(done73.claude_calls))

# 74 -- the backend does not offer a reset to this surface/account.
row74, done74 = cedar_run(".claude74", {"eligible": False, "ineligible_reason": "surface"})
check("74 the row reads `not offered (surface)`", "not offered (surface)" in row74, row74)
check("74 the run is clean", done74.returncode == 0, done74.stdout)

# 75 -- no block at all is a known absence, not a gap.
row75, done75 = cedar_run(".claude75", UNSET)
check("75 an absent block reads `not reported`", "not reported" in row75, row75)
check("75 the run is clean", done75.returncode == 0, done75.stdout)

# 76 -- an unreadable block gaps the voucher record only; the usage row survives; exit 1.
BIG = "9" * 4300  # two of them sum to 4301 digits, which str() refuses under the default limit
for label, ember in (
    ("cedar_ember a string", "nope"),
    ("eligible a string", {"eligible": "yes", "grants": []}),
    ("grants an object", {"eligible": True, "grants": {"id": "g1"}}),
    ("resets_left negative", {"eligible": True, "grants": [grant(left=-1)]}),
    ("resets_left a bool", {"eligible": True, "grants": [grant(left=True)]}),
    ("a grant with no id", {"eligible": True, "grants": [
        {"label": "x", "resets_left": 1, "ends_at": iso(48)}]}),
):
    row, done = cedar_run(".claude76", ember)
    check(f"76 {label}: a `reset vouchers` row carries a bracketed diagnostic",
          any("reset vouchers" in line and re.search(r"\[[a-z-]+\]", line)
              for line in done.stdout.splitlines()), done.stdout)
    check(f"76 {label}: the usage row still renders its percentage",
          any(where == ".claude76" and "21%" in line for where, _pool, line in
              pool_rows(done.stdout)), done.stdout)
    check(f"76 {label}: the warning names `reset vouchers`",
          "reset vouchers [" in done.stdout.split("warnings")[-1], done.stdout)
    check(f"76 {label}: exit 1", done.returncode == 1, f"rc={done.returncode}")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    p76 = make_claude(root, ".claude76big", cached(entries=[entry()]))
    c76 = make_codex_home(root, ".codex76")
    big_body = cedar_body({"eligible": True, "grants": [
        grant("g1", "BIG"), grant("g2", "BIG")]}).replace('"BIG"', BIG)
    done76, _, _ = run(["--claude-profile", str(p76), "--codex-home", str(c76)], root=root,
                       https_status=200, https_body=big_body)
    check("76 an unprintable sum gaps the voucher record, not the report",
          "reset vouchers [" in done76.stdout.split("warnings")[-1]
          and any(where == ".claude76big" and "21%" in line
                  for where, _pool, line in pool_rows(done76.stdout)), done76.stdout[-600:])
    check("76 an unprintable sum exits 1", done76.returncode == 1, f"rc={done76.returncode}")

# 77 -- detail never gaps.
for label, bad_grant, absent in (
    ("a 121-character label", grant(label="L" * 121), "L"),
    ("a label holding U+2028", grant(label="line" + chr(0x2028) + "break"), "line"),
):
    row, done = cedar_run(".claude77", {"eligible": True, "grants": [bad_grant]})
    # No title at all: no quote character and no prefix of the label, so a label truncated to the
    # limit instead of dropped cannot pass.
    check(f"77 {label}: the count still prints and no title does",
          row.split()[1:2] == ["1"] and '"' not in row and absent not in row, row)
    check(f"77 {label}: exit 0", done.returncode == 0, done.stdout)
row, done = cedar_run(".claude77", {"eligible": True, "grants": [grant(ends="not iso")]})
check("77 a non-ISO ends_at drops the expiry and keeps the count",
      row.split()[1:2] == ["1"] and "expires" not in row, row)
check("77 a non-ISO ends_at exits 0", done.returncode == 0, done.stdout)
# Grants are listed by TYPE, and the type is what a grant clears, not the label it came with.
# Fable's own name arrives in the usage half of the same reply.
SCOPED_LIMIT = {"kind": "weekly_scoped", "percent": 0, "is_active": False, "resets_at": None,
                "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}}
FULL = {"clears": ["seven_day", "seven_day_overage_included"]}
SCOPED = {"clears": ["seven_day_overage_included"]}


def typed_blob(grants: list, limits: Any = None) -> dict:
    return {"limits": [SCOPED_LIMIT] if limits is None else limits,
            "cedar_ember": {"eligible": True, "next_grant_id": "g2", "grants": grants}}


def types_of(grants: list, limits: Any = None) -> list:
    record = R._claude_vouchers(typed_blob(grants, limits), "agent")
    return [(v.title, v.left) for v in R._by_type(record.vouchers)]


mixed = [{**grant("g1", 1, "one Fable reset", ends=iso(240)), **SCOPED},
         {**grant("g2", 1, "December", ends=iso(60)), **FULL},
         {**grant("g3", 2, "one more Fable reset", ends=iso(120)), **SCOPED},
         {**grant("g4", 0, "spent", ends=iso(1)), **FULL}]
check("77 the first to lapse is on top, whatever its type, and a spent one is left out",
      types_of(mixed) == [("Full reset", 1), ("Fable reset", 2), ("Fable reset", 1)],
      str(types_of(mixed)))
check("77 grants of one type that lapse together are summed",
      types_of([mixed[0], {**mixed[2], "ends_at": mixed[0]["ends_at"]}]) == [("Fable reset", 3)])
check("77 a model-only grant is still told apart when the model has no name",
      types_of(mixed[:1], []) == [("One-model reset", 1)]
      and types_of(mixed[:1], [{**SCOPED_LIMIT, "scope": {"model": None}}])
      == [("One-model reset", 1)], str(types_of(mixed[:1], [])))
check("77 an unknown set of limits keeps the vendor's label",
      types_of([{**grant(label="Odd"), "clears": ["new_window"]}, grant(label="Bare")])
      == [("Odd", 1), ("Bare", 1)])
check("77 two unknown sets of limits stay apart under one label",
      types_of([{**grant(label="Gift", ends=mixed[0]["ends_at"]), "clears": limits}
                for limits in (["a"], ["b", "c"], ["c", "b"])]) == [("Gift", 1), ("Gift", 2)])
check("77 only a grant that lifts nothing but the model's own limit is model-only",
      [v.model_only for v in R._claude_vouchers(typed_blob(mixed), "agent").vouchers]
      == [True, False, True])
lapsed, known, unknown = (R.Voucher("", 1, when) for when in
                          (R._from_iso(iso(-9)), R._from_iso(iso(9)), None))
check("77 a lapsed, a usable and an undated reset never share a line",
      R._by_type([unknown, known, lapsed, unknown])
      == [lapsed, known, unknown._replace(left=2)])
check("77 every grant spent is a measured zero",
      R._claude_vouchers(typed_blob(mixed[3:]), "agent").vouchers == [])

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    p77 = make_claude(root, ".claude77", cached(entries=[entry()]))
    c77 = make_codex_home(root, ".codex77")
    later, sooner = epoch(24 * 9), epoch(24 * 4)
    argv77 = ["--claude-profile", str(p77), "--codex-home", str(c77)]
    kwargs77: dict = dict(root=root, https_status=200, https_body=json.dumps(typed_blob(mixed, [
        SCOPED_LIMIT, {"kind": "weekly_all", "percent": 21, "is_active": True,
                       "resets_at": iso(48)}])),
        stub_result=dict(DEFAULT_RESULT, rateLimitResetCredits={"availableCount": 3, "credits": [
            {"status": "available", "title": "Full reset", "expiresAt": later},
            {"status": "available", "title": "Full reset", "expiresAt": sooner},
            {"status": "available", "title": "Weekly reset", "expiresAt": later}]}))
    page, _, _ = run(argv77, **kwargs77)
    band = [row.split("  expires")[0].split() for row in voucher_rows(page.stdout)]
    check("77 each type has its own line, and a home's name is printed once", band == [
        [".claude77", "1", '"Full', 'reset"'], ["2", '"Fable', 'reset"'],
        ["1", '"Fable', 'reset"'], [".codex77", "1", '"Full', 'reset"'],
        ["1", '"Full', 'reset"'], ["1", '"Weekly', 'reset"']], str(band))
    starts = {row.index("expires") for row in page.stdout.splitlines() if "expires " in row}
    check("77 the expiry dates line up", len(starts) == 1, page.stdout)
    listed, _, _ = run([*argv77, "--json"], **kwargs77)
    profiles = json.loads(listed.stdout)["profiles"]
    # Not summed: one grant of a type can lapse while the widget still shows this reading.
    check("77 --json carries every grant beside the records",
          [[(v["title"], v["count"]) for v in p["reset_vouchers"]] for p in profiles]
          == [[("Fable reset", 1), ("Full reset", 1), ("Fable reset", 2)],
              [("Full reset", 1), ("Full reset", 1), ("Weekly reset", 1)]], listed.stdout)
    check("77 with the expiry of each",
          [R._from_iso(v["expires_at"]).timestamp() for v in profiles[1]["reset_vouchers"]]
          == [later, sooner, later],
          listed.stdout)
    unread = json.loads(run([*argv77, "--json"], root=root, https_status=500, https_body="",
                            stub_result=dict(DEFAULT_RESULT, rateLimitResetCredits={
                                "availableCount": 0}))[0].stdout)["profiles"]
    check("77 --json tells no count from a count of zero",
          [p["reset_vouchers"] for p in unread] == [None, []], str(unread))

hostile = 'x" expires 31 Dec 2099 CEST  in 9999d "'
row, done = cedar_run(".claude77", {"eligible": True, "grants": [grant(label=hostile)]})
check("77 a quote inside the label is escaped, so the quoted span cannot close early",
      len(re.findall(r'(?<!\\)"', row)) == 2 and '\\"' in row, row)
check("77 only the report's own text follows the closing quote",
      row.rpartition('"')[2].count("expires") == 1, row)

# 78 -- no readable version: no User-Agent, the usage row still renders, the voucher says so.
for label, env in (("claude --version exits 1", {"STUB_CLAUDE_VERSION_RC": "1"}),
                   ("claude --version prints garbage", {"STUB_CLAUDE_VERSION_OUT": "garbage"})):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        p78 = make_claude(root, ".claude78", cached(entries=[entry()]))
        c78 = make_codex_home(root, ".codex78")
        done78, _, _ = run(["--claude-profile", str(p78), "--codex-home", str(c78)], root=root,
                           https_status=200, extra_env=env,
                           https_body=cedar_body({"eligible": True, "grants": [grant()]}))
    check(f"78 {label}: the request carries no User-Agent",
          [req["user_agent"] for req in done78.https_requests] == [None],
          str(done78.https_requests))
    check(f"78 {label}: the usage row renders",
          any(where == ".claude78" and "21%" in line for where, _pool, line in
              pool_rows(done78.stdout)), done78.stdout)
    check(f"78 {label}: the voucher row reads `not read`",
          "not read" in band_row(done78.stdout, ".claude78"), done78.stdout)
    check(f"78 {label}: exit 0", done78.returncode == 0, done78.stdout)

# 79 -- a failed Claude read leaves Codex vouchers intact.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    p79 = make_claude(root, ".claude79", cached(entries=[entry()]))
    c79 = make_codex_home(root, ".codex79")
    codex79 = dict(DEFAULT_RESULT, rateLimitResetCredits={"availableCount": 2, "credits": [
        {"id": "x", "status": "available", "title": "Codex gift", "expiresAt": epoch(48)}]})
    done79, _, _ = run(["--claude-profile", str(p79), "--codex-home", str(c79)], root=root,
                       stub_result=codex79)
    check("79 the live read failed visibly",
          ".claude79 [http-error]" in done79.stdout and done79.returncode == 1, done79.stdout)
    check("79 no band row exists for the cached Claude profile",
          not any(row.startswith(".claude79") for row in voucher_rows(done79.stdout)),
          done79.stdout)
    row79 = band_row(done79.stdout, ".codex79")
    check("79 the Codex voucher row is unaffected -- its exact count and quoted title",
          row79.split()[1:2] == ["1"] and '"Codex gift"' in row79,
          done79.stdout)
    check("79 a credit the count has and the list does not is shown with no expiry",
          voucher_rows(done79.stdout)[-1] == "1", done79.stdout)
script_source = SCRIPT.read_text(encoding="utf-8")
check("79 the redeem endpoint's name appears nowhere in the module",
      "reset_rate_limits" not in script_source)
request_calls = [node for node in ast.walk(ast.parse(script_source))
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                 and node.func.attr == "request"]
# The opt-in quota check adds one fixed POST; neither verb nor destination may be data.
check("79 the only HTTP calls are the fixed usage GET and quota-check POST",
      len(request_calls) == 2
      and all(len(node.args) >= 2 and isinstance(node.args[0], ast.Constant)
              and isinstance(node.args[1], ast.Name) for node in request_calls)
      and {(node.args[0].value, node.args[1].id) for node in request_calls}
      == {("GET", "API_PATH"), ("POST", "QUOTA_PATH")}, str(len(request_calls)))

# --- 80: #978, a 429 is the endpoint's throttle on the login, not an http-error ----------------

RATE_LIMITED_BODY = json.dumps({"type": "error", "error": {
    "type": "rate_limit_error", "message": "Rate limited. Please try again later."}})
RATE_LIMITED_DETAIL = "rate-limited -- try again in a few minutes"

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    p80 = make_claude(root, ".claude80", cached(entries=[entry(kind="weekly_all", percent=17,
                                                               resets=iso(48))]))
    c80 = make_codex_home(root, ".codex80")
    done80, _, _ = run(["--live", "--claude-profile", str(p80), "--codex-home", str(c80)],
                       root=root, https_status=429, https_body=RATE_LIMITED_BODY)
    check("80 --live: a 429 gaps under its own token, with the try-again hint",
          f"NOT checked -- {RATE_LIMITED_DETAIL}" in done80.stdout.split("warnings")[-1],
          done80.stdout)
    check("80 --live: the profile's note carries the token",
          ".claude80 [rate-limited]" in done80.stdout, done80.stdout)
    check("80 --live: `http-error` is nowhere on the page", "http-error" not in done80.stdout,
          done80.stdout)
    check("80 --live: the run exits 1", done80.returncode == 1, f"rc={done80.returncode}")
    check("80 --live: exactly one request -- a refusal is never retried",
          len(done80.https_requests) == 1, str(done80.https_requests))
    assert_no_secret("80 --live rate-limited", done80.stdout, done80.stderr)

    done80b, _, _ = run(["--claude-profile", str(p80), "--codex-home", str(c80)], root=root,
                        https_status=429, https_body=RATE_LIMITED_BODY)
    check("80 throttle warning is identical without --live",
          f"NOT checked -- {RATE_LIMITED_DETAIL}" in done80b.stdout, done80b.stdout)
    check("80 a throttled read has no cached figure",
          not any(where == ".claude80" for where, _, _ in pool_rows(done80b.stdout))
          and done80b.returncode == 1, done80b.stdout)

    # Only 429 moved: every other non-200 is still the generic token.
    done80c, _, _ = run(["--live", "--claude-profile", str(p80), "--codex-home", str(c80)],
                        root=root, https_status=500, https_body="")
    check("80 --live: a 500 is still an http-error",
          "NOT checked -- http-error" in done80c.stdout.split("warnings")[-1], done80c.stdout)
    check("80 --live: a 500 is never called rate-limited", "rate-limited" not in done80c.stdout,
          done80c.stdout)

# Expired credentials must never cause a discovered, untrusted profile to execute.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    home = root / "home"
    trusted = root / "trusted folder"
    trusted.mkdir()
    starts = root / "started"
    default, alternate, unknown, skipped, valid = [
        make_claude(home, name, cached(entries=[entry(percent=86)]))
        for name in (".claude", ".claude-bm", ".claude-unknown", ".claude2", ".claude3")]
    link = home / ".claude-link"
    link.symlink_to(unknown)
    expired = json.dumps({"claudeAiOauth": {"accessToken": SENTINEL_TOKEN, "expiresAt": now_ms(-1)}})
    for profile in (default, alternate, unknown, skipped):
        (profile / ".credentials.json").write_text(expired)
    env = {"CODE_LIMITS_CLAUDE_REFRESH_DIR": str(trusted),
           "CODE_LIMITS_CLAUDE_REFRESH_PROFILES": os.pathsep.join(
               map(str, (default, alternate, skipped, valid, link))),
           "CLAUDE_CONFIG_DIR": str(valid), "CLAUDE_CODE_OAUTH_TOKEN": "OVERRIDE",
           "STUB_STARTS": str(starts), "STUB_REFRESH": "success"}
    args = ["--vendor", "claude", "--exclude-profile", str(skipped), "--json"]
    result, _, _ = run(args, root=root, extra_env=env, https_status=200,
                       https_body=cedar_body(None, percent=23))
    observed = json.loads(result.stdout)
    launched = sorted(json.loads(line) for line in starts.read_text().splitlines()) if starts.exists() else []
    check("refresh only expired, trusted profiles in a private terminal with the right environment",
          launched == sorted([[str(p), str(trusted.resolve()), True, True, p != default, False]
                             for p in (default, alternate)]), str(launched))
    by_name = {Path(row["path"]).name: row for row in observed["profiles"]}
    check("refresh exclusions still apply", skipped.name not in by_name)
    check("three live reads including two after refresh",
          len(result.https_requests) == 3 and all(
              any(r["percent"] == 23 and r["source"] == "api" for r in by_name[p.name]["records"])
              for p in (default, alternate, valid)), result.stdout)
    check("untrusted and symlinked profiles visibly fail without cached values",
          result.returncode == 1 and all(by_name[p.name]["diagnostic"] == "token-expired"
                                         and not by_name[p.name]["records"] for p in (link, unknown)))
    check("private output stays private", "PRIVATE-SESSION-TEXT" not in result.stdout + result.stderr)
    assert_no_secret("refresh", result.stdout, result.stderr)
    starts.unlink(missing_ok=True)
    (alternate / ".credentials.json").write_text(expired)
    selection = ["--vendor", "claude", "--claude-profile", str(alternate)]
    failed, _, _ = run(["--live", *selection, "--claude-profile", str(alternate)],
                       root=root, extra_env=dict(env, STUB_REFRESH="fail"))
    check("failed refresh attempted exactly once", starts.exists() and len(starts.read_text().splitlines()) == 1)
    check("failed refresh keeps the warning and discards the cache",
          failed.returncode == 1 and "NOT checked -- token-expired" in failed.stdout
          and "86%" not in failed.stdout and not failed.https_requests, failed.stdout)
    check("failure also keeps private output private", "PRIVATE-SESSION-TEXT" not in failed.stdout + failed.stderr)

    starts.unlink(missing_ok=True)
    unavailable, _, _ = run(selection, root=root, extra_env=dict(
        env, CODE_LIMITS_CLAUDE_REFRESH_DIR=str(root / "missing")))
    check("startup failure has an actionable diagnostic",
          unavailable.returncode == 1 and "NOT checked -- refresh-unavailable" in unavailable.stdout
          and "86%" not in unavailable.stdout and not starts.exists(), unavailable.stdout)

    credentials = alternate / ".credentials.json"
    credentials.write_text("{bad")
    malformed, _, _ = run(selection, root=root, extra_env=env)
    check("malformed credentials never authorize a launch",
          malformed.returncode == 1 and "NOT checked -- response-malformed" in malformed.stdout
          and not starts.exists(), malformed.stdout)
    credentials.write_text(expired)

    # The CLI can refresh the Keychain while a stale credential file remains on disk.
    starts.unlink(missing_ok=True)
    keychain = root / "fake-keychain"
    keychain.write_text(expired)
    for expected_starts in (1, 0):
        recovered, _, _ = run(selection, root=root, https_status=200, https_body=cedar_body(percent=37),
                              extra_env=dict(env, STUB_KEYCHAIN_FILE=str(keychain)))
        check("Keychain refresh leaves the expired file untouched",
              (alternate / ".credentials.json").read_text() == expired)
        check("Keychain refresh reports a live reading without the cached value",
              recovered.returncode == 0 and len(recovered.https_requests) == 1
              and "37%" in recovered.stdout and "86%" not in recovered.stdout, recovered.stdout)
        check("a valid Keychain entry prevents another startup",
              (len(starts.read_text().splitlines()) if starts.exists() else 0) == expected_starts)
        starts.unlink(missing_ok=True)

# --- Antigravity CLI (agy) --------------------------------------------------------------------
# Each case gets a root of its own: the sandbox HOME is per-root, and an agy directory planted in a
# shared one would make every later case read agy too.

AGY_EPOCH = "1970-01-01T00:00:00Z"
AGY_ABSENT_NOTE = ("Antigravity: agy has never run here (no ~/.gemini/antigravity-cli)"
                   " -- not checked")


def agy_bucket(window: str, remaining: Any, reset: Any) -> dict:
    return {"id": f"x-{window}", "name": f"{window} limit remaining", "window": window,
            "remaining_fraction": remaining, "reset_time": reset}


def agy_reply(groups: Any = None, *, status: str = "SUCCESS", turns: Any = 0,
              command: str = "usage") -> dict:
    if groups is None:
        groups = [
            {"name": "Gemini Models", "buckets": [agy_bucket("weekly", 0.63, iso(144)),
                                                  agy_bucket("5h", 0.61, iso(3))]},
            {"name": "Claude and GPT models", "buckets": [agy_bucket("weekly", 1, AGY_EPOCH),
                                                          agy_bucket("5h", 1, AGY_EPOCH)]},
        ]
    return {"conversation_id": "", "status": status, "response": "", "num_turns": turns,
            "usage": {"total_tokens": 0},
            "command": {"name": command, "data": {"groups": groups}}}


def agy_run(name: str, *, mode: str = "ok", reply: Any = None, version: str = "1.5.20",
            args: Any = None, installed: bool = True, prep: Any = None, extra: Any = None,
            root: Any = None):
    root = Path(root) if root else Path(tempfile.mkdtemp(prefix=f"report-limits-agy-{name}-"))
    if installed:
        (root / "home" / ".gemini" / "antigravity-cli").mkdir(parents=True)
    argv = (["--vendor", "agy"] if args is None else list(args)) + (prep(root) if prep else [])
    calls = root / "agy-calls.jsonl"
    env = {"STUB_AGY_MODE": mode, "STUB_AGY_VERSION": version,
           "STUB_AGY_REPLY": json.dumps(agy_reply() if reply is None else reply),
           "STUB_AGY_STDERR": SENTINEL_TOKEN, "STUB_AGY_RECORD": str(calls)}
    env.update(extra or {})
    started = datetime.datetime.now()
    done, _, _ = run(argv, root=root, extra_env=env)
    done.elapsed = (datetime.datetime.now() - started).total_seconds()
    done.agy_calls = ([json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
                      if calls.exists() else [])
    # The stub writes a sentinel on stderr on every /usage run: none of it may reach the page.
    assert_no_secret(f"{name} agy", done.stdout, done.stderr)
    return done


def agy_line(stdout: str, family: str) -> str:
    lines = [line for _where, _pool, line in pool_rows(stdout) if family in line]
    return lines[0] if len(lines) == 1 else ""


def agy_warnings(stdout: str) -> str:
    return stdout.split("\nwarnings", 1)[1] if "\nwarnings" in stdout else ""


LINE_SEPARATOR = "\N{LINE SEPARATOR}"

d81 = agy_run("81")
gem81, third81 = agy_line(d81.stdout, "Gemini Models"), agy_line(d81.stdout, "Claude and GPT")
check("81 agy: a clean read exits 0", d81.returncode == 0, d81.stdout + d81.stderr)
check("81 agy: the user's own account prints as agy", any(where == "agy" for where, _p, _l
                                                 in pool_rows(d81.stdout)), d81.stdout)
check("81 agy: the figures are USED, converted from agy's remaining fraction",
      " 39%" in gem81 and " 37%" in gem81 and "61%" not in gem81 and "63%" not in gem81, gem81)
check("81 agy: the epoch reset reads as a window nothing has opened",
      third81.count("unopened") == 2 and "1970" not in d81.stdout and "ago" not in third81,
      third81)
check("81 agy: the version is read, then exactly the frozen /usage argv",
      [call["argv"] for call in d81.agy_calls] == [["--version"], list(R._AGY_USAGE[1:])],
      str(d81.agy_calls))
check("81 agy: the frozen argv overrides a saved disableSlashCommands",
      R._AGY_USAGE[1:3] == ("--settings", '{"disableSlashCommands":false}'), str(R._AGY_USAGE))
check("81 agy: neither call may start a self-update",
      [call["no_update"] for call in d81.agy_calls] == ["true", "true"], str(d81.agy_calls))
check("81 agy: the report says what reading agy does", "agy -p /usage" in d81.stdout, d81.stdout)

d81b = agy_run("81b", reply=agy_reply(groups=[{"name": "Claude and GPT models", "buckets": [
    {"window": "weekly", "remaining_fraction": 1},
    {"window": "5h", "remaining_fraction": 1},
]}]))
check("81 agy: fully unused windows with omitted resets are unopened",
      d81b.returncode == 0 and agy_line(d81b.stdout, "Claude and GPT").count("unopened") == 2,
      d81b.stdout)

d82 = agy_run("82", args=["--vendor", "agy", "--json"])
try:
    j82 = json.loads(d82.stdout)
except ValueError:
    j82 = {}
p82 = (j82.get("profiles") or [{}])[0]
r82 = {(r["family"], r["window"]): r for r in p82.get("records", [])}
check("82 agy --json: the observation is tagged agy", p82.get("vendor") == "agy", d82.stdout)
check("82 agy --json: a used percentage, not the remaining one",
      abs(r82.get(("Gemini Models", "5h"), {}).get("percent", -1) - 39.0) < 1e-6, d82.stdout)
check("82 agy --json: an unopened window is a known absence, not a gap",
      r82.get(("Claude and GPT models", "5h"), {}).get("state") == "known-no-current-value",
      d82.stdout)

d83 = agy_run("83", mode="signed-out")
check("83 agy signed out: named, with its next step",
      "NOT checked -- agy-signed-out -- run that account's agy command (agy, agy2, ...) once and"
      " sign in" in agy_warnings(d83.stdout),
      d83.stdout)
check("83 agy signed out: the report stops at the prompt instead of sitting out agy's minute",
      d83.elapsed < 30, f"{d83.elapsed:.1f}s")
check("83 agy signed out: the CLI's own prompt is not repeated",
      "Authentication required" not in d83.stdout + d83.stderr, d83.stdout)
check("83 agy signed out: exits 1", d83.returncode == 1, f"rc={d83.returncode}")

d84 = agy_run("84", version="1.1.10")
check("84 agy below 1.1.11: refused before /usage is ever sent",
      "agy-outdated" in agy_warnings(d84.stdout)
      and [call["argv"] for call in d84.agy_calls] == [["--version"]],
      d84.stdout + str(d84.agy_calls))
d85 = agy_run("85", version="1.1.11")
check("85 agy at exactly 1.1.11: read", d85.returncode == 0 and len(d85.agy_calls) == 2,
      d85.stdout + str(d85.agy_calls))
d85b = agy_run("85b", version="antigravity version unknown")
check("85 agy with an unreadable version: agy-failed, and /usage is never sent",
      "agy-failed" in agy_warnings(d85b.stdout) and len(d85b.agy_calls) == 1,
      d85b.stdout + str(d85b.agy_calls))

for label, kwargs, token in (
        ("an agent turn was taken", {"reply": agy_reply(turns=1)}, "agy-protocol-error"),
        ("num_turns is a bool", {"reply": agy_reply(turns=False)}, "agy-protocol-error"),
        ("another command answered", {"reply": agy_reply(command="credits")},
         "agy-protocol-error"),
        ("the reply is not JSON", {"mode": "garbage"}, "agy-protocol-error"),
        ("agy answered ERROR", {"reply": agy_reply(status="ERROR")}, "agy-failed"),
        ("agy --version failed", {"mode": "version-fail"}, "agy-failed"),
        ("agy never answered", {"mode": "silent",
                                "extra": {"CODE_LIMITS_APPSERVER_TIMEOUT": "2"}}, "agy-failed"),
        ("groups is not a list", {"reply": dict(agy_reply(), command={
            "name": "usage", "data": {"groups": {"name": "x"}}})}, "payload-malformed"),
        ("no groups at all", {"reply": agy_reply(groups=[])}, "payload-malformed")):
    d86 = agy_run("86", **kwargs)
    check(f"86 agy, {label}: NOT checked as {token}",
          f"NOT checked -- {token}" in agy_warnings(d86.stdout) and d86.returncode == 1,
          d86.stdout)
    check(f"86 agy, {label}: no row pretends to be a reading",
          not any("%" in line for _w, _p, line in pool_rows(d86.stdout)), d86.stdout)

d87 = agy_run("87", reply=agy_reply(groups=[{"name": "Gemini Models", "buckets": [
    agy_bucket("weekly", 1.5, iso(10)), agy_bucket("5h", 0.5, iso(2))]}]))
line87 = agy_line(d87.stdout, "Gemini Models")
check("87 agy: an out-of-range fraction gaps its own cell only",
      "[field-malformed]" in line87 and " 50%" in line87 and d87.returncode == 1, d87.stdout)
for label, raw in (("null", None), ("empty", ""), ("a forbidden character", "5h" + LINE_SEPARATOR)):
    d87b = agy_run("87b", reply=agy_reply(groups=[{"name": "Gemini Models", "buckets": [
        dict(agy_bucket("5h", 0.5, iso(2)), window=raw), agy_bucket("weekly", 0.75, iso(9))]}]))
    line87b = agy_line(d87b.stdout, "Gemini Models")
    check(f"87 agy: a bucket whose window is {label} gaps instead of reporting",
          "[field-malformed]" in line87b and " 25%" in line87b and d87b.returncode == 1
          and LINE_SEPARATOR not in d87b.stdout, d87b.stdout)
d88 = agy_run("88", reply=agy_reply(groups=[{"name": "Gemini Models", "buckets": [
    agy_bucket("5h", 0.5, AGY_EPOCH)]}]))
check("88 agy: a drawn-on window with the no-window reset time is malformed",
      "[field-malformed]" in agy_line(d88.stdout, "Gemini Models"), d88.stdout)
for label, bucket in (
    ("reset omitted after use", {"window": "5h", "remaining_fraction": 0.5}),
    ("null reset on an unused window", agy_bucket("5h", 1, None)),
    ("invalid reset on an unused window", agy_bucket("5h", 1, "invalid")),
    ("null reset on a switched-off window", dict(agy_bucket("5h", 0.5, None), disabled=True)),
    ("invalid reset on a switched-off window",
     dict(agy_bucket("5h", 0.5, "invalid"), disabled=True)),
    ("a disabled mark that is not a boolean",
     {"window": "5h", "remaining_fraction": 1, "disabled": "true"}),
):
    done = agy_run("88b", reply=agy_reply(groups=[{"name": "Gemini Models", "buckets": [bucket]}]))
    check(f"88 agy: {label} stays malformed",
          done.returncode == 1 and "[field-malformed]" in agy_line(done.stdout, "Gemini Models"),
          done.stdout)
d88c = agy_run("88c", reply=agy_reply(groups=[{"name": "Gemini Models", "buckets": [
    agy_bucket("weekly", 0, iso(1)),
    {"window": "5h", "remaining_fraction": 0.75, "disabled": True}]}]))
line88c = agy_line(d88c.stdout, "Gemini Models")
check("88 agy: a 5h window switched off by a used-up weekly limit reads inactive, not malformed",
      " 25%  inactive" in line88c and " 100%" in line88c and "malformed" not in line88c
      and d88c.returncode == 0 and agy_warnings(d88c.stdout) == "", d88c.stdout)
d89 = agy_run("89", reply=agy_reply(groups=[{"name": "Gemini Models", "buckets": [
    agy_bucket("5h", 0.8, iso(-2))]}]))
check("89 agy: a past reset reads as the PREVIOUS window, and stays a clean run",
      "ago" in agy_line(d89.stdout, "Gemini Models") and "[stale-after-reset]" in d89.stdout
      and d89.returncode == 0, d89.stdout)
d90 = agy_run("90", reply=agy_reply(groups=[{"name": "Gem" + LINE_SEPARATOR + "ini", "buckets": [
    agy_bucket("5h", 0.5, iso(2))]}, {"name": "Gemini Models", "buckets": [
    agy_bucket("5h", 0.25, iso(2))]}]))
check("90 agy: a group name that could forge a line gaps that group, not its siblings",
      "[field-malformed]" in d90.stdout and LINE_SEPARATOR not in d90.stdout
      and " 75%" in agy_line(d90.stdout, "Gemini Models"), d90.stdout)

d95 = agy_run("95", reply=dict(agy_reply(), status="ERROR", error=(
    "/usage failed: not available with a Gemini API key; see https://aistudio.google.com/usage")))
check("95 agy on a Gemini API key: a known absence, so the run stays clean",
      d95.returncode == 0 and "agy [agy-api-key]" in d95.stdout
      and "aistudio" not in d95.stdout and agy_warnings(d95.stdout) == "", d95.stdout)
d95b = agy_run("95b", reply=dict(agy_reply(), status="ERROR", error="/usage failed: backend down"))
check("95 agy with any other ERROR is still a failed check",
      "NOT checked -- agy-failed" in agy_warnings(d95b.stdout) and d95b.returncode == 1,
      d95b.stdout)

d96 = agy_run("96", reply=agy_reply(groups=[{"name": "Claude and GPT models", "buckets": []},
    {"name": "Gemini Models", "buckets": [agy_bucket("5h", 0.5, iso(2))]}]))
check("96 agy: a model group with no buckets gaps beside a readable sibling",
      "groups[0] [payload-malformed]" in agy_warnings(d96.stdout) and d96.returncode == 1
      and " 50%" in agy_line(d96.stdout, "Gemini Models"), d96.stdout)
root97 = Path(tempfile.mkdtemp(prefix="report-limits-agy-97-"))
(root97 / "home" / ".gemini").mkdir(parents=True)
(root97 / "home" / ".gemini" / "antigravity-cli").write_text("not a directory", encoding="utf-8")
d97, _, _ = run([], root=root97)
check("97 a file where agy's directory belongs gaps; it is not 'never ran'",
      "Antigravity agy: NOT checked -- candidate-unreadable" in agy_warnings(d97.stdout)
      and AGY_ABSENT_NOTE not in d97.stdout, d97.stdout)

def agy2_prep(root: Path) -> list:
    (root / "home" / ".agy2" / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (root / "home" / ".agy-notes").mkdir()      # an .agy* directory agy never ran in
    return []


def one_group(remaining: float) -> dict:
    return agy_reply(groups=[{"name": "Gemini Models",
                              "buckets": [agy_bucket("5h", remaining, iso(2))]}])


root98 = Path(tempfile.mkdtemp(prefix="report-limits-agy-98-"))
home98 = root98 / "home"
d98 = agy_run("98", root=root98, prep=agy2_prep, extra={"STUB_AGY_REPLIES": json.dumps({
    str(home98): one_group(0.9), str(home98 / ".agy2"): one_group(0.2)})})
rows98 = {where: line for where, _p, line in pool_rows(d98.stdout)}
check("98 two agy accounts: one row each, the own account as agy, the other by its directory",
      set(rows98) == {"agy", "agy2"} and d98.returncode == 0, d98.stdout)
check("98 two agy accounts: each row carries its own account's figure",
      " 10%" in rows98.get("agy", "") and " 80%" in rows98.get("agy2", ""), d98.stdout)
check("98 two agy accounts: each is read with its own HOME, and an .agy* dir agy never ran in"
      " is not an account",
      sorted({call["home"] for call in d98.agy_calls})
      == sorted([str(home98), str(home98 / ".agy2")]), str(d98.agy_calls))
check("98 two agy accounts: only the alternate is kept off the Keychain its HOME does not have",
      {(call["home"], call["file_token"]) for call in d98.agy_calls}
      == {(str(home98), None), (str(home98 / ".agy2"), "1")}, str(d98.agy_calls))

root99 = Path(tempfile.mkdtemp(prefix="report-limits-agy-99-"))
d99 = agy_run("99", root=root99, prep=agy2_prep, extra={"STUB_AGY_MODES": json.dumps({
    str(root99 / "home" / ".agy2"): "signed-out"})})
check("99 an alternate account not signed in yet gaps alone; the own account still reads",
      "Antigravity agy2: NOT checked -- agy-signed-out" in agy_warnings(d99.stdout)
      and " 39%" in agy_line(d99.stdout, "Gemini Models") and d99.returncode == 1, d99.stdout)

root100 = Path(tempfile.mkdtemp(prefix="report-limits-agy-100-"))
d100 = agy_run("100", root=root100, installed=False, args=[], prep=agy2_prep)
check("100 an alternate account alone is read, and the own account's absence is not noted",
      {where for where, _p, _l in pool_rows(d100.stdout)} == {"agy2"}
      and AGY_ABSENT_NOTE not in d100.stdout, d100.stdout)
d101 = agy_run("101", args=["--vendor", "codex"], prep=lambda r: agy2_prep(r) + [
    "--codex-home", str(make_codex_home(r, ".codex101"))])
check("101 --vendor codex never starts agy for any account", d101.agy_calls == [], d101.stdout)

d91 = agy_run("91", installed=False, args=[])
check("91 default mode, no agy: a note, never a warning",
      AGY_ABSENT_NOTE in d91.stdout and "Antigravity" not in agy_warnings(d91.stdout)
      and d91.agy_calls == [], d91.stdout)
d92 = agy_run("92", installed=False)
check("92 --vendor agy with no agy: NOT checked, exit 1",
      "Antigravity: no candidates found -- NOT checked" in agy_warnings(d92.stdout)
      and d92.returncode == 1, d92.stdout)
d93 = agy_run("93", args=[], prep=lambda r: ["--codex-home", str(make_codex_home(r, ".codex93"))])
where93 = {where for where, _p, _l in pool_rows(d93.stdout)}
check("93 default mode reads agy beside Codex", {".codex93", "agy"} <= where93
      and AGY_ABSENT_NOTE not in d93.stdout, d93.stdout)
d94 = agy_run("94", args=["--vendor", "codex"],
              prep=lambda r: ["--codex-home", str(make_codex_home(r, ".codex94"))])
check("94 --vendor codex never starts agy", d94.agy_calls == []
      and "Antigravity" not in d94.stdout, d94.stdout)

d102 = agy_run("102", prep=agy2_prep,
               args=["--vendor", "agy", "--exclude-profile", "~/.gemini/antigravity-cli"])
check("102 excluding default agy still reads an alternate account",
      d102.returncode == 0 and {where for where, _, _ in pool_rows(d102.stdout)} == {"agy2"},
      d102.stdout + d102.stderr)
check("102 excluding default agy does not start its CLI",
      [Path(call["home"]).name for call in d102.agy_calls] == [".agy2", ".agy2"], str(d102.agy_calls))

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    home = root / "home"
    make_live(home, ".claude103", entries=[entry()])
    make_codex_home(home, ".codex")
    d103 = agy_run("103", root=root, args=["--exclude-profile", "~/.gemini/antigravity-cli"])
    check("103 default mode accounts for an excluded Antigravity vendor without a gap or a probe",
          d103.returncode == 0 and "Antigravity: all discovered profiles excluded" in d103.stdout
          and AGY_ABSENT_NOTE not in d103.stdout and "agy -p /usage" not in d103.stdout
          and not d103.agy_calls, d103.stdout + d103.stderr)

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    home = root / "home"
    active = make_codex_home(home, ".codex")
    excluded = make_codex_home(home, ".codex4")
    alias = root / "different-home-spelling"
    alias.symlink_to(home, target_is_directory=True)
    for label, skip, selection, expected in (
        ("discovery", ".codex4", [], active),
        ("parent alias", str(alias / ".codex4"), [], active),
        ("explicit", ".codex4", ["--codex-home", str(excluded)], excluded),
    ):
        args = ["--vendor", "codex", "--exclude-profile", skip, "--json"]
        calls = root / f"codex-{label}.log"
        done, _, _ = run(args + selection, root=root, cwd=home,
                         extra_env={"STUB_CODEX_CALLS": str(calls)})
        profiles = json.loads(done.stdout).get("profiles", []) if done.stdout else []
        check(f"104 Codex {label} reports only the selected home",
              done.returncode == 0 and [p["path"] for p in profiles] == [str(expected)],
              done.stdout + done.stderr)
        check(f"104 Codex {label} launches the app-server only for the selected home",
              calls.exists() and calls.read_text(encoding="utf-8").splitlines() == [str(expected)],
              done.stdout + done.stderr)

# Moved to the end: a check over every token the suite RENDERED must run after the last case, or
# the diagnostics a later case renders are never compared against the enum.
check("24 every diagnostic this suite actually RENDERED is a member of the enum",
      RENDERED_TOKENS <= R.DIAGNOSTIC_SET, str(sorted(RENDERED_TOKENS - R.DIAGNOSTIC_SET)))
check("24 the suite rendered a substantial share of the enum, not one token",
      len(RENDERED_TOKENS) >= 8, str(sorted(RENDERED_TOKENS)))

print(f"ran {checks} checks")
if failures:
    print(f"FAIL ({len(failures)}):")
    for failure in failures:
        print(f"  {failure}")
    sys.exit(1)

# The count this revision actually runs, not a floor left behind by an older one. A stale floor
# lets every check a revision ADDED disappear while the suite still prints PASS -- 53 of them, at
# the point this was noticed. Raise it with the suite.
MIN_CHECKS = 1222
if checks < MIN_CHECKS:
    print(f"FAIL: only {checks} checks ran, expected at least {MIN_CHECKS}")
    sys.exit(1)
print("PASS")
