"""Tests for lz_common.py: the shared library every other script imports."""

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import lz_common


# ---------------------------------------------------------------------------
# emit / fail / run_main / make_parser
# ---------------------------------------------------------------------------


def test_emit_prints_one_sorted_ascii_json_line(capsys):
    lz_common.emit({"b": 1, "a": "café"})
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 1
    assert lines[0] == '{"a": "caf\\u00e9", "b": 1}'
    assert json.loads(lines[0]) == {"a": "café", "b": 1}


def test_fail_emits_ok_false_with_extra_fields_and_exits(capsys):
    with pytest.raises(SystemExit) as exc_info:
        lz_common.fail("bad thing", lz_common.EXIT_FAIL, extra="x")
    assert exc_info.value.code == lz_common.EXIT_FAIL
    out = capsys.readouterr()
    payload = json.loads(out.out.splitlines()[0])
    assert payload == {"ok": False, "error": "bad thing", "extra": "x"}
    assert "bad thing" in out.err


def test_fail_default_code_is_exit_fail(capsys):
    with pytest.raises(SystemExit) as exc_info:
        lz_common.fail("nope")
    assert exc_info.value.code == lz_common.EXIT_FAIL


def test_run_main_returns_the_exit_code(capsys):
    with pytest.raises(SystemExit) as exc_info:
        lz_common.run_main(lambda: 7)
    assert exc_info.value.code == 7


def test_run_main_converts_uncaught_exception_to_exit_cannot(capsys):
    def boom():
        raise ValueError("kaboom")

    with pytest.raises(SystemExit) as exc_info:
        lz_common.run_main(boom)
    assert exc_info.value.code == lz_common.EXIT_CANNOT
    payload = json.loads(capsys.readouterr().out.splitlines()[0])
    assert payload["ok"] is False
    assert "kaboom" in payload["error"]


def test_run_main_lets_system_exit_and_keyboard_interrupt_propagate():
    def raises_system_exit():
        raise SystemExit(3)

    with pytest.raises(SystemExit) as exc_info:
        lz_common.run_main(raises_system_exit)
    assert exc_info.value.code == 3


def test_make_parser_bad_argument_emits_one_json_line_and_exits_cannot(capsys):
    parser = lz_common.make_parser(prog="x", description="d")
    parser.add_argument("--root", required=True)
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args([])
    assert exc_info.value.code == lz_common.EXIT_CANNOT
    out = capsys.readouterr().out
    payload = json.loads(out.splitlines()[0])
    assert payload["ok"] is False


# ---------------------------------------------------------------------------
# read_json / atomic writes
# ---------------------------------------------------------------------------


def test_read_json_round_trips(work_root):
    path = work_root / "a.json"
    lz_common.atomic_write_json(path, {"x": 1})
    assert lz_common.read_json(path, "a.json") == {"x": 1}


def test_read_json_missing_file_fails_cannot(work_root, capsys):
    with pytest.raises(SystemExit) as exc_info:
        lz_common.read_json(work_root / "missing.json", "missing.json")
    assert exc_info.value.code == lz_common.EXIT_CANNOT


def test_read_json_invalid_json_fails_cannot(work_root, capsys):
    path = work_root / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        lz_common.read_json(path, "bad.json")
    assert exc_info.value.code == lz_common.EXIT_CANNOT


def test_atomic_write_text_creates_parent_dirs_and_leaves_no_temp_file(work_root):
    path = work_root / "sub" / "dir" / "f.txt"
    lz_common.atomic_write_text(path, "hello")
    assert path.read_text(encoding="utf-8") == "hello"
    leftovers = [p for p in path.parent.iterdir() if p.name.startswith(".lz-tmp-")]
    assert leftovers == []


@pytest.mark.skipif(os.name != "posix", reason="permission bits are POSIX-only")
def test_atomic_write_text_preserves_an_existing_destinations_permission_bits(work_root):
    path = work_root / "f.txt"
    path.write_text("v1", encoding="utf-8")
    os.chmod(path, 0o644)
    lz_common.atomic_write_text(path, "v2")
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


@pytest.mark.skipif(os.name != "posix", reason="permission bits are POSIX-only")
def test_atomic_write_text_gives_a_new_file_the_umask_default(work_root):
    path = work_root / "new.txt"
    umask = os.umask(0)
    os.umask(umask)  # read-only: restore immediately
    lz_common.atomic_write_text(path, "v1")
    assert stat.S_IMODE(path.stat().st_mode) == (0o666 & ~umask)


def test_atomic_write_json_preserves_non_ascii_and_is_pretty(work_root):
    path = work_root / "u.json"
    lz_common.atomic_write_json(path, {"greeting": "日本"})
    text = path.read_text(encoding="utf-8")
    assert "日本" in text
    assert "\n" in text  # indented, not a single line


def test_resolve_root_fails_cannot_on_non_directory(tmp_path):
    with pytest.raises(SystemExit) as exc_info:
        lz_common.resolve_root(tmp_path / "does-not-exist")
    assert exc_info.value.code == lz_common.EXIT_CANNOT


def test_resolve_root_returns_resolved_path(work_root):
    assert lz_common.resolve_root(work_root) == work_root.resolve()


# ---------------------------------------------------------------------------
# sha256 helpers / value_sha256
# ---------------------------------------------------------------------------


def test_sha256_bytes_and_text_agree():
    assert lz_common.sha256_text("hello") == lz_common.sha256_bytes(b"hello")


def test_sha256_file_matches_sha256_bytes(work_root):
    path = work_root / "f.bin"
    path.write_bytes(b"some content \xff\x00")
    assert lz_common.sha256_file(path) == lz_common.sha256_bytes(b"some content \xff\x00")


def test_sha256_json_is_order_independent_and_keeps_unicode_literal():
    a = lz_common.sha256_json({"x": 1, "y": "日本"})
    b = lz_common.sha256_json({"y": "日本", "x": 1})
    assert a == b
    text = json.dumps({"x": 1, "y": "日本"}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    assert a == lz_common.sha256_bytes(text.encode("utf-8"))


def test_value_sha256_accepts_string():
    assert lz_common.value_sha256("hi") == lz_common.sha256_json("hi")


def test_value_sha256_accepts_forms_dict():
    value = {"forms": ["a", "b"]}
    assert lz_common.value_sha256(value) == lz_common.sha256_json(value)


def test_value_sha256_rejects_other_shapes():
    with pytest.raises(TypeError):
        lz_common.value_sha256(42)
    with pytest.raises(TypeError):
        lz_common.value_sha256({"not_forms": []})


def test_now_iso_shape():
    stamp = lz_common.now_iso()
    assert stamp.endswith("Z")
    assert "." not in stamp
    assert len(stamp) == len("2024-01-02T03:04:05Z")


# ---------------------------------------------------------------------------
# validate_config / load_config
# ---------------------------------------------------------------------------


def _valid_config(root: Path, project_root: Path) -> dict:
    # adapter.code_dir defaults to ADAPTER_DIR_NAME ("adapter") and must
    # already exist as a directory (validate_config now requires it even
    # when argv, as here, names no file inside it).
    Path(root, "adapter").mkdir(parents=True, exist_ok=True)
    return {
        "schema": 1,
        "project_root": str(project_root),
        "source_locale": "en",
        "target_locales": ["de", "ru"],
        "adapter": {"argv": [sys.executable, "-c", "pass"], "options": {}},
        "style": {
            "de": {"formality": "Sie", "notes": ""},
            "ru": {"formality": "вы", "notes": ""},
        },
        "allow_identical": [],
        "batch_size": 40,
        "max_rounds": 3,
        "adapter_timeout_s": 300,
    }


def test_validate_config_accepts_a_well_formed_config(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    assert lz_common.validate_config(cfg, work_root) == []


def test_validate_config_flags_every_remaining_choose_sentinel(work_root):
    cfg = {
        "schema": 1,
        "project_root": "CHOOSE_PROJECT_ROOT",
        "source_locale": "CHOOSE_SOURCE_LOCALE",
        "target_locales": "CHOOSE_TARGET_LOCALES",
        "adapter": {"argv": "CHOOSE_ADAPTER_ARGV", "options": {}},
        "style": {},
        "allow_identical": [],
        "batch_size": 40,
        "max_rounds": 3,
        "adapter_timeout_s": 300,
    }
    problems = lz_common.validate_config(cfg, work_root)
    fields = {p["field"] for p in problems}
    assert "project_root" in fields
    assert "source_locale" in fields
    assert "target_locales" in fields
    assert "adapter.argv" in fields


def test_validate_config_reports_every_problem_at_once(work_root):
    cfg = {
        "schema": 2,
        "project_root": "CHOOSE_PROJECT_ROOT",
        "source_locale": "",
        "target_locales": ["en", "en"],
        "adapter": {"argv": [], "options": {}},
        "style": {},
    }
    problems = lz_common.validate_config(cfg, work_root)
    fields = {p["field"] for p in problems}
    assert "schema" in fields
    assert "source_locale" in fields
    assert any(f.startswith("target_locales[") for f in fields)
    assert "adapter.argv" in fields


def test_validate_config_refuses_project_root_equal_to_workspace_root(work_root):
    cfg = _valid_config(work_root, work_root)
    cfg["project_root"] = str(work_root)
    problems = lz_common.validate_config(cfg, work_root)
    assert any(
        p["field"] == "project_root"
        and p["message"] == "project_root must not equal or sit inside the workspace root"
        for p in problems
    )


def test_validate_config_refuses_project_root_inside_workspace_root(work_root):
    inside = work_root / "proj"
    inside.mkdir()
    cfg = _valid_config(work_root, inside)
    problems = lz_common.validate_config(cfg, work_root)
    assert any(p["field"] == "project_root" for p in problems)


def test_validate_config_accepts_a_workspace_inside_the_project(tmp_path):
    # The workspace may sit inside the project (its durable files are then
    # committed in the project's own repository).
    outer = tmp_path / "outer"
    outer.mkdir()
    nested_root = outer / "nested" / "root"
    nested_root.mkdir(parents=True)
    cfg = _valid_config(nested_root, outer)
    problems = lz_common.validate_config(cfg, nested_root)
    assert not any(p["field"] == "project_root" for p in problems)


def test_validate_config_accepts_a_relative_parent_project_root(tmp_path):
    project = tmp_path / "project"
    root = project / "localization"
    root.mkdir(parents=True)
    cfg = _valid_config(root, project)
    cfg["project_root"] = ".."
    assert lz_common.validate_config(cfg, root) == []
    lz_common.atomic_write_json(root / "localize.json", cfg)
    assert lz_common.load_config(root)["project_root"] == str(project.resolve())


def test_workspace_relpath_inside_nested_outside_equal_and_project_inside(tmp_path):
    project = tmp_path / "project"
    (project / "a" / "b").mkdir(parents=True)
    (project / "localization").mkdir()
    other = tmp_path / "other"
    other.mkdir()
    assert lz_common.workspace_relpath(project / "localization", project) == "localization"
    assert lz_common.workspace_relpath(project / "a" / "b", project) == "a/b"
    assert lz_common.workspace_relpath(other, project) is None
    assert lz_common.workspace_relpath(project, project) is None
    assert lz_common.workspace_relpath(project, project / "a") is None


def test_validate_config_accepts_an_absent_or_valid_research_block(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    assert "research" not in cfg
    assert lz_common.validate_config(cfg, work_root) == []
    cfg["research"] = {"field": "genealogy web app", "sites": {"de": ["wiki.genealogy.net", "https://example.de"]}}
    assert lz_common.validate_config(cfg, work_root) == []
    cfg["research"] = {}  # both parts are optional
    assert lz_common.validate_config(cfg, work_root) == []


@pytest.mark.parametrize("research, field", [
    ("not an object", "research"),
    ({"field": ""}, "research.field"),
    ({"field": 3}, "research.field"),
    ({"sites": ["de"]}, "research.sites"),
    ({"sites": {"fr": ["example.fr"]}}, "research.sites.fr"),
    ({"sites": {"de": "example.de"}}, "research.sites.de"),
    ({"sites": {"de": ["example.de", ""]}}, "research.sites.de"),
    ({"sites": {"de": [3]}}, "research.sites.de"),
])
def test_validate_config_refuses_a_malformed_research_block(work_root, tmp_path, research, field):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    cfg["research"] = research
    problems = lz_common.validate_config(cfg, work_root)
    assert [p["field"] for p in problems] == [field]


def test_validate_config_refuses_source_locale_among_targets(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    cfg["source_locale"] = "de"
    problems = lz_common.validate_config(cfg, work_root)
    assert any(p["field"] == "target_locales" for p in problems)


def test_validate_config_refuses_style_missing_or_extra_locale(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    del cfg["style"]["ru"]
    cfg["style"]["fr"] = {"formality": "vous", "notes": ""}
    problems = lz_common.validate_config(cfg, work_root)
    fields = {p["field"] for p in problems}
    assert "style.ru" in fields
    assert "style.fr" in fields


def test_validate_config_refuses_unresolvable_adapter_argv(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    cfg["adapter"]["argv"] = ["no-such-command-anywhere-xyz"]
    problems = lz_common.validate_config(cfg, work_root)
    assert any(p["field"] == "adapter.argv[0]" for p in problems)


def test_validate_config_accepts_adapter_argv_relative_to_root(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)  # creates work_root/"adapter" already
    (work_root / "adapter" / "adapter.py").write_text("# adapter\n", encoding="utf-8")
    cfg["adapter"]["argv"] = ["adapter/adapter.py"]
    problems = lz_common.validate_config(cfg, work_root)
    assert not any(p["field"].startswith("adapter.argv") for p in problems)


@pytest.mark.parametrize("interpreter", [False, True])
def test_validate_config_requires_adapter_file_before_setup_can_finish(work_root, tmp_path, interpreter):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    script = work_root / "adapter" / "adapter.py"
    cfg["adapter"]["argv"] = ([sys.executable] if interpreter else []) + ["adapter/adapter.py"]

    problems = lz_common.validate_config(cfg, work_root)
    assert problems == [{
        "field": f"adapter.argv[{int(interpreter)}]",
        "message": f"{script} does not exist yet (write the adapter in step 2)",
    }]

    script.write_text("# adapter\n", encoding="utf-8")
    assert lz_common.validate_config(cfg, work_root) == []


def test_validate_config_refuses_a_missing_adapter_code_dir(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    cfg["adapter"]["code_dir"] = "does-not-exist"
    problems = lz_common.validate_config(cfg, work_root)
    assert any(p["field"] == "adapter.code_dir" for p in problems)


def test_validate_config_refuses_an_argv_script_outside_code_dir(work_root, tmp_path):
    # code_dir defaults to work_root/"adapter" (created by _valid_config); a
    # relative argv script that resolves under R but NOT under code_dir must
    # be refused -- all adapter code lives in the one hashed directory.
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    (work_root / "other_dir").mkdir()
    (work_root / "other_dir" / "adapter.py").write_text("", encoding="utf-8")
    cfg["adapter"]["argv"] = [sys.executable, "other_dir/adapter.py"]
    problems = lz_common.validate_config(cfg, work_root)
    matching = [p for p in problems if p["field"] == "adapter.argv[1]"]
    assert len(matching) == 1
    assert "code_dir" in matching[0]["message"]


def test_validate_config_refuses_an_absolute_argv_script_outside_code_dir(work_root, tmp_path):
    # Not just a relative argv element: an ABSOLUTE argv[1:] element that
    # resolves to a file outside code_dir must also be refused, or the
    # adapter's actual entry script could sit unhashed outside code_dir.
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    outside = tmp_path / "outside_adapter.py"
    outside.write_text("", encoding="utf-8")
    cfg["adapter"]["argv"] = [sys.executable, str(outside)]
    problems = lz_common.validate_config(cfg, work_root)
    matching = [p for p in problems if p["field"] == "adapter.argv[1]"]
    assert len(matching) == 1
    assert "code_dir" in matching[0]["message"]


def test_validate_config_accepts_an_absolute_argv0_adapter_executable_outside_code_dir(work_root, tmp_path):
    # argv[0] -- the interpreter, or (as here) the adapter executable itself
    # with no separate interpreter -- is exempt from the containment rule;
    # only argv[1:] must sit inside code_dir.
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    outside = tmp_path / "adapter_entrypoint.py"
    outside.write_text("", encoding="utf-8")
    cfg["adapter"]["argv"] = [str(outside)]
    problems = lz_common.validate_config(cfg, work_root)
    assert not any(p["field"].startswith("adapter.argv") for p in problems)


def test_validate_config_accepts_an_absolute_code_dir_inside_the_project(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    code_dir = project / "adapter-src"
    code_dir.mkdir()
    cfg = _valid_config(work_root, project)
    cfg["adapter"]["code_dir"] = str(code_dir)
    problems = lz_common.validate_config(cfg, work_root)
    assert not any(p["field"] == "adapter.code_dir" for p in problems)


def test_validate_config_refuses_a_symlinked_file_in_code_dir(work_root, tmp_path):
    # [bot P1] A symlink inside code_dir records only its target STRING in
    # the tree digest (lz_common._tree_digests); editing the target's bytes
    # then leaves adapter_digest unchanged, so an accepted adapter could
    # silently run different code. Refuse it up front instead.
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    outside = tmp_path / "outside_helper.py"
    outside.write_text("v1", encoding="utf-8")
    (work_root / "adapter" / "helper.py").symlink_to(outside)
    problems = lz_common.validate_config(cfg, work_root)
    matching = [p for p in problems if p["field"] == "adapter.code_dir" and "symlink" in p["message"]]
    assert len(matching) == 1, problems
    assert "helper.py" in matching[0]["message"]


def test_validate_config_refuses_a_symlinked_directory_in_code_dir(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "helper.py").write_text("v1", encoding="utf-8")
    (work_root / "adapter" / "vendored").symlink_to(outside_dir, target_is_directory=True)
    problems = lz_common.validate_config(cfg, work_root)
    matching = [p for p in problems if p["field"] == "adapter.code_dir" and "symlink" in p["message"]]
    assert len(matching) == 1, problems
    assert "vendored" in matching[0]["message"]


def test_validate_config_refuses_a_project_relative_adapter_script(work_root, tmp_path):
    # A script that exists only under the project, not under R, used to run
    # anyway: `adapter_client` invokes the adapter with `cwd=project_dir`, so
    # the OS resolved this relative element against the project, not R --
    # while `adapter_digest` looked for it under R and never found it, so it
    # was never hashed either. Refusing it here (a relative element that
    # LOOKS like a path -- it has a separator -- and is not under R) closes
    # that gap before `load_config` can ever hand it to either.
    project = tmp_path / "project"
    project.mkdir()
    (project / "scripts").mkdir()
    (project / "scripts" / "adapter.js").write_text("", encoding="utf-8")
    cfg = _valid_config(work_root, project)
    cfg["adapter"]["argv"] = [sys.executable, "scripts/adapter.js"]
    problems = lz_common.validate_config(cfg, work_root)
    matching = [p for p in problems if p["field"] == "adapter.argv[1]"]
    assert len(matching) == 1
    assert str(work_root / "scripts" / "adapter.js") in matching[0]["message"]
    assert "does not exist yet" in matching[0]["message"]


@pytest.mark.parametrize("field", ["batch_size", "max_rounds", "adapter_timeout_s"])
@pytest.mark.parametrize("bad_value", [0, -1, "40", 1.5, True])
def test_validate_config_refuses_non_positive_int_tuning_fields(work_root, tmp_path, field, bad_value):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    cfg[field] = bad_value
    problems = lz_common.validate_config(cfg, work_root)
    assert any(p["field"] == field for p in problems)


def test_validate_config_accepts_tuning_fields_absent(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    del cfg["batch_size"]
    del cfg["max_rounds"]
    del cfg["adapter_timeout_s"]
    assert lz_common.validate_config(cfg, work_root) == []


def test_validate_config_refuses_allow_identical_not_a_list_of_strings(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    cfg["allow_identical"] = ["m1", 2]
    problems = lz_common.validate_config(cfg, work_root)
    assert any(p["field"] == "allow_identical" for p in problems)


def test_validate_config_refuses_a_path_unsafe_source_locale(work_root, tmp_path):
    # A locale is joined straight into output paths (ledger.py); an
    # unrestricted string lets "../../outside" escape the workspace tree.
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    cfg["source_locale"] = "../x"
    problems = lz_common.validate_config(cfg, work_root)
    assert any(p["field"] == "source_locale" for p in problems)


def test_validate_config_refuses_a_path_unsafe_target_locale(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    cfg["target_locales"] = ["../../outside"]
    del cfg["style"]["de"]
    del cfg["style"]["ru"]
    problems = lz_common.validate_config(cfg, work_root)
    assert any(p["field"] == "target_locales[0]" for p in problems)


def test_validate_config_accepts_locale_identifiers_with_underscore_and_hyphen(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    cfg["source_locale"] = "en_US"
    cfg["target_locales"] = ["pt-BR"]
    cfg["style"] = {"pt-BR": {"formality": "você", "notes": ""}}
    assert lz_common.validate_config(cfg, work_root) == []


def test_load_config_fails_cannot_with_problems(work_root, capsys):
    lz_common.atomic_write_json(work_root / "localize.json", {"schema": 1})
    with pytest.raises(SystemExit) as exc_info:
        lz_common.load_config(work_root)
    assert exc_info.value.code == lz_common.EXIT_CANNOT
    payload = json.loads(capsys.readouterr().out.splitlines()[0])
    assert payload["problems"]


def test_load_config_returns_cfg_when_valid(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    lz_common.atomic_write_json(work_root / "localize.json", cfg)
    loaded = lz_common.load_config(work_root)
    assert loaded["source_locale"] == "en"


def test_load_config_fills_documented_defaults_when_absent(work_root, tmp_path):
    # validate_config accepts these fields absent (they are optional); a
    # consumer indexing cfg["adapter_timeout_s"] straight (adapter_client.run
    # does) used to KeyError when they were never filled in anywhere.
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    del cfg["batch_size"]
    del cfg["max_rounds"]
    del cfg["adapter_timeout_s"]
    del cfg["allow_identical"]
    lz_common.atomic_write_json(work_root / "localize.json", cfg)

    loaded = lz_common.load_config(work_root)

    assert loaded["batch_size"] == 40
    assert loaded["max_rounds"] == 3
    assert loaded["adapter_timeout_s"] == 300
    assert loaded["allow_identical"] == []


def test_load_config_runs_an_adapter_command_when_tuning_fields_were_absent(work_root, tmp_path):
    # End-to-end version of the above: a config missing adapter_timeout_s
    # must still let adapter_client.run index cfg["adapter_timeout_s"]
    # directly, because load_config is the one place that fills it in.
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)  # creates work_root/"adapter" (the code_dir)
    adapter_script = work_root / "adapter" / "adapter.py"
    adapter_script.write_text(
        "import json, sys\n"
        "print(json.dumps({'ok': True}))\n",
        encoding="utf-8",
    )
    cfg["adapter"]["argv"] = [sys.executable, "adapter/adapter.py"]
    del cfg["batch_size"]
    del cfg["max_rounds"]
    del cfg["adapter_timeout_s"]
    del cfg["allow_identical"]
    lz_common.atomic_write_json(work_root / "localize.json", cfg)

    loaded = lz_common.load_config(work_root)

    import adapter_client

    reply = adapter_client.run(str(work_root), loaded, str(project), "collect", [])
    assert reply == {"ok": True}


def test_load_config_resolves_relative_project_root_against_root(tmp_path, monkeypatch):
    # A relative project_root resolves against `root` (R), not the process's
    # current working directory -- a script run from anywhere else must
    # still target the same, R-relative, directory. (A sibling here, reached
    # by "../project".)
    root = tmp_path / "R"
    root.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(root, project)
    cfg["project_root"] = "../project"
    lz_common.atomic_write_json(root / "localize.json", cfg)

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    loaded = lz_common.load_config(root)
    assert loaded["project_root"] == str(project.resolve())


def test_load_config_leaves_an_absolute_project_root_unchanged(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    lz_common.atomic_write_json(work_root / "localize.json", cfg)
    loaded = lz_common.load_config(work_root)
    assert loaded["project_root"] == str(project.resolve())


# ---------------------------------------------------------------------------
# load_messages
# ---------------------------------------------------------------------------


def _write_messages(work_root, data) -> Path:
    path = work_root / "messages.json"
    lz_common.atomic_write_json(path, data)
    return path


def test_load_messages_accepts_a_non_plural_message(work_root):
    data = {
        "schema": 1,
        "files": ["a.json"],
        "messages": [
            {
                "id": "x.y",
                "source": "Hello {name}",
                "context": {"file": "a.json", "key": "x.y", "max_length": None, "comment": None},
                "targets": {"de": "Hallo {name}", "ru": None},
            }
        ],
    }
    path = _write_messages(work_root, data)
    assert lz_common.load_messages(path) == data


def test_load_messages_accepts_a_plural_message(work_root):
    data = {
        "schema": 1,
        "files": ["a.json"],
        "messages": [
            {
                "id": "x.plural",
                "source": {"forms": ["{n} item", "{n} items"]},
                "plural": {
                    "source_labels": [{"label": "one", "exact": True}, {"label": "other", "exact": False}],
                    "target_labels": {"de": [{"label": "one", "exact": True}, {"label": "other", "exact": False}]},
                    "count_arguments": ["n"],
                    "general_index": 1,
                },
                "context": {"file": "a.json", "key": "x.plural", "max_length": None, "comment": None},
                "targets": {"de": {"forms": ["{n} Stück", "{n} Stücke"]}},
            }
        ],
    }
    path = _write_messages(work_root, data)
    assert lz_common.load_messages(path) == data


def test_load_messages_fails_on_duplicate_id(work_root, capsys):
    data = {
        "schema": 1,
        "files": [],
        "messages": [
            {"id": "x", "source": "a", "context": {"file": "f", "key": "x", "max_length": None, "comment": None}, "targets": {}},
            {"id": "x", "source": "b", "context": {"file": "f", "key": "x", "max_length": None, "comment": None}, "targets": {}},
        ],
    }
    path = _write_messages(work_root, data)
    with pytest.raises(SystemExit) as exc_info:
        lz_common.load_messages(path)
    assert exc_info.value.code == lz_common.EXIT_CANNOT
    assert "duplicate" in capsys.readouterr().out


def test_load_messages_fails_when_general_index_out_of_range(work_root):
    data = {
        "schema": 1,
        "files": [],
        "messages": [
            {
                "id": "x",
                "source": {"forms": ["a", "b"]},
                "plural": {
                    "source_labels": [{"label": "one", "exact": True}, {"label": "other", "exact": False}],
                    "target_labels": {},
                    "count_arguments": ["n"],
                    "general_index": 5,
                },
                "context": {"file": "f", "key": "x", "max_length": None, "comment": None},
                "targets": {},
            }
        ],
    }
    path = _write_messages(work_root, data)
    with pytest.raises(SystemExit) as exc_info:
        lz_common.load_messages(path)
    assert exc_info.value.code == lz_common.EXIT_CANNOT


def test_load_messages_fails_when_target_forms_length_mismatches_label_count(work_root):
    data = {
        "schema": 1,
        "files": [],
        "messages": [
            {
                "id": "x",
                "source": {"forms": ["a", "b"]},
                "plural": {
                    "source_labels": [{"label": "one", "exact": True}, {"label": "other", "exact": False}],
                    "target_labels": {"de": [{"label": "one", "exact": True}, {"label": "other", "exact": False}]},
                    "count_arguments": ["n"],
                    "general_index": 1,
                },
                "context": {"file": "f", "key": "x", "max_length": None, "comment": None},
                "targets": {"de": {"forms": ["only one form"]}},
            }
        ],
    }
    path = _write_messages(work_root, data)
    with pytest.raises(SystemExit) as exc_info:
        lz_common.load_messages(path)
    assert exc_info.value.code == lz_common.EXIT_CANNOT


def test_load_messages_fails_on_wrong_schema(work_root):
    path = _write_messages(work_root, {"schema": 2, "files": [], "messages": []})
    with pytest.raises(SystemExit) as exc_info:
        lz_common.load_messages(path)
    assert exc_info.value.code == lz_common.EXIT_CANNOT


def test_load_messages_accepts_a_zero_max_length(work_root):
    data = {
        "schema": 1,
        "files": [],
        "messages": [
            {
                "id": "x", "source": "a",
                "context": {"file": "f", "key": "x", "max_length": 0, "comment": None},
                "targets": {},
            }
        ],
    }
    path = _write_messages(work_root, data)
    assert lz_common.load_messages(path) == data


def test_load_messages_fails_on_a_negative_max_length(work_root):
    data = {
        "schema": 1,
        "files": [],
        "messages": [
            {
                "id": "x", "source": "a",
                "context": {"file": "f", "key": "x", "max_length": -1, "comment": None},
                "targets": {},
            }
        ],
    }
    path = _write_messages(work_root, data)
    with pytest.raises(SystemExit) as exc_info:
        lz_common.load_messages(path)
    assert exc_info.value.code == lz_common.EXIT_CANNOT


# ---------------------------------------------------------------------------
# resolve_argv
# ---------------------------------------------------------------------------


def test_resolve_argv_resolves_relative_file_under_root(work_root):
    (work_root / "adapter.py").write_text("", encoding="utf-8")
    cfg = {"adapter": {"argv": ["python3", "adapter.py"]}}
    resolved = lz_common.resolve_argv(work_root, cfg)
    # argv[0] is a bare command, not a file under root -- resolved on PATH,
    # same as adapter_client.run's own subprocess lookup.
    assert resolved[0] == os.path.abspath(shutil.which("python3"))
    assert resolved[1] == str(work_root / "adapter.py")


def test_resolve_argv_resolves_bare_argv0_on_path_when_not_a_file_under_root(work_root):
    # [bot P1] argv[0] used to pass through bare here, and adapter_digest
    # alone resolved it (against ITS OWN cwd) to decide what to hash --
    # while adapter_client.run launched the child with cwd=project_dir, so a
    # relative PATH entry could make the two resolve to different files.
    # resolve_argv now does this resolution once, for every caller, so both
    # agree. argv[1:] elements that are not files under root still pass
    # through unchanged (checked by test_resolve_argv_leaves_non_argv0_bare_element_unchanged).
    cfg = {"adapter": {"argv": ["python3", "adapter.py"]}}
    resolved = lz_common.resolve_argv(work_root, cfg)
    assert resolved[0] == os.path.abspath(shutil.which("python3"))
    assert resolved[1] == "adapter.py"


def test_resolve_argv_leaves_non_argv0_bare_element_unchanged(work_root):
    # A bare argv[1:] element (a flag, or a command name in position > 0)
    # is never resolved on PATH -- only argv[0] is.
    cfg = {"adapter": {"argv": ["/usr/bin/env", "python3", "--version"]}}
    resolved = lz_common.resolve_argv(work_root, cfg)
    assert resolved == ["/usr/bin/env", "python3", "--version"]


def test_resolve_argv_fails_cannot_when_bare_argv0_does_not_resolve_on_path(work_root, monkeypatch):
    cfg = {"adapter": {"argv": ["no-such-command-anywhere-xyz"]}}
    monkeypatch.setenv("PATH", "")
    with pytest.raises(SystemExit) as exc_info:
        lz_common.resolve_argv(work_root, cfg)
    assert exc_info.value.code == lz_common.EXIT_CANNOT


def test_resolve_argv_leaves_absolute_path_untouched(work_root):
    cfg = {"adapter": {"argv": ["/usr/bin/env", "adapter.py"]}}
    resolved = lz_common.resolve_argv(work_root, cfg)
    assert resolved[0] == "/usr/bin/env"


# ---------------------------------------------------------------------------
# adapter_digest / require_accepted_adapter
# ---------------------------------------------------------------------------


def test_adapter_digest_hashes_the_whole_code_dir_tree_when_present(work_root):
    adapter_dir = work_root / "adapter"
    adapter_dir.mkdir()
    (adapter_dir / "adapter.py").write_text("one", encoding="utf-8")
    (adapter_dir / "helper.py").write_text("two", encoding="utf-8")
    cfg = {"adapter": {"argv": ["python3", "adapter/adapter.py"], "options": {"k": "v"}}}

    digest = lz_common.adapter_digest(work_root, cfg)

    # helper.py is never named in argv -- it is hashed anyway, because
    # adapter_digest hashes the whole code_dir tree, not just argv's files.
    # argv[1] ("adapter/adapter.py") also resolves to a file, so it is
    # hashed a second time, keyed by its resolved absolute path -- redundant
    # with the tree-walk entry, not wrong. argv[0] ("python3") is a bare
    # command; adapter_digest resolves it with shutil.which (the same PATH
    # lookup adapter_client.run's subprocess performs) and hashes what it finds.
    absolute_key = str((adapter_dir / "adapter.py").resolve())
    which_key = str(Path(shutil.which("python3")).resolve())
    assert set(digest["files"]) == {"adapter.py", "helper.py", absolute_key, which_key}
    assert digest["files"]["adapter.py"] == lz_common.sha256_file(adapter_dir / "adapter.py")
    assert digest["files"][absolute_key] == lz_common.sha256_file(adapter_dir / "adapter.py")
    assert digest["files"][which_key] == lz_common.sha256_file(which_key)
    assert digest["options_sha256"] == lz_common.sha256_json({"k": "v"})


def test_adapter_digest_hashes_an_absolute_code_dir_when_set(work_root, tmp_path):
    # code_dir may be an absolute directory outside R (e.g. inside the
    # project); adapter_digest resolves it the same way validate_config does.
    code_dir = tmp_path / "adapter_src"
    code_dir.mkdir()
    (code_dir / "adapter.py").write_text("v1", encoding="utf-8")
    cfg = {"adapter": {"argv": ["python3", str(code_dir / "adapter.py")], "code_dir": str(code_dir), "options": {}}}

    digest = lz_common.adapter_digest(work_root, cfg)

    # argv[1] resolves to a file already inside code_dir, so it is hashed
    # twice -- once by the tree walk (relative key), once directly (its
    # resolved absolute path as key) -- both correct, both the same hash.
    # argv[0] ("python3") is a bare command, resolved and hashed via
    # shutil.which the same way as above.
    absolute_key = str((code_dir / "adapter.py").resolve())
    which_key = str(Path(shutil.which("python3")).resolve())
    assert digest["files"] == {
        "adapter.py": lz_common.sha256_file(code_dir / "adapter.py"),
        absolute_key: lz_common.sha256_file(code_dir / "adapter.py"),
        which_key: lz_common.sha256_file(which_key),
    }


def test_adapter_digest_hashes_argv0_even_when_outside_code_dir(work_root, tmp_path):
    # argv[0] (the interpreter, or here the adapter executable itself) is
    # exempt from the code_dir-containment RULE, but its own content still
    # decides how the adapter behaves, so adapter_digest hashes it anyway
    # when it resolves to a file -- an interpreter/executable upgrade
    # correctly invalidates acceptance.
    adapter_dir = work_root / "adapter"
    adapter_dir.mkdir()  # code_dir must exist, even though it stays empty here
    script = tmp_path / "adapter_entrypoint.py"
    script.write_text("v1", encoding="utf-8")
    cfg = {"adapter": {"argv": [str(script)], "options": {}}}

    before = lz_common.adapter_digest(work_root, cfg)
    assert str(script.resolve()) in before["files"]

    script.write_text("v2 -- changed", encoding="utf-8")
    after = lz_common.adapter_digest(work_root, cfg)

    assert before != after


def test_adapter_digest_fails_cannot_when_code_dir_does_not_exist(work_root):
    # No `adapter.code_dir` given -> default ADAPTER_DIR_NAME ("adapter"),
    # which does not exist under work_root in this test.
    cfg = {"adapter": {"argv": ["python3"], "options": {}}}
    with pytest.raises(SystemExit) as exc_info:
        lz_common.adapter_digest(work_root, cfg)
    assert exc_info.value.code == lz_common.EXIT_CANNOT


def test_adapter_digest_refuses_a_symlink_in_code_dir(work_root, tmp_path):
    # adapter_digest enforces the same rule as validate_config, for a caller
    # (like this test, or require_accepted_adapter) that reaches it directly.
    adapter_dir = work_root / "adapter"
    adapter_dir.mkdir()
    (adapter_dir / "adapter.py").write_text("v1", encoding="utf-8")
    outside = tmp_path / "outside_helper.py"
    outside.write_text("v1", encoding="utf-8")
    (adapter_dir / "helper.py").symlink_to(outside)
    cfg = {"adapter": {"argv": ["python3", "adapter/adapter.py"], "options": {}}}
    with pytest.raises(SystemExit) as exc_info:
        lz_common.adapter_digest(work_root, cfg)
    assert exc_info.value.code == lz_common.EXIT_CANNOT


def test_adapter_digest_fails_cannot_when_argv0_does_not_resolve_on_path(work_root, monkeypatch):
    adapter_dir = work_root / "adapter"
    adapter_dir.mkdir()
    cfg = {"adapter": {"argv": ["no-such-command-anywhere-xyz"], "options": {}}}
    monkeypatch.setenv("PATH", "")
    with pytest.raises(SystemExit) as exc_info:
        lz_common.adapter_digest(work_root, cfg)
    assert exc_info.value.code == lz_common.EXIT_CANNOT


def test_adapter_digest_changes_when_a_bare_argv0_resolves_to_a_different_executable_on_path(work_root, tmp_path, monkeypatch):
    # [bot P1] resolve_argv() leaves a bare argv[0] relative, and the old
    # code hashed only absolute paths -- a PATH change that swaps in a
    # different "node"/"python3" binary of the same name left the digest
    # (and any lock built from it) unchanged, even though
    # adapter_client.run's own subprocess call would execute the new one.
    adapter_dir = work_root / "adapter"
    adapter_dir.mkdir()
    (adapter_dir / "adapter.py").write_text("v1", encoding="utf-8")
    cfg = {"adapter": {"argv": ["fake-runner", "adapter/adapter.py"], "options": {}}}

    bin_a = tmp_path / "bin_a"
    bin_a.mkdir()
    runner_a = bin_a / "fake-runner"
    runner_a.write_text("#!/bin/sh\necho a\n", encoding="utf-8")
    runner_a.chmod(0o755)

    bin_b = tmp_path / "bin_b"
    bin_b.mkdir()
    runner_b = bin_b / "fake-runner"
    runner_b.write_text("#!/bin/sh\necho a different binary of the same name\n", encoding="utf-8")
    runner_b.chmod(0o755)

    monkeypatch.setenv("PATH", str(bin_a))
    before = lz_common.adapter_digest(work_root, cfg)
    resolved_a = str(runner_a.resolve())
    assert before["files"][resolved_a] == lz_common.sha256_file(runner_a)

    monkeypatch.setenv("PATH", str(bin_b))
    after = lz_common.adapter_digest(work_root, cfg)
    resolved_b = str(runner_b.resolve())
    assert after["files"][resolved_b] == lz_common.sha256_file(runner_b)

    assert before != after

    # The MAJOR consequence: a lock accepted under bin_a must now be refused,
    # exactly like an edited adapter file would be.
    lz_common.atomic_write_json(work_root / "adapter.lock.json", before)
    with pytest.raises(SystemExit) as exc_info:
        lz_common.require_accepted_adapter(work_root, cfg)  # still on PATH=bin_b
    assert exc_info.value.code == lz_common.EXIT_FAIL


def test_adapter_digest_changes_when_a_file_changes(work_root):
    adapter_dir = work_root / "adapter"
    adapter_dir.mkdir()
    (adapter_dir / "adapter.py").write_text("v1", encoding="utf-8")
    cfg = {"adapter": {"argv": ["python3", "adapter/adapter.py"], "options": {}}}
    before = lz_common.adapter_digest(work_root, cfg)
    (adapter_dir / "adapter.py").write_text("v2", encoding="utf-8")
    after = lz_common.adapter_digest(work_root, cfg)
    assert before != after


def test_adapter_digest_changes_when_argv_changes(work_root):
    # The digest must cover what actually executes, not just file content:
    # a changed argument invalidates the lock even when adapter.py itself
    # is untouched.
    adapter_dir = work_root / "adapter"
    adapter_dir.mkdir()
    (adapter_dir / "adapter.py").write_text("same content", encoding="utf-8")
    cfg_before = {"adapter": {"argv": ["python3", "adapter/adapter.py"], "options": {}}}
    cfg_after = {"adapter": {"argv": ["python3", "adapter/adapter.py", "--strict"], "options": {}}}

    before = lz_common.adapter_digest(work_root, cfg_before)
    after = lz_common.adapter_digest(work_root, cfg_after)

    assert before != after
    assert before["argv"] == ["python3", "adapter/adapter.py"]
    assert after["argv"] == ["python3", "adapter/adapter.py", "--strict"]


def test_require_accepted_adapter_fails_when_lock_missing(work_root):
    adapter_dir = work_root / "adapter"
    adapter_dir.mkdir()
    (adapter_dir / "adapter.py").write_text("v1", encoding="utf-8")
    cfg = {"adapter": {"argv": ["python3", "adapter/adapter.py"], "options": {}}}
    with pytest.raises(SystemExit) as exc_info:
        lz_common.require_accepted_adapter(work_root, cfg)
    assert exc_info.value.code == lz_common.EXIT_FAIL


def test_require_accepted_adapter_passes_when_lock_matches(work_root):
    adapter_dir = work_root / "adapter"
    adapter_dir.mkdir()
    (adapter_dir / "adapter.py").write_text("v1", encoding="utf-8")
    cfg = {"adapter": {"argv": ["python3", "adapter/adapter.py"], "options": {}}}
    digest = lz_common.adapter_digest(work_root, cfg)
    lz_common.atomic_write_json(work_root / "adapter.lock.json", digest)
    lz_common.require_accepted_adapter(work_root, cfg)  # must not raise


def test_require_accepted_adapter_fails_when_adapter_changed_since_lock(work_root):
    adapter_dir = work_root / "adapter"
    adapter_dir.mkdir()
    (adapter_dir / "adapter.py").write_text("v1", encoding="utf-8")
    cfg = {"adapter": {"argv": ["python3", "adapter/adapter.py"], "options": {}}}
    digest = lz_common.adapter_digest(work_root, cfg)
    lz_common.atomic_write_json(work_root / "adapter.lock.json", digest)

    (adapter_dir / "adapter.py").write_text("v2 -- changed", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        lz_common.require_accepted_adapter(work_root, cfg)
    assert exc_info.value.code == lz_common.EXIT_FAIL


def test_require_accepted_adapter_fails_when_a_helper_in_an_absolute_code_dir_changes(work_root, tmp_path):
    # The MAJOR finding this closes: an adapter script that lives OUTSIDE R
    # and imports a sibling helper. Before this fix, acceptance only hashed
    # the single file adapter.argv named (the script itself) -- editing the
    # helper left acceptance looking current even though the adapter's
    # actual behavior (what `parse` does, say) could change. Centralizing
    # on `adapter.code_dir` -- here an absolute directory outside R, e.g. a
    # directory inside the project -- makes adapter_digest hash the WHOLE
    # tree, helper included, and also demonstrates an absolute code_dir works.
    code_dir = tmp_path / "adapter_src"
    code_dir.mkdir()
    (code_dir / "adapter.py").write_text("import helper\n", encoding="utf-8")
    (code_dir / "helper.py").write_text("v1", encoding="utf-8")
    cfg = {
        "adapter": {
            "argv": ["python3", str(code_dir / "adapter.py")],
            "code_dir": str(code_dir),
            "options": {},
        }
    }
    digest = lz_common.adapter_digest(work_root, cfg)
    lz_common.atomic_write_json(work_root / "adapter.lock.json", digest)
    lz_common.require_accepted_adapter(work_root, cfg)  # accepted: does not raise

    # helper.py is never named in adapter.argv -- only imported by adapter.py.
    (code_dir / "helper.py").write_text("v2 -- changed", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        lz_common.require_accepted_adapter(work_root, cfg)
    assert exc_info.value.code == lz_common.EXIT_FAIL


def test_require_accepted_adapter_fails_when_the_script_in_an_absolute_code_dir_changes(work_root, tmp_path):
    # Editing the SCRIPT itself (argv[1], named directly), not just an
    # unreferenced helper, inside an absolute code_dir must also invalidate
    # acceptance -- the tree walk covers it regardless of argv membership.
    code_dir = tmp_path / "adapter_src"
    code_dir.mkdir()
    script = code_dir / "adapter.py"
    script.write_text("v1", encoding="utf-8")
    cfg = {"adapter": {"argv": [sys.executable, str(script)], "code_dir": str(code_dir), "options": {}}}
    digest = lz_common.adapter_digest(work_root, cfg)
    lz_common.atomic_write_json(work_root / "adapter.lock.json", digest)
    lz_common.require_accepted_adapter(work_root, cfg)  # accepted: does not raise

    script.write_text("v2 -- changed", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        lz_common.require_accepted_adapter(work_root, cfg)
    assert exc_info.value.code == lz_common.EXIT_FAIL


# ---------------------------------------------------------------------------
# CLI smoke: importing and running lz_common itself is not a script, but a
# subprocess run of a downstream script proves make_parser/run_main/emit
# work end to end as actual argv processing, not just as importable calls.
# ---------------------------------------------------------------------------


def test_cli_bad_argument_via_subprocess_prints_one_json_line(work_root):
    scripts_dir = Path(lz_common.__file__).resolve().parent
    proc = subprocess.run(
        [sys.executable, str(scripts_dir / "config_validate.py")],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == lz_common.EXIT_CANNOT
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["ok"] is False


def test_require_accepted_adapter_fails_when_a_dependency_in_code_dir_node_modules_changes(work_root, tmp_path):
    # An adapter's own installed dependencies live in code_dir/node_modules and
    # can change what `parse` or `export` does, so they are adapter code too.
    code_dir = tmp_path / "adapter_src"
    (code_dir / "node_modules" / "dep").mkdir(parents=True)
    (code_dir / "adapter.mjs").write_text("import 'dep'\n", encoding="utf-8")
    dep = code_dir / "node_modules" / "dep" / "index.js"
    dep.write_text("v1", encoding="utf-8")
    cfg = {"adapter": {"argv": ["node", str(code_dir / "adapter.mjs")], "code_dir": str(code_dir), "options": {}}}
    lz_common.atomic_write_json(work_root / "adapter.lock.json", lz_common.adapter_digest(work_root, cfg))
    lz_common.require_accepted_adapter(work_root, cfg)

    dep.write_text("v2", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        lz_common.require_accepted_adapter(work_root, cfg)
    assert exc_info.value.code == lz_common.EXIT_FAIL


def test_validate_config_reviewer_is_claude_or_codex_and_defaults_to_claude(work_root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    cfg = _valid_config(work_root, project)
    assert lz_common.validate_config(cfg, work_root) == []
    lz_common.atomic_write_json(work_root / "localize.json", cfg)
    assert lz_common.load_config(work_root)["reviewer"] == "claude"
    for reviewer in ("claude", "codex", None):
        cfg["reviewer"] = reviewer
        assert lz_common.validate_config(cfg, work_root) == []
    for reviewer in ("gemini", "Codex", ["codex"], 1):
        cfg["reviewer"] = reviewer
        assert [p["field"] for p in lz_common.validate_config(cfg, work_root)] == ["reviewer"]
