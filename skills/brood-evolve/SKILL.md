---
name: brood-evolve
description: >-
  Run a seeded, replayable evolutionary code search: an AIDE draft/debug/improve
  solution tree over a MAP-Elites island archive, with UCB1 mutation arms,
  novelty filtering and a periodic meta-scratchpad, on a frozen harness. Use when
  asked to evolve, search or open-endedly optimize code against a metric.
---

# brood-evolve

The coordinator records and decides; it never edits code, runs an evaluator or
calls a model. You (or a dispatcher) produce each candidate and its evaluation
and hand both back. Every decision is recomputed by replaying the ledger.

## Host capability boundary

`scripts/evolve.py` needs Python 3.9+ only: no network, model, scheduler or
daemon. It refuses a state directory inside any Git worktree (by absolute and
by real path) and serializes writers with `flock`. Without Python, report no
result; never invent a node, score or verdict.

## Invocation

Set `BROOD_EVOLVE_DIR` to the directory holding this `SKILL.md`; every command
is `python3 "$BROOD_EVOLVE_DIR/scripts/evolve.py" <command> --state-dir S ...`.
Output is JSON. Exit 0 ok, 1 verify problems, 2 refused, 3 budget exhausted.

| Command | Does |
|---|---|
| `init --config C --harness-root H` | Freeze `campaign.lock.json` (write-once); hash the harness. |
| `plan-next [--batch N]` | Reserve slots: action, parent, island, arm, inspirations, hints. |
| `record-mutation --input M` | File a candidate against a slot; returns its admission status. |
| `record-eval --input R` | File the evaluator's result for a `QUEUED_EVAL` node. |
| `migrate` | Copy each island's best native elite to its clockwise neighbour. |
| `record-meta --text-file F` | Append the scratchpad synthesis. |
| `request-promotion --node N` | Ask to promote an `ELITE` node. |
| `record-confirmation --node N --decision keep\|revert --evidence E` | Close a promotion. |
| `record-knowledge --tag T --text X [--node N] [--corrects S]` | Append one advice-only fact. |
| `status`, `verify`, `recover` | Summarize; check chain and rebuild; repair a torn tail. |

`init` also takes `--selftest-receipt R`, `--judge-receipt R` and
`--require-selftest`: PASS receipts from brood-hillclimb's
`scripts/scorer_selftest.py` (scorer self-test; cross-family judge agreement),
verified and recorded in the lock. A file-bound scorer hash must match a frozen
harness file and its direction the objective's; `--require-selftest` refuses
without one. Run both checks before spending compute.

Mutating commands take `--intent-key K`: the same key and payload return the
recorded outcome and append nothing; a different payload is refused.

## The loop

1. `plan-next`. On `SCRATCHPAD_DUE`, write the synthesis first.
2. Per slot, build a child from `parent_id` (the base commit for a `draft`)
   with the slot's `route` and `style`, editing only `editable` paths.
3. `record-mutation` with `{"slot", "tree_sha256", "diff", "changed_paths",
   "sources"}`: `diff` is the incremental parent->child unified diff with git
   `a/` and `b/` prefixes (its header paths are fenced too), `sources`
   the full child text of changed Python files.
4. Evaluate only `QUEUED_EVAL` nodes. `DUPLICATE` returns the earlier receipt;
   spend nothing. `NEAR_SKIPPED` means resample. `FENCE_VIOLATION` touched the
   harness or a path outside `editable`.
5. `record-eval` with `{"node", "status", "metrics", "behavior", "tamper",
   "note"}` plus optional `slice_scores` (`{slice: number}`, raw metric
   values) and `diagnostics` (printable text or a flat object of short
   scalars, at most 1200 characters); status is `SCORED`, `BUGGY`, `TIMEOUT`,
   `EVAL_INFRA_FAILED` or `INVALID_EVAL`; `behavior` holds the descriptors.
6. `migrate` when `plan-next` reports `migration_due`.

## Knowledge

`record-knowledge` appends a one-line fact (printable, at most 240 characters)
to the same ledger. `--tag` is `machine`, `harness`, `closed`, `bug` or
`code:<subsystem>` (`[a-z0-9][a-z0-9_-]{0,47}`); `--node` is `base` (default)
or an existing node id, the entry's root. `--corrects S` strikes the one active
entry whose text contains `S` literally; zero or several matches refuse. Ids run
`k0001`, `k0002`, ... Knowledge never changes nodes, budgets, arms, the archive
or promotions; `status` reports `active_knowledge` and `total_knowledge`.

## The config

`base_commit`, `editable` globs, `harness` paths, `objective` (`metric`,
`direction`, `min_delta`, `guardrails`), `descriptors` with fixed bin edges,
`islands`, `debug`, `novelty`, `parent_selector`, `meta`, `arms` as
`[{"arm_id", "route", "style": "diff|rewrite|crossover|merge", "enabled"}]`,
`budgets` (`max_nodes`, `max_evals`) and `seed`. Unknown keys are refused and
defaults are pinned in the lock, so every switch is pre-registered. Arms are
opaque routes; the script names no model. The objective metric is refused as a
descriptor.

## Rules that decide

- **Archive.** Per island, a cell keeps the best direction-adjusted fitness
  (ties keep the earlier node). Guardrail failures are `DOMINATED`.
- **Parents.** `weighted` (default): `sigmoid(lambda * (z - median z)) / (1 +
  offspring)`, without replacement per batch, plus a 0.2 uniform-cell draw.
  `ucb_offspring` is the alternative. `pareto` draws from the island's
  per-slice non-dominated front (a dominator measures every slice the other
  does; `(1 + slices won) / (1 + offspring)`) and is `weighted` until two
  candidates carry `slice_scores`.
  Slots log the parent's offspring counts.
- **Merge.** A `merge` arm is offered only when two eligible island nodes each
  strictly win a shared slice; the fitter is `parent_id`, the other
  `merge_partner` and the sole inspiration. Like `crossover`, never the only arm.
- **Arms.** UCB1: every enabled arm once, ties by `arm_id`, reward in [0, 1].
- **Debugging.** At most 2 debug children per node, 2 consecutive and 3 per
  lineage, and 25% (up to 30%) of slots. Past its bounds a node is `DEAD`.
  Fence, tamper and infra failures are never debug targets or parent penalties.
- **Novelty.** An exact tree repeat is always `DUPLICATE`; an alpha-renamed
  twin never is (renaming can break keyword callers). Similarity compares
  incremental hunks with siblings and the parent's hunk, never whole files.
  `audit_sample` (default) admits a one-draw 1-in-5 lottery per cluster, funded
  only by 9 spent ordinary units per audit unit; `redirect` rejects and leaves
  an `improve` hint plus an earned per-skeleton numeric-tweak cap.
- **Scratchpad.** Every 10 newly scored nodes, only debug slots are offered
  until `record-meta` stores at most 2000 characters citing 3 node ids with a
  `## Directives` section. Directives are advice, never fitness or authority.

The state machine, ledger, admission order and recovery rules are in
[the protocol reference](references/protocol.md).

## Dispatch through brood-swarm and brood-hillclimb

`scripts/evolve_dispatch.py --state-dir S <command>` connects the loop to
brood-swarm, brood-hillclimb and brood-review-gate, which must be installed
beside this skill. It emits plans and packets and ingests judged evidence; it
never submits a job, calls a model or writes `decision.tsv`. An arm `route` is
a swarm provider spelling, `<lor|claude|codex|pi>/<model>`, which sets the code
unit's agent and the `--author` identity.

| Command | Does |
|---|---|
| `emit-mutate-plan --repo R --target-branch B --out P [--max-knowledge-chars N]` | Stage A: one `kind: code` unit per open slot, scoped to `editable`. |
| `ingest-code --slot G --repo R --swarm-state-dir D` | File the `READY_FOR_PR` attempt's produced head from Git. |
| `emit-eval-plan --scorer CMD --out P [--sbatch=F]... [--no-isolate-jit-cache]` | Stage B: one `kind: slurm` unit per `QUEUED_EVAL` node. |
| `ingest-eval --node N --swarm-state-dir D` | Check `eval_receipt.json`; file it with `record-eval`. |
| `emit-ablation-plan --node N --repo R --scorer CMD --out P` | Leave-one-out Stage B plan over N's parent chain. |
| `emit-promotion --node N... --rapid-state-dir RS ...` | Seal finalists with `rapid.py seal`; request promotion. |
| `ingest-confirmation --node N --out F` | Read the confirmation; on keep write the review argv. |

Stage B has no `needs` edge to Stage A: a code unit stops at `READY_FOR_PR`
until its PR merges, so evaluation runs on the unmerged commit in its own plan.
Run both plans through `swarm.py validate`. Stage A prompts carry the active
knowledge as untrusted advice, `[closed]` dead ends first, within
`--max-knowledge-chars` (default 2400). Stage B gives each attempt and commit
its own Numba, Triton and TorchInductor caches under
`$SWARM_UNIT_DIR/cache/<commit[:12]>` unless `--no-isolate-jit-cache`; the
wrapper is shell, so a unit with an `isolation` profile needs the opt-out.
`ingest-eval` keeps the receipt's `note`, `diagnostics` and `slice_scores`;
prompts show them per parent and inspiration as one untrusted line of at most
600 characters, and a merge prompt names each parent's winning slices.
`emit-ablation-plan` takes a `CONFIRMED_KEEP` or `ELITE` node and writes, from
a temporary index and `git commit-tree` (no checkout touched), one commit per
lineage step reverse-applied from N, kept under `refs/brood-evolve/ablation/`;
a step that conflicts is `CONFLICT_SKIPPED`. Its plan scores N and each
ablated commit with the Stage B contract. It is evidence only: an ablated
variant you want to ship is a new candidate needing fresh hillclimb confirmation.
Receipt checks, bindings and
the promotion rules are in the protocol reference's Dispatch section.

## Limits

The SHA-256 chain catches accidental edits and torn writes, not a same-UID
writer. `record-confirmation` records a promotion decision; a separate
authorized step must check the candidate first (`ingest-confirmation`
reads it from brood-hillclimb).
