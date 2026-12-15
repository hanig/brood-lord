"""Scoped continuation edges: static shape, and live admission before any
dispatch, retry, recovery or resume (`launch_problem`, under the lease).
Missing, stale or reset state fails closed; nothing here mutates state.
"""

from pathlib import Path

import swarm_code_launch as SCL
import swarm_evidence as SE
import swarm_plan_rules as SPR
import swarm_preflight as SP
import swarm_provider_stops as SPS
import swarm_state as SS
import unit as U
import worktree as W
from swarm_types import PlanError

QUIESCENT = ("READY_FOR_PR", "DONE", "SUPERSEDED")
RESOLVED = ("DONE", "SUPERSEDED", "ABANDONED", "FAILED", "FAILED_EVIDENCE")
PENDING = ("bind_pending", "launch_recovery_pending", "launch_recovery_problem",
           "host_judgment")
UNATTEMPTED = ("For recovery, ratify a plan change that removes or re-points "
               "the never-attempted continuation, or abandon the successor.")
ATTEMPTED = ("The continuation has launched: restore its recorded continues "
             "binding in the plan, let its live work resolve, or use the "
             "operator process (swarm.py abandon or supersede); never edit "
             "recorded pins.")


def declared_continues(u):
    """Shape of optional {unit, attempt}; orders writers, never completion."""
    if "continues" not in u:
        return None
    edge = u["continues"]
    prefix = f"unit {u.get('id', '?')!r}: continues"
    if not isinstance(edge, dict) or set(edge) != {"unit", "attempt"}:
        raise PlanError(prefix + " must be an object with exactly unit and attempt")
    for field in ("unit", "attempt"):
        value = edge[field]
        if not isinstance(value, str) or not value or "\0" in value:
            raise PlanError(prefix + "." + field + " must be a non-empty string")
    if "/" in edge["attempt"] or edge["attempt"] in (".", ".."):
        raise PlanError(prefix + ".attempt must be an attempt id, not a path")
    if u.get("kind") != "code":
        raise PlanError(prefix + " is supported only for kind=code")
    scopes = u.get("write_scopes")
    if not isinstance(scopes, list) or not scopes:
        raise PlanError(prefix + " requires non-empty write_scopes")
    return edge


def continuation_edges(by_id):
    """Linear same-line code chains; returns {successor: predecessor}.

    Mixed needs/continues cycles are refused by the DAG check.
    """
    edges, successor = {}, {}
    for uid, u in by_id.items():
        edge = declared_continues(u)
        if edge is None:
            continue
        pred = edge["unit"]
        prefix = f"unit {uid!r}: continues {pred!r}"
        if pred == uid:
            raise PlanError(prefix + ", itself")
        if pred not in by_id:
            raise PlanError(prefix + ", which is not in the plan")
        old = by_id[pred]
        for field in ("kind", "repo", "execution_workspace", "target_branch",
                      "write_scopes"):
            a, b = old.get(field), u.get(field)
            if field == "write_scopes" and isinstance(a, list) and isinstance(b, list):
                # The same roots in any order; spellings and repeats still count.
                a, b = sorted(a, key=repr), sorted(b, key=repr)
            if a != b:
                raise PlanError(prefix + f" but declares a different {field}; "
                                "a continuation must copy the predecessor's "
                                "declaration spelling exactly")
        if pred in successor:
            raise PlanError(f"units {successor[pred]!r} and {uid!r} both "
                            f"continue {pred!r}; chains must be linear")
        successor[pred] = uid
        edges[uid] = pred
    return edges


def _edge(u):
    edge = (u or {}).get("continues")
    return edge if isinstance(edge, dict) else None


def ancestor_problem(state, pred, pu, attempt):
    """Why predecessor `pred` cannot authorize a successor writer, or None."""
    us = (state.get("units") or {}).get(pred)
    if not isinstance(us, dict) or pu is None:
        return f"predecessor {pred!r} has no coordinator state"
    attempt_dir = us.get("attempt_dir")
    latest = Path(attempt_dir).name if attempt_dir else None
    if latest != attempt:
        return f"predecessor {pred!r} latest attempt {latest!r} != pins {attempt!r}"
    if us.get("state") not in QUIESCENT:
        return f"predecessor {pred!r} is {us.get('state')!r}, not quiescent"
    intent = (us.get("attempt_launch_intents") or {}).get(attempt)
    problem = SCL._code_launch_intent_problem(intent, pu, attempt)
    if problem:
        return problem
    if intent.get("continues") != pu.get("continues"):
        return (f"predecessor {pred!r} was launched with continuation "
                f"{intent.get('continues')!r}, but the plan now declares "
                f"{pu.get('continues')!r}")
    facts = SS.trusted_launch_facts(state, pred, attempt)
    repo, err = SP._plan_workspace(pu)
    if err or {intent["repo"], (facts or {}).get("repo", repo)} != {repo}:
        return (f"predecessor {pred!r} attempt {attempt!r} was launched in "
                f"repo {intent['repo']!r}, not the plan's {repo or err!r}")
    head = SE.trusted_produced_head(state, pred, attempt_dir)
    if not head:
        return f"predecessor {pred!r} attempt {attempt!r} has no judged head"
    problem = W.validate_pinned_head(U.run, facts, head)
    if problem:
        return f"predecessor {pred!r} judged head: {problem}"
    if _held(pu, us):
        return f"predecessor {pred!r} has live, retained or unresolved resources"
    return None


def _held(u, us):
    return (SS._occupies_live_resources(u, us)
            or SPS.retained(us, us.get("attempt_dir"))
            or any(us.get(k) for k in PENDING))


def _rivals(units, sus, pins, uid, ancestors):
    """Unresolved recorded descendants of `uid`'s ancestors, through any
    number of resolved links and historical forks; the writer and its own
    ancestors are never their own rivals. Cycle-safe."""
    children = {}
    for s, p in pins:
        children.setdefault(p, set()).add(s)
    todo, seen, out = list(ancestors), {uid, *ancestors}, set()
    while todo:
        for s in children.get(todo.pop(), ()):
            if s not in seen:
                seen.add(s)
                todo.append(s)
                us = sus.get(s)
                if (not isinstance(us, dict) or us.get("state") not in RESOLVED
                        or _held(units.get(s) or {}, us)):
                    out.add(s)
    return sorted(out)


def _recorded_pins(state):
    """(unit, pin) for every recorded launch intent carrying an edge; an
    unreadable pin is (unit, None). Recorded pins outlive plan edits."""
    out = []
    for sid, sus in (state.get("units") or {}).items():
        intents = sus.get("attempt_launch_intents") if isinstance(sus, dict) else None
        if intents is not None and not isinstance(intents, dict):
            out.append((sid, None))
            continue
        for intent in (intents or {}).values():
            if not isinstance(intent, dict) or "continues" not in intent:
                continue
            pin = intent["continues"]
            ok = isinstance(pin, dict) and isinstance(pin.get("unit"), str)
            out.append((sid, pin["unit"] if ok else None))
    return out


def _frozen_scopes(us):
    """write_scopes frozen on the recorded attempts that may still write: the
    current attempt (named by attempt_dir, its recorded intent froze roots,
    no pending recovery) plus any old attempt with a retained provider stop;
    otherwise every recorded attempt. [] when none were recorded (unscoped,
    or launched before scopes were frozen: nothing is inferred), None when
    unreadable (overlaps everything)."""
    if not isinstance(us, dict):
        return []
    intents = us.get("attempt_launch_intents")
    if intents is not None and not isinstance(intents, dict):
        return None
    intents, cur = intents or {}, us.get("attempt_dir")
    cur = Path(cur).name if isinstance(cur, str) and cur else None
    keys = list(intents)
    stops = us.get("attempt_provider_stops")
    if (isinstance(intents.get(cur), dict) and "write_scopes" in intents[cur]
            and not any(us.get(k) for k in PENDING)
            and (stops is None or isinstance(stops, dict))):
        keys = [cur] + [a for a in (stops or {})
                        if a != cur and a in intents and SPS.retained(us, a)]
    out = []
    for intent in (intents[a] for a in keys):
        if isinstance(intent, dict) and "write_scopes" in intent:
            scopes = intent["write_scopes"]
            if (not isinstance(scopes, list) or not scopes
                    or not all(isinstance(s, str) for s in scopes)):
                return None
            out.extend(scopes)
    return out


def _scope_problem(units, sus, uid, ancestors):
    """Single writer by scope, not lineage: any recorded writer whose frozen
    roots overlap `uid`'s plan or own frozen roots blocks until resolved,
    planned or not. Self and plan-chain ancestors (validated quiescent by
    ancestor_problem) are exempt."""
    u = units.get(uid) or {}
    own = _frozen_scopes(sus.get(uid))
    if own is None:
        return f"{uid!r} has unreadable recorded write_scopes"
    mine = own + (u["write_scopes"] if isinstance(u.get("write_scopes"), list) else [])
    if not mine:
        return None
    for s in sorted(set(sus) - {uid, *ancestors}):
        theirs = _frozen_scopes(sus[s])
        if theirs == [] or (sus[s].get("state") in RESOLVED
                            and not _held(units.get(s) or {}, sus[s])):
            continue
        if theirs is None or any(SPR._scopes_overlap(a, b)
                                 for a in mine for b in theirs):
            return (f"{uid!r} write scopes overlap recorded writer {s!r}, "
                    f"which is {sus[s].get('state')!r} or holds resources; "
                    "wait for it to resolve or use the operator process "
                    "(swarm.py abandon or supersede)")
    return None


def launch_problem(units, state, uid):
    """Why no work may be submitted for `uid` now (units: id -> unit)."""
    u = units.get(uid) or {}
    sus = state.get("units") or {}
    pins = _recorded_pins(state)
    pinned = sorted({s for s, p in pins if s != uid and p in (uid, None)})
    heirs = sorted({x for x, v in units.items()
                    if (_edge(v) or {}).get("unit") == uid} | set(pinned))
    if heirs:
        return (f"{uid!r} is continued by {', '.join(map(repr, heirs))}; a "
                f"continued predecessor is never relaunched. "
                + (ATTEMPTED if pinned else UNATTEMPTED))
    edge = _edge(u)
    us = sus.get(uid) or {}
    attempt_dir = us.get("attempt_dir")
    intents = us.get("attempt_launch_intents") or {}
    # Every recorded attempt, even after a retry cleared attempt_dir: an
    # attempted edge cannot be dropped or re-pointed by a later ratification.
    own = [(a, i.get("continues") if isinstance(i, dict) else None)
           for a, i in intents.items()]
    if attempt_dir and Path(attempt_dir).name not in intents:
        own.append((Path(attempt_dir).name, None))
    for attempt, pin in own:
        if pin != u.get("continues"):
            return (f"{uid!r} attempt {attempt!r} was launched "
                    f"with continuation {pin!r}, but the plan now declares "
                    f"{u.get('continues')!r}. " + ATTEMPTED)
    ancestors, e = [], edge
    while e is not None and e.get("unit") not in (uid, *ancestors):
        ancestors.append(e.get("unit"))
        e = _edge(units.get(e.get("unit")))
    problem = _scope_problem(units, sus, uid, ancestors)
    if problem:
        return problem
    if edge is None:
        return None
    recovery = ATTEMPTED if own else UNATTEMPTED
    # Any recorded descendant of an ancestor keeps its place until its work
    # resolves, whatever the plan now says.
    rivals = _rivals(units, sus, pins, uid, ancestors)
    if rivals:
        return (f"{uid!r} cannot continue {edge.get('unit')!r}: recorded "
                f"successor {', '.join(map(repr, rivals))} is unresolved. "
                + recovery)
    seen = {uid}
    while edge is not None:
        pred = edge.get("unit")
        if pred in seen:
            return f"continuation cycle through {pred!r}. " + recovery
        seen.add(pred)
        problem = ancestor_problem(state, pred, units.get(pred),
                                   edge.get("attempt"))
        if problem:
            return (f"{uid!r} continuation is not admissible: {problem}. "
                    + recovery)
        edge = _edge(units.get(pred))
    return None
