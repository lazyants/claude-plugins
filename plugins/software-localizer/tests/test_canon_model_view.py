"""The model view of a batch packet (#1051): `prompt.md` and `request.json`
carry each embedded canon entry with only the packet locale's translation and
only the batch's occurrences, while `packet.json` keeps the whole entries
that accept hashes."""

import copy
import json
from pathlib import Path

import pytest

import ledger as ledger_mod
import lz_common
import packet_handoff
import packets
from handoff_fixture import record_agent_turn
from test_packet_handoff import cli_records, request_for
from test_packets import (TEMPLATES_DIR, make_candidate, make_cfg, make_entry, make_message,
                          make_messages, setup_workspace)


MSG = "app:cart"
OTHER = "web:cart"
VALUE = "Acme-Warenkorb öffnen"
APPROVED = {"status": "approved", "approved_by": "owner", "approved_at": "2026-11-28T00:00:00Z"}
LOCK = {"schema": 1, "entries": [
    # Literal match, approved for both locales, used across the workspace.
    {"id": "t-cart", "kind": "term", "source": "Cart", "note": "shopping cart",
     "occurrences": [OTHER, MSG], "translations": {"de": {"value": "Warenkorb", **APPROVED},
                                                    "ru": {"value": "Корзина", **APPROVED}}},
    # Literal match with no approved rendering for this packet's locale.
    {"id": "t-open", "kind": "term", "source": "Open", "note": "",
     "occurrences": [OTHER], "translations": {"ru": {"value": "Открыть", **APPROVED}}},
    {"id": "d-acme", "kind": "dnt", "source": "Acme", "note": "", "occurrences": [OTHER, MSG]},
    # Linked only by explicit occurrence: note and audit context, not enforcement.
    {"id": "t-checkout", "kind": "term", "source": "Checkout", "note": "payment step", "note_revision": "r1",
     "occurrences": [MSG, OTHER], "translations": {"de": {"value": "Kasse", **APPROVED},
                                                    "ru": {"value": "Оформление", **APPROVED}}},
]}
MESSAGES = [make_message(MSG, "Open Acme Cart", targets={"de": VALUE}),
            make_message(OTHER, "Acme Cart", targets={"de": "Acme-Warenkorb"})]


def build(work_root, kind):
    state = {"translate": lambda: make_entry("pending"),
             "review": lambda: make_entry("translated", candidate=make_candidate(VALUE)),
             "audit": lambda: make_entry("existing")}[kind]
    setup_workspace(work_root, make_cfg(target_locales=("de", "ru"), batch_size=1), make_messages(MESSAGES),
                    {"de": {m["id"]: state() for m in MESSAGES}}, canon_lock=LOCK)
    result = packets.do_build(work_root, kind, "de", TEMPLATES_DIR)
    directory = next(Path(b["dir"]) for b in result["batches"]
                     if [i["id"] for i in lz_common.read_json(Path(b["dir"]) / "packet.json", "packet")["items"]] == [MSG])
    return directory, lz_common.read_json(directory / "packet.json", "packet")


def payload(directory):
    parts = json.loads((directory / "instructions.json").read_text(encoding="utf-8"))
    prompt = (directory / "prompt.md").read_text(encoding="utf-8")
    assert prompt.startswith(parts["prefix"]) and prompt.endswith(parts["suffix"])
    return prompt, json.loads(prompt[len(parts["prefix"]):len(prompt) - len(parts["suffix"])])


def answer(directory, packet):
    if packet["kind"] == "translate":
        output = {"translations": {MSG: VALUE}}
    else:
        output = {"verdicts": {MSG: {"value_sha256": packet["items"][0]["value_sha256"], "verdict": "pass",
                                     "issues": [], "proposed": None, "new_canon_candidates": []}}}
    output["note_revisions"] = packet["note_revisions"]
    path = directory / "output.json"
    lz_common.atomic_write_json(path, output)
    return path


@pytest.mark.parametrize("kind", ["translate", "review", "audit"])
def test_prompt_carries_only_the_packet_locale_and_batch_occurrences(work_root, kind):
    directory, packet = build(work_root, kind)
    by_id = {entry["id"]: entry for entry in LOCK["entries"]}
    # packet.json is unchanged: whole lock entries, in lock order.
    assert packet["canon"]["entries"] == [by_id[i] for i in ("t-cart", "t-open", "d-acme")]
    assert packet["canon"]["note_context"][MSG]["entries"] == [by_id["t-checkout"]]
    prompt, seen = payload(directory)
    assert seen == packet_handoff.model_view(packet)
    entries = {entry["id"]: entry for entry in seen["canon"]["entries"]}
    assert list(entries) == ["t-cart", "t-open", "d-acme"]
    assert entries["t-cart"] == {**by_id["t-cart"], "translations": {"de": by_id["t-cart"]["translations"]["de"]},
                                 "occurrences": [MSG]}
    assert entries["t-open"]["translations"] == {} and entries["t-open"]["occurrences"] == []
    assert "translations" not in entries["d-acme"] and entries["d-acme"]["occurrences"] == [MSG]
    [note] = seen["canon"]["note_context"][MSG]["entries"]
    assert note["translations"] == {"de": by_id["t-checkout"]["translations"]["de"]} and note["occurrences"] == [MSG]
    if kind == "audit":
        [context] = seen["canon_context"][MSG]["entries"]
        assert context["id"] == "t-checkout"
        assert context["translations"].keys() == {"de"} and context["occurrences"] == [MSG]
        assert packet["canon_context"][MSG]["entries"][0] == by_id["t-checkout"]
    for absent in ("Корзина", "Открыть", "Оформление", OTHER):
        assert json.dumps(absent)[1:-1] not in prompt
    if kind in packet_handoff.GUARDED_KINDS:
        assert json.loads((directory / "request.json").read_text(encoding="utf-8"))["prompt"] == prompt


@pytest.mark.parametrize("kind", ["translate", "review", "audit"])
def test_accept_hashes_the_whole_packet_not_the_view(work_root, kind):
    directory, packet = build(work_root, kind)
    output = answer(directory, packet)
    if kind in packet_handoff.GUARDED_KINDS:
        record_agent_turn(directory, output)
        assert packet_handoff.verify(directory, output)[0] == packet
    packets.do_accept(work_root, directory, output)
    entry = ledger_mod.load(work_root)["locales"]["de"][MSG]
    expected = ledger_mod.canon_sha256(MESSAGES[0], LOCK, "de")
    if kind == "audit":
        snapshot = entry["audit"]["snapshot"]
        assert snapshot["canon_context_sha256"] == lz_common.sha256_json(
            ledger_mod.informational_canon_context(MESSAGES[0], LOCK, "de"))
        stored = snapshot["canon_sha256"]
        assert entry["audit"]["packet_sha256"] == lz_common.sha256_json(packet)
    else:
        stored = entry["candidate"]["canon_sha256"]
    if kind == "review":
        # Review keeps the candidate's own snapshot; the view must not touch it.
        expected = make_candidate(VALUE)["canon_sha256"]
    assert stored == expected


@pytest.mark.parametrize("kind", ["review", "audit"])
def test_view_prompt_is_verified_on_both_transports(work_root, kind):
    directory, packet = build(work_root, kind)
    output = answer(directory, packet)
    transcript, stream = cli_records(directory, output)
    assert packet_handoff.capture(directory, output, transcript, cli_stream=stream)["status"] == "verified"
    assert packet_handoff.verify(directory, output)[0] == packet
    request, wire = request_for(directory, packet, ascii=False), request_for(directory, packet, ascii=True)
    assert request["prompt"] != wire["prompt"]
    assert record_agent_turn(directory, output, request, wire_input=wire)["status"] == "verified"
    assert packet_handoff.verify(directory, output)[0] == packet


@pytest.mark.parametrize("change", ["view_codepoint", "whole_packet"])
def test_a_changed_or_whole_packet_prompt_is_refused(work_root, change):
    directory, packet = build(work_root, "review")
    output = answer(directory, packet)
    request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    if change == "view_codepoint":
        assert request["prompt"].count('"Warenkorb"') == 1
        request["prompt"] = request["prompt"].replace('"Warenkorb"', '"Warenkorp"')
    else:
        # The 0.7.2 rendering: the child saw more than the view, not the view.
        parts = json.loads((directory / "instructions.json").read_text(encoding="utf-8"))
        request["prompt"] = parts["prefix"] + json.dumps(packet, indent=2, sort_keys=True) + parts["suffix"]
    with pytest.raises(SystemExit):
        record_agent_turn(directory, output, request)
    receipt = json.loads(packet_handoff.receipt_path(output).read_text())
    assert receipt["status"] == "rejected" and "input-fidelity" in receipt["error"]


def test_a_batch_built_with_the_whole_packet_prompt_must_be_rebuilt(work_root):
    directory, packet = build(work_root, "audit")
    output = answer(directory, packet)
    parts = json.loads((directory / "instructions.json").read_text(encoding="utf-8"))
    old = parts["prefix"] + json.dumps(packet, indent=2, sort_keys=True, ensure_ascii=True) + parts["suffix"]
    (directory / "prompt.md").write_text(old, encoding="utf-8")
    request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    request["prompt"] = old
    with pytest.raises(SystemExit):
        record_agent_turn(directory, output, request)
    assert "rebuild the packet" in json.loads(packet_handoff.receipt_path(output).read_text())["error"]


def test_view_is_identity_without_embedded_canon_and_never_mutates_the_packet():
    research = {"kind": "research", "locale": "de", "batch": "b", "items": [
        {"id": "t-cart", "kind": "term", "source": "Cart", "examples": [{"id": OTHER, "source": "Cart"}]}]}
    canon = {"kind": "canon", "locales": ["de", "ru"], "batch": "b", "items": [{"id": MSG, "source": "Cart"}]}
    for packet in (research, canon):
        assert packet_handoff.model_view(packet) == packet
    packet = {"kind": "review", "locale": "de", "items": [{"id": MSG}], "canon": copy.deepcopy(LOCK)}
    before = copy.deepcopy(packet)
    assert packet_handoff.model_view(packet) != packet
    assert packet == before
