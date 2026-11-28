"""Tests for `report.py`: the native-speaker report -- exported and pending
candidates, escalated ids with problems, audit findings
with proposals, canon candidates raised by reviews, and existing/human-locked
notes. Ledger and messages are hand-built (report.py only reads durable
state, never re-derives it), matching `test_ledger.py`'s own convention.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "skills" / "software-localizer" / "scripts"
FIXTURES_DIR = TESTS_DIR / "fixtures"
sys.path.insert(0, str(SCRIPTS_DIR))

import canon  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import lz_common  # noqa: E402
import report  # noqa: E402


# --- helpers -----------------------------------------------------------


def make_cfg(target_locales=("de",)):
    return {
        "schema": 1, "project_root": str(FIXTURES_DIR / "toy_project"), "source_locale": "en",
        "target_locales": list(target_locales),
        "adapter": {
            "argv": [sys.executable, str(FIXTURES_DIR / "toy_adapter.py")],
            "code_dir": str(FIXTURES_DIR),  # the shared fixture script lives here
            "options": {},
        },
        "style": {loc: {"formality": "Sie", "notes": ""} for loc in target_locales},
        "allow_identical": [], "batch_size": 40, "max_rounds": 3, "adapter_timeout_s": 30,
    }


def make_message(msg_id, source, targets=None, context=None):
    return {
        "id": msg_id, "source": source,
        "context": context or {"file": "f.json", "key": msg_id, "max_length": None, "comment": None},
        "targets": dict(targets or {}),
    }


def make_messages(msgs):
    return {"schema": 1, "files": [], "messages": msgs}


def make_entry(state="pending", candidate=None, notes=None):
    entry = {
        "state": state, "source_sha256": "s", "context_sha256": "c", "style_sha256": "st",
        "project_value_sha256": None, "last_exported_sha256": None,
        "candidate": candidate, "rounds": 0, "notes": list(notes or []),
    }
    return entry


def make_candidate(value="Hallo", checks="pass", problems=None, verdict=None):
    return {
        "value": value, "value_sha256": lz_common.value_sha256(value), "origin": "translate",
        "source_sha256": "s", "context_sha256": "c", "style_sha256": "st",
        "audited_target_sha256": None, "checks": checks, "problems": list(problems or []),
        "verdict": verdict, "accepted_by": None,
    }


def setup_workspace(root, cfg, messages, ledger_locales):
    lz_common.atomic_write_json(root / "localize.json", cfg)
    lz_common.load_config(root)  # proves cfg is well-formed
    lz_common.atomic_write_json(root / "messages.json", messages)
    ledger_data = {"schema": 1, "locales": ledger_locales}
    ledger_mod.save(root, ledger_data)


def run_cli(args):
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "report.py"), *args],
        capture_output=True, text=True,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected one JSON line; stdout={proc.stdout!r} stderr={proc.stderr!r}"
    return proc.returncode, json.loads(lines[0])


# --- content -------------------------------------------------------------


def test_report_summary_counts(work_root):
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello"), make_message("b", "World")])
    ledger_locales = {"de": {"a": make_entry("pending"), "b": make_entry("translated",
                       candidate=make_candidate("Welt"))}}
    setup_workspace(work_root, cfg, msgs, ledger_locales)

    text = report.build_report(work_root, "de")
    assert "- pending: 1" in text
    assert "- translated: 1" in text


def test_report_exported_section(work_root):
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello")])
    candidate = make_candidate("Hallo")
    ledger_locales = {"de": {"a": make_entry("translated", candidate=candidate)}}
    setup_workspace(work_root, cfg, msgs, ledger_locales)

    text = report.build_report(work_root, "de")
    assert "## Exported" in text
    assert "`a`" in text
    assert "value: Hallo" in text


def test_report_adopted_entry_shows_project_value_under_adopted_label(work_root):
    """`ledger.adopt` moves existing/human-locked entries to "translated"
    without a candidate; reading `candidate.value` for one of these would
    print "value: None" for a value the project genuinely has, so it must
    render under "Adopted" with the project's current value instead."""
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello", targets={"de": "Hallo (adopted)"})])
    entry = make_entry("translated", candidate=None)
    setup_workspace(work_root, cfg, msgs, {"de": {"a": entry}})

    text = report.build_report(work_root, "de")
    assert "## Adopted" in text
    adopted_section = text.split("## Adopted")[1].split("## Ready to export")[0]
    assert "`a`" in adopted_section
    assert "value: Hallo (adopted)" in adopted_section
    assert "None" not in adopted_section
    # must not also appear under "Exported"
    exported_section = text.split("## Exported")[1].split("## Adopted")[0]
    assert "`a`" not in exported_section


def test_report_ready_vs_still_needs_translation(work_root):
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello"), make_message("b", "World")])
    ready_candidate = make_candidate("Hallo")
    ready_candidate["verdict"] = {"value_sha256": ready_candidate["value_sha256"], "verdict": "pass",
                                   "issues": [], "run": "x"}
    problems = [{"check": "arguments", "detail": "missing {x}"}]
    failing_candidate = make_candidate("Welt", checks="fail", problems=problems)
    ledger_locales = {
        "de": {
            "a": make_entry("pending", candidate=ready_candidate),
            "b": make_entry("stale", candidate=failing_candidate),
        }
    }
    setup_workspace(work_root, cfg, msgs, ledger_locales)

    text = report.build_report(work_root, "de")
    assert "## Ready to export" in text
    ready_section = text.split("## Ready to export")[1].split("## Still needs translation")[0]
    assert "`a`" in ready_section
    needs_section = text.split("## Still needs translation")[1].split("## Escalated")[0]
    assert "`b`" in needs_section
    assert "missing {x}" in needs_section


def test_report_escalated_with_kept_proposal(work_root):
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello")])
    problems = [{"check": "arguments", "detail": "still broken"}]
    candidate = make_candidate("Hallo!", checks="fail", problems=problems)
    entry = make_entry("escalated", candidate=candidate)
    entry["review_proposal"] = {"value": "Hallo", "issues": [{"kind": "style", "text": "off"}], "run": "b1"}
    setup_workspace(work_root, cfg, msgs, {"de": {"a": entry}})

    text = report.build_report(work_root, "de")
    escalated_section = text.split("## Escalated")[1].split("## Audit findings")[0]
    assert "`a`" in escalated_section
    assert "still broken" in escalated_section
    assert "kept proposal (never installed): Hallo" in escalated_section


def test_report_audit_findings_with_current_and_proposed(work_root):
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello", targets={"de": "Hallo"})])
    entry = make_entry("existing")
    entry["audit_proposal"] = {
        "value": "Hallo!", "checks": "pass",
        "issues": [{"kind": "meaning", "text": "too terse"}],
    }
    setup_workspace(work_root, cfg, msgs, {"de": {"a": entry}})

    text = report.build_report(work_root, "de")
    audit_section = text.split("## Audit findings")[1].split("## Existing")[0]
    assert "current: Hallo" in audit_section
    assert "proposed: Hallo! (checks pass)" in audit_section
    assert "too terse" in audit_section
    # An id with an audit proposal is not also listed under existing/human-locked.
    existing_section = text.split("## Existing")[1].split("## Canon candidates")[0]
    assert "`a`" not in existing_section


def test_report_accepted_audit_candidate_is_ready_to_export(work_root):
    """`accept-audit` leaves the entry `existing`/`human_locked` and clears
    `audit_proposal`: a candidate that is otherwise ready (checks pass,
    verdict pass on its hash, `accepted_by` set) must show up under
    "Ready to export", not disappear into a plain note."""
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello", targets={"de": "Hallo"})])
    candidate = make_candidate("Hallo!")
    candidate["verdict"] = {"value_sha256": candidate["value_sha256"], "verdict": "pass", "issues": [], "run": "x"}
    candidate["accepted_by"] = "alice"
    entry = make_entry("existing", candidate=candidate)  # audit_proposal already cleared
    setup_workspace(work_root, cfg, msgs, {"de": {"a": entry}})

    text = report.build_report(work_root, "de")
    ready_section = text.split("## Ready to export")[1].split("## Still needs translation")[0]
    assert "`a`" in ready_section
    assert "candidate: Hallo!" in ready_section
    existing_section = text.split("## Existing")[1].split("## Canon candidates")[0]
    assert "`a`" not in existing_section


def test_report_existing_notes(work_root):
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello", targets={"de": "Hallo"})])
    entry = make_entry("existing", notes=[{"at": "2026-01-01T00:00:00Z", "note": "source changed while existing"}])
    setup_workspace(work_root, cfg, msgs, {"de": {"a": entry}})

    text = report.build_report(work_root, "de")
    existing_section = text.split("## Existing")[1].split("## Canon candidates")[0]
    assert "`a`" in existing_section
    # A note is rendered as its own readable text, not the raw ledger dict
    # that carries it (which would leak its `at` timestamp and quoting).
    assert "  - note: source changed while existing" in existing_section
    assert "'at':" not in existing_section
    assert "{'" not in existing_section


def test_report_note_with_problems_rendered_one_per_line(work_root):
    """A note recorded by a failed context re-check (`ledger.sync`) or an
    escalation (`ledger.mark_escalated`) carries a `problems` list alongside
    its text; each problem must render as its own line, not fold into the
    note's dict repr."""
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello", targets={"de": "Hallo"})])
    note = {"at": "2026-01-01T00:00:00Z", "note": "context changed and the re-check failed",
            "problems": [{"check": "arguments", "detail": "missing {x}"}]}
    entry = make_entry("existing", notes=[note])
    setup_workspace(work_root, cfg, msgs, {"de": {"a": entry}})

    text = report.build_report(work_root, "de")
    existing_section = text.split("## Existing")[1].split("## Canon candidates")[0]
    assert "  - note: context changed and the re-check failed" in existing_section
    assert "    - problem: arguments: missing {x}" in existing_section
    assert "{'check'" not in existing_section


@pytest.mark.parametrize("batch_path", [
    "batch1", "audit/batch1", "review/batch1",
    "_packets/audit/batch1", "_packets/review/batch1",
])
def test_report_canon_candidates_from_review_side_files(work_root, batch_path):
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello")])
    setup_workspace(work_root, cfg, msgs, {"de": {"a": make_entry("existing")}})
    side_file_dir = work_root / "runs" / "de" / batch_path
    lz_common.atomic_write_json(side_file_dir / "new_canon_candidates.json", {
        "candidates": [{"kind": "term", "source": "Cart", "note": "seen twice"}],
    })

    text = report.build_report(work_root, "de")
    canon_section = text.split("## Canon candidates raised by reviews")[1]
    assert "Cart" in canon_section
    assert "seen twice" in canon_section


def test_report_unknown_locale_refused(work_root):
    cfg = make_cfg()
    setup_workspace(work_root, cfg, make_messages([]), {})
    with pytest.raises(SystemExit) as exc:
        report.build_report(work_root, "fr")
    assert exc.value.code == lz_common.EXIT_CANNOT


def test_do_report_writes_file(work_root):
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello")])
    setup_workspace(work_root, cfg, msgs, {"de": {"a": make_entry("pending")}})

    result = report.do_report(work_root, "de")
    assert result["ok"] is True
    out_path = Path(result["report"])
    assert out_path == work_root / "reports" / "de.md"
    assert out_path.is_file()
    assert "# Localization report" in out_path.read_text(encoding="utf-8")


def test_report_via_cli(work_root):
    cfg = make_cfg()
    msgs = make_messages([make_message("a", "Hello")])
    setup_workspace(work_root, cfg, msgs, {"de": {"a": make_entry("pending")}})

    code, payload = run_cli(["--root", str(work_root), "--locale", "de"])
    assert code == 0, payload
    assert Path(payload["report"]).is_file()


# --- canon usage research -------------------------------------------------


def make_research_record(source="account", confidence="low", verdict="weak", confirmed=(True, False, False),
                         better="Benutzerkonto"):
    research = {
        "recommendation": "Konto", "confidence": confidence, "note": "conflicts with Benutzerkonto",
        "findings": [
            {"site": f"s{i}", "url": f"https://example.org/{i}", "rendering": "Konto", "quote": "q"}
            for i in range(len(confirmed))
        ],
    }
    verification = None
    if verdict is not None:
        verification = {
            "research_sha256": canon.research_sha256(research),
            "findings": [{"index": i, "confirmed": c, "detail": "d"} for i, c in enumerate(confirmed)],
            "verdict": verdict, "problems": "", "better": better, "run": "r", "at": "2026-01-01T00:00:00Z",
        }
    return {
        "kind": "term", "source": source, "research": research,
        "research_sha256": canon.research_sha256(research),
        "researched": {"run": "r", "at": "2026-01-01T00:00:00Z"}, "verification": verification,
    }


def research_section(root, locale="de"):
    # Slice to the research section: other sections print `_none_` too.
    return report.build_report(root, locale).split("## Canon usage research", 1)[1].split("\n## ", 1)[0]


def setup_research_workspace(root, records):
    setup_workspace(root, make_cfg(), make_messages([make_message("a", "Hello")]),
                    {"de": {"a": make_entry("pending")}})
    canon.save(root, {"schema": 1, "entries": [{
        "id": "t-account", "kind": "term", "source": "account", "note": "", "occurrences": [],
        "translations": {"de": {"value": "Konto", "status": "proposed", "approved_by": None, "approved_at": None}},
    }, {
        "id": "t-tree", "kind": "term", "source": "tree", "note": "", "occurrences": [],
        "translations": {},
    }]})
    data = canon.load_research(root, "de")
    data["entries"].update(records)
    canon.save_research(root, "de", data)


def test_report_research_section_lists_a_flagged_record_with_reasons_and_canon_value(work_root):
    setup_research_workspace(work_root, {"t-account": make_research_record()})
    section = research_section(work_root)
    assert "- researched: 1, verified: 1, flagged for a native speaker: 1" in section
    assert "- `t-account` — account" in section
    assert "  - canon: Konto (proposed)" in section
    assert "  - recommendation: Konto (confidence low)" in section
    assert "  - verification: weak, 1 of 3 sources confirmed" in section
    assert "  - better: Benutzerkonto" in section
    assert "  - check: verdict weak; low confidence" in section
    assert "  - note: conflicts with Benutzerkonto" in section
    assert "_none_" not in section
    pending = report.build_report(work_root, "de").split("## Canon work awaiting another turn", 1)[1]
    assert pending.strip() == "_none_"


def test_report_research_section_omits_better_when_empty_and_shows_an_unverified_record(work_root):
    setup_research_workspace(work_root, {"t-tree": make_research_record(source="tree", verdict=None)})
    section = research_section(work_root)
    assert "  - canon: (no de translation)" in section
    assert "  - verification: not run" in section
    assert "  - better:" not in section
    assert "  - check: not verified; low confidence" in section


def test_report_research_section_omits_an_unflagged_record_but_counts_it(work_root):
    clean = make_research_record(confidence="high", verdict="holds", confirmed=(True,), better="")
    setup_research_workspace(work_root, {
        "t-account": clean,
        "t-tree": make_research_record(source="tree", verdict="refuted", confirmed=(False,)),
    })
    section = research_section(work_root)
    assert "- researched: 2, verified: 2, flagged for a native speaker: 1" in section
    assert "- `t-tree` — tree" in section
    assert "t-account" not in section


def test_report_research_section_is_none_without_a_research_file(work_root):
    setup_workspace(work_root, make_cfg(), make_messages([make_message("a", "Hello")]),
                    {"de": {"a": make_entry("pending")}})
    assert not canon.research_path(work_root, "de").exists()
    section = research_section(work_root)
    assert "- researched: 0, verified: 0, flagged for a native speaker: 0" in section
    assert "_none_" in section


def test_report_research_rows_are_sorted_by_entry_id(work_root):
    setup_research_workspace(work_root, {
        "t-tree": make_research_record(source="tree"),
        "t-account": make_research_record(),
    })
    section = research_section(work_root)
    assert section.index("`t-account`") < section.index("`t-tree`")


def _reviewed_candidate(value, reviewer):
    candidate = make_candidate(value)
    candidate["verdict"] = {"value_sha256": candidate["value_sha256"], "verdict": "pass", "issues": [],
                            "run": "x", "reviewer": reviewer}
    return candidate


def test_report_marks_codex_reviewed_values_and_counts_them(work_root):
    codex = {"route": "codex-exec", "model": "synthetic-model", "session_id": "s-1"}
    claude = {"route": "claude-cli", "model": None, "session_id": "s-2"}
    msgs = make_messages([make_message(i, "Hello") for i in ("a", "b", "c")])
    setup_workspace(work_root, make_cfg(), msgs, {"de": {
        "a": make_entry("translated", candidate=_reviewed_candidate("Hallo", codex)),
        "b": make_entry("pending", candidate=_reviewed_candidate("Hallo b", codex)),
        "c": make_entry("translated", candidate=_reviewed_candidate("Hallo c", claude)),
    }})
    text = report.build_report(work_root, "de")
    assert "- reviewed by Codex: 2 (marked per value below)" in text
    exported = text.split("## Exported")[1].split("## Adopted")[0]
    ready = text.split("## Ready to export")[1].split("## Still needs translation")[0]
    assert exported.count("  - reviewed by: Codex (synthetic-model)") == 1
    assert ready.count("  - reviewed by: Codex (synthetic-model)") == 1
    row_c = exported.split("`c`")[1]
    assert "reviewed by" not in row_c


def test_report_without_codex_reviews_has_no_reviewer_lines(work_root):
    msgs = make_messages([make_message("a", "Hello")])
    setup_workspace(work_root, make_cfg(), msgs, {"de": {"a": make_entry("translated", candidate=make_candidate("Hallo"))}})
    assert "reviewed by" not in report.build_report(work_root, "de")
