#!/usr/bin/env python3
"""Evolutionary search coordinator: AIDE solution tree x MAP-Elites island archive.

State lives in one directory outside every Git worktree, serialized by flock:

  campaign.lock.json  write-once frozen config (schema brood_evolve_campaign.v1)
  nodes.jsonl         append-only SHA-256-chained ledger, one transaction per line
  nodes.state.json    [committed size, last line sha256]
  archive.json        projection rebuilt solely by replaying nodes.jsonl

Every command replays the ledger and recomputes each recorded outcome; a
divergence refuses. The chain detects accidental edits and torn writes, not a
same-UID writer. This program calls no model, network, scheduler or daemon.
Exit codes: 0 ok, 1 verify found problems, 2 refused, 3 budget exhausted.
"""
import argparse
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import evolve_policy as P  # noqa: E402

SCHEMA = "brood_evolve_campaign.v1"
ARCHIVE_SCHEMA = "brood_evolve_archive.v1"
LOCK, LEDGER, STATE, ARCHIVE = ("campaign.lock.json", "nodes.jsonl",
                                "nodes.state.json", "archive.json")
GENESIS = "0" * 64
NODE_REF = re.compile(r"\bn\d{4,}\b")
KNOWLEDGE_TAGS = ("machine", "harness", "closed", "bug")
SUBSYSTEM = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}\Z")
MAX_KNOWLEDGE_TEXT = 240
J = os.path.join


class Refusal(Exception):
    def __init__(self, message, code=2):
        Exception.__init__(self, message)
        self.code = code


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def _float(text):
    value = float(text)
    return value if math.isfinite(value) else text


def load_json(path):
    """Parse JSON; NaN, Infinity and overflowing floats stay strings, never numbers."""
    with open(path, "rb") as handle:
        return json.loads(handle.read().decode("utf-8"), parse_constant=str,
                          parse_float=_float)


def write_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    fd = os.open(os.path.dirname(path), os.O_RDONLY)
    try:
        os.fsync(fd)  # make the rename durable
    finally:
        os.close(fd)


def worktree_of(path):
    for cur in (os.path.abspath(path), os.path.realpath(path)):
        while not os.path.lexists(J(cur, ".git")):
            if os.path.dirname(cur) == cur:
                break
            cur = os.path.dirname(cur)
        else:
            return cur
    return None


# ---------------------------------------------------------------- projection
def new_state(cfg):
    return {"schema": ARCHIVE_SCHEMA, "head": None, "lock_sha256": None, "nodes": {},
            "islands": [{"members": [], "cells": {}} for _ in range(cfg["islands"]["count"])],
            "arms": {a["arm_id"]: [0, 0.0] for a in cfg["arms"]},
            "slots": {}, "gen": 0, "slots_issued": 0, "debug_planned": 0,
            "debug_children": {}, "evals_reserved": 0, "ordinary_spent": 0,
            "audit_units": 0, "clusters": {}, "hints": {}, "skeletons": {},
            "scored_total": 0, "scored_since_meta": 0, "migrated_at": 0, "migrations": 0,
            "meta": [], "intents": {}, "knowledge": [], "knowledge_next": 1}


def eligible_fitness(st):
    return {k: n["fitness"] for k, n in st["nodes"].items() if n["eligible"]}


def scratchpad_due(st, cfg):
    return st["scored_since_meta"] >= cfg["meta"]["cadence"]


def budget_exhausted(st, cfg):
    b = cfg["budgets"]
    return len(st["nodes"]) >= b["max_nodes"] or st["evals_reserved"] >= b["max_evals"]


def directives(st):
    if not st["meta"]:
        return None
    text = st["meta"][-1]["text"]
    return text[text.index(P.DIRECTIVES):]


def pull(st, arm, reward):
    stats = st["arms"][arm]
    stats[0] += 1
    stats[1] += reward


def h_campaign(st, cfg, inp):
    st["lock_sha256"] = inp["lock_sha256"]
    return {"lock_sha256": inp["lock_sha256"]}


def h_plan(st, cfg, inp):
    batch = inp["batch"]
    if isinstance(batch, bool) or not isinstance(batch, int) or not 1 <= batch <= 64:
        raise Refusal("--batch must be an integer in 1..64")
    due, nodes, gen = scratchpad_due(st, cfg), st["nodes"], st["gen"]
    out = {"gen": gen, "slots": [], "scratchpad_due": due, "directives": directives(st),
           "migration_due": st["scored_total"] - st["migrated_at"]
           >= cfg["islands"]["migration_interval"]}
    if budget_exhausted(st, cfg):
        return dict(out, status="BUDGET_EXHAUSTED")
    open_slots = sum(1 for s in st["slots"].values() if s["node_id"] is None)
    room = cfg["budgets"]["max_nodes"] - len(nodes) - open_slots
    z = P.zscores(eligible_fitness(st))
    offspring = {k: n["offspring_count"] for k, n in nodes.items()}
    enabled = [a for a in cfg["arms"] if a["enabled"]]
    stats = {k: tuple(v) for k, v in st["arms"].items()}
    taken, planned = set(), {}
    slices = {k: n["slice_scores"] for k, n in nodes.items() if n.get("slice_scores")}
    direction = cfg["objective"]["direction"]
    for k in range(min(batch, max(room, 0))):
        rng = P.rng_for(cfg["seed"], gen, k)
        island = st["slots_issued"] % len(st["islands"])
        debuggable = [nid for nid in sorted(nodes) if nid not in taken and P.debug_allowed(
            nodes[nid], cfg, st["debug_children"].get(nid, 0))]
        frac_ok = st["debug_planned"] + 1 <= cfg["debug"]["max_fraction"] * (st["slots_issued"] + 1)
        parent, how = None, None
        if debuggable and frac_ok and (due or rng.random() < cfg["debug"]["probability"]):
            parent, action, how = debuggable[int(rng.random() * len(debuggable))], "debug", "debug"
            island = nodes[parent]["island"]
        elif due:
            continue
        else:
            isl = st["islands"][island]
            pool = sorted(m for m in isl["members"] if nodes[m]["eligible"] and m not in taken)
            parent, how = P.select_parent(rng, pool, z, offspring,
                                          sorted(set(isl["cells"].values())), cfg["parent_selector"],
                                          slices, direction)
            action = "improve" if parent else "draft"
        insp, pair = [], None
        if action == "improve":
            peers = [m for m in st["islands"][island]["members"]
                     if nodes[m]["eligible"] and m != parent]
            insp = sorted(set(peers), key=lambda m: (-nodes[m]["fitness"], m))[:cfg["inspirations"]]
            if any(a["style"] == "merge" for a in enabled):
                pair = P.complementary_pair({m: nodes[m] for m in pool}, direction)
        try:
            arm = P.select_arm(enabled, stats, planned, cfg["arm_ucb_c"], insp, bool(pair))
        except ValueError as exc:
            raise Refusal(str(exc))
        merge = pair and [a["style"] for a in enabled if a["arm_id"] == arm][0] == "merge"
        if merge:  # Pareto-complementary parents: the fitter builds, the other is the partner
            parent, insp, how = pair[0], [pair[1]], "merge"
        sid = "g%ds%d" % (gen, k)
        slot = {"slot": sid, "action": action, "parent_id": parent, "island": island,
                "arm_id": arm, "route": [a["route"] for a in enabled if a["arm_id"] == arm][0],
                "inspiration_ids": insp, "how": how or "draft",
                "hints": list(st["hints"].get(parent, [])) if action == "improve" else [],
                "node_id": None}
        if merge:
            slot["merge_partner"] = pair[1]
        if parent:
            taken.add(parent)
            p = nodes[parent]
            slot["parent_offspring"] = [p["offspring_count"], p["offspring_improved_count"]]
        planned[arm] = planned.get(arm, 0) + 1
        st["slots"][sid] = slot
        st["slots_issued"] += 1
        if action == "debug":  # the parent turns DEAD in settle_debug, not here
            st["debug_planned"] += 1
            st["debug_children"][parent] = st["debug_children"].get(parent, 0) + 1
        out["slots"].append(copy.deepcopy(slot))
    if out["slots"]:
        st["gen"] += 1
        return dict(out, status="SCRATCHPAD_DUE" if due else "OK")
    return dict(out, status="SCRATCHPAD_DUE" if due else "SLOTS_OPEN")


def set_status(node, path):
    node["status"] = P.walk(node["status"], path)
    node["history"].extend(path)


def settle_debug(st, cfg, child):
    """A debug child reached an outcome: refund it when infra voided it, else spend it.

    An EVAL_INFRA_FAILED child returns its slot to the parent's allowance and the
    campaign's debug share. The parent turns DEAD only once max_children debug
    children have real (non-infra) outcomes.
    """
    pid = child["parent_id"]
    if child["action"] != "debug":
        return
    if child["status"] == "EVAL_INFRA_FAILED":
        st["debug_children"][pid] -= 1
        st["debug_planned"] -= 1
        return
    spent = sum(1 for n in st["nodes"].values() if n["parent_id"] == pid
                and n["action"] == "debug"
                and n["status"] not in ("QUEUED_EVAL", "EVAL_INFRA_FAILED"))
    parent = st["nodes"][pid]
    if parent["status"] == "BUGGY" and spent >= cfg["debug"]["max_children"]:
        set_status(parent, ["DEAD"])


def live(node):
    """Admitted to evaluation and not voided by infra: the set every dedupe check sees."""
    return "QUEUED_EVAL" in node["history"] and node["status"] != "EVAL_INFRA_FAILED"


def h_mutation(st, cfg, inp):
    nodes = st["nodes"]
    slot = st["slots"].get(inp["slot"])
    if slot is None or slot["node_id"] is not None:
        raise Refusal("slot %s is unknown or already used" % inp["slot"])
    if budget_exhausted(st, cfg):
        raise Refusal("budget exhausted", 3)
    nid = "n%04d" % (len(nodes) + 1)
    parent = nodes.get(slot["parent_id"])
    debug = slot["action"] == "debug"
    node = {"node_id": nid, "slot": slot["slot"], "parent_id": slot["parent_id"],
            "inspiration_ids": slot["inspiration_ids"], "action": slot["action"],
            "island": slot["island"], "arm_id": slot["arm_id"],
            "debug_depth": parent["debug_depth"] + 1 if debug else 0,
            "lineage_debug": (parent["lineage_debug"] if parent else 0) + int(debug),
            "tree_sha256": inp["tree_sha256"], "diff_sha256": inp["diff_sha256"],
            "canonical_ast_sha256": inp["canonical_ast_sha256"],
            "skeleton_sha256": inp["skeleton_sha256"], "changed_paths": inp["changed_paths"],
            "diff_paths": inp["diff_paths"],
            "features": inp["features"], "metrics": None, "behavior": None, "cell": None,
            "fitness": None, "eligible": False, "status": None, "history": [],
            "offspring_count": 0, "offspring_improved_count": 0, "audit": False,
            "reuse_of": None, "novelty": None, "reason": None, "tamper": False}
    set_status(node, ["DRAFTED", "MUTATED"])
    admitted = sorted(k for k, n in nodes.items() if live(n))
    # The diff's own headers are fenced too: changed_paths is only the caller's claim.
    paths = inp["changed_paths"] + [p for p in inp["diff_paths"] if p not in inp["changed_paths"]]
    bad = P.fence_violations(paths, cfg["editable"], cfg["harness"])
    twin = [k for k in admitted if nodes[k]["tree_sha256"] == inp["tree_sha256"]]
    result = "QUEUED_EVAL"
    if bad:
        result, node["reason"] = "FENCE_VIOLATION", "outside allowlist or harness: " + ", ".join(bad)
    elif twin:  # exact tree under the same lock: 0% bypass, reuse the existing receipt
        result, node["reuse_of"] = "DUPLICATE", twin[0]
    elif not debug:  # debug children of a BUGGY parent are exempt from similarity rejection
        result = novelty(st, cfg, node, admitted, parent)
    set_status(node, [result])
    nodes[nid] = node
    slot["node_id"] = nid
    if result != "QUEUED_EVAL":
        settle_debug(st, cfg, node)
    if result == "QUEUED_EVAL":
        st["evals_reserved"] += 1
        sk = node["skeleton_sha256"]
        if sk:
            st["skeletons"].setdefault(sk, {"variants": 0, "improving": 0, "first": nid})
            st["skeletons"][sk]["variants"] += 1
    else:
        pull(st, node["arm_id"], 0.0)
    out = {"node_id": nid, "status": node["status"], "reuse_of": node["reuse_of"],
           "reason": node["reason"], "novelty": node["novelty"], "audit": node["audit"]}
    if node["reuse_of"]:
        ref = nodes[node["reuse_of"]]
        out["receipt"] = {"node_id": ref["node_id"], "status": ref["status"],
                          "metrics": ref["metrics"]}
    return out


def novelty(st, cfg, node, admitted, parent):
    nodes, nov = st["nodes"], cfg["novelty"]
    peers = {k: nodes[k]["features"] for k in admitted
             if nodes[k]["parent_id"] == node["parent_id"]}
    if parent is not None:
        peers[parent["node_id"]] = parent["features"]
    near = P.nearest(node["features"], peers, nov["threshold"])
    sk = node["skeleton_sha256"]
    fam = st["skeletons"].get(sk) if sk else None
    ast_twin = [k for k in admitted if node["canonical_ast_sha256"]
                and nodes[k]["canonical_ast_sha256"] == node["canonical_ast_sha256"]]
    if nov["mode"] == "redirect":
        cap = nov["redirect_base_cap"] + (fam["improving"] if fam else 0)
    else:
        cap = nov["skeleton_cap"]
    tweaks = fam["variants"] - 1 if fam else -1
    if near:
        cluster, target, score = "near:" + near[0], near[0], near[1]
    elif ast_twin:
        cluster, target, score = "ast:" + ast_twin[0], ast_twin[0], 1.0
    elif fam and tweaks >= cap:
        cluster, target, score = "skeleton:" + sk[:16], fam["first"], None
    else:
        node["novelty"] = {"near": False}
        return "QUEUED_EVAL"
    log = {"near": True, "cluster": cluster, "neighbor": target, "score": score,
           "skeleton_tweaks": tweaks, "skeleton_cap": cap, "mode": nov["mode"]}
    node["novelty"] = log
    if nov["mode"] == "redirect":
        st["hints"].setdefault(target, []).append(node["node_id"])
        node["reason"] = "near-duplicate redirected as an improve hint on " + target
        return "NEAR_SKIPPED"
    known = st["clusters"].get(cluster)
    if known and known["closed"]:
        log.update(p=0.0, draw=known["draw"], funded=None)
        node["reason"] = "near-duplicate; cluster already drawn"
        return "NEAR_SKIPPED"
    draw = P.audit_draw(cfg["seed"], cluster)
    won = draw < 1.0 / nov["audit_rate"]
    funded = P.audit_funded(st["ordinary_spent"], st["audit_units"], nov["audit_ratio"])
    log.update(draw=draw, funded=funded, p=1.0 / nov["audit_rate"] if funded else 0.0)
    st["clusters"][cluster] = {"draw": draw, "closed": funded or not won,
                               "admitted": node["node_id"] if won and funded else None}
    if won and funded:
        node["audit"] = True
        st["audit_units"] += 1
        return "QUEUED_EVAL"
    node["reason"] = "near-duplicate; resample (%s)" % ("audit unfunded" if won else "lottery lost")
    return "NEAR_SKIPPED"


def h_eval(st, cfg, inp):
    nodes, obj = st["nodes"], cfg["objective"]
    node = nodes.get(inp["node"])
    if node is None or node["status"] != "QUEUED_EVAL":
        raise Refusal("node %s is not QUEUED_EVAL" % inp["node"])
    result = inp["status"]
    if result not in P.EVAL_RESULTS:
        raise Refusal("status must be one of " + ", ".join(P.EVAL_RESULTS))
    diagnostics = inp.get("diagnostics")
    if diagnostics is not None:  # advisory; an absent key keeps a legacy node unchanged
        try:
            P.check_diagnostics(diagnostics, lambda v: len(canon(v)))
        except ValueError as exc:
            raise Refusal(str(exc))
        node["diagnostics"] = diagnostics
    metrics, behavior = inp.get("metrics") or {}, inp.get("behavior") or {}
    node.update(metrics=metrics, behavior=behavior, tamper=bool(inp.get("tamper")))
    reason = None
    if node["tamper"]:
        result, reason = "INVALID_EVAL", "tamper flagged by evaluator"
    elif result == "SCORED":
        try:
            if not P.finite(metrics.get(obj["metric"])):
                raise ValueError("objective %s is not a finite number" % obj["metric"])
            node["cell"] = P.cell_of(cfg["descriptors"], behavior)
            if inp.get("slice_scores") is not None:
                node["slice_scores"] = P.check_slice_scores(inp["slice_scores"])
        except ValueError as exc:
            result, reason = "INVALID_EVAL", str(exc)
    path, parent = ["EVALUATING", result], nodes.get(node["parent_id"])
    out = {"node_id": node["node_id"], "reward": None}
    if result == "SCORED":
        node["fitness"] = P.fitness(metrics[obj["metric"]], obj["direction"])
        node["eligible"] = P.guardrails_ok(obj["guardrails"], metrics)
        st["scored_total"] += 1
        st["scored_since_meta"] += 1
        if not node["eligible"]:
            path.append("DOMINATED")
            reason = "guardrail failed"
        else:
            isl = st["islands"][node["island"]]
            occ = isl["cells"].get(node["cell"])
            if occ is None or node["fitness"] > nodes[occ]["fitness"]:
                isl["cells"][node["cell"]] = node["node_id"]
                path.append("ELITE")
            else:
                path.append("ARCHIVED")
            isl["members"].append(node["node_id"])
    elif result == "BUGGY" and not P.debug_allowed(dict(node, status="BUGGY"), cfg, 0):
        path.append("DEAD")
    set_status(node, path)
    settle_debug(st, cfg, node)
    node["reason"] = reason or inp.get("note")
    if result == "EVAL_INFRA_FAILED" or node["tamper"]:
        # Excluded from debug targets, arm rewards and parent offspring counts.
        if result == "EVAL_INFRA_FAILED":
            st["evals_reserved"] -= 1  # the reservation bought no evaluation
            void_skeleton(st, node["skeleton_sha256"])
            void_audit(st, node)
        out.update(status=node["status"], excluded=True)
        return out
    if not node["audit"]:
        st["ordinary_spent"] += 1
    reward = 0.0
    if node["eligible"]:
        z = P.zscores(eligible_fitness(st))
        zp = z.get(parent["node_id"], 0.0) if parent and parent["eligible"] else 0.0
        reward = P.arm_reward(z[node["node_id"]], zp)
    pull(st, node["arm_id"], reward)
    improved = False
    if parent is not None:
        parent["offspring_count"] += 1
        if node["eligible"] and parent["eligible"]:
            delta = node["fitness"] - parent["fitness"]
            improved = delta > 0 and delta >= obj["min_delta"]
        parent["offspring_improved_count"] += int(improved)
    if improved and node["skeleton_sha256"] in st["skeletons"]:
        st["skeletons"][node["skeleton_sha256"]]["improving"] += 1
    out.update(status=node["status"], reward=reward, cell=node["cell"], improved=improved,
               fitness=node["fitness"])
    return out


def void_audit(st, node):
    """Refund an infra-voided audit and reopen its cluster, as if never drawn."""
    if not node["audit"]:
        return
    st["audit_units"] = max(0, st["audit_units"] - 1)
    cluster = (node["novelty"] or {}).get("cluster")
    if cluster and (st["clusters"].get(cluster) or {}).get("admitted") == node["node_id"]:
        del st["clusters"][cluster]


def void_skeleton(st, sk):
    """Recount a skeleton family after an infra failure so a retry is not a tweak."""
    if sk not in st["skeletons"]:
        return
    rest = sorted(k for k, n in st["nodes"].items() if n["skeleton_sha256"] == sk and live(n))
    if rest:
        st["skeletons"][sk].update(variants=len(rest), first=rest[0])
    else:
        del st["skeletons"][sk]


def h_migrate(st, cfg, inp):
    nodes, islands = st["nodes"], st["islands"]
    bests = [P.island_best(isl, nodes) for isl in islands]
    moves = []
    for src, dest, nid in P.ring_migrants(islands, nodes):
        isl, cell = islands[dest], nodes[nid]["cell"]
        isl["members"].append(nid)
        occ = isl["cells"].get(cell)
        placed = occ is None or (occ != bests[dest] and nodes[nid]["fitness"] > nodes[occ]["fitness"])
        if placed:
            isl["cells"][cell] = nid
        moves.append({"node_id": nid, "from": src, "to": dest, "cell": cell, "placed": placed})
    st["migrated_at"] = st["scored_total"]
    st["migrations"] += 1
    return {"moves": moves}


def h_meta(st, cfg, inp):
    text, m = inp["text"], cfg["meta"]
    if not isinstance(text, str) or len(text) > m["max_chars"]:
        raise Refusal("scratchpad must be text of at most %d characters" % m["max_chars"])
    if P.DIRECTIVES not in [line.strip() for line in text.splitlines()]:
        raise Refusal("scratchpad needs a '## Directives' section")
    cites = sorted(set(NODE_REF.findall(text)) & set(st["nodes"]))
    if len(cites) < m["min_citations"]:
        raise Refusal("scratchpad must cite at least %d existing node ids (found %d)"
                      % (m["min_citations"], len(cites)))
    st["meta"].append({"index": len(st["meta"]), "cites": cites, "text": text,
                       "at_scored": st["scored_total"]})
    st["scored_since_meta"] = 0
    return {"index": len(st["meta"]) - 1, "cites": cites}


def h_promotion(st, cfg, inp):
    node = st["nodes"].get(inp["node"])
    if node is None or node["status"] != "ELITE" or not node["eligible"]:
        raise Refusal("only an ELITE node can request promotion")
    set_status(node, ["PROMOTION_REQUESTED"])
    return {"node_id": node["node_id"], "status": node["status"], "fitness": node["fitness"]}


def h_confirmation(st, cfg, inp):
    node = st["nodes"].get(inp["node"])
    if node is None or node["status"] != "PROMOTION_REQUESTED":
        raise Refusal("node %s has no open promotion request" % inp["node"])
    if inp["decision"] not in ("keep", "revert") or not inp.get("evidence"):
        raise Refusal("confirmation needs --decision keep|revert and non-empty --evidence")
    set_status(node, ["CONFIRMED_" + inp["decision"].upper()])
    node["confirmation"] = inp["evidence"]
    return {"node_id": node["node_id"], "status": node["status"]}


def active_knowledge(st):
    """Knowledge entries no later entry has struck, in recording order."""
    return [e for e in st.get("knowledge", []) if e["superseded_by"] is None]


def h_knowledge(st, cfg, inp):
    """Append one advice-only fact; touches no search, budget or archive state.

    `corrects` must be a literal substring of exactly one active entry; that entry
    is struck. The target is resolved from replayed state, so replay strikes the
    same entry and the recorded outcome pins its id.
    """
    tag, node, text, corrects = inp["tag"], inp["node"], inp["text"], inp["corrects"]
    if not isinstance(tag, str) or not (tag in KNOWLEDGE_TAGS or (
            tag.startswith("code:") and SUBSYSTEM.match(tag[5:]))):
        raise Refusal("--tag must be machine, harness, closed, bug or code:<subsystem> "
                      "(subsystem matching [a-z0-9][a-z0-9_-]{0,47})")
    if node != "base" and node not in st["nodes"]:
        raise Refusal("--node must be base or an existing node id")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_KNOWLEDGE_TEXT \
            or not text.isprintable():
        raise Refusal("--text must be one non-empty printable line of at most %d characters"
                      % MAX_KNOWLEDGE_TEXT)
    target = None
    if corrects is not None:
        hits = [e for e in active_knowledge(st) if isinstance(corrects, str) and corrects
                and corrects in e["text"]]
        if len(hits) != 1:
            raise Refusal("--corrects must match exactly one active knowledge entry (matched %d)"
                          % len(hits))
        target = hits[0]
    kid = "k%04d" % st["knowledge_next"]
    st["knowledge_next"] += 1
    if target:
        target["superseded_by"] = kid
    st["knowledge"].append({"id": kid, "tag": tag, "node": node, "text": text.strip(),
                            "corrects": corrects, "corrects_id": target and target["id"],
                            "superseded_by": None})
    return {"knowledge_id": kid, "tag": tag, "node": node,
            "corrects_id": target and target["id"]}


HANDLERS = {"campaign": h_campaign, "plan": h_plan, "mutation": h_mutation, "eval": h_eval,
            "migrate": h_migrate, "meta": h_meta, "promotion": h_promotion,
            "confirmation": h_confirmation, "knowledge": h_knowledge}


def seal(st, event, seq, line_sha):
    if event.get("intent"):
        st["intents"][event["intent"]] = [seq, sha(canon(event["input"]).encode())]
    st["head"] = [seq, line_sha]


def line_for(seq, prev, event):
    body = {"seq": seq, "prev": prev, "event": event}
    digest = sha(canon(body).encode())
    return (canon(dict(body, sha=digest)) + "\n").encode(), digest


def replay(data, cfg, lock_sha):
    """Replay a ledger; return (state, intent outcomes, valid end offset, last sha, error)."""
    st, outcomes, prev, pos, seq = new_state(cfg), {}, GENESIS, 0, 0
    while pos < len(data):
        end = data.find(b"\n", pos)
        if end < 0:
            return st, outcomes, pos, prev, "torn tail at byte %d" % pos
        try:
            rec = json.loads(data[pos:end].decode("utf-8"))
            event = rec["event"]
            want, digest = line_for(seq, prev, event)
            if want != data[pos:end + 1] or rec["sha"] != digest:
                raise ValueError("chain or encoding mismatch")
            bare = {k: v for k, v in event.items() if k != "outcome"}
            if (seq == 0) != (bare["type"] == "campaign") or \
                    (seq == 0 and bare["input"]["lock_sha256"] != lock_sha):
                raise ValueError("genesis must be the campaign event for this lock")
            got = HANDLERS[bare["type"]](st, cfg, bare["input"])
            if canon(got) != canon(event.get("outcome")):
                raise ValueError("recorded outcome diverges on replay")
        except (ValueError, KeyError, TypeError, AttributeError, Refusal) as exc:
            # The handler may have half-applied; rebuild from the known-good prefix.
            st, outcomes = replay(data[:pos], cfg, lock_sha)[:2]
            return st, outcomes, pos, prev, "line %d: %s" % (seq, exc)
        seal(st, bare, seq, digest)
        if bare.get("intent"):
            outcomes[bare["intent"]] = event["outcome"]
        prev, pos, seq = digest, end + 1, seq + 1
    return st, outcomes, pos, prev, None


# ---------------------------------------------------------------- CLI
def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def open_campaign(state_dir):
    raw = read_bytes(J(state_dir, LOCK))
    lock = json.loads(raw.decode("utf-8"))
    if lock.get("schema") != SCHEMA:
        raise Refusal("campaign.lock.json is not " + SCHEMA)
    return lock, P.normalize_config(lock["config"]), sha(raw)


def committed(state_dir):
    try:
        size, digest = load_json(J(state_dir, STATE))
        return size, digest
    except (OSError, ValueError, TypeError):
        raise Refusal("nodes.state.json is missing or malformed")


def persist(state_dir, st, size):
    write_atomic(J(state_dir, STATE), canon([size, st["head"][1]]).encode())
    write_atomic(J(state_dir, ARCHIVE), (json.dumps(st, sort_keys=True, indent=1) + "\n").encode())


def append(state_dir, st, event, outcome):
    event = dict(event, outcome=outcome)
    seq = st["head"][0] + 1 if st["head"] else 0
    line, digest = line_for(seq, st["head"][1] if st["head"] else GENESIS, event)
    path = J(state_dir, LEDGER)
    with open(path, "ab") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    seal(st, event, seq, digest)
    persist(state_dir, st, os.path.getsize(path))


def drift(lock, cfg):
    bad = []
    for rel, frozen in sorted(cfg["harness"].items()):
        try:
            if sha(read_bytes(J(lock["harness_root"], rel))) != frozen:
                bad.append(rel + " changed")
        except OSError as exc:
            bad.append("%s unreadable (%s)" % (rel, exc.strerror))
    return bad


def receipt_fields(args, harness_digests, direction):
    """Validated --selftest-receipt/--judge-receipt lock fields; {} when no flag is given."""
    if not (args.selftest_receipt or args.judge_receipt or args.require_selftest):
        return {}
    import importlib.util
    from pathlib import Path
    import skill_paths as SKP
    try:
        root = SKP.sibling_skill_root(Path(os.path.dirname(os.path.abspath(__file__))).parent, "brood-evolve", "brood-hillclimb")
    except SKP.SkillPathError as exc:
        raise Refusal("receipt checks need brood-hillclimb: %s" % exc)
    spec = importlib.util.spec_from_file_location("_evolve_scorer_selftest",
                                                  str(root / "scripts" / "scorer_selftest.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        return module.bind_receipts(args.selftest_receipt, args.judge_receipt, args.require_selftest,
                                    harness_digests, direction)
    except module.Refusal as exc:
        raise Refusal(str(exc))


def cmd_init(args, state_dir):
    if os.path.lexists(J(state_dir, LOCK)):
        raise Refusal("state dir is already initialized")
    raw = load_json(args.config)
    if not isinstance(raw, dict) or not isinstance(raw.get("harness"), list) or not raw["harness"]:
        raise Refusal("config.harness must be a non-empty JSON list of paths under --harness-root")
    root = os.path.abspath(args.harness_root)
    bad = [rel for rel in raw["harness"] if not P.canonical_relpath(rel)]
    if bad or len(set(raw["harness"])) != len(raw["harness"]):
        raise Refusal("config.harness needs distinct canonical relative paths; refused: %s"
                      % ", ".join(map(repr, bad or raw["harness"])))
    try:
        raw["harness"] = {rel: sha(read_bytes(J(root, rel))) for rel in raw["harness"]}
    except (OSError, TypeError) as exc:
        raise Refusal("cannot hash harness file: %s" % exc)
    try:
        cfg = P.normalize_config(raw)
    except P.ConfigError as exc:
        raise Refusal(str(exc))
    lock = dict(receipt_fields(args, set(cfg["harness"].values()), cfg["objective"]["direction"]),
                schema=SCHEMA, harness_root=root, config=cfg)
    data = (json.dumps(lock, sort_keys=True, indent=1) + "\n").encode()
    fd = os.open(J(state_dir, LOCK), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    st = new_state(cfg)
    event = {"type": "campaign", "input": {"lock_sha256": sha(data)}}
    append(state_dir, st, event, h_campaign(st, cfg, event["input"]))
    return {"initialized": state_dir, "lock_sha256": sha(data), "seed": cfg["seed"]}


def cmd_recover(state_dir):
    lock, cfg, lock_sha = open_campaign(state_dir)
    path = J(state_dir, LEDGER)
    data = read_bytes(path)
    size, digest = committed(state_dir)
    st, _, end, last, error = replay(data, cfg, lock_sha)
    if end < size or len(data) < size:
        raise Refusal("committed ledger prefix is damaged (%s); refusing to truncate it" % error)
    with open(path, "r+b") as handle:
        handle.truncate(end)
        handle.flush()
        os.fsync(handle.fileno())
    persist(state_dir, st, end)
    return {"recovered": True, "kept_bytes": end, "dropped_bytes": len(data) - end,
            "adopted_lines": len(data[size:end].splitlines()), "head": st["head"],
            "reason": error}


def load_inputs(args):
    if args.command not in ("record-mutation", "record-eval"):
        return {}
    data = load_json(args.input)
    key = "slot" if args.command == "record-mutation" else "node"
    if not isinstance(data, dict) or not isinstance(data.get(key), str):
        raise Refusal("--input must be a JSON object with a string %r" % key)
    return data


def mutation_input(data):
    diff, paths, sources = data.get("diff"), data.get("changed_paths"), data.get("sources") or {}
    tree = data.get("tree_sha256")
    if not isinstance(tree, str) or not (P.HEX40.match(tree) or P.HEX64.match(tree)):
        raise Refusal("tree_sha256 must be a 40- or 64-hex tree id")
    if not isinstance(diff, str) or not isinstance(paths, list) or \
            not all(isinstance(p, str) for p in paths):
        raise Refusal("mutation needs diff (text) and changed_paths (JSON list)")
    if not isinstance(sources, dict) or not all(isinstance(v, str) for v in sources.values()):
        raise Refusal("sources must map path to text")
    try:
        headers = P.diff_paths(diff)
    except ValueError as exc:
        raise Refusal("diff headers are malformed or ambiguous (%s)" % exc)
    canon_sha, skel_sha = P.program_hashes(sources) if sources else (None, None)
    return {"slot": data["slot"], "tree_sha256": tree,
            "diff_sha256": sha(diff.encode("utf-8")), "canonical_ast_sha256": canon_sha,
            "skeleton_sha256": skel_sha, "changed_paths": paths, "diff_paths": headers,
            "features": P.hunk_features(diff)}


def eval_input(data):
    out = {k: data.get(k) for k in ("node", "status", "metrics", "behavior", "tamper", "note")}
    if not isinstance(out["status"], str) or any(
            out[k] is not None and not isinstance(out[k], dict) for k in ("metrics", "behavior")):
        raise Refusal("eval needs a string status; metrics and behavior must be JSON objects")
    # Optional keys are added only when given, so a legacy payload keeps its intent digest.
    for key in ("diagnostics", "slice_scores"):
        if data.get(key) is not None:
            out[key] = data[key]
    if out.get("slice_scores") is not None and not isinstance(out["slice_scores"], dict):
        raise Refusal("slice_scores must be a JSON object of {slice: number}")
    return out


def summary(st, cfg):
    nodes = st["nodes"]
    counts = {}
    for n in nodes.values():
        counts[n["status"]] = counts.get(n["status"], 0) + 1
    islands = []
    for i, isl in enumerate(st["islands"]):
        best = P.island_best(isl, nodes)
        islands.append({"island": i, "best": best, "fitness": nodes[best]["fitness"] if best else None,
                        "members": len(isl["members"]), "cells": len(isl["cells"])})
    return {"head": st["head"], "nodes": len(nodes), "status_counts": counts,
            "evals_reserved": st["evals_reserved"], "budgets": cfg["budgets"],
            "budget_exhausted": budget_exhausted(st, cfg),
            "scratchpad_due": scratchpad_due(st, cfg), "islands": islands,
            "arms": {k: {"pulls": v[0], "mean": v[1] / v[0] if v[0] else None}
                     for k, v in sorted(st["arms"].items())},
            "audit": {"units": st["audit_units"], "ordinary_spent": st["ordinary_spent"],
                      "clusters": st["clusters"]},
            "hints": st["hints"], "meta_records": len(st["meta"]),
            "active_knowledge": len(active_knowledge(st)), "total_knowledge": len(st["knowledge"])}


def cmd_verify(state_dir, lock, cfg, lock_sha, data):
    st, _, end, last, error = replay(data, cfg, lock_sha)
    problems = [error] if error else []
    try:
        if list(committed(state_dir)) != [end, last] or end != len(data):
            problems.append("nodes.state.json disagrees with the ledger; run recover")
    except Refusal as exc:
        problems.append(str(exc))
    try:
        disk = load_json(J(state_dir, ARCHIVE))
        if isinstance(disk, dict) and not st["knowledge"] and \
                "knowledge" not in disk and "knowledge_next" not in disk:
            disk = dict(disk, knowledge=[], knowledge_next=1)  # written before the ledger had it
        if canon(disk) != canon(st):
            problems.append("archive.json differs from the deterministic rebuild")
    except (OSError, ValueError) as exc:
        problems.append("archive.json unreadable: %s" % exc)
    problems += ["harness drifted: " + d for d in drift(lock, cfg)]
    return problems, st


def run(args):
    state_dir = os.path.abspath(args.state_dir)
    tree = worktree_of(args.state_dir)
    if tree:
        raise Refusal("state dir is inside the Git worktree " + tree)
    if args.command != "init" and not os.path.lexists(J(state_dir, LOCK)):
        raise Refusal("state dir is not initialized")
    os.makedirs(state_dir, 0o700, exist_ok=True)
    with open(J(state_dir, ".lock"), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        if args.command == "init":
            return 0, cmd_init(args, state_dir)
        if args.command == "recover":
            return 0, cmd_recover(state_dir)
        lock, cfg, lock_sha = open_campaign(state_dir)
        data = read_bytes(J(state_dir, LEDGER))
        if args.command == "verify":
            problems, _ = cmd_verify(state_dir, lock, cfg, lock_sha, data)
            return (1 if problems else 0), {"ok": not problems, "problems": problems}
        st, outcomes, end, last, error = replay(data, cfg, lock_sha)
        if error or list(committed(state_dir)) != [end, last]:
            raise Refusal("ledger tail is uncommitted or damaged (%s); run recover"
                          % (error or "state file disagrees"))
        if args.command == "status":
            return 0, summary(st, cfg)
        event = build_event(args)
        key = event.get("intent")
        if key and key in st["intents"]:
            if st["intents"][key][1] != sha(canon(event["input"]).encode()):
                raise Refusal("--intent-key %s was used with a different payload" % key)
            return 0, dict(outcomes[key], replayed=True)
        if event["type"] == "eval":
            bad = drift(lock, cfg)
            if bad:
                raise Refusal("harness drifted: " + "; ".join(bad))
        outcome = HANDLERS[event["type"]](st, cfg, event["input"])
        if event["type"] == "plan" and not outcome["slots"]:
            return (3 if outcome["status"] == "BUDGET_EXHAUSTED" else 0), outcome
        append(state_dir, st, event, outcome)
        return 0, outcome


def build_event(args):
    data = load_inputs(args)
    kind, inp = {
        "plan-next": lambda: ("plan", {"batch": args.batch}),
        "record-mutation": lambda: ("mutation", mutation_input(data)),
        "record-eval": lambda: ("eval", eval_input(data)),
        "migrate": lambda: ("migrate", {}),
        "record-meta": lambda: ("meta", {"text": read_bytes(args.text_file).decode("utf-8")}),
        "request-promotion": lambda: ("promotion", {"node": args.node}),
        "record-confirmation": lambda: ("confirmation", {"node": args.node,
                                                         "decision": args.decision,
                                                         "evidence": args.evidence}),
        "record-knowledge": lambda: ("knowledge", {"tag": args.tag, "node": args.node,
                                                   "text": args.text, "corrects": args.corrects}),
    }[args.command]()
    event = {"type": kind, "input": inp}
    if args.intent_key:
        event["intent"] = args.intent_key
    return event


def parser():
    top = argparse.ArgumentParser(description="AIDE tree x MAP-Elites island archive coordinator")
    sub = top.add_subparsers(dest="command", required=True)
    specs = {
        "init": [("--config", True), ("--harness-root", True)],
        "plan-next": [("--batch", False)], "record-mutation": [("--input", True)],
        "record-eval": [("--input", True)], "migrate": [], "record-meta": [("--text-file", True)],
        "request-promotion": [("--node", True)],
        "record-confirmation": [("--node", True), ("--decision", True), ("--evidence", True)],
        "record-knowledge": [("--tag", True), ("--node", False), ("--text", True),
                             ("--corrects", False)],
        "status": [], "verify": [], "recover": [],
    }
    for name, flags in specs.items():
        cmd = sub.add_parser(name)
        cmd.add_argument("--state-dir", required=True)
        for flag, required in flags:
            extra = {"type": int, "default": 1} if flag == "--batch" else {}
            if name == "record-knowledge" and flag == "--node":
                extra = {"default": "base"}
            cmd.add_argument(flag, required=required, **extra)
        if name == "init":
            cmd.add_argument("--selftest-receipt", help="PASS scorer self-test receipt (brood-hillclimb)")
            cmd.add_argument("--judge-receipt", help="PASS cross-family judge-check receipt")
            cmd.add_argument("--require-selftest", action="store_true",
                             help="refuse init without a harness-bound PASS self-test receipt")
        if name not in ("init", "status", "verify", "recover"):
            cmd.add_argument("--intent-key", default=None)
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        code, payload = run(args)
    except Refusal as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return exc.code
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return 2
    print(json.dumps(payload, sort_keys=True, indent=1))
    return code


if __name__ == "__main__":
    sys.exit(main())
