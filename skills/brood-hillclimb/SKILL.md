---
name: brood-hillclimb
description: >-
  Hill-climb a metric on a frozen harness: pre-register each hypothesis, answer
  seven benchmark questions, keep or revert by a paired A/B noise screen.
---

# brood-hillclimb

## Host capability boundary

`scripts/hillclimb.py` needs Python 3.9+ only and no network; it refuses state
inside a Git worktree. Without Python, report no verdict; never invent one.

## Invocation

Set `HANIG_HILLCLIMB_DIR` to the loaded `SKILL.md` directory and run
`python3 "$HANIG_HILLCLIMB_DIR/scripts/hillclimb.py" init`, then per attempt
`hypothesize` before measuring and `record` after; `--help` lists flags.
Runs are `[{"arm": "A", "value": 812.0}, ...]` in run order (A is baseline);
the checklist answers each question plus `"errors": N`.

## The benchmark questions

1. **Why not double?** Name the limiter.
2. **Was it tuned?** Run every side with production settings.
3. **Did it break limits?** Check arithmetic, bandwidth and Amdahl limits.
4. **Did it error?** Count failures and non-successes; check output correctness.
5. **Does it reproduce?** 5+ alternating A/B runs per side; median, range, rank-sum test.
6. **Does it matter?** Report the end-to-end path share.
7. **Did it even happen?** Confirm the work ran inside the timed region.

## Pre-baseline seeding check

Before the first baseline, run `scripts/check_seeding.py`: a screen, not proof, of
replicate independence. `--scan-only --scan PATH...` lists advisory AST suspects
(constant seeds, unseeded RNGs, unseedable entropy) and exits 0. `--cmd "... {seed} ..."`
runs seeds A, B, A, C interleaved, each with a fresh cache dir (`{cache_dir}` and JIT
cache env vars), and exits 0 OK, 1 `WARN_UNSEEDED_NOISE` (same-seed spread `>= 0.5` of
between-seed), 2 `FAIL_IDENTICAL_ACROSS_SEEDS` (`--metric-kind timing` reports
`DETERMINISTIC_TIMING`, exit 0) or 3 on a refused input or failed run.

## The paired A/B noise screen

`keep` needs 5+ runs per arm, strict alternation, median gain `>= min_effect`
and `> max(A) - min(A)`, exact two-sided Mann-Whitney U `p < 0.05`, no
guardrail regression and zero errors. Missing inputs or over 60 runs give
`inconclusive`; other failures `revert`. `decision.tsv` is append-only; its
SHA-256 chain catches accidental edits, not tampering.

## Rapid loop and sealed confirmation

`scripts/rapid.py` adds a fast tier beside `decision.tsv` v1, which it never edits
directly. `init` freezes `campaign.lock.json`: harness hashes, a repo-relative
`--editable` allowlist disjoint from the harness, a fixed per-run budget, an attempt
cap and `K` confirmation slots. Per attempt, `record-screen` (or `record-crash`)
appends to the chained `screen.jsonl`; `--repo-dir` runs the editable-file fence
first. Screens class each value as advance, flat, regress or timeout against a MAD
noise band; they carry no p-value and write no `decision.tsv` row. Crash streaks,
the attempt cap and a second fence violation halt the campaign.

To promote, `seal` the finalists before any reveal, then `confirm-promote` each one:
it spends a slot and runs `hillclimb.py` with the guardrail rank-sum `p < 1/(20K)`
and at least `n_min(K)` runs per arm, so a failing slot cannot record `keep`.
`summary --json`, `verify` and `recover` (torn last line only) inspect the ledger.

`seal --manifest` (TSV, CSV or JSONL row -> group map) records only salted group
digests and refuses any group shared with `--exclude-manifest` (train/dev) or with an
already revealed holdout, whatever its id, file name, row order or subset.
`reserve-confirm` spends the slot before the scorer sees the holdout; with
`init --require-receipts`, `confirm-promote` derives runs and per-group deltas from
`brood_scorer_receipt.v1` receipts (commit, harness, holdout and spent-once attempt
checks) instead of trusting `--runs-json`. `power-check` is an advisory, seeded
estimate of the confirm keep-rate per effect size; it writes nothing.
Protocol, flags and limits: `references/rapid-loop.md`.

Before spending compute, `scripts/scorer_selftest.py selftest` checks good fixtures beat every broken one (a crash,
timeout, traceback or non-finite score is `SELFTEST_INCONCLUSIVE`, exit 3, never a catch); `judge-check` needs a judge
family disjoint from every arm and Cohen's kappa `>= 0.6`; `rapid.py init` records both (`references/rapid-loop.md`).
