"""Live admission for plan-ratified scoped continuation edges.

Static validation (`continuation_edges`) only proves the
plan's shape; it cannot read attempts. Before any dispatch, retry, recovery
submit or resume, the coordinator calls `launch_problem` under its lease:

- a unit that another unit continues is never relaunched, so the successor's
  write ordering cannot be undone from the predecessor's side;
- a continuation is admitted only while every ancestor's pinned attempt is
  still its latest one, has a valid coordinator launch intent and judged
  head, is READY_FOR_PR, DONE or SUPERSEDED, and holds no live, retained or
  unresolved resources;
- an existing attempt resumes or is recovered only under the edge it was
  launched with.

Missing, stale or reset state fails closed. Nothing here mutates state.
"""

from pathlib import Path

import swarm_code_launch as SCL
import swarm_evidence as SE
import swarm_provider_stops as SPS
import swarm_state as SS
from swarm_types import PlanError

QUIESCENT = ("READY_FOR_PR", "DONE", "SUPERSEDED")
RECOVERY = ("For recovery, ratify a plan change that removes or re-points "
            "the continuation, or abandon the successor.")


def declared_continues(u):
    """Validate an optional scoped-continuation edge {unit, attempt}.

    The edge orders overlapping writers only. It is not a completion
    dependency: `needs` keeps meaning DONE, and launch admission re-checks the
    pinned predecessor attempt against live coordinator state.
    """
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
        raise PlanError(prefix + " requires non-empty write_scopes; an "
                        "unscoped continuation needs no write ordering")
    return edge


def continuation_edges(by_id):
    """Relational checks for `continues`; returns {successor: predecessor}.

    Chains must be linear (one successor per predecessor) between code peers
    declaring the same repository, target and exact write_scopes. Cycles,
    including ones mixed with `needs`, are refused by the DAG check.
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
                            f"continue {pred!r}; continuation chains must be "
                            "linear, so sibling writers still need disjoint "
                            "scopes or 'needs'")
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
        return (f"predecessor {pred!r} latest attempt is {latest!r}, but the "
                f"continuation pins {attempt!r}")
    if us.get("state") not in QUIESCENT:
        return (f"predecessor {pred!r} attempt {attempt!r} is "
                f"{us.get('state')!r}, not one of {', '.join(QUIESCENT)}")
    problem = SCL._code_launch_intent_problem(
        (us.get("attempt_launch_intents") or {}).get(attempt), pu, attempt)
    if problem:
        return problem
    if not SE.trusted_produced_head(state, pred, attempt_dir):
        return f"predecessor {pred!r} attempt {attempt!r} has no judged head"
    if (SS._occupies_live_resources(pu, us) or SPS.retained(us, attempt_dir)
            or us.get("bind_pending") or us.get("launch_recovery_pending")
            or us.get("launch_recovery_problem")
            or us.get("host_judgment")):
        return (f"predecessor {pred!r} attempt {attempt!r} still holds live, "
                f"retained or unresolved resources")
    return None


def launch_problem(units, state, uid):
    """Why the coordinator must not submit work for `uid` now, or None.

    `units` maps every plan unit id to its declaration.
    """
    u = units.get(uid)
    heirs = sorted(x for x, v in units.items()
                   if (_edge(v) or {}).get("unit") == uid)
    if heirs:
        return (f"{uid!r} is continued by {', '.join(map(repr, heirs))}; a "
                f"continued predecessor is never relaunched. " + RECOVERY)
    edge = _edge(u)
    us = (state.get("units") or {}).get(uid) or {}
    attempt_dir = us.get("attempt_dir")
    if attempt_dir:
        # Also when the plan dropped the edge: an existing attempt resumes
        # only under the edge it was admitted with.
        intent = (us.get("attempt_launch_intents") or {}).get(
            Path(attempt_dir).name)
        pinned = intent.get("continues") if isinstance(intent, dict) else None
        if pinned != (u or {}).get("continues"):
            return (f"{uid!r} attempt {Path(attempt_dir).name!r} was launched "
                    f"with continuation {pinned!r}, but the plan now declares "
                    f"{(u or {}).get('continues')!r}. " + RECOVERY)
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
