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
| `status`, `verify`, `recover` | Summarize; check chain and rebuild; repair a torn tail. |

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
   "note"}`; status is `SCORED`, `BUGGY`, `TIMEOUT`, `EVAL_INFRA_FAILED` or
   `INVALID_EVAL`; `behavior` holds the evaluator-reported descriptors.
6. `migrate` when `plan-next` reports `migration_due`.

## The config

`base_commit`, `editable` globs, `harness` paths, `objective` (`metric`,
`direction`, `min_delta`, `guardrails`), `descriptors` with fixed bin edges,
`islands`, `debug`, `novelty`, `parent_selector`, `meta`, `arms` as
`[{"arm_id", "route", "style": "diff|rewrite|crossover", "enabled"}]`,
`budgets` (`max_nodes`, `max_evals`) and `seed`. Unknown keys are refused and
defaults are pinned in the lock, so every switch is pre-registered. Arms are
opaque routes; the script names no model. The objective metric is refused as a
descriptor.

## Rules that decide

- **Archive.** Per island, a cell keeps the best direction-adjusted fitness
  (ties keep the earlier node). Guardrail failures are `DOMINATED`.
- **Parents.** `weighted` (default): `sigmoid(lambda * (z - median z)) / (1 +
  offspring)`, without replacement per batch, plus a 0.2 uniform-cell draw.
  `ucb_offspring` is the alternative. Slots log the parent's offspring counts.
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

## Limits

The SHA-256 chain catches accidental edits and torn writes, not a same-UID
writer. `record-confirmation` records a promotion decision; a separate
authorized step must check the candidate first.
