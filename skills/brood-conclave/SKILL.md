---
name: brood-conclave
description: >-
  Convene a panel of the top frontier model from each family (GPT, Gemini,
  Claude, Muse) and have them deliberate to a shared conclusion: blind
  answers, anonymized cross-examination on the cruxes, a ratification vote.
  Use when the owner asks to convene the conclave, the panel or the
  committee, to "ask all the models", to get the models to debate or agree, or
  for a multi-model answer to a strategy, science or review question. The moderator
  (you) runs the protocol and never votes. Not for a quick second opinion on
  code (use brood-review-gate).
---

# brood-conclave

A structured panel, not a chat room. Free-form debate between models mostly
converges on the most confident voice; majority voting explains most of what
debate gains (Choi et al. 2025, "Debate or Vote"), and diverse starting views
plus explicit confidence are what actually help (Zhu et al., ACL Findings
2026). So the protocol keeps the first answers independent, makes every later
move cite an argument, hides who said what, and ends in a vote.

You are the moderator. You write the brief, list the cruxes, draft the joint
statement and report. You do not add claims, take sides, or resolve a crux
yourself. The owner wants the panel's spread and disagreement, not your
synthesis.

Set `BROOD_CONCLAVE_DIR` to the directory containing the loaded `SKILL.md`;
every command is `python3 "$BROOD_CONCLAVE_DIR/scripts/conclave.py" <command>`
(below: `conclave`). Run the long ones (`round`, `ratify`, `doctor`) in the
background; you are notified when they finish.

## Host capability boundary

`scripts/conclave.py` needs Python 3.9+ (standard library only) plus the seat
harnesses it routes to: by default `claude` and `codex` on their subscriptions
and, inside a Lor session (`LOR_SESSION_ID` set), the `lor` CLI; `agy` runs
only under `--no-lor` or an explicit `--route`, and the paid `pi` and
`opencode` only under an explicit `--route`. codex, agy and
claude use their own logins; pi and opencode take provider keys from the
environment, falling back to `export` lines in `~/.zshrc`. It never installs a
harness. Without a working route for a seat, report that seat unavailable with
the reason `new`, `round` or the doctor printed; never invent a panelist's
answer, stance or vote.

`claude` and `codex` run on subscriptions only (`scripts/subscriptions.py`):
every call, login check and `codex debug models` discovery gets the caller's
environment minus every provider, billing and session variable (API keys,
`*_BASE_URL`, Bedrock/Vertex switches, every `LOR_*`), keeping only
`CLAUDE_CONFIG_DIR`/`CODEX_HOME`. Before each call and each discovery `claude
auth status` must exit 0 and show an active `claude.ai` login on the
first-party API, and `codex login status` must exit 0 and say `Logged in using
ChatGPT`; anything else makes the route unavailable, never billed another way.
Codex runs with `forced_login_method="chatgpt"` and `model_provider="openai"`,
and is refused when `$CODEX_HOME/config.toml` (default `~/.codex`), read as
TOML, sets another `model_provider` or an `openai_base_url` or
`chatgpt_base_url` at top level or in the active `profile`, or does not parse. Claude gets `--tools` and `--allowedTools` with the same
list, so a saved profile permission cannot add a tool such as Write.

On a constrained host, a Slurm login node (any of sbatch, squeue or scancel on
PATH outside a job) or an interactive `sh_agent` allocation (or a pty allocation
inside a Lor session), those calls, the doctor's probes and discovery run as
Slurm jobs (`scripts/conclave_slurm.py`, the same
placement and cleanup as brood-review-gate): `sbatch --parsable --export=NONE
--no-requeue`, job name `brood-conclave-*`, from a private 0700 staging
directory under `$XDG_STATE_HOME/brood-conclave/slurm-seats` (or
`BROOD_CONCLAVE_SLURM_STAGE_DIR`), and the command under `env -i` with only
HOME, USER, PATH, LANG, LC_ALL and a node-local TMPDIR. The compute node checks
the subscription login and that the seat's working directory and every audit
read path are visible before the CLI starts (Claude's check reads top-level JSON
keys with `python3`, so it must be on the compute PATH). Queue wait does not count against
the call timeout: it runs from the job's CLI start, the login preflight gets 60
s, and a job still queued after `BROOD_CONCLAVE_SLURM_QUEUE_SECONDS` (default
three times the timeout, at least 10 minutes) is cancelled. Each job has a
unique name (`brood-conclave-<seat>-<token>`), registered before sbatch runs:
the job is cancelled and its staging removed on success, failure, timeout,
interruption and SIGTERM, by name if sbatch has not yet printed its ID, and on
the cluster sbatch reports (`<id>;<cluster>`, or `--clusters`/`-M` in
`EXTRA_ARGS`, which may not set the job name, `--export`, `--requeue`,
`--parsable` or `--chdir`). A late answer whose node-side runtime exceeds the
timeout is refused; `--time` is the call timeout plus 6 minutes. A missing Slurm
tool, a failed submission, staging or preflight makes the route unavailable
with its reason; the CLI is never run on the constrained host instead. Ordinary hosts, batch jobs and other
interactive allocations run locally, and a conclave job never submits another.
Prerequisites: the board, the staging root, both CLIs and their subscription
logins must be visible from compute nodes (a shared filesystem). Settings:
`BROOD_CONCLAVE_SLURM=off|force|auto` and `BROOD_CONCLAVE_SLURM_{PARTITION,
ACCOUNT,QOS,CPUS,MEM,TIME,QUEUE_SECONDS,EXTRA_ARGS}`; without a partition, an interactive
default partition's `<name>_batch` sibling is chosen when listed `up`.

## 1. Roster

`conclave resolve` picks the top model per family from the live OpenRouter
catalog plus what codex and agy list natively, and maps each to its harness
routes. Show the owner the roster in one line per seat. Say explicitly when
the output says `CHANGED`, `NEW_LINE`, `NATIVE`, a native note, or
`unranked new lines`: those are the moments a new flagship (Gemini Carbon,
Opus 6, GPT-7 Astra) appears. The rules live in `families.json`:

- each family lists product `lines`, best first; the newest version of the
  first listed line wins, so a new version inside a line needs no edit;
- an unknown line released after the current pick and priced at least
  `adopt_ratio` (0.5) of it is adopted automatically and flagged `NEW_LINE`;
  add it to `lines` afterwards so the choice is explicit;
- `pin` overrides everything (an OpenRouter-style id, even one only a native
  harness lists);
- a family whose `default_route` is `codex` takes the newest model of its lines
  that `codex debug models` lists on the ChatGPT subscription, flagged
  `SUBSCRIPTION` when OpenRouter's pick is newer (a subscription that refused
  Astra 6.3 listed 6.2 as its highest, and 6.2 ran). If codex lists no model of
  those lines, the seat is unavailable. Only the codex route takes that model:
  the seat's Lor and OpenRouter routes keep the OpenRouter flagship, so an
  explicit `--lor` runs (and records) the model Lor serves, and mixed runs
  (and records) the one codex lists. `claude` lists no models, so the
  anthropic seat keeps the catalog pick and an unsupported id is refused, not
  replaced.

Effort is `high` by default (`families.json` `effort`, lowered from `xhigh`
by the owner's quota decision of 2026-12-14), clamped down only where the
model's ceiling is lower. `--effort xhigh` (or `max`) on `new`, `round` or
`ratify` raises it explicitly; say what the model's ceiling clamps it to. A
board records its effort when created and keeps it, so a board created at
`xhigh` stays at `xhigh`. A new board and `doctor` take the default from
`families.json`, never from the cached roster, so a roster resolved under the
old default cannot make a new board `xhigh`.

## 2. Routes and web search

Every route runs with web search on; a route without search is not a route.
Routing (`scripts/routes.py`) is mixed by default, on new and existing boards:

| family | default route | other routes (`--route`; agy also `--no-lor`) | search |
|---|---|---|---|
| openai | codex (ChatGPT subscription) | pi, opencode, opencode-direct, lor | `codex --search`; OpenRouter `:online`; opencode Exa `websearch` |
| google | lor | agy, pi, opencode | `lor web search`; Google grounding; `:online`; Exa |
| anthropic | claude (Claude subscription) | opencode-direct, pi, opencode, lor | `--tools`/`--allowedTools WebSearch,WebFetch` (plus `Read` for figures and audit files); `:online`; Exa |
| meta | lor | pi, opencode | `lor web search`; `:online`; Exa |

Each seat runs exactly one route. When that route is missing (CLI not
installed, no qualifying model in codex's inventory, no Lor session, a cached
roster without it) or exits non-zero, times out, answers too briefly or is
refused, the seat is reported `UNAVAILABLE` or `FAILED` with the reason and
stays on the board (a quorum counts it missing). It is never moved to Lor, a
paid API or another provider; its `.meta.json` records the one attempt, its
`harness`, `route_model` and `effort` (also when it failed), and `routing`
(mode and why). Precedence, highest first:

1. `--route SEAT=HARNESS` on this command: only that harness for that seat
   (pi, opencode and opencode-direct are paid; say so).
2. `--lor` on this command: every seat as a Lor subagent (`lor` on PATH and
   `LOR_SESSION_ID` required, unless `--route` moves every selected seat
   off Lor). Never stored: pass it to each command.
3. `--no-lor` on this command, or a stored no-Lor constraint: board.json
   `"routing": "no-lor"` (written by `new --no-lor`), a legacy board's
   `"lor": false`, `CONCLAVE_LOR=0`, or `"lor": false` in families.json.
   Each seat runs only its family's first non-paid, non-Lor route: claude and
   codex seats stay on their subscriptions, google runs agy. A paid API route
   (pi, opencode, opencode-direct) is never chosen implicitly, so meta, or
   google when agy is not installed or not planned, is `UNAVAILABLE` with zero
   paid calls; opt in per seat with `--route meta=pi`. A route the doctor
   failed is still the one route: it is attempted and its failure reported.
4. Mixed.

A stored `"lor": true` (boards created before mixed routing, `CONCLAVE_LOR=1`,
an old families.json) runs mixed: the old default wrote it on every board, so
it is not a choice. An old board whose openai seat has no codex route (codex
did not list its model) reports that seat unavailable: rerun it with `--route
openai=lor` to keep the board's model on Lor, or start a new board.

A `lor` seat runs as a Lor subagent on the Lor router with the caller's
sandbox tools (shell, file tools) and `lor web search` / `lor web fetch`.
Each runs fresh in its own `work/<seat>` working directory (isolated
from other panelists' files on the board) and reads attached figures and other
attachments directly. Its model ids can differ from OpenRouter's: `lor model
list` is matched automatically, dots become dashes, and `lor_ids` in
`families.json` maps the rest; the id that worked is kept in `lor_ids.json` in
the state directory. Each seat's `work/<seat>/session.json` (and `.meta.json`)
records its Lor session and cost in USD. A Lor moderator also receives each
seat's final message as a subagent report; ignore those and read the board.

`conclave doctor` proves routes before you rely on it: it asks each route for
the latest release tag of a GitHub repo, a fact newer than any model's
training data, and passes a route only if the answer matches the real tag.
Without `--harness` it probes the one route each seat runs in the current mode
and prints `UNAVAILABLE` seats; `--harness` probes the named harnesses. Run it
when the roster changes and at least weekly. Exit 3 means some seat has no working route: tell
the owner which, and why (the doctor's detail line), before going on. OpenRouter
seats can fail on the owner's ZDR privacy setting (Muse has before, and Fable
always does); that is the owner's setting to change, and `opencode-direct` avoids
OpenRouter where a direct key exists. A harness older than the model also
fails fast: "Claude Code 2.1.274 does not support this model" meant the
Homebrew cask was behind (`brew upgrade --cask claude-code`; on a native
install, `claude update`). Updating a harness changes the owner's machine, so
say so when you do it.

## 3. Brief

Write `brief.md` yourself, then confirm the question with the owner if it is
strategic and not fully specified. A good brief:

- asks one question that has an answer, and demands one decisive answer per
  seat rather than an option list;
- carries every fact the seats need (they see nothing else), including
  numbers that exist only in figures, transcribed neutrally;
- states constraints and what is off the table;
- never contains your own view or a draft answer.

Figures go in with `--attach`. lor, codex, pi, opencode and claude receive
them (lor also receives non-image attachments); agy cannot read files
headless, so if figures matter and you are running with `--no-lor`, add
`--route google=pi` to each `round`.

## 4. Round 0, blind

```
conclave new <board-dir> --brief brief.md [--attach fig*.png] [--no-lor]
conclave round <board-dir> 0
```

Boards are plain folders; put them next to the work (for example
`./conclave/<date>-<slug>`). Each seat posts markdown plus a JSON block of
claims with 0 to 100 confidences. The slowest seat, Astra with search, took 15
to 30 minutes at the former `xhigh` default. A failed seat can be rerun alone with
`--seats <seat>`; seats that already posted are skipped unless `--force`.

## 5. Cruxes

`conclave digest <board-dir> 0` prints every seat's bottom line and claims
with real names (for you only). Write `r1-cruxes.json`:

```json
{"round": 1, "cruxes": [
  {"id": "C1", "statement": "A declarative claim, as one side would put it.",
   "for": ["openai", "meta"], "against": ["google"], "uncertain": ["anthropic"],
   "note": "optional neutral context"}]}
```

- 2 to 6 cruxes, each a real, load-bearing split: a claim that, if it went
  the other way, would change some seat's bottom line;
- one statement per crux, written so "agree" and "disagree" are both
  defensible; no loaded wording, no compound claims;
- skip disagreements over trivia, wording or things one web search settles
  (check those yourself and put the fact in `note`);
- if all seats agree on everything, say so to the owner and go to step 7.

## 6. Cross-examination

```
conclave round <board-dir> 1
conclave status <board-dir>
conclave cruxes <board-dir>        # writes r2-cruxes.json from open cruxes
conclave round <board-dir> 2
```

Each seat sees the cruxes, its own last answer, and the others' answers as
Panelist A/B/C, shuffled per reader and scrubbed of self-identification. It
must take a stance on every crux and may change only by naming the argument
that moved it. One seat per round, in rotation, also plays devil's advocate
against the majority, while keeping its honest positions in the JSON.
Cross-examination rounds take as long as round 0 or longer, because seats
re-check the facts each crux turns on (about 9 minutes even at low effort in
the first smoke test).

`status` prints the stance table and the stop rule: stop when every crux is
settled, when a round changes no position, or at `max_rounds` (3). Between
rounds, edit the file `cruxes` wrote:

- add a crux a seat raised under "New crux" if it is load-bearing;
- reword an open crux when the seats' reasons show they split on the
  wording rather than the substance (keep its id, say so in `note`). In the
  first smoke test, "unique filenames need no locking" split 2-2 only
  because two seats added "with temp-file-and-rename" and two read it
  without; the sharpened statement is the real crux;
- never drop an open crux, and never reword one toward your own view.

## 7. Statement and ratification

Draft `statement.md` from the posts alone:

1. the panel's answer, where it agrees (with how many seats, at what
   confidence);
2. majority positions with each dissent stated as strongly as its holder put
   it ("one panelist holds ..."), anonymous;
3. open cruxes with what evidence would settle each;
4. nothing the panel did not say.

```
conclave ratify <board-dir>
```

Every seat votes approve, approve_with_reservations or object, with edits.
If anyone objects, apply the edits that do not misstate other seats and
ratify once more; record what is still objected to as dissent. Two passes at
most.

## 8. Report

`conclave export <board-dir>` writes `transcript.md` with real model names.
Give the owner: the roster line (model, route actually used, effort, from each
post's `.meta.json`; say which seats were unavailable or failed, and why), the
statement, the vote tally, and the board path. Name the
seats in the report; anonymity is for the seats, not for the owner.

## Code-audit mode

`conclave new <board> --brief brief.md --mode code-audit --repo PATH [--ref REF]
[--focus PATH ...]` audits a finished codebase for critical bugs only (likely to
change reported results). The brief carries the claims, headline numbers and
claim-to-code pointers. `new` refuses a dirty repo or a board inside it, pins commit
and tree, writes every tracked blob into `snapshot/` from the object store (never
`git archive`) with `manifest.json`, `repo-manifest.md` and a hidden read challenge,
and refuses blind routes (agy, pi). In code-audit and phase-audit `round` and
`ratify`, claude gets only `Read,WebSearch,WebFetch` with `--add-dir` for the
snapshot (the board directory itself is not added; `repo-manifest.md` is copied
into the seat's working directory), and codex runs `-s read-only`; both packets
list those read-only paths at every stage. The read challenge, not the
invocation, is the evidence that a seat read the snapshot.

Around every `round` and `ratify` the snapshot must match the manifest and the repo
keep its pinned HEAD and a clean worktree, else exit 4 and an `incomplete` verdict
(detection, not sandboxing). `digest <board> 0` prints `FAST_PATH_ELIGIBLE` only when
all (at least 4) seats passed, covered every in-scope file and found nothing; then
skip to `statement.md` and `ratify`. Otherwise every finding (`<seat>:<id>`, or
`r<k>:<seat>:<id>` from round k's `new_findings`) goes into `origin_finding_ids` of a
crux (with `location`, `mechanism`, `result_impact`) in a later `r<m>-cruxes.json`
and the panel votes on it in round m; there is no moderator dismissal, and a finding
in no voted crux keeps the verdict `incomplete`. `tally`, `export` and `verdict <board>` write
`audit-verdict.json` from board files: `incomplete`, then `critical_bugs_found` (3 of
4 agree), `unresolved_dispute`, `clean`; `verdict --verify` rechecks it. Reproduce
confirmed bugs before fixing; `clean` is not proof of no bugs.

## Phase-audit mode

Run before promoting a phase's `findings.json`, starting the next phase, or writing it up:
`conclave new <board> --brief brief.md --mode phase-audit --phase-id ID --spec PLAN.md
--repo PATH --manifest phase.json [--plan plan.json] [--ref REF] [--verify-large-digests]`. The manifest
(`schema_version` 1) lists `receipts` (`{run_id, path}` to promoted `verification.json` files with a
`provenance` block) and `promoted_artifacts` (`{role, path, source_run_id?}`). `snapshot/` holds
`spec/`, `executed_scripts/` (copied from the path that ran), `receipts/`, `artifacts/`, `repo/`
(clean git blobs at `--ref`), `repo_commits/<commit[:12]>/` (for each other `git_commit` a committed
run executed, the tracked files whose blob differs from `repo/`) and `provenance_index.json`. Files
over 2 MiB are never copied and never hashed unless `--verify-large-digests` (compute nodes only):
`receipt_attested` is fine, `declared_only` keeps the verdict `incomplete`, as do unhashed committed
git blobs over 2 MiB, tracked files over 2 MiB left out of `repo/` or `repo_commits/` (narrow
`--focus`), receipt files absent on this host (`MISSING_IO_FILE`) and a run `git_commit` absent
from the clone. A declared size or digest is still checked when the other is missing.
The manifest (at most 16 MiB) is always hashed. Seats answer
a multi-stratum read challenge and all six checklist items with evidence citations (`path:line`,
snapshot or JSON path, digest, or `name=count`); every cited path, and its line range, must exist in
the snapshot: a stratum-qualified path (`spec/`, `repo/`, ...) exactly, a bare `path:line` (any
extension or none, e.g. `Makefile:1`) as the tail of a snapshot path. Deterministic hard-fails (script, git-blob, lineage, binary, count, phase-id
mismatches) force at least `hold_rework`; seats cannot outvote them. `verdict` / `verify-verdict`
write and recheck `phase-audit-verdict.json`: `incomplete` > `hold_rework` > `unresolved_dispute` >
`pass`, with hard-fails and confirmed bugs listed even when `incomplete` wins.

## Confidential material

Claude Code's auto-mode classifier may block sending an unpublished
manuscript to outside providers. Do not work around it. Prepare the board,
then give the owner the exact `conclave round ...` command to run in their
own terminal, and read the posts when they say it finished. `round --dry-run`
writes the packets and prints the commands without running them.
`ratify` has no dry run.

The classifier also blocks briefs that carry unpublished results (it did on
the first naming board, 2026-11-01). The owner can lift this for conclave.py by
running `scripts/allow.py` themselves, which adds
`Bash(python3 .../conclave.py:*)` allow rules for this installed copy to
`~/.claude/settings.json`. Never run it for them: it changes their permission
settings. Once the rules are in, call conclave.py by the absolute path
`allow.py` printed (the expanded `$BROOD_CONCLAVE_DIR/scripts/conclave.py`),
so the command matches the rule's prefix.

## Files

- `families.json`: lines, adoption rule, routes, effort, round limit
- `scripts/conclave.py`: all commands; standard library only; no model ids
- `scripts/routes.py`: routing modes and the one route each seat runs
- `scripts/allow.py`: adds (or `--remove`s) the allow rules for conclave.py;
  the owner runs it, never the moderator
- `templates/`: the round-0, cross-examination, devil's-advocate and
  ratification prompts
- `scripts/audit.py`, `templates/audit_*.md`: code-audit mode
- `scripts/phase_audit.py`, `templates/phase_audit_*.md`: phase-audit mode
- state: `${XDG_STATE_HOME:-~/.local/state}/brood-conclave/` (`roster.json`,
  `doctor.json`, `lor_ids.json`), falling back to legacy `hanig-conclave/`
- board: `brief.md`, `board.json`, `roster.json`, `r<k>/` (posts, meta,
  packets, logs, labels), `r<k>-cruxes.json`, `statement.md`, `votes/p<n>/`,
  `transcript.md`
