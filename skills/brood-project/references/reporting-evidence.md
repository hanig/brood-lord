# Reporting evidence details

The generated declarations in `../SKILL.md` are the decision surface. This file
explains the evidence labels and findings shape. <!-- declaration: placement.reference-elaboration -->

## Completion report

The final unit reaching DONE is not run completion. The report must be produced, <!-- declaration: report.required -->
its fragment published, and the owner given the artifact link. <!-- declaration: report.required -->

The report is assembled from `plan.json`, coordinator state, attempt
receipts and an optional structured tracker audit. A narrative memory must never supply a fact absent from that evidence. <!-- declaration: report.evidence-source -->

Three sections carry the main claim:

- Evidence lists each delivered artifact with its judgment-time digest.
- Limits repeat each receipt's basis, including conventional rather than <!-- declaration: report.contents -->
  OS-enforced isolation and the absence of attribution-by-observation.
- Findings are labeled as project claims because the coordinator cannot verify <!-- declaration: report.contents -->
  their scientific meaning. <!-- declaration: report.contents -->

Dropping a receipt hedge while printing DONE silently strengthens the claim and
must not happen. <!-- declaration: report.contents -->

## Findings

Not every project has findings. Training artifacts and merged code changes can
be complete deliverables without a `findings.json`; the interview must ask <!-- declaration: findings.interview -->
rather than forcing an empty file. <!-- declaration: findings.interview -->

When findings exist, the producing unit must declare `findings.json` as an <!-- declaration: findings.contract -->
output and must promote it to the project directory where the report reads it. <!-- declaration: findings.contract -->

```json
{"findings":[{"title":"one sentence a reader can act on",
              "detail":"the numbers, and what they do not prove"}]}
```

A clean sample bounds a rate; it does not establish that no defects exist. <!-- declaration: findings.bound -->
Findings must state the measured bound, what is not proved, every deliberate <!-- declaration: findings.bound -->
omission, and why it was made so readers do not mistake silence for evidence. <!-- declaration: findings.bound -->

Supply `report.py --tracker-audit FILE` to render the shared tracker section; without an audit it says `Tracker: UNKNOWN (no audit)`. The consumer selects tickets, plan and state when tickets exist, otherwise the repository binding. <!-- declaration: report.evidence-source -->

## Completion codebase audit

A repository-bearing project is not complete until `report.py --require-audit` exits 0 with each `audit-verdict.json` passed as a repeated `--completion-audit FILE`. <!-- declaration: completion.codebase-audit -->
The required repositories come from `plan.json` alone: every `code` unit's `repo`, resolved against the project directory to its Git top level and deduplicated. A plan with no code unit is `NOT APPLICABLE`; a code unit whose `repo` is absent or not a readable Git repository is `UNRESOLVABLE_REPO` and blocks completion. <!-- declaration: completion.codebase-audit -->
A repository passes only with a schema-version-1 verdict whose status is `clean`, whose scope kind is `full`, and whose audited commit equals the live `HEAD` of a worktree with no uncommitted or untracked change (`FRESH`), read offline with `git --no-optional-locks`. <!-- declaration: completion.codebase-audit -->
Verdict status, scope kind and freshness stay separate fields: a focused `clean` renders `FOCUSED`, a moved `HEAD` renders `STALE`, uncommitted work renders `DIRTY`, and none of them is a pass. The dirty check respects `.gitignore`, and the only path it ignores is an untracked file at the current run's own `--out`. <!-- declaration: completion.codebase-audit -->
Write gated reports outside every audited repository, for example `--out "$STATE/report.html"` and then `--fragment --out "$STATE/frag.html"`: an earlier run's report left inside the checkout is untracked and makes the next run `DIRTY`. A missing or malformed `plan.json` (no `units` list, or a unit that is not an object) is `INVALID PLAN` and blocks, never `NOT APPLICABLE`. <!-- declaration: completion.codebase-audit -->
An owner waiver is a JSON file passed as `--completion-audit-waived FILE`; `scope` is `"*"`, `"all"` or a list of repository paths, an optional `project` names the plan, and the report renders approver, reason and date verbatim. An agent never writes its own waiver, and a malformed waiver blocks instead of passing. <!-- declaration: completion.codebase-audit -->

```json
{"schema_version": 1, "approver": "Owner Name", "reason": "why the audit is waived",
 "date": "2026-12-06", "scope": ["../code-repo"], "project": "plan project name"}
```

Without `--require-audit` the section is informational and `report.py` keeps exit 0, so draft reports read as before. A `clean` verdict bounds what a four-seat panel found; it is not proof of no bugs. <!-- declaration: completion.codebase-audit -->

## Phase spec-vs-results audits

Promote `findings.json` or a final phase report only on exit 0 from `report.py --require-phase-audit`, supplying each verdict with `--phase-audit FILE`. <!-- declaration: phase.spec-audit -->
Repeat `--phase ID` to gate only the selected phases, for example `--phase phase-1` while phase-2 is still unstarted. Unknown IDs are refused when phases are declared. Otherwise required phases default to the ordered union of `phases` and unit `phase`/`phase_id`. Without phase metadata, evaluate every supplied verdict; a plan with units needs evidence. <!-- declaration: phase.spec-audit -->
A `pass` needs pinned scripts, receipts and results. Bind it to the live plan hash when pinned, an in-project spec or matching `PLAN.md`, and a commit in a declared code repo when applicable. Verify committed drivers at their pinned Git blobs, not at HEAD or in the working tree; blobs over 2 MiB require `--verify-large-digests`. <!-- declaration: phase.spec-audit -->
Binary pins default to size and digest-source checks; `--verify-large-digests` rehashes. `declared_only` blocks. <!-- declaration: phase.spec-audit -->
Two declared execution inputs may sit outside those roots, for a `pass` whose live `plan.json` matches `plan_sha256`, with authority read from pinned promoted receipts, one receipt file per run (no shared path, alias or hardlink). In each case the consuming plan unit is the single unit whose `id` is the run ID, its `phase` is the verdict's, and its `inputs` list names the exact absolute path.
A committed driver may run from a clean, registered, detached linked worktree of a declared code repo whose `HEAD` is the pinned `git_commit`: the run's `inputs` names that worktree root, and its receipt entrypoint repeats `path` as `realpath` with `repo_clean_tracked: true` and `wrapper_path: null`. Other files in that worktree stay outside the roots, and a mismatch stays `PROJECT_MISMATCH`.
A `pinned_binary_artifacts` row with `source_run_id: null` is a reference input when every same-phase consumer that receipts its path in `provenance.inputs` (same role, `size_bytes`, `sha256`, null `source_run_id`) declares it once, and the pins equal those consumers tuple for tuple. It lies outside the project roots and, by path component, outside every registered worktree (main, linked, locked or prunable, nested repositories included) and Git common directory of a declared code repo, and is neither a plan or receipt output nor another pin under any alias. It is rehashed once, with `--verify-large-digests` when large; an unauthorized one is `INVALID`, and results keep their receipted `source_run_id` pins.
Both exceptions list worktrees with `git worktree list --porcelain -z`, or on Git before 2.36 with the legacy `--porcelain` form parsed strictly (one absolute `worktree` line and distinct known attributes per record), and use the list when it equals the repository's `worktrees/*/gitdir` registry; an unavailable, empty or ambiguous list blocks both. Their Git reads drop process-local `GIT_CONFIG`, `GIT_CONFIG_COUNT` and `GIT_CONFIG_PARAMETERS`, so a repository that Git reads just with such an override (for example a `safe.directory` set in the environment) fails these checks with a note saying so; user or system Git config works instead. Ordinary pins keep the caller's Git environment.
Show status and freshness separately. Missing or changed pins are `STALE`; duplicate verdicts are invalid. <!-- declaration: phase.spec-audit -->
An owner waiver (`--phase-audit-waived FILE`) renders `WAIVED` with its approver, reason and date. A wildcard (`*` or `all`) cannot waive a legacy-pinned phase or a named phase without a verdict. A changed scoped pin is `WAIVER_STALE` even on an unused waiver; large scoped pins require `--verify-large-digests`. <!-- declaration: phase.spec-audit -->

```json
{"schema_version": 1, "phase_id": "phase-2", "approver": "Owner Name",
 "reason": "why the phase audit is waived", "date": "2026-12-12",
 "scoped_artifact_hashes": {"/abs/path/findings.json": "<64-hex sha256>"}}
```

Without `--require-phase-audit` the section is informational. Even in informational mode, `--out` cannot overwrite evidence. Offline validation checks schema consistency and live content pins, not cryptographic panel origin. A `pass` bounds what the panel found; it does not prove the results right. <!-- declaration: phase.spec-audit -->
