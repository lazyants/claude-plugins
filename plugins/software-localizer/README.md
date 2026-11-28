# software-localizer

Translate a software project's user-interface strings into another language, or audit the
translation it already has, with `literary-translator`'s discipline: a canon and glossary
decided once, translation in small checked units, a review of every value, and a report for a
native speaker.

- **Core, not formats.** The plugin ships the canon, the checks, the model-turn contracts, the
  ledger, the export pipeline and the reports. How strings are collected from a project and
  written back — and how message syntax is parsed — is a per-project **adapter** written when
  the skill is used (see `skills/software-localizer/references/adapter-contract.md`), accepted
  only after round-trip, parse and coverage checks.
- **Two modes.** *Translate* new and changed strings incrementally; *audit* the existing
  translation and propose fixes a person accepts. Audit verdicts persist with snapshot
  provenance; status and report show current reviewed/total coverage, and builds resume the
  remaining messages. Use `packets.py build --kind audit --locale L --root R --fresh` to rerun
  every eligible message.
- **Term evidence.** Before a person approves a canon term in a language they cannot judge, a
  research turn finds how established products in the project's field name it there, with a
  verbatim quote per source, and an independent turn re-opens every source and tries to refute
  the recommendation. The evidence is kept next to the canon; unclear terms go into the report
  for a native speaker. A person still approves every term.
- **Models.** Codex translates (read-only, returns JSON); Claude subagents review, audit, propose
  the canon, research and verify term usage on the web, and check adapter coverage. An operator
  can set `"reviewer": "codex"` so that fresh read-only Codex sessions review instead; each
  verdict records its reviewer, and the report marks the exported and ready values Codex reviewed.
- **Approved audit context.** Explicit reviewed concept groups, scope notes and approved term
  occurrences accompany audit messages without expanding mechanical enforcement
  ([format and bounds](skills/software-localizer/references/state.md#approved-audit-context)).
- **DNT scope decisions.** A person can explicitly add/remove do-not-translate occurrences
  using an expected entry hash, with durable history and audits across target locales. Imported
  expansions stay pending until that decision; subset imports never delete scope.
- **Safety.** A person's translation is never overwritten; nothing is exported without script
  checks and a review verdict bound to the exact value; export re-collects, compares, and writes
  under a journal that rolls back on failure. Native Claude packet turns and Codex reviews require
  a receipt comparing their actual submitted input and returned answer with the original packet and
  instructions ([handoff](skills/software-localizer/references/packet-handoff.md)). This
  verifies transport separately from linguistic correctness.
- **Workspace.** The workspace can sit outside the project or inside it (for example
  `<project>/localization`). Inside, the config, the adapter and the approved canon are committed
  with the project; a generated `.gitignore` keeps run state out of git.

The procedure is in `skills/software-localizer/SKILL.md`. Scripts are stdlib-only Python ≥ 3.11.

Tests: `bash tests/run-all.sh` from this directory (CI runs it on Python 3.11 and 3.14).
