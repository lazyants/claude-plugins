"""Ledger state management for software-localizer. See `references/state.md`
for the full state machine `sync()` implements.

Stored as one file per locale, `R/ledger/<locale>.json`:

    {"schema": 1, "locale": "<locale>", "entries": {id: entry}}

-- never a single `R/ledger.json` -- so two processes each working one
locale (a `packets.py`/`export_values.py` run per locale, in parallel) never
write the same file. In memory `load()`/`save()` still use the shape
`{"schema": 1, "locales": {locale: {id: entry}}}`; `save(root, ledger,
locales=None)` writes only the listed locales (`None` = every locale in the
in-memory dict), each atomically, so a locale-scoped caller never touches a
sibling locale's file. An entry:

    {"state": "pending|translated|stale|existing|human_locked|escalated",
     "source_sha256": "...", "context_sha256": "...", "style_sha256": "...",
     "project_value_sha256": "...", "last_exported_sha256": None,
     "candidate": None, "rounds": 0, "notes": []}

An absent ID additionally carries `retired: true` until sync sees it again.
Retirement preserves the entry's state and evidence but excludes it from export.

`sync()` is the only place these states move for reasons other than a human
decision (`adopt`) or a model turn's outcome (`set_candidate`/`record_verdict`
/`mark_escalated`, applied by `packets.py`) or an export
(`record_export`, applied by `export_values.py`). Those four plus `load`,
`save`, `exportable`, `locale_entries`, `candidate_ready` and
`candidate_needs_review` are the cross-module surface: `packets.py` and
`export_values.py` import and call them directly, never through the CLI.

`sync()` takes a `parse_fn` (a unary callable: `items -> {key: {"ok": ...}}`,
the same result shape `adapter_client.parse` returns) instead of calling
`adapter_client` itself, so a test can pass a fake and the pure logic never
needs a real adapter. The CLI's `sync` subcommand is the only place that
binds `parse_fn` to the real `adapter_client.parse`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import adapter_client  # noqa: E402
import canon  # noqa: E402
import checks  # noqa: E402
import lz_common  # noqa: E402

# States sync() may move straight to "existing" when a project value shows up
# that the plugin itself did not export.
_MAY_BECOME_EXISTING = ("pending", "stale", "escalated")

# States sync() only annotates with a note on drift, never moves.
_NOTE_ONLY_ON_DRIFT = ("existing", "human_locked")


# ---------------------------------------------------------------------------
# load / save
# ---------------------------------------------------------------------------


def _ledger_dir(root) -> Path:
    return Path(root) / "ledger"


def _locale_path(root, locale: str) -> Path:
    return _ledger_dir(root) / f"{locale}.json"


def load(root) -> dict:
    ledger_dir = _ledger_dir(root)
    locales: dict = {}
    if ledger_dir.is_dir():
        for path in sorted(ledger_dir.glob("*.json")):
            data = lz_common.read_json(path, f"ledger/{path.name}")
            locale = data.get("locale", path.stem)
            locales[locale] = data.get("entries", {})
    return {"schema": 1, "locales": locales}


def save(root, ledger: dict, locales: list | None = None) -> None:
    """Write only `locales` (default: every locale currently in `ledger`),
    each to its own file. A caller scoped to one locale passes `locales=[L]`
    so it never rewrites a sibling locale's file out from under a parallel
    process working that locale."""
    target = locales if locales is not None else list(ledger.get("locales", {}).keys())
    for locale in target:
        entries = ledger.get("locales", {}).get(locale, {})
        lz_common.atomic_write_json(_locale_path(root, locale), {
            "schema": 1, "locale": locale, "entries": entries,
        })


# ---------------------------------------------------------------------------
# per-locale content hashes
# ---------------------------------------------------------------------------


def source_sha256(message: dict) -> str:
    return lz_common.value_sha256(message["source"])


def context_sha256(message: dict, locale: str) -> str:
    """The whole plural spec `checks.py` depends on for this locale, plus
    the complete normalized `context` object (`file`, `key`, `comment`,
    `max_length` — whatever the message carries): the locale's
    `target_labels`, `general_index`, `source_labels`, and the sorted
    `count_arguments`. A change to any of these must trigger the re-check
    `sync()` runs on a `translated` entry whose context changed —
    `general_index` picks which source form is "the general one" for
    argument-parity and structure checks, so a change there can flip which
    arguments a value is required to carry even though no other field
    moved; a changed developer `comment` can just as surely change the
    semantics a reviewer judged the value under, even though it is not
    itself a check input, because `build_review_item`/`build_audit_item`
    hand the whole `context` object to the reviewing turn as the meaning it
    is judging the value against."""
    plural = message.get("plural")
    if plural is None:
        target_labels = None
        general_index = None
        source_labels = None
        count_arguments: list = []
    else:
        target_labels = plural.get("target_labels", {}).get(locale)
        general_index = plural.get("general_index")
        source_labels = plural.get("source_labels")
        count_arguments = sorted(plural.get("count_arguments", []))
    context = message.get("context") or {}
    payload = {
        "context": context,
        "plural_target_labels": target_labels,
        "general_index": general_index,
        "source_labels": source_labels,
        "count_arguments": count_arguments,
    }
    return lz_common.sha256_json(payload)


def style_sha256(cfg: dict, locale: str) -> str:
    return lz_common.sha256_json(cfg.get("style", {}).get(locale))


def relevant_canon(message: dict, canon_lock: dict) -> list:
    """The `canon.lock.json` entries relevant to one message: every `dnt`
    entry naming this message's id in `occurrences`, plus every entry whose
    `source` occurs as a substring of any form of this message's own source
    text. This is the enforcement subset packets embed in `canon.entries`.
    `canon_sha256` also binds informational corrected-note context for
    explicit nonliteral occurrences."""
    entries = canon_lock.get("entries", []) if isinstance(canon_lock, dict) else []
    msg_id = message.get("id")
    source_forms = checks.forms_of(message.get("source"))
    kept = []
    for entry in entries:
        if entry.get("kind") == "dnt" and msg_id in entry.get("occurrences", []):
            kept.append(entry)
            continue
        entry_source = entry.get("source", "")
        if any(entry_source in form for form in source_forms):
            kept.append(entry)
    return kept


def informational_canon_context(message: dict, canon_lock: dict, locale: str) -> dict:
    """Direct owner-approved context, shared by audit packets and note dependencies."""
    entries = [entry for entry in canon_lock.get("entries", [])
               if entry.get("kind") == "dnt" or
               entry.get("translations", {}).get(locale, {}).get("status") == "approved"]
    literal = {entry["id"] for entry in relevant_canon(message, {"entries": entries})}
    occurrences = {entry["id"] for entry in entries if message["id"] in entry.get("occurrences", [])}
    seeds = literal | occurrences
    groups = [group for group in canon_lock.get("groups", [])
              if group.get("locale") == locale and group.get("approved_by")
              and group.get("approved_at") and seeds.intersection(group["entry_ids"])]
    context_ids = (occurrences - literal) | {entry_id for group in groups for entry_id in group["entry_ids"]}
    if not context_ids:
        return {}
    return {"entries": [entry for entry in entries if entry["id"] in context_ids], "groups": groups}


def canon_note_context(message: dict, canon_lock: dict, locale: str | None = None) -> list:
    """Corrected notes linked by explicit occurrence or approved locale group.

    These entries travel beside enforcement entries, so a review sees the
    corrected meaning without making the term applicable as a literal rule.
    """
    enforced = {entry["id"] for entry in relevant_canon(message, canon_lock)}
    if "note_context" in canon_lock:
        available = canon_lock["note_context"].get(message["id"], {}).get("entries", [])
    else:
        available = [entry for entry in canon_lock.get("entries", [])
                     if message.get("id") in entry.get("occurrences", [])]
        if locale is not None:
            available += informational_canon_context(message, canon_lock, locale).get("entries", [])
    unique = {entry["id"]: entry for entry in available}
    return [entry for entry in unique.values() if entry.get("note_revision") and entry["id"] not in enforced]


def canon_dependencies(message: dict, canon_lock: dict, locale: str | None = None) -> list:
    return relevant_canon(message, canon_lock) + canon_note_context(message, canon_lock, locale)


def canon_sha256(message: dict, canon_lock: dict, locale: str | None = None) -> str:
    """A candidate's canon snapshot: enforcement entries plus corrected-note
    context for explicit occurrences and locale-scoped groups, sorted by id so a
    packet's first-seen batch order and the lock's order hash identically.
    A candidate stores this at accept time; `sync()` clears it once it no
    longer matches the canon lock's current relevant entries (a newly
    approved/changed entry must force a fresh check, the same way a
    source/context/style change does)."""
    entries = sorted(canon_dependencies(message, canon_lock, locale), key=lambda entry: entry["id"])
    return lz_common.sha256_json(entries)


def _project_value_sha256(message: dict, locale: str) -> str | None:
    value = (message.get("targets") or {}).get(locale)
    if value is None:
        return None
    return lz_common.value_sha256(value)


# ---------------------------------------------------------------------------
# Audit provenance and current coverage
# ---------------------------------------------------------------------------


def audit_snapshot(message: dict, locale: str, cfg: dict, canon_lock: dict, *, canon_context=None) -> dict:
    """The exact inputs a full audit judges, independent of translation state.

    Read current inputs rather than sync's cached hashes: status and a resumed
    build must notice drift even before the operator runs sync again.
    """
    if canon_context is None:
        canon_context = informational_canon_context(message, canon_lock, locale)
    return {
        "source_sha256": source_sha256(message),
        "value_sha256": _project_value_sha256(message, locale),
        "context_sha256": context_sha256(message, locale),
        "style_sha256": style_sha256(cfg, locale),
        "canon_sha256": canon_sha256(message, canon_lock, locale),
        "canon_context_sha256": lz_common.sha256_json(canon_context),
    }


def audit_coverage(ledger_data: dict, messages: dict, cfg: dict, canon_lock: dict, locale: str) -> dict:
    """Partition every collected message into current pass/fail or remaining.

    A missing target is never reviewed. Restricted canon audits are separate
    evidence and do not contribute to full-audit coverage. Keep stale records
    on disk so their original finding and provenance remain recoverable.
    """
    ids: dict = {"pass": [], "fail": [], "stale": [], "unreviewed": []}
    entries = locale_entries(ledger_data, locale)
    for message in sorted(messages["messages"], key=lambda m: m["id"]):
        msg_id = message["id"]
        entry = entries.get(msg_id, {})
        record = entry.get("audit") if isinstance(entry, dict) else None
        category = "unreviewed"
        if record is not None:
            category = "stale"
            if (isinstance(record, dict) and record.get("scope") == "full"
                    and record.get("verdict") in ("pass", "fail")):
                snapshot = audit_snapshot(message, locale, cfg, canon_lock)
                if snapshot["value_sha256"] is not None and record.get("snapshot") == snapshot:
                    category = record["verdict"]
        ids[category].append(msg_id)

    result = {category: len(values) for category, values in ids.items()}
    result["reviewed"] = result["pass"] + result["fail"]
    result["total"] = result["reviewed"] + result["stale"] + result["unreviewed"]
    result["unresolved"] = result["fail"] + result["stale"] + result["unreviewed"]
    result["ids"] = ids
    return result


def audit_check_inputs(root, cfg: dict) -> dict:
    """Mechanical inputs beyond the per-message audit snapshot."""
    return {
        "adapter": lz_common.adapter_digest(root, cfg),
        "allow_identical": sorted(cfg.get("allow_identical", [])),
    }


def audit_checks_status(record, snapshot, check_inputs) -> str:
    """Missing checks are unreviewed; obsolete observations remain evidence."""
    if not record or not record.get("current_checks"):
        return "unreviewed"
    if snapshot is None or record.get("snapshot") != snapshot or record.get("check_inputs") != check_inputs:
        return "stale"
    return record["current_checks"]["status"]


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------


def _new_entry(state: str, source_sha: str, context_sha: str, style_sha: str, project_sha) -> dict:
    return {
        "state": state,
        "source_sha256": source_sha,
        "context_sha256": context_sha,
        "style_sha256": style_sha,
        "project_value_sha256": project_sha,
        "last_exported_sha256": None,
        "candidate": None,
        "rounds": 0,
        "notes": [],
    }


def _clear_candidate_if_stale(
    entry: dict, new_source_sha: str, new_context_sha: str, new_style_sha: str, new_canon_sha: str,
) -> bool:
    """Clear `entry["candidate"]` when its snapshot no longer matches the
    message's current hashes, or (for an audit candidate) when the project
    value it judged has since moved. Returns True when it cleared one."""
    candidate = entry.get("candidate")
    if candidate is None:
        return False
    snapshot_mismatch = (
        candidate.get("source_sha256") != new_source_sha
        or candidate.get("context_sha256") != new_context_sha
        or candidate.get("style_sha256") != new_style_sha
        or candidate.get("canon_sha256") != new_canon_sha
    )
    audited_mismatch = (
        candidate.get("origin") == "audit"
        and candidate.get("audited_target_sha256") is not None
        and candidate.get("audited_target_sha256") != entry["project_value_sha256"]
    )
    if snapshot_mismatch or audited_mismatch:
        entry["candidate"] = None
        return True
    return False


def sync(root, cfg: dict, messages: dict, parse_fn: Callable[[list], dict], canon_lock: dict) -> dict:
    """Apply this ledger's locale/id state transitions for every message and
    persist the result (see `references/state.md`). Returns a report:
    `{"gone": [...], "notes": [...], "counts": {locale: {...}}}`."""
    ledger = load(root)
    locales_dict = ledger.setdefault("locales", {})
    target_locales = cfg["target_locales"]

    report: dict = {"gone": [], "notes": [], "counts": {}}
    recheck_items: list = []

    for locale in target_locales:
        # Corrected notes may be linked through locale-scoped approved groups.
        canon_sha_by_id = {m["id"]: canon_sha256(m, canon_lock, locale) for m in messages["messages"]}
        locale_entries = locales_dict.setdefault(locale, {})
        # `style_sha256` depends only on `cfg`/`locale`, never on the
        # message -- computed once per locale instead of once per message.
        new_style_sha = style_sha256(cfg, locale)
        counts = {
            "new": 0, "existing_from_pending": 0, "human_locked": 0, "stale": 0,
            "notes": 0, "candidates_cleared": 0, "gone": 0, "context_rechecked": 0, "reopened": 0,
        }
        seen_ids: set = set()

        for message in messages["messages"]:
            msg_id = message["id"]
            seen_ids.add(msg_id)

            new_project_sha = _project_value_sha256(message, locale)
            new_source_sha = source_sha256(message)
            new_context_sha = context_sha256(message, locale)
            new_canon_sha = canon_sha_by_id[msg_id]

            entry = locale_entries.get(msg_id)
            if entry is None:
                state = "existing" if new_project_sha is not None else "pending"
                locale_entries[msg_id] = _new_entry(
                    state, new_source_sha, new_context_sha, new_style_sha, new_project_sha,
                )
                counts["new"] += 1
                continue

            # Reappearing IDs resume their normal transitions and freshness
            # checks against the retained entry, never a fabricated baseline.
            entry.pop("retired", None)
            state = entry["state"]
            changed = []
            if entry["source_sha256"] != new_source_sha:
                changed.append("source")
            if entry["context_sha256"] != new_context_sha:
                changed.append("context")
            if entry["style_sha256"] != new_style_sha:
                changed.append("style")

            if (
                state in _MAY_BECOME_EXISTING
                and new_project_sha is not None
                and (entry["last_exported_sha256"] is None or new_project_sha != entry["last_exported_sha256"])
            ):
                entry["state"] = "existing"
                entry["candidate"] = None
                counts["existing_from_pending"] += 1
            elif state in _NOTE_ONLY_ON_DRIFT:
                if changed:
                    note_text = f"{', '.join(changed)} changed while {state}"
                    entry["notes"].append({"at": lz_common.now_iso(), "note": note_text})
                    report["notes"].append({"locale": locale, "id": msg_id, "note": note_text})
                    counts["notes"] += 1
            elif state == "translated":
                if new_project_sha != entry["last_exported_sha256"]:
                    entry["state"] = "human_locked"
                    # A person's edit supersedes whatever the plugin last
                    # exported; a still-passing old candidate must not
                    # survive to be re-exported over that edit -- see
                    # `adopt()` below for the other half.
                    entry["candidate"] = None
                    counts["human_locked"] += 1
                elif "source" in changed or "style" in changed:
                    entry["state"] = "stale"
                    counts["stale"] += 1
                elif "context" in changed:
                    target_value = (message.get("targets") or {}).get(locale)
                    recheck_items.append({
                        "locale": locale, "id": msg_id, "message": message, "value": target_value,
                    })
                    counts["context_rechecked"] += 1
            elif state == "escalated" and entry.get("rounds", 0) < cfg["max_rounds"]:
                # The operator raised `max_rounds` after the escalation report.
                note_text = _reopen_escalated(entry, cfg["max_rounds"])
                report["notes"].append({"locale": locale, "id": msg_id, "note": note_text})
                counts["reopened"] += 1
            # else: pending or stale, or escalated still at its limit, with no
            # drift into "existing" this round -- nothing else to do here.

            entry["source_sha256"] = new_source_sha
            entry["context_sha256"] = new_context_sha
            entry["style_sha256"] = new_style_sha
            entry["project_value_sha256"] = new_project_sha
            if _clear_candidate_if_stale(entry, new_source_sha, new_context_sha, new_style_sha, new_canon_sha):
                counts["candidates_cleared"] += 1

        for msg_id in locale_entries:
            if msg_id not in seen_ids:
                # Keep candidate/verdict/audit history intact, but stop this
                # absent ID from blocking unrelated exports in this locale.
                locale_entries[msg_id]["retired"] = True
                report["gone"].append({"locale": locale, "id": msg_id})
                counts["gone"] += 1

        report["counts"][locale] = counts

    if recheck_items:
        _apply_context_rechecks(recheck_items, parse_fn, canon_lock, cfg, locales_dict, report)

    save(root, ledger, locales=list(target_locales))
    return report


def _reopen_escalated(entry: dict, max_rounds: int) -> str:
    """Return an escalated entry to `pending` under a raised `max_rounds`.

    The failed candidate stays, so the next translate round carries its
    problems. A proposal kept at the old limit moves into the note: left on
    the entry, a later escalation through a failed translate check would be
    reported with it as if that round had kept it."""
    rounds = entry.get("rounds", 0)
    escalations = [n for n in entry.get("notes", []) if n.get("note") == "escalated"]
    before = escalations[-1].get("max_rounds") if escalations else None
    if before is None:
        text = (f"reopened: max_rounds is now {max_rounds}, {rounds} rounds used; "
                "the limit at escalation was not recorded")
    else:
        text = f"reopened: max_rounds raised from {before} to {max_rounds}, {rounds} rounds used"
    note = {"at": lz_common.now_iso(), "note": text}
    proposal = entry.pop("review_proposal", None)
    if proposal is not None:
        note["review_proposal"] = proposal
    entry["state"] = "pending"
    entry.setdefault("notes", []).append(note)
    return text


def _apply_context_rechecks(
    recheck_items: list, parse_fn: Callable[[list], dict], canon_lock: dict, cfg: dict,
    locales_dict: dict, report: dict,
) -> None:
    """Re-run `checks.check_candidate` on the project's current value for
    every `translated` entry whose context changed, in one batched
    `parse_fn` call. A check failure moves the entry to `stale`."""
    parse_items: list = []
    plan: list = []
    for info in recheck_items:
        locale, msg_id, message, value = info["locale"], info["id"], info["message"], info["value"]
        source_forms = checks.forms_of(message["source"])
        value_forms = checks.forms_of(value)

        source_keys = [f"{locale}:{msg_id}:source:{i}" for i in range(len(source_forms))]
        value_keys = [f"{locale}:{msg_id}:value:{i}" for i in range(len(value_forms))]
        for key, form in zip(source_keys, source_forms):
            parse_items.append({"key": key, "id": msg_id, "text": form})
        for key, form in zip(value_keys, value_forms):
            parse_items.append({"key": key, "id": msg_id, "text": form})

        is_plural = message.get("plural") is not None
        plan.append((locale, msg_id, message, value, source_keys, value_keys, is_plural))

    results = parse_fn(parse_items) if parse_items else {}

    for locale, msg_id, message, value, source_keys, value_keys, is_plural in plan:
        if is_plural:
            source_parse: Any = [results[k] for k in source_keys]
            value_parse: Any = [results[k] for k in value_keys]
        else:
            source_parse = results[source_keys[0]]
            value_parse = results[value_keys[0]]

        problems = checks.check_candidate(message, locale, value, source_parse, value_parse, canon_lock, cfg)
        entry = locales_dict[locale][msg_id]
        if problems:
            entry["state"] = "stale"
            note_text = "context changed and the re-check failed"
            entry["notes"].append({"at": lz_common.now_iso(), "note": note_text, "problems": problems})
            report["notes"].append({"locale": locale, "id": msg_id, "note": note_text})
            report["counts"][locale]["stale"] += 1


# ---------------------------------------------------------------------------
# adopt
# ---------------------------------------------------------------------------


def adopt(ledger: dict, locale: str, ids: list | None, by: str) -> dict:
    """Move `existing`/`human_locked` entries to `translated`, treating the
    project's current value as if the plugin had exported it. `ids=None`
    adopts every eligible id for `locale` (`--all-existing`)."""
    locale_entries = ledger.get("locales", {}).get(locale, {})
    if ids is None:
        ids = [i for i, e in locale_entries.items() if e["state"] in ("existing", "human_locked")]

    adopted, skipped = [], []
    for msg_id in ids:
        entry = locale_entries.get(msg_id)
        if entry is None or entry["state"] not in ("existing", "human_locked"):
            skipped.append(msg_id)
            continue
        entry["state"] = "translated"
        entry["last_exported_sha256"] = entry["project_value_sha256"]
        # Adoption takes the project's current value as the plugin's own
        # baseline; an older candidate (from before the existing/human-locked
        # state) is judged against a value this no longer is, and must not
        # linger to be re-exported over it.
        entry["candidate"] = None
        adopted.append(msg_id)

    return {"adopted": adopted, "skipped": skipped, "by": by, "at": lz_common.now_iso()}


# ---------------------------------------------------------------------------
# functions packets.py / export_values.py call directly (never shell out)
# ---------------------------------------------------------------------------


def set_candidate(ledger: dict, locale: str, msg_id: str, candidate: dict) -> None:
    ledger["locales"][locale][msg_id]["candidate"] = dict(candidate)


def record_verdict(ledger: dict, locale: str, msg_id: str, verdict: dict) -> None:
    """Attach `verdict` to the id's candidate, unless it was cast on a value
    that is no longer the candidate (a stale verdict is silently dropped)."""
    entry = ledger["locales"][locale][msg_id]
    candidate = entry.get("candidate")
    if candidate is None or verdict.get("value_sha256") != candidate.get("value_sha256"):
        return
    candidate["verdict"] = dict(verdict)


def mark_escalated(ledger: dict, locale: str, msg_id: str, problems, max_rounds: int | None = None) -> None:
    """`max_rounds` is the limit this escalation reached; sync names it when
    a raised limit reopens the entry."""
    entry = ledger["locales"][locale][msg_id]
    entry["state"] = "escalated"
    note = {"at": lz_common.now_iso(), "note": "escalated", "problems": problems}
    if max_rounds is not None:
        note["max_rounds"] = max_rounds
    entry.setdefault("notes", []).append(note)


def locale_entries(ledger_data: dict, locale: str) -> dict:
    return ledger_data.get("locales", {}).get(locale, {})


def candidate_ready(entry: dict) -> bool:
    """A candidate whose checks passed and whose verdict is a pass bound to
    that exact candidate hash -- nothing left for a translate round to do
    (the predicate `exportable` uses). Defensive: never raises on a
    malformed entry."""
    if not isinstance(entry, dict):
        return False
    candidate = entry.get("candidate")
    if not isinstance(candidate, dict) or candidate.get("checks") != "pass":
        return False
    verdict = candidate.get("verdict")
    if not isinstance(verdict, dict) or verdict.get("verdict") != "pass":
        return False
    return verdict.get("value_sha256") == candidate.get("value_sha256")


def candidate_needs_review(entry: dict) -> bool:
    """A candidate whose checks passed but carries no verdict bound to its
    current value hash -- still needs a review turn. Defensive: never
    raises on a malformed entry."""
    if not isinstance(entry, dict):
        return False
    candidate = entry.get("candidate")
    if not isinstance(candidate, dict) or candidate.get("checks") != "pass":
        return False
    verdict = candidate.get("verdict")
    if not isinstance(verdict, dict):
        return True
    return verdict.get("value_sha256") != candidate.get("value_sha256")


def exportable(ledger: dict, locale: str) -> list:
    """Non-retired ids ready for `export_values.py`."""
    ids = []
    for msg_id, entry in locale_entries(ledger, locale).items():
        if not candidate_ready(entry):
            continue
        if entry.get("retired"):
            continue
        candidate = entry.get("candidate")
        eligible_state = entry.get("state") in ("pending", "stale", "translated", "escalated")
        if eligible_state or candidate.get("accepted_by"):
            ids.append(msg_id)
    return ids


def record_export(ledger: dict, locale: str, exported: dict) -> None:
    """After a successful export: each exported id becomes `translated`,
    with `last_exported_sha256` and `project_value_sha256` set to the value
    that was written."""
    for msg_id, value in exported.items():
        entry = ledger["locales"][locale][msg_id]
        value_sha = lz_common.value_sha256(value)
        entry["state"] = "translated"
        entry["last_exported_sha256"] = value_sha
        entry["project_value_sha256"] = value_sha


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cmd_sync(args) -> int:
    root = lz_common.resolve_root(args.root)
    cfg = lz_common.load_config(root)
    messages = lz_common.load_messages(root / "messages.json")
    canon_lock = canon.load_lock(root)

    def parse_fn(items):
        return adapter_client.parse(str(root), cfg, cfg["project_root"], items)

    report = sync(root, cfg, messages, parse_fn, canon_lock)
    lz_common.emit({"ok": True, **report})
    return lz_common.EXIT_OK


def _cmd_adopt(args) -> int:
    root = lz_common.resolve_root(args.root)
    ledger = load(root)
    # `--id`/`--all-existing` is a required mutually exclusive group
    # (`build_parser` below), so `args.ids` is always non-empty when
    # `--all-existing` was not given -- no separate guard needed.
    ids = None if args.all_existing else args.ids
    result = adopt(ledger, args.locale, ids, args.by)
    save(root, ledger, locales=[args.locale])
    lz_common.emit({"ok": True, **result})
    return lz_common.EXIT_OK


def build_parser():
    parser = lz_common.make_parser("ledger.py", "Ledger state management")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="sync the ledger against the last collect")
    p_sync.add_argument("--root", required=True)

    p_adopt = sub.add_parser("adopt", help="treat existing project values as plugin translations")
    p_adopt.add_argument("--root", required=True)
    p_adopt.add_argument("--locale", required=True)
    group = p_adopt.add_mutually_exclusive_group(required=True)
    group.add_argument("--id", action="append", dest="ids", metavar="ID")
    group.add_argument("--all-existing", action="store_true")
    p_adopt.add_argument("--by", required=True)

    return parser


def main() -> int:
    dispatch = {"sync": _cmd_sync, "adopt": _cmd_adopt}
    args = build_parser().parse_args()
    return dispatch[args.command](args)


if __name__ == "__main__":
    lz_common.run_main(main)
