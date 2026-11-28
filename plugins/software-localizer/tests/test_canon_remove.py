"""Tests for `canon.py remove` (#1050): an operator deletes a candidate that
is not a term, the decision is recorded in `canon.history.json`, its research
records leave with it, and an approved entry refuses without any write.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "skills" / "software-localizer" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import canon  # noqa: E402
import lz_common  # noqa: E402


def entry(entry_id, kind="term", source="Cart", translations=None, **extra):
    return {"id": entry_id, "kind": kind, "source": source, "note": "", "occurrences": ["m1"],
            "translations": translations or {}, **extra}


def proposed(value):
    return {"value": value, "status": "proposed", "approved_by": None, "approved_at": None}


def approved(value):
    return {"value": value, "status": "approved", "approved_by": "alice", "approved_at": "2026-01-01T00:00:00Z"}


def research_record(source):
    research = {"recommendation": "x", "confidence": "low", "note": "", "findings": []}
    return {"kind": "term", "source": source, "research": research,
            "research_sha256": canon.research_sha256(research), "researched": {"run": "r1", "at": "t"},
            "verification": None, "attempts": []}


def seed(root, entries, research=None, history=None):
    canon.save(root, {"schema": 1, "entries": entries})
    for locale, records in (research or {}).items():
        canon.save_research(root, locale, {"schema": 1, "locale": locale, "entries": records})
    lz_common.atomic_write_json(Path(root) / "canon.history.json", {"schema": 1, "events": history or []})


def state_bytes(root):
    root = Path(root)
    paths = [root / "canon.json", root / "canon.history.json", *sorted((root / "canon.research").glob("*.json"))]
    return {p.name: p.read_bytes() for p in paths if p.exists()}


def run_cli(args):
    proc = subprocess.run([sys.executable, str(SCRIPTS_DIR / "canon.py"), *args], capture_output=True, text=True)
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected one JSON line; stdout={proc.stdout!r} stderr={proc.stderr!r}"
    return proc.returncode, json.loads(lines[0])


def test_remove_deletes_an_unapproved_entry_and_records_it(work_root):
    placeholder = entry("d-attribute", kind="dnt", source=":attribute")
    seed(work_root, [entry("t-cart", translations={"de": proposed("Warenkorb")}), placeholder],
         history=[{"action": "approve", "entry": "x"}])
    data = canon.load(work_root)

    event = canon.remove(work_root, data, "d-attribute", "a message placeholder, not a term", "alice")

    assert [e["id"] for e in data["entries"]] == ["t-cart"]
    events = canon.load_history(work_root)["events"]
    assert events[0] == {"action": "approve", "entry": "x"}
    assert events[1] == event
    assert {k: event[k] for k in ("action", "entry", "locale", "before", "after", "reason", "by")} == {
        "action": "remove", "entry": "d-attribute", "locale": None, "before": placeholder, "after": None,
        "reason": "a message placeholder, not a term", "by": "alice",
    }
    assert event["at"] and event["research_before"] == {}


def test_remove_takes_the_entry_research_records_with_it(work_root):
    seed(work_root, [entry("t-cart"), entry("t-note", source="Owned by another team. Coordinate first.")],
         research={"de": {"t-note": research_record("Owned by another team."), "t-cart": research_record("Cart")},
                   "ru": {"t-note": research_record("Owned by another team.")}})
    data = canon.load(work_root)
    kept = canon.load_research(work_root, "de")["entries"]["t-cart"]
    removed = {loc: canon.load_research(work_root, loc)["entries"]["t-note"] for loc in ("de", "ru")}

    event = canon.remove(work_root, data, "t-note", "an engineering note", "alice")

    assert event["research_before"] == removed
    assert canon.load_research(work_root, "de")["entries"] == {"t-cart": kept}
    assert canon.load_research(work_root, "ru")["entries"] == {}
    assert canon.load_history(work_root)["events"][-1]["research_before"] == removed


def test_a_reused_id_starts_without_the_removed_entry_research(work_root):
    seed(work_root, [entry("t-cart", translations={"de": proposed("Wagen")})],
         research={"de": {"t-cart": research_record("Cart")}})
    data = canon.load(work_root)
    canon.remove(work_root, data, "t-cart", "a bare word with two meanings", "alice")
    canon.save(work_root, data)

    data = canon.load(work_root)
    result = canon.import_candidates(data, [{"kind": "term", "source": "cart", "translations": {
        "de": {"proposed": "Warenkorb"}}}])
    assert result["added"] == ["t-cart"]
    assert "t-cart" not in canon.load_research(work_root, "de")["entries"]
    approval = canon.approve(work_root, data, "t-cart", "de", None, "alice")
    assert "research" not in approval
    assert "research" not in canon.load_history(work_root)["events"][-1]


@pytest.mark.parametrize("entries, entry_id, by, reason", [
    pytest.param([entry("t-cart", translations={"de": proposed("Wagen"), "ru": approved("Корзина")})],
                 "t-cart", "alice", "not a term", id="approved-in-one-locale"),
    pytest.param([entry("d-brand", kind="dnt", source="SampleBrand", approved_by="alice",
                        approved_at="2026-01-01T00:00:00Z", approved_occurrences=["m1"])],
                 "d-brand", "alice", "not a term", id="approved-dnt"),
    pytest.param([entry("t-cart")], "t-missing", "alice", "not a term", id="unknown-entry"),
    pytest.param([entry("t-cart")], "t-cart", "  ", "not a term", id="blank-by"),
    pytest.param([entry("t-cart")], "t-cart", "alice", "", id="blank-reason"),
])
def test_remove_refuses_without_writing(work_root, entries, entry_id, by, reason):
    seed(work_root, entries, research={"de": {"t-cart": research_record("Cart"),
                                              "d-brand": research_record("SampleBrand")}})
    before = state_bytes(work_root)
    data = canon.load(work_root)

    with pytest.raises(SystemExit) as exc:
        canon.remove(work_root, data, entry_id, reason, by)

    assert exc.value.code == lz_common.EXIT_FAIL
    assert data == canon.load(work_root)
    assert state_bytes(work_root) == before


def test_cli_remove_round_trip_and_refusal(work_root):
    seed(work_root, [entry("t-cart", translations={"de": approved("Warenkorb")}),
                     entry("d-email", kind="dnt", source="{email}")],
         research={"de": {"d-email": research_record("{email}")}})

    code, result = run_cli(["remove", "--root", str(work_root), "--entry", "t-cart",
                            "--reason", "not a term", "--by", "alice"])
    assert code == lz_common.EXIT_FAIL and result["ok"] is False and result["entry"] == "t-cart"
    before = state_bytes(work_root)
    assert [e["id"] for e in canon.load(work_root)["entries"]] == ["t-cart", "d-email"]

    code, result = run_cli(["remove", "--root", str(work_root), "--entry", "d-email",
                            "--reason", "a message placeholder", "--by", "alice"])
    assert code == lz_common.EXIT_OK, result
    assert result["ok"] is True and result["action"] == "remove" and result["entry"] == "d-email"
    assert result["research_locales"] == ["de"] and "research_before" not in result
    assert [e["id"] for e in canon.load(work_root)["entries"]] == ["t-cart"]
    assert canon.load_research(work_root, "de")["entries"] == {}
    assert canon.load_history(work_root)["events"][-1]["research_before"]["de"]["source"] == "{email}"
    assert state_bytes(work_root) != before
