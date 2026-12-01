# Rapid loop and sealed confirmation

`scripts/rapid.py` runs many cheap screens and a few expensive confirmations. The two
tiers share a frozen harness and nothing else: screens never write `decision.tsv`, and
confirmation results never feed back into screen state.

## Two-tier ledger

| File | Written | Holds |
| --- | --- | --- |
| `campaign.lock.json` | once, by `init` | schema `brood_hillclimb_rapid.v1`, random `campaign_id`, harness SHA-256s, editable allowlist, metric, direction, `min_effect`, budget, caps, `K`, runs per arm, sampling unit, claim scope, scorer mode and boundary, guardrails, optional base commit as a 40-hex SHA |
| `screen.jsonl` | append-only | one event per line: `screen`, `crash`, `halt`, `seal`, `confirm_begin`, `confirm`, `slots_raised` |
| `screen.state.json` | after each append | `[size, sha256]` of `screen.jsonl` |
| `decision.tsv` (hillclimb state dir) | by `hillclimb.py` only | v1 rows, written during `confirm-promote` |

Each event's `chain` is SHA-256 over the previous chain and the canonical
`[seq, kind, record]`; the first link is the SHA-256 of `campaign.lock.json`, so an
edited lock breaks the whole chain. Lines are flushed and fsynced before the state file
moves. Like v1, the chain is evidence of accidental edits, not of tampering: a same-UID
writer can rewrite every file here.

`recover` handles one crash shape: bytes after the recorded `[size, sha256]` prefix.
It keeps complete lines that extend the chain, truncates a torn last line, and refuses
when the recorded prefix no longer matches or a complete line breaks the chain.

State lives outside every Git worktree (checked on both the absolute and resolved
path) and one `flock` on `.lock` serializes writers.

## Idempotent transitions

Every mutating command takes `--intent-key` (defaults: `screen:<attempt>`,
`crash:<attempt>`, `seal:<batch>`, `confirm:<batch>/<finalist>`). The event stores the
key and the SHA-256 of the canonical inputs. Replaying the same key and inputs prints
the stored event and changes nothing; the same key with other inputs exits 2.

## Editable-file fence

`--editable` entries are repo-relative POSIX fnmatch patterns (`*` crosses `/`); a
trailing `/` makes a directory prefix. `init` refuses absolute paths, `..`, `.`,
`.git`, ignore and attribute files, and any entry that covers a harness file by name,
symlink or realpath. `init` resolves `--base-commit` through `--repo-dir` and stores the
40-hex SHA, so a moving ref cannot shift the base; a non-SHA without `--repo-dir` is
refused. `check-fence` and `record-screen --repo-dir` inspect the worktree
against that pinned base (else `HEAD`) and report each path outside the
allowlist: modified, added, deleted, renamed, copied, mode changes, type changes,
unmerged entries and untracked files. The worktree is what gets evaluated, so an
index-only difference (`git rm --cached` of an unchanged file) is not a violation: the
comparison runs through a scratch index seeded from the base and refreshed from disk,
with new blobs in a scratch object dir, so the repo's `.git` is not written. Allowlisted paths, changed or not, that
resolve to a harness file or point outside the allowlist are violations too. Only tracked
`.gitignore` rules hide a file; `.git/info/exclude` and global excludes do not, and a
new or edited `.gitignore` is itself a violation. A violating screen is recorded as
`fence_violation`; the second one halts the campaign as `HALTED_FENCE_VIOLATION`, and
nothing from a fence-halted campaign may be sealed.

## Screens

Each `record-screen` is one attempt at a fixed `--budget-seconds`. A run over
`budget_seconds x 1.1` is `timeout`. Otherwise the gain over the best value so far (or
the median of `--baseline-values-json` before any best exists) is compared with the
noise band `max(min_effect, 2 x 1.4826 x MAD(baseline))`: `advance` clears it upward
and becomes the new best, `regress` clears it downward, `flat` stays inside. The first
measurement with no baseline sets the reference. This is a noise screen for choosing
finalists, not evidence that a change helps.

`record-crash` grows the crash streak; any measured screen resets it. The campaign
halts as `HALTED_CRASH_STREAK` at `--max-consecutive-crashes` (default 3) and as
`BUDGET_EXHAUSTED` at `--max-attempts`. A halted campaign records no more attempts but
may still seal and confirm, except after a fence halt.

## Two-process frozen scorer contract

`--scorer-mode two_process_frozen` declares that the candidate process produces
outputs and a separate process, running only frozen harness files, scores them. The
boundary is recorded as `same_uid_boundary` (default; detects careless writes only) or
`container_ro` (scorer and holdout mounted read-only to the candidate). `rapid.py`
records the declaration and checks harness hashes; it does not enforce the boundary.

## Sealed confirmation batches

`seal` pins 1 to `remaining` finalists before any confirmation result is seen. Each
finalist names `id`, `commit`, `baseline_commit`, `hypothesis`, `expected_limiter` and
optionally `sampling_unit` and `claim_scope`. The seal event records `K`,
`alpha = 1/(20K)` as an exact fraction, `n_min(K)`, the runs required, the holdout id
and SHA-256, an optional scorer SHA-256 and the harness hashes. Sealing refuses after
harness drift, beyond the remaining slots, when the same holdout id arrives with a
different digest, and once a confirmation has begun on any batch sealed with that
holdout id or digest: the result may be revealed, so a new batch needs a fresh disjoint
holdout.

Batch and finalist ids match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`. `confirm-promote`
runs one sealed finalist. It first refuses anything `hillclimb.py` would refuse later:
malformed inputs, a hillclimb state dir inside a Git worktree or not creatable and
lockable, a `harness.lock.json` that differs, another open hypothesis or a reused id.
It then writes its inputs, appends `confirm_begin` (the slot is
spent from here, whatever the outcome), then calls the untouched `hillclimb.py`:
`init` on first use, `hypothesize`, `record`. The hillclimb id is
`<campaign_id>/<batch>/<finalist>`, where `campaign_id` is random at `init`, so
campaigns sharing a hillclimb state dir never share a decision; a resumed
confirmation adopts an existing row only if its runs, checklist and guardrails match. The hillclimb state carries three
reserved guardrails that `rapid.py` computes and the caller may not supply:

| Guardrail | Rule |
| --- | --- |
| `bonferroni_rank_sum_p` | exact two-sided rank-sum p `< 1/(20K)` |
| `runs_per_arm_min` | smaller arm `>= max(runs_per_arm, n_min(K))` |
| `paired_unit_p` | paired-unit p `<= 1/(20K)`, when deltas are given or claim scope is not `fixed_workload` |

`hillclimb.py` therefore records `revert` (or `inconclusive`) for a slot that misses
the bound. `rapid.py` then re-reads `decision.tsv` and records `confirmed_keep` only if
the verdict is `keep` and its own exact check agrees; otherwise `confirmed_revert` or
`confirmed_inconclusive`. A hillclimb state dir holds one guardrail set, so finalists
with and without the paired-unit check need separate dirs.

## Cumulative K and n_min(K)

`K` (`--confirm-slots`, default 5) caps sealed finalists over the campaign's life, so
the family-wise false keep rate stays at or below 1/20 by Bonferroni. Re-running
`init` may raise `K` only before the first seal and may never lower it. `n_min(K)` is
the smallest `n` in 5..30 with `2 / C(2n, n) < 1/(20K)`, the best exact p that `n` runs
per arm can reach: 5 for `K <= 6`, 6 for `7 <= K <= 23`. `--runs-per-arm` below it is
refused.

## Sampling unit and claim scope

`--sampling-unit` (default `run_seed`) names what one run varies. With
`--claim-scope fixed_workload` (default) a keep claims a gain on this workload only,
and the rank-sum check over runs suffices. Any wider scope (a population of inputs,
models or tasks) needs `--paired-deltas-json`: one baseline-to-candidate delta per
paired unit. The paired-unit p is an exact sign-flip permutation for up to 16 nonzero
deltas and an exact sign test above; zero deltas are dropped. Eight or more units all
in one direction are needed to reach `1/(20K)` at `K = 5`.

## Before the first screen

Run `scripts/check_seeding.py` on the harness first (see `SKILL.md`). If different
seeds give identical values, or same-seed reruns differ as much as different seeds,
the per-run noise band and `run_seed` sampling unit do not mean what they claim.
