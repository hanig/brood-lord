---
name: brood-portable-handoff
description: >-
  Capture and restore durable research state across machines, clusters, and
  sessions. Use when picking work back up on a different host, resuming after a
  break, or being asked "where was I?", "what was running?", "is this the same
  code I left?" — and to regenerate the factual sections of a project's
  MEMORY.md from real state rather than from recollection. Not for moving data
  (it records pointers, never copies), not for credential transfer, and not for
  deciding whether a run succeeded (use brood-verified-workflow or
  hanig-verified-training, whose verdicts this records).
---

# brood-portable-handoff

## Host capability boundary

Read the active host's project instructions and preserve `AGENTS.md`,
`CLAUDE.md`, and `MEMORY.md` as repository context, not host-owned state.  Any
host may consume a handoff; `capture`, `resume`, and factual `MEMORY.md`
refresh require usable local Python, Git, and referenced paths.  If one is
unavailable, report that bounded limit and retain the handoff unchanged; never
copy credentials, provision services, or alter approvals to make a resume
appear clean.  The shared contract is in the repository's
[agent compatibility notes](https://github.com/hanig/brood-lord/blob/main/docs/agent-compatibility.md)
(not shipped with installs).

Context switching between institutions and clusters loses two things: which
code was running, and which of your runs were unfinished. Both are recoverable
from state already on disk, so neither should depend on remembering.

## The rule

**A handoff records identities and pointers. It never copies data, and it never
decides anything a verifier already decided.**

## Run from the loaded skill, not a checkout

Before running a command, set `HANIG_PORTABLE_HANDOFF_DIR` to the directory
containing the `SKILL.md` instance this agent actually loaded. This is an
ordinary shell variable rather than agent-specific interpolation, so it works
with Claude, Codex, OpenCode, and Pi; it may contain spaces. Commands retain
your current project directory, so relative run, input, and output paths below
still mean paths in that project.

```bash
export HANIG_PORTABLE_HANDOFF_DIR="/path/to/loaded/brood-portable-handoff"
H="$HANIG_PORTABLE_HANDOFF_DIR/scripts/handoff.py"

python3 "$H" capture run1 run2 --out handoff.json    # before you leave
python3 "$H" resume handoff.json                     # where you land
python3 "$H" memory .                                # regenerate MEMORY.md facts
```

## `resume` exit codes

| code | state | what it means | what to do |
|---|---|---|---|
| 0 | `HANDOFF_CLEAN` | code and inputs match, pointers resolve here | continue |
| 1 | `HANDOFF_DRIFTED` | code, input identity, or an artifact size differs | reconcile before running |
| 2 | `HANDOFF_ELSEWHERE` | code matches; an artifact is not reachable from here | go to that host, or `--base` |
| 3 | `HANDOFF_MALFORMED` | the handoff file itself is unusable | re-capture |

Checked in that order, first match wins, so they cannot overlap. Never a
boolean: "the code differs" and "I cannot see the data from here" need
different actions from you, and collapsing them would hide which one you have.

**A different host is not drift.** Captured on lambda, resumed on andromeda,
same commit, shared filesystem: that is `CLEAN`, and the host difference is
reported. **A changed mtime is not drift either** — a checkpoint restored from
backup with fresh mtimes and identical bytes must not send you back to the
queue. By default only existence and size feed the verdict.

## Content digests: size is not content

A 100-byte artifact overwritten with 100 different bytes keeps its size, so a
pointer-only resume still says `CLEAN`. Digests close that, and stay opt-in so
a normal handoff never reads a multi-TB payload:

```bash
python3 "$H" hash-manifest --out manifest.json results/ ckpt/   # where the bytes live
python3 "$H" capture run1 --out handoff.json --manifest manifest.json
python3 "$H" capture run1 --out handoff.json --hash-artifacts   # small artifacts only
python3 "$H" resume handoff.json --verify-hashes [--json]
```

`hash-manifest` writes a `brood_artifact_manifest.v1` file: per-file path,
`relpath`, size and SHA-256, plus `manifest_body_sha256` over the sorted
entries. `capture --manifest` checks that body digest and stats each listed
file, but never opens a payload; an edited manifest is refused as
`MANIFEST_INVALID`, one whose sizes disagree with the disk as
`MANIFEST_STALE`, and one that lists only some files of a declared directory
as `MANIFEST_INCOMPLETE`. `--hash-artifacts` hashes declared artifacts directly,
skipping files above `--hash-limit-mb` (default 256).

`resume` reports a status per artifact once any digest is in play:

| status | meaning |
|---|---|
| `size_path_match` | path and size match; no digest recorded |
| `digest_recorded_unverified` | a digest is recorded; bytes were not re-read |
| `bytes_verified` | `--verify-hashes` re-read the bytes and they match |
| `CONTENT_DRIFT` | `--verify-hashes` found different bytes, even at equal size, or a directory file with no recorded digest |

`CONTENT_DRIFT` makes the verdict `HANDOFF_DRIFTED`. So does a recorded
manifest that is reachable but no longer valid or no longer the one captured
(`MANIFEST_INVALID`). Without `--verify-hashes`, `CLEAN` still means size only;
never report `digest_recorded_unverified` as verified. Bytes that cannot be
read here give `HANDOFF_ELSEWHERE`. Large payloads need a larger `--watchdog`.

## What `capture` will not tell you

It records the verdict from a verifier's receipt **only when that receipt names
the same contract instance**. If you ran `init --force`, the old receipt is
still on disk and describes a contract that no longer exists — so the verdict
comes back null with that reason, not as a pass. Neither verifier stamped its
receipt with a contract id until this skill was designed and the gap showed up;
the fix went into them first.

It also never runs `check`. A handoff records what was decided, and re-deciding
would silently replace the state you are trying to preserve.

## Credentials

The contract is recorded twice: a **digest of the original** for comparison, and
a **redacted copy** for reading. Nothing you or a log will ever see carries a
credential-shaped value, and because the digest is taken before redaction, a
redacted field cannot make an honest resume report drift.

`CONDA_PREFIX` is kept. It is reproducibility information, not a secret, and
stripping it would destroy what the contract exists to record.

## `memory`, and the standing MEMORY.md rule

`CLAUDE.md` requires a `MEMORY.md` per project and warns that a stale one is
worse than none — which today depends on someone remembering. This generates
the factual half from real state and never touches the rest:

- commits in range, uncommitted paths, open contracts and their attributed
  verdicts, between `<!-- handoff:facts:begin sha=... -->` and its end marker
- **never** decisions, blockers or recommendations; those are yours, and the
  command refuses to write a block that even mentions such a heading

**Scoped by commit sha, not by time.** A restored file or a skewed clock makes a
time boundary omit or repeat commits silently, and stamping a fresh timestamp
each run makes determinism impossible. The marker carries the sha the facts were
generated from, and the command checks that sha is an ancestor of HEAD first:
after a rebase it is not, and `git log <sha>..HEAD` then returns the entire
branch rather than failing. When ancestry breaks it regenerates in full and says
why.

Deterministic given its inputs — HEAD, the recorded sha, the receipts on disk.
Not "no diff on an unchanged repo": the first run has no marker, so it
bootstraps with recent history and legitimately differs from the run after it.

## Audited decision trails

For an audited trail of why decisions were made, use `brood-debrief`'s
`decisions_log.py` (hash-chained log outside the worktree) and
`debrief_audit.py` (checks its claims against this workspace's transcripts).

## Design record

The repository's [portable handoff plan](https://github.com/hanig/brood-lord/blob/main/docs/plan-portable-handoff.md)
(not shipped with installs) carries the plan and the thirteen acceptance
criteria, plus what three plan reviews rejected before any code was written.
Worth reading before changing this: one review found a defect in two already
shipped skills, and two others caught contradictions introduced while fixing the
round before.

## What this does not do

Move data. Transfer credentials. Run a daemon. Decide whether a run succeeded.
