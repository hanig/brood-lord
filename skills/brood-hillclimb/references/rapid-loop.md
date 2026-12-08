# Rapid loop and sealed confirmation

`scripts/rapid.py` runs many cheap screens and a few expensive confirmations. The two
tiers share a frozen harness and nothing else: screens never write `decision.tsv`, and
confirmation results never feed back into screen state.

## Two-tier ledger

| File | Written | Holds |
| --- | --- | --- |
| `campaign.lock.json` | once, by `init` | schema `brood_hillclimb_rapid.v1`, random `campaign_id`, harness SHA-256s, editable allowlist, metric, direction, `min_effect`, budget, caps, `K`, runs per arm, sampling unit, claim scope, scorer mode and boundary, guardrails, optional base commit as a 40-hex SHA, `group_salt`, `require_receipts`; `selftest`, `judge_check`, `require_selftest` when given |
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
`crash:<attempt>`, `seal:<batch>`, `reserve:<batch>/<finalist>`, `confirm:<batch>/<finalist>`). The event stores the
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

## Group-aware holdouts

A holdout id and file digest say nothing about members: a renamed, reordered or
subset copy of a revealed holdout has a new digest. `seal --manifest PATH` reads the
manifest itself (`.tsv`, `.csv` or `.jsonl`; columns `--row-col`, default `row_id`,
and `--group-col`, default `group_id`, naming the independent unit: donor, patient,
cohort, cluster). It refuses an empty manifest, a missing column, a blank id or a
repeated row id. Ids are compared after stripping surrounding whitespace and Unicode
NFC, which can only match more. Each group id is stored as
`sha256(group_salt + "\0" + group_id)` with `group_salt` frozen in
`campaign.lock.json` at `init` (random, or `--group-salt-hex`), next to a salted,
order-independent `canonical_manifest_sha256` over the sorted `(row_id, group_id)`
pairs, `group_count` and `row_count`; raw ids never reach `screen.jsonl`. The salt
sits in the lock, so this is pseudonymization against a ledger reader, not
anonymization.

The seal refuses when any group also appears in a `--exclude-manifest` (repeatable;
train/dev) or in the holdout of any batch with a `confirm_begin` or `confirm` event, or
when its canonical digest matches one, and a manifest seal refuses once a batch
without one is revealed (disjointness cannot be established). Finalists of one batch
share its holdout, and an unrevealed batch may share groups with another, but
`reserve-confirm` and `confirm-promote` re-run these holdout checks against every other
revealed batch before spending a slot, so only one of them can ever be revealed.
Once one seal carries a manifest, every later seal must; a lock written before group
sealing has no salt and refuses `--manifest`. Non-claim: a manifest that relabels the same subjects under new group
ids is not detected; group ids must be stable identifiers.

## Reservation and scorer receipts

`reserve-confirm --batch-id B --finalist-id F` appends a `confirm_begin` marked
`reserved` (the slot is spent and the holdout counts as revealed from here) before any
private holdout input goes to the scorer, and prints the fields a receipt must carry.
`confirm-promote` then settles that slot under any intent key, first appending a
`confirm_bind` (receipt digest, attempt ids, hillclimb state dir, input digest) before
`hillclimb.py` runs: an interrupted settlement resumes only with identical inputs, and
the bound attempt ids count as spent. Without a reservation it reserves and settles in
one call as before.

`init --require-receipts` makes `confirm-promote` refuse `--runs-json`. Either way,
`--receipts-json PATH` (a JSON list of receipt objects or paths relative to the list)
or `--receipt-dir DIR` (`*.json` sorted by name) replaces it. Each receipt is an object
with `schema: "brood_scorer_receipt.v1"`, `attempt_id`, `batch_id`, `finalist_id`,
`arm` (`A` or `B`), `replicate_id` (unique per arm), `commit` (the finalist's
`baseline_commit` for A, `commit` for B), `harness_sha256` (SHA-256 of the canonical
`files` map in the lock; `init`, `summary` and `reserve-confirm` print it),
`holdout_id`, `holdout_sha256`, finite `value`, integer `errors >= 0`, optional
`scorer_sha256` (required to match the sealed one or `--scorer-sha256`) and optional
`unit_scores` (`{unit_id: number}`). Before any slot is spent the receipts must match
the sealed batch on every field, alternate A/B in order, give at least the runs the
seal requires per arm and use attempt ids never used by another confirmation. `runs`
are derived from them; `--paired-deltas-json` is refused. When every receipt carries
`unit_scores` over the same units, each unit's delta is the mean B score minus the mean
A score over replicates. For a batch sealed with a manifest, the units must be exactly
the sealed groups; row-keyed scores need `--manifest` (the sealed one, checked by
digest) and fold into group means first, so the paired unit is the group, not the row.
Non-claim: receipts bind identity, not first use; a same-UID caller can score
repeatedly and submit one receipt set.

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

## Power pre-flight

`power-check [--confirm-slots K] [--runs-per-arm N] [--effect-sigma D,...] [--trials T]
[--seed S] [--min-effect-sigma E] [--json]` needs no state dir and writes nothing. For
each effect size it draws `T` (default 1000, at most 20000) trials of `N` unit-sigma
Gaussian runs per arm from `random.Random(S)`, applies the untouched `hillclimb.screen`
(gain `>= E` and `> max(A) - min(A)`, rank-sum `p < 0.05`) plus `p < 1/(20K)`, and
reports the keep-rate. `N` defaults to `n_min(K)` and must lie in `n_min(K)..30`. Above
`n_min(K)` it also reports the rate at `n_min(K)` and adds a note when more runs keep
less often: the baseline-range guard widens with `N`. It is an estimate under a
Gaussian model, not a guarantee.

## Scorer self-test and judge receipts

`scripts/scorer_selftest.py` runs before any compute is spent.

`selftest` runs `--scorer-cmd` once per fixture (`{fixture}` is replaced, else the
path is appended) with stdin closed and `--timeout` seconds (default 60). The score
is the last non-empty stdout line as a JSON number, or its `--score-key` field
(default `score`). A non-zero exit, timeout, launch error, `Traceback (most recent
call last)` on either stream, non-JSON line, non-finite value or integer beyond the
float range makes that fixture
unscored, and any unscored fixture makes the run `INCONCLUSIVE` (exit 3): a crash on
a broken fixture never counts as catching it. Otherwise `PASS` (exit 0) needs the
margin, `min(good) - max(broken)` (`higher`) or `min(broken) - max(good)` (`lower`),
to be positive and at least `--min-margin`, and every score inside `--good-range` /
`--broken-range` when given; anything else is `FAIL` (exit 1). The margin is computed
exactly on the scores' decimal values (integer scores stay integers, so distinct large
integers never tie), so extreme finite scores never overflow; it is recorded as an
integer between integer scores, else a number, or an exact decimal string when it
exceeds the float range. The
`brood_scorer_selftest.v1` receipt binds the command, `scorer_sha256` (of
`--scorer-file`, else of the parsed command; `scorer_sha256_source` says which),
direction, scores, margin and per-fixture SHA-256s. `--scorer-file` is refused (exit 2)
unless a `--scorer-cmd` token resolves to it (the program through `PATH`, arguments
from the working directory); this shows the file is named, not that it is executed.

`judge-check` reads `--labels` as a JSON list (or `{"labels": [...]}`) or a TSV with
a header: `arm`, `item_id`, `human_label`, `judge_label`, optional `cant_tell`. A
true `cant_tell`, or a label that is null, empty, `cant_tell` or `cannot_tell`,
counts toward the can't-tell rate and leaves the kappa sample. Families come first
from recognized vendor and family words (`openai`, `gpt`, `claude`, `gemini`, `llama`,
`kimi`, ...) found anywhere in the route split on `/ : - _ . @`, so a fine-tune
prefix or suffix cannot hide its base family. Only when none matches does a clean
`vendor/model` route (leading router segments such as `openrouter` or `bedrock`
stripped) name its lowercase vendor segment; a bare name, a router with no vendor, or
a placeholder head (`ft`, `local`, `custom`, `unknown`) names no family, and a model
with no family is never disjoint. Thresholds must be
finite: `--min-kappa` in [-1, 1], `--max-cant-tell` in [0, 1], `--min-labels` >= 1,
`--min-margin` >= 0; anything else, `nan` included, exits 2. `PASS` needs disjoint families,
`--min-labels` (100) scored rows, exact unweighted Cohen's kappa `>= --min-kappa`
(0.6) overall and for every arm, and a can't-tell rate `<= --max-cant-tell` (0.15).
Constant labels give chance agreement 1 and kappa `null`, which fails.

`verify --receipt R [--kind selftest|judge] [--scorer-file F]` checks the schema,
refuses any non-finite number (`1e999` included) and any kappa outside [-1, 1],
re-derives the status from the recorded figures (a hand-edited `PASS` fails), and
requires `PASS` plus, with `--scorer-file`, a matching file digest.

`init --selftest-receipt R` records the verified receipt in `campaign.lock.json`
under `selftest`; a file-bound `scorer_sha256` must equal a frozen harness file's
digest and the direction must match. `--judge-receipt R` records `judge_check`.
`--require-selftest` refuses init without a file-bound `PASS` self-test receipt. The
fields are written only when a flag is given, so earlier locks compare unchanged,
and a re-run of `init` must pass the same receipts. A receipt is evidence a same-UID
writer could forge, not proof.

## Before the first screen

Run `scripts/check_seeding.py` on the harness first (see `SKILL.md`). If different
seeds give identical values, or same-seed reruns differ as much as different seeds,
the per-run noise band and `run_seed` sampling unit do not mean what they claim.
