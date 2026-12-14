"""Scoped continuation edges: static shape, and live admission before any
dispatch, retry, recovery or resume (`launch_problem`, under the lease).
Missing, stale or reset state fails closed; nothing here mutates state.
"""

from pathlib import Path

import swarm_code_launch as SCL
import swarm_evidence as SE
import swarm_preflight as SP
import swarm_provider_stops as SPS
import swarm_state as SS
import unit as U
import worktree as W
from swarm_types import PlanError

QUIESCENT = ("READY_FOR_PR", "DONE", "SUPERSEDED")
RECOVERY = ("For recovery, ratify a plan change that removes or re-points "
            "the continuation, or abandon the successor.")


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
            if old.get(field) != u.get(field):
                raise PlanError(prefix + f" but declares a different {field}; "
                                "a continuation must be the same code line")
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
    if (SS._occupies_live_resources(pu, us) or SPS.retained(us, attempt_dir)
            or us.get("bind_pending") or us.get("launch_recovery_pending")
            or us.get("launch_recovery_problem")
            or us.get("host_judgment")):
        return f"predecessor {pred!r} has live, retained or unresolved resources"
    return None


def launch_problem(units, state, uid):
    """Why no work may be submitted for `uid` now (units: id -> unit)."""
    u = units.get(uid) or {}
    # Only scoped code units can be continued; others skip the O(n) scan.
    heirs = sorted(x for x, v in units.items()
                   if (_edge(v) or {}).get("unit") == uid
                   ) if u.get("kind") == "code" and u.get("write_scopes") else []
    if heirs:
        return (f"{uid!r} is continued by {', '.join(map(repr, heirs))}; a "
                f"continued predecessor is never relaunched. " + RECOVERY)
    edge = _edge(u)
    us = (state.get("units") or {}).get(uid) or {}
    attempt_dir = us.get("attempt_dir")
    intents = us.get("attempt_launch_intents") or {}
    # Every recorded attempt, even after a retry cleared attempt_dir: an
    # attempted edge cannot be dropped or re-pointed by a later ratification.
    pins = [(a, i.get("continues") if isinstance(i, dict) else None)
            for a, i in intents.items()]
    if attempt_dir and Path(attempt_dir).name not in intents:
        pins.append((Path(attempt_dir).name, None))
    for attempt, pinned in pins:
        if pinned != u.get("continues"):
            return (f"{uid!r} attempt {attempt!r} was launched "
                    f"with continuation {pinned!r}, but the plan now declares "
                    f"{u.get('continues')!r}. " + RECOVERY)
    if edge is None:
        return None
    seen = {uid}
    while edge is not None:
        pred = edge.get("unit")
        if pred in seen:
            return f"continuation cycle through {pred!r}. " + RECOVERY
        seen.add(pred)
        problem = ancestor_problem(state, pred, units.get(pred),
                                   edge.get("attempt"))
        if problem:
            return (f"{uid!r} continuation is not admissible: {problem}. "
                    + RECOVERY)
        edge = _edge(units.get(pred))
    return None
