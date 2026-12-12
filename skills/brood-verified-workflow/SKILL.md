---
name: brood-verified-workflow
description: >-
  Launch, monitor, and verify batch compute against a contract declared before
  the run. Use when submitting, resuming, retrying, or deciding whether a Slurm
  job, Nextflow pipeline, Snakemake workflow, or long-running analysis actually
  finished — especially when asked "did that job work?", "is it done?", "did the
  run succeed?", or when a job reports COMPLETED but the result looks wrong. Not
  for choosing partitions, accounts, or storage tiers (use the cluster's own
  skill), and not for editing pipeline code that will not be executed.
---

# brood-verified-workflow

## Host capability boundary

Read project instructions through the current host's conventions, then use
only the shell/filesystem, Python, Git, and scheduler capabilities that are
actually available.  A missing program or denied approval is absent evidence:
state the blocked check and the resulting incomplete/unverified limit instead
of fabricating output or changing the host's permissions.  Paseo and the agent
bus are optional services, not prerequisites that this skill installs; their
portable fallback is documented in the repository's
[agent compatibility notes](https://github.com/hanig/brood-lord/blob/main/docs/agent-compatibility.md)
(not shipped with installs).

The brood-wandb-logging skill describes run presentation.

A scheduler reporting `COMPLETED` is not evidence that work was produced.

These all look like success and are not:

- Python catches an exception, logs it, and returns 0.
- A pipeline stage emits a header-only table.
- A training run hits its wall-clock limit and exits cleanly.
- A job re-runs against inputs that silently changed underneath it.
- A step is skipped because a stale cached intermediate looked fresh.

So completion is decided by `contract.py`, which did not do the work: a contract
is declared **before** the run, and a verifier checks it **after**, independently
of the job's own exit code.

## Never do this

Do not report a job as done based on `sacct` state, a zero exit code, a "done"
message in a log, or the job's own claim. Those are necessary, never sufficient.
If no contract exists, say what evidence you actually have and what you cannot
confirm — do not fill the gap with an assumption.

## The three commands

Set `HANIG_VERIFIED_WORKFLOW_DIR` to the directory containing the `SKILL.md`
instance this agent actually loaded. It is a normal shell variable, not a
Claude-only expansion; quoted commands work from any launch directory and keep
relative run, input, and output paths relative to that directory.

```bash
export HANIG_VERIFIED_WORKFLOW_DIR="/path/to/loaded/brood-verified-workflow"
C="$HANIG_VERIFIED_WORKFLOW_DIR/scripts/contract.py"

python3 "$C" init   <run-dir> --command "..." [--output P] [--input P] [--predicate JSON]
python3 "$C" submit <run-dir> [--sbatch-arg ...]     # sbatches <run-dir>/job.sbatch
python3 "$C" check  <run-dir> [--json]               # verdict + receipt
```

`init` records, before anything runs: the command, git commit and a digest of
any uncommitted diff, environment identity (interpreter, conda prefix, Slurm
partition/account, any `NCCL_*` settings), input identities, declared outputs,
and the predicates that must hold.

`check` writes `verification.json` and exits with the state's code.

## Verification states

| Exit | State | Meaning |
|---|---|---|
| 0 | `SCIENTIFIC_PASS` | Terminal, and every declared predicate holds |
| 1 | `RUNNING` | Not terminal — re-check later |
| 2 | `FAILED` | Scheduler or wrapper reports failure |
| 3 | `TECHNICALLY_COMPLETE` | **Exited cleanly, produced nothing declared** |
| 4 | `CONTRACT_VIOLATED` | Inputs drifted, or ran outside declared scope |
| 5 | `PREEMPTED` | Requeued — another attempt is expected |
| 6 | `INCOMPLETE_EVIDENCE` | Cannot determine; missing logs or predicates |

**`TECHNICALLY_COMPLETE` is the state this skill exists for.** It is a failure
that every other tool reports as success. Surface it plainly, name which
predicates went unmet, and do not let it pass as done.

`PREEMPTED` is not failure — on a preemptible partition it is expected. Resubmit
and record a new attempt rather than reporting a problem.

## Writing predicates that catch real failures

Declared outputs (`--output`) auto-generate `exists` + non-empty checks. Those
are the floor, not the goal — an empty file and a wrong file both "exist".

Prefer **one cross-cutting invariant** over many shallow file checks. The useful
question is: *what would be true of this output if the science worked, and false
if it silently didn't?*

```bash
# Weak: the file is there.
--output results/de_genes.tsv

# Stronger: it has the rows it must have.
--predicate '{"kind":"min_lines","path":"results/de_genes.tsv","lines":1000}'

# Stronger still: a caught traceback did not masquerade as success.
--predicate '{"kind":"log_matches","path":"logs/job.log","pattern":"Traceback","expect":false}'

# Strongest: a domain invariant, via the shell escape hatch.
--predicate '{"kind":"command","run":"python3 qc.py --assert-cells-retained 0.9"}'
```

Predicate kinds: `exists`, `min_size`, `min_lines`, `log_matches`
(with `expect` true/false), and `command` (any shell exit code).

## Calibrate predicates before the run

A predicate that has never rejected anything is not yet evidence. Before
spending compute, run the declared predicates against fixtures whose right
answer you already know:

```bash
python3 "$C" calibrate --contract <run-dir>/contract.json \
  --good fixtures/good --empty fixtures/empty --wrong fixtures/zeros [--wrong ...] [--json]
```

Each fixture directory stands in for the contract's cwd, so predicate paths
must be relative and stay inside it (absolute or `..` paths are refused). No
scheduler is consulted; only the predicates run.

| Fixture | Must | Fails calibration when |
|---|---|---|
| `--good` | pass every predicate | any predicate rejects or crashes |
| `--empty` | be rejected cleanly | every predicate passes, or any crashes |
| `--wrong` (each) | be rejected cleanly | every predicate passes, or any crashes |

Exit `0` `CALIBRATED`, `1` `CALIBRATION_FAILED` (the report names the fixture
and the weak or crashing predicates), `2` refused (missing fixture directory,
malformed contract, no `--empty` or `--wrong`).

**A crashed verifier is never a valid rejection.** A `command` predicate
rejects by exiting `1`. Exit `126`/`127` (not runnable, not found, timed out),
a signal, any other code, or exit `1` with a Python traceback is a crash. A
check that rejects all-zeros output only because it divides by their standard
deviation will crash on good output for some other reason too. The usual
finding is that `--output` alone (`exists` + `min_size`) passes a `--wrong`
fixture of the right shape and size; add a domain predicate that fails it.
Calibration is evidence about these fixtures, not proof the predicates catch
every failure.

## Input identity at genomics scale

Digesting a multi-TB dataset is not viable, so `init` records the strongest
affordable rung and marks the weak ones:

1. `content-digest` — full sha256 (files under `--hash-limit-mb`, default 256)
2. `prefix-digest` — sha256 of the leading N MB — **weak**
3. `dir-mtime-size` — directory mtime and entry count — **weak**

Only `content-digest` inputs are re-checked for drift on `check`. When an input
is weak, say so rather than implying provenance you do not have.

## Retrospective contracts

`--retrospective` audits a run that already happened. It is labeled in the
contract and every receipt, and carries weaker assurance — criteria chosen after
seeing results are not the same as criteria declared before. Use it to document
history, never to claim a run was validated.

## Promoted provenance (opt-in)

A run whose results are promoted (phase findings, checkpoints, benchmark
tables) declares `init --promoted --phase-id ID --script PATH`. The lock is
persisted in `contract.json` and digested, so `submit`, `record` and `check`
enforce it without flags, and it cannot be dropped to downgrade the contract.
Every breach is exit `4` `CONTRACT_VIOLATED`, never a pass.

```bash
python3 "$C" init <run-dir> --command "python3 src/train.py --config c.json" \
  --output out/model.ckpt --provenance-output checkpoint=out/model.ckpt \
  --promoted --phase-id demo-phase --script src/train.py \
  --provenance-input dataset=data/train.tsv \
  --expected-bounds '{"n_rows":{"min":5000},"n_folds":{"equals":5}}'
```

- **Committed driver.** `--script` (and `--wrapper`) must be a regular file
  inside the repository, tracked at `HEAD` (not a mode-`120000` symlink, not a
  link out of the repository), byte-identical to `HEAD`, with no tracked file
  dirty or staged. It must be the program the command *executes*: after `env`,
  `VAR=val` and known launchers (`python*`, `bash`/`sh`/`zsh`, `srun`,
  `torchrun`, `accelerate launch`, `mpirun`) with their options, the first
  program operand must resolve to `--script` (or `--wrapper` when given).
  Assignments go only before the first command or after `env` options. For a
  shell-prefix assignment, write `NAME=` literally; the value can be quoted.
  Launchers must be bare names on a trusted `PATH` or explicit paths in a
  trusted system or active environment prefix, not in the repo or `/tmp`.
  `init` records the matched environment prefixes for `submit` and `check`;
  those commands do not need the same environment activated.
  Invoke the locked script by path (e.g. `python3 scripts/train.py` or
  `torchrun --nproc_per_node 2 scripts/train.py`). `python -m` and launcher
  module modes are refused: resolving a module can run package initialization,
  so a static path check cannot establish which file will execute.
  Use one simple command. Inline code, stdin, cwd changes, scheduler hooks,
  multi-program `:` separators, unrecognized launcher options, login or
  interactive/custom shell startup, and explicit startup or import environment
  overrides (e.g. `PATH` and `BASH_ENV`) are refused. Python `-X` and
  `--check-hash-based-pycs` are refused, as are `PYTHON*` assignments and
  exports except for `PYTHONUNBUFFERED` and `PYTHONHASHSEED`. Shell `-o`/`+o`
  accept only `errexit`, `nounset`, `pipefail`, `xtrace`, and `noclobber`.
  Slurm and MPI export names must be shell identifiers. Promoted commands
  cannot pass MPI MCA overrides or explicitly assign or export variables
  beginning with `SLURM_`, `OMPI_MCA_`, `PRTE_MCA_`, `PMIX_MCA_`, `HYDRA_`,
  or `BASH_FUNC_`.
  `$PWD`/`${PWD}` expand to `--cwd` unless quoted literally or escaped; other
  shell operators/expansions are refused. `--argv-json` must equal the parsed
  `--command`, including any empty arguments. Use a locked wrapper for
  complex setup. The check validates the declaration, not the ambient job
  environment or a runtime trace of an independently written batch script.
  `submit` and `check` re-hash the driver and diff the tracked tree (work tree
  and index) against the locked commit, so editing the driver or an imported
  library, or moving `HEAD`, after `init` is a violation even if committed.
  Without `--hash-large`, the work-tree diff omits declared tracked inputs
  (including symlink targets) and non-symlinked outputs over 2 MiB whose on-disk
  size matches their `HEAD` blob. Provenance still checks their identities or
  digests, and the committed-mode index check still covers those paths.
  A driver over 2 MiB needs `--hash-large` at `init`.
- **`--legacy-pinned`** is the narrow escape for an uncommitted driver: it
  needs both `--script-sha256 <64-hex>` and `--legacy-pin-reason TEXT`, and is
  recorded as `entrypoint.mode: legacy_pinned`.
- **Digests without bulk login-node reads.** Files up to 2 MiB are hashed
  directly when accessible. For larger inputs, pass compute-node `role`, `path`,
  `size_bytes` and `sha256` via `--provenance-input JSON` (optional
  `source_run_id`, `mtime_ns`, `ino` and `dev`). Capture stat identity with the
  digest rather than letting `init` record it later. For larger outputs run
  `python3 "$C" digest <run-dir>` on the compute node at the end of the job;
  it records the digest and stat identity together, and exits nonzero without
  writing a partial digest file if any declared output is unreadable.

  Default login-node checks carry compute-node-attested digests into the receipt
  and compare size and recorded `mtime_ns`/`ino`, not bytes. For an input absent
  at `init`, only supplied identity fields can be compared when it becomes
  accessible, falling back to size alone if neither field was supplied. Large
  output digest records need both fields. `dev` is diagnostic: mount device
  numbers can differ by node. Stat checks cannot prove a supplied digest matches
  the bytes already on disk or detect a same-size in-place rewrite that preserves
  inode and mtime, including within one filesystem tick. Run `check --hash-large`
  on a compute node with the files accessible to re-verify the bytes.

  Every `--output` is a promoted output; `--provenance-output ROLE=PATH` assigns
  roles and adds outputs (an uncovered `--output` gets role `output`).
- **Observed counts.** The job writes `<run-dir>/observed_counts.json` (or
  `--observed-counts-file`), a non-empty object of non-negative numbers,
  with a filesystem timestamp no older than `contract.json`. Keep the files
  on a filesystem that uses the same clock; equal timestamps are allowed for
  writes in one filesystem tick. Use a fresh run directory so stale counts
  cannot share that tick. Counts are never filled from declared values, and every
  `--expected-bounds` `min`/`max`/`equals` is enforced against it. Relative bounds
  file paths are resolved against `--cwd`.

`check` writes the frozen `provenance` block (`provenance_schema_version: 1`)
into `verification.json`. Contracts declared without `--promoted` are
unchanged.

## Cluster notes

Measured 2026-08-25 on all three; `contract.py` passes its suite on each.

- **`sacct` works on chimera, lambda, and andromeda.** Scheduler history is used
  as primary terminal-state evidence, with predicates as the fallback that
  catches exit-0-with-no-output — which `sacct` structurally cannot see.
- Missing accounting data is treated as *absent evidence*, never as failure.
  When `sacct` returns nothing (an accounting outage), `scontrol show job` is
  consulted as a fallback under the same `SubmitTime` ownership window; a job
  the controller has forgotten (`MinJobAge`) stays absent evidence.
- **No `nextflow` or `snakemake` is installed system-wide on any login node.**
  Locate them per-project (usually a conda env); never assume a global binary.
- Usernames differ: `hani` on chimera and lambda, `hgoodarzi` on andromeda.
  Never hardcode `$USER` or a home path.
- Storage is tight — andromeda `/mnt/weka` is ~97% full, lambda `/data` ~93%.
  A run can fail on write. `min_size` predicates catch truncated output.

## What this skill does not do

It cannot tell you the result is scientifically correct — only that the run
produced what it declared. Interpretation stays with you. Choosing partitions,
accounts, and storage tiers belongs to the cluster's own skill; figure and table
provenance was `hanig-reproducible-result`, deleted 2026-08-28: figures and tables are not a swarm unit kind.
