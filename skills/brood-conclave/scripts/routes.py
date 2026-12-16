"""Which one route each conclave seat runs. Standard library only.

The default is mixed: every family runs on its families.json `default_route`
(anthropic on the subscription `claude` CLI, openai on subscription `codex`,
google and meta as Lor subagents). Precedence, highest first:

1. `--route SEAT=HARNESS` on the current command: that harness, for that seat.
2. `--lor` on the current command: every seat as a Lor subagent. Never stored.
3. `--no-lor` on the current command.
4. A stored no-Lor constraint: board.json `"routing": "no-lor"` (or a legacy
   board's `"lor": false`), `CONCLAVE_LOR=0`, or `"lor": false` in families.json.
5. Mixed.

A stored `"lor": true` (a legacy board, `CONCLAVE_LOR=1`, families.json) is not
an opt-in: the old default wrote it on every board, so it cannot be told from a
deliberate choice, and it must not move a subscription seat onto paid calls.
Under no-Lor a seat runs only its family's first non-paid, non-Lor harness
(claude, codex, agy): a subscription seat its CLI, google agy. A paid API
harness (PAID) runs only by `--route`, so meta under no-Lor, or google when agy
is missing, is unavailable. A seat runs exactly one route: a failure or refusal
is reported, never retried on another route.
"""

import os

MIXED, ALL_LOR, NO_LOR = "mixed", "lor", "no-lor"
LOR = "lor"
SUBSCRIPTION = ("claude", "codex")
PAID = ("pi", "opencode", "opencode-direct")
DEFAULTS = SUBSCRIPTION + (LOR,)
FALSY = {"0", "false", "no", "off"}


def mode(flag, board_meta=None, config=None, environ=None):
    """(mode, why) for one command; see the module docstring."""
    if flag is True:
        return ALL_LOR, "--lor on this command"
    if flag is False:
        return NO_LOR, "--no-lor on this command"
    meta = board_meta if isinstance(board_meta, dict) else {}
    if meta.get("routing") == NO_LOR or ("lor" in meta and not meta["lor"]):
        return NO_LOR, "the board's stored no-Lor constraint"
    env = os.environ if environ is None else environ
    raw = (env.get("CONCLAVE_LOR") or "").strip().lower()
    if raw in FALSY:
        return NO_LOR, "CONCLAVE_LOR=%s" % raw
    if isinstance(config, dict) and "lor" in config and not config["lor"]:
        return NO_LOR, "families.json lor=false"
    return MIXED, "mixed default"


def _family(seat_key, config):
    family = ((config or {}).get("families") or {}).get(seat_key)
    return family if isinstance(family, dict) else None


def default_harness(seat_key, seat, config):
    """The family's mixed-mode harness: claude, codex or lor, else None. A seat
    families.json does not name keeps its first stored such route."""
    family = _family(seat_key, config)
    if family is not None:
        harness = family.get("default_route")
        return harness if harness in DEFAULTS else None
    return next((r.get("harness") for r in (seat or {}).get("routes") or []
                 if isinstance(r, dict) and r.get("harness") in DEFAULTS), None)


def harnesses(seat_key, seat, run_mode, config, prefer=None):
    """(candidate harnesses, why): the caller runs one of them, never two."""
    if prefer:
        return [prefer], "--route %s=%s on this command" % (seat_key, prefer)
    if run_mode == ALL_LOR:
        return [LOR], "--lor on this command"
    default = default_harness(seat_key, seat, config)
    if run_mode == MIXED:
        return ([default] if default else []), "mixed default"
    if default in SUBSCRIPTION:
        return [default], "no-Lor; a subscription seat stays on its CLI"
    family = _family(seat_key, config)
    if family is not None:
        chain = family.get("routes") or []
    else:
        chain = [r.get("harness") for r in (seat or {}).get("routes") or []
                 if isinstance(r, dict)]
    free = [h for h in chain if h and h != LOR and h not in PAID]
    return free[:1], "no-Lor; paid API routes run only with --route"


def stored_mode(run_mode):
    """What board.json records: a no-Lor constraint, never a --lor opt-in."""
    return NO_LOR if run_mode == NO_LOR else MIXED
