#!/usr/bin/env python3
"""Rapid inner loop and sealed confirmation for brood-hillclimb.

Tier 1 (screen): fixed-budget attempts classed by effect against a MAD noise band. It
writes no p-values and no decision.tsv rows. Tier 2 (confirm): each sealed finalist
spends one of K cumulative slots through the untouched hillclimb.py, whose guardrails
carry the Bonferroni rank-sum bound p < 1/(20K), so a failing slot cannot record keep.

screen.jsonl's SHA-256 chain is accidental-edit evidence, not cryptographic: a same-UID
writer can rewrite it, campaign.lock.json and the frozen files.
"""
import argparse
import fcntl
import hashlib
import json
import math
import os
import random
import re
import statistics
import subprocess
import sys
from fractions import Fraction

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import hillclimb as hc  # noqa: E402
import holdout_groups as groups  # noqa: E402
import scorer_selftest as selftest  # noqa: E402
import screen_fence as fence  # noqa: E402

SCHEMA = "brood_hillclimb_rapid.v1"
LOCK, LEDGER, STATE = "campaign.lock.json", "screen.jsonl", "screen.state.json"
BUDGET_GRACE = 1.1  # a run may overrun budget_seconds by 10% before it is a timeout
MAD_SCALE, NOISE_WIDTH = 1.4826, 2  # noise band = max(min_effect, 2 * 1.4826 * MAD(baseline))
FENCE_HALT_AFTER = 2
PERMUTATION_MAX = 16  # exact sign-flip enumeration up to 2**16; exact sign test above
RESERVED = ("bonferroni_rank_sum_p", "runs_per_arm_min", "paired_unit_p")
MEASURED = ("advance", "flat", "regress", "timeout")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")
SALT_HEX = re.compile(r"^[0-9a-f]{32,128}$")
RECEIPT_SCHEMA = "brood_scorer_receipt.v1"
LOCK_DEFAULTS = {"require_receipts": False}  # fields newer than a lock compare at their default
POWER_TRIALS_MAX = 20000
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")  # batch and finalist ids name files and hillclimb ids
J = os.path.join


class Refusal(Exception):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def alpha(k):
    return Fraction(1, 20 * k)


def n_min(k):
    """Smallest n in 5..30 whose best exact two-sided rank-sum p, 2/C(2n, n), is below 1/(20K)."""
    for n in range(hc.MIN_RUNS, hc.EXACT_MAX_N // 2 + 1):
        if Fraction(2, math.comb(2 * n, n)) < alpha(k):
            return n
    raise Refusal("K=%d needs more than %d runs per arm" % (k, hc.EXACT_MAX_N // 2))


def frac(value):
    return {"numerator": value.numerator, "denominator": value.denominator}


def paired_unit_p(deltas):
    """Exact two-sided paired-unit p and its method; zero deltas carry no sign and are dropped."""
    d = [Fraction(x) for x in deltas if x != 0]
    if not d:
        return Fraction(1), "no_nonzero_deltas"
    n = len(d)
    if n <= PERMUTATION_MAX:
        counts = {Fraction(0): 1}
        for x in d:
            nxt = {}
            for s, ways in counts.items():
                nxt[s + x] = nxt.get(s + x, 0) + ways
                nxt[s - x] = nxt.get(s - x, 0) + ways
            counts = nxt
        observed = abs(sum(d))
        return Fraction(sum(w for s, w in counts.items() if abs(s) >= observed), 2 ** n), "sign_flip_permutation"
    tail = min(sum(x > 0 for x in d), sum(x < 0 for x in d))
    return min(Fraction(1), Fraction(2 * sum(math.comb(n, i) for i in range(tail + 1)), 2 ** n)), "exact_sign_test"


def durable_save(path, data):
    with open(path + ".tmp", "w") as handle:
        json.dump(data, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(path + ".tmp", path)
    _fsync_dir(os.path.dirname(path))


def _fsync_dir(path):
    fd = os.open(path or ".", os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def event_line(seq, kind, record, prev):
    chain = sha((prev + "\t" + canonical([seq, kind, record])).encode())
    return canonical({"chain": chain, "kind": kind, "record": record, "seq": seq}) + "\n", chain


def parse_events(data, chain, events=None):
    """Parse complete chained lines; return (events, chain, bytes consumed, problem or None)."""
    events, pos = list(events or []), 0
    while True:
        end = data.find(b"\n", pos)
        if end < 0:
            return events, chain, pos, None
        try:
            obj = json.loads(data[pos:end].decode("utf-8"))
            line, nxt = event_line(obj["seq"], obj["kind"], obj["record"], chain)
            good = obj["seq"] == len(events) + 1 and line.encode() == data[pos:end + 1]
        except (ValueError, KeyError, TypeError, AttributeError):
            good = False
        if not good:
            return events, chain, pos, "event %d edited" % (len(events) + 1)
        events.append({"seq": obj["seq"], "kind": obj["kind"], "record": obj["record"]})
        chain, pos = nxt, end + 1


class Campaign:
    def __init__(self, state):
        self.state, self.lock = state, load_json(J(state, LOCK))
        self.genesis = sha(read_bytes(J(state, LOCK)))

    def read(self):
        data = read_bytes(J(self.state, LEDGER))
        size, want = load_json(J(self.state, STATE))
        problems = [] if (len(data), sha(data)) == (size, want) else [
            "screen.jsonl does not match screen.state.json; run recover after a crash, or the prefix was edited"]
        events, chain, used, bad = parse_events(data, self.genesis)
        problems += [bad] * bool(bad) + ["ends mid-event"] * (not bad and used != len(data))
        return problems, events, chain

    def events(self):
        problems, events, _chain = self.read()
        if problems:
            raise Refusal("ledger failed verification: " + "; ".join(problems))
        return events

    def append(self, kind, record):
        problems, events, chain = self.read()
        if problems:
            raise Refusal("ledger failed verification: " + "; ".join(problems))
        line, _ = event_line(len(events) + 1, kind, record, chain)
        path = J(self.state, LEDGER)
        with open(path, "ab") as handle:  # O_APPEND
            handle.write(line.encode())
            handle.flush()
            os.fsync(handle.fileno())
        data = read_bytes(path)
        durable_save(J(self.state, STATE), [len(data), sha(data)])
        events.append({"seq": len(events) + 1, "kind": kind, "record": record})
        return events

    def drift(self):
        return hc.drift(self.lock)


def load_json(path):
    with open(path, "rb") as handle:
        return json.loads(handle.read())


def load_input(path, what):
    try:
        return load_json(path)
    except (OSError, ValueError) as exc:
        raise Refusal("cannot read %s %s: %s" % (what, path, exc))


def finite(value, what, low=-math.inf):
    try:
        return hc.num(value, low)
    except ValueError:
        raise Refusal("%s must be a finite number >= %s, got %r" % (what, low, value))


def positive_int(text):
    value = int(text)
    if value < 1:
        raise ValueError(text)
    return value


def positive_float(text):
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(text)
    return value


def derived(lock, events):
    """Campaign facts derived from the ledger; nothing here is stored as authority."""
    k = max([lock["confirm_slots"]] + [e["record"]["confirm_slots"] for e in events if e["kind"] == "slots_raised"])
    attempts = [e for e in events if e["kind"] in ("screen", "crash")]
    streak, fences, halt = 0, 0, None
    for count, e in enumerate(attempts, 1):  # the halt is derived from attempts; a halt event only records it
        if e["kind"] == "crash":
            streak += 1
        elif e["record"]["status"] in MEASURED:
            streak = 0
        fences += e["kind"] == "screen" and e["record"]["status"] == "fence_violation"
        if halt is None:
            if fences >= lock["fence_halt_after"]:
                halt = "HALTED_FENCE_VIOLATION"
            elif e["kind"] == "crash" and streak >= lock["max_consecutive_crashes"]:
                halt = "HALTED_CRASH_STREAK"
            elif count >= lock["max_attempts"]:
                halt = "BUDGET_EXHAUSTED"
    halts = [e["record"]["reason"] for e in events if e["kind"] == "halt"]
    seals = [e["record"] for e in events if e["kind"] == "seal"]
    begun = {(e["record"]["batch_id"], e["record"]["finalist_id"]): e["record"] for e in events if e["kind"] == "confirm_begin"}
    done = {(e["record"]["batch_id"], e["record"]["finalist_id"]): e["record"] for e in events if e["kind"] == "confirm"}
    screens = [e for e in events if e["kind"] == "screen"]
    best = next((e["record"]["best_so_far"] for e in reversed(screens) if e["record"].get("best_so_far") is not None), None)
    noise = next((e["record"]["noise_mad"] for e in reversed(screens) if e["record"].get("noise_mad") is not None), None)
    return {"K": k, "runs_required": max(lock["runs_per_arm"], n_min(k)), "attempts": attempts, "streak": streak,
            "halt": halts[0] if halts else halt, "halt_recorded": bool(halts), "seals": seals, "sealed": sum(len(s["finalists"]) for s in seals),
            "begun": begun, "done": done, "best": best, "noise_mad": noise,
            "fence_violations": fences}


def replay(events, kinds, key, payload):
    """The prior event under key with an identical payload, None if key is new; conflicts refuse."""
    digest = sha(canonical(payload).encode())
    for e in events:
        if e["kind"] in kinds and e["record"].get("intent_key") == key:
            if e["record"].get("payload_sha256") != digest:
                raise Refusal("intent key %s was already used with a different payload" % key)
            return e
    return None


def stamp(record, key, payload):
    record.update(intent_key=key, payload_sha256=sha(canonical(payload).encode()))
    return record


def require_clean_harness(campaign):
    bad = campaign.drift()
    if bad:
        raise Refusal("harness drifted: " + "; ".join(bad))


def emit(obj):
    print(json.dumps(obj, indent=1, sort_keys=True))


def resolve_commit(ref, repo_dir):
    """A full lowercase 40-hex commit SHA; a moving ref needs --repo-dir to resolve it."""
    if not repo_dir:
        if not HEX40.match(ref):
            raise Refusal("--base-commit %r is not a 40-hex SHA; pass --repo-dir to resolve it" % ref)
        return ref.lower()
    try:
        out = fence.git(repo_dir, "rev-parse", "--verify", "--quiet", "%s^{commit}" % ref).decode().strip()
    except fence.FenceError as exc:
        raise Refusal("--base-commit %r does not name a commit in %s: %s" % (ref, repo_dir, exc))
    if not HEX40.match(out):
        raise Refusal("--base-commit %r resolved to %r, not a 40-hex SHA" % (ref, out))
    return out.lower()


def config_from(args):
    k = args.confirm_slots
    needed = n_min(k)
    if args.runs_per_arm is not None and args.runs_per_arm < needed:
        raise Refusal("--runs-per-arm %d is below n_min(K=%d) = %d" % (args.runs_per_arm, k, needed))
    harness = [os.path.abspath(p) for p in args.harness]
    try:
        files = {path: hc.digest(path) for path in harness}
    except OSError as exc:
        raise Refusal("harness file unreadable: %s" % exc)
    try:
        editable = fence.validate(args.editable, harness, args.repo_dir)
    except fence.FenceError as exc:
        raise Refusal(str(exc))
    for g in args.guardrail:
        if g["name"] in RESERVED:
            raise Refusal("guardrail name %s is reserved for the confirmation tier" % g["name"])
    if args.group_salt_hex is not None and not SALT_HEX.match(args.group_salt_hex):
        raise Refusal("--group-salt-hex must be 32 to 128 lowercase hex digits")
    try:  # recorded only when given, so a lock frozen without receipts compares unchanged
        receipts = selftest.bind_receipts(args.selftest_receipt, args.judge_receipt, args.require_selftest,
                                          set(files.values()), args.direction)
    except selftest.Refusal as exc:
        raise Refusal(str(exc))
    return dict(receipts, **{"schema": SCHEMA, "campaign_id": os.urandom(8).hex(), "files": files, "editable": list(editable), "metric": args.metric,
            "direction": args.direction, "min_effect": args.min_effect, "budget_seconds": args.budget_seconds,
            "budget_grace": BUDGET_GRACE, "max_attempts": args.max_attempts,
            "max_consecutive_crashes": args.max_consecutive_crashes, "fence_halt_after": FENCE_HALT_AFTER,
            "confirm_slots": k, "runs_per_arm": needed if args.runs_per_arm is None else args.runs_per_arm,
            "runs_per_arm_explicit": args.runs_per_arm is not None, "sampling_unit": args.sampling_unit,
            "claim_scope": args.claim_scope, "scorer_mode": args.scorer_mode, "scorer_boundary": args.scorer_boundary,
            "guardrails": args.guardrail,
            "base_commit": resolve_commit(args.base_commit, args.repo_dir) if args.base_commit else None,
            "noise_band": {"mad_scale": MAD_SCALE, "width": NOISE_WIDTH},
            "group_salt": args.group_salt_hex or os.urandom(16).hex(), "require_receipts": args.require_receipts})


def harness_sha256(lock):
    """The campaign's frozen harness digest: SHA-256 of the canonical {path: sha256} map."""
    return sha(canonical(lock["files"]).encode())


def cmd_init(args, state):
    """freeze campaign.lock.json (write-once); a re-run may only raise K before any seal"""
    config = config_from(args)
    if not os.path.lexists(J(state, LOCK)):
        with open(J(state, LEDGER), "wb") as handle:  # a crash before the lock link leaves an unused ledger
            handle.flush()
            os.fsync(handle.fileno())
        durable_save(J(state, STATE), [0, sha(b"")])
        with open(J(state, LOCK + ".tmp"), "w") as handle:
            json.dump(config, handle, sort_keys=True, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(J(state, LOCK + ".tmp"), J(state, LOCK))  # fails if another init won
        os.unlink(J(state, LOCK + ".tmp"))
        _fsync_dir(state)
        emit({"initialized": state, "K": config["confirm_slots"], "runs_per_arm": config["runs_per_arm"],
              "harness_sha256": harness_sha256(config)})
        return 0
    campaign = Campaign(state)
    lock, events = campaign.lock, campaign.events()
    facts = derived(lock, events)
    scaled = ("campaign_id", "confirm_slots", "runs_per_arm", "runs_per_arm_explicit", "group_salt")
    differ = sorted(k for k in set(lock) | set(config) if k not in scaled
                    and lock.get(k, LOCK_DEFAULTS.get(k)) != config.get(k, LOCK_DEFAULTS.get(k)))
    if args.group_salt_hex is not None and args.group_salt_hex != lock.get("group_salt"):
        differ.append("group_salt")
    if differ:
        raise Refusal("campaign.lock.json is write-once; differing fields: " + ", ".join(differ))
    if config["confirm_slots"] < facts["K"]:
        raise Refusal("K may never decrease (frozen K=%d, asked %d)" % (facts["K"], config["confirm_slots"]))
    if lock["runs_per_arm_explicit"] and config["runs_per_arm"] != lock["runs_per_arm"]:
        raise Refusal("runs_per_arm is frozen at %d" % lock["runs_per_arm"])
    if config["confirm_slots"] == facts["K"]:
        emit({"initialized": state, "noop": True, "K": facts["K"]})
        return 0
    if facts["seals"]:
        raise Refusal("K is fixed once a batch is sealed; alpha was pinned at seal")
    payload = {"confirm_slots": config["confirm_slots"]}
    key = args.intent_key or "slots:%d" % config["confirm_slots"]
    if not replay(events, ("slots_raised",), key, payload):
        campaign.append("slots_raised", stamp({"confirm_slots": config["confirm_slots"],
                                               "previous": facts["K"]}, key, payload))
    emit({"initialized": state, "K": config["confirm_slots"], "runs_required": n_min(config["confirm_slots"])})
    return 0


def base_for(lock, asked, repo_dir):
    pinned = lock.get("base_commit")
    if pinned and asked and resolve_commit(asked, repo_dir) != pinned:
        raise Refusal("base commit is pinned at %s" % pinned)
    return pinned or asked


def run_fence(lock, repo_dir, base):
    try:  # live symlink tricks are violations here; init already refused a static overlap
        return fence.inspect(repo_dir, lock["editable"], list(lock["files"]), base)
    except fence.FenceError as exc:
        raise Refusal("fence check failed: %s" % exc)


def cmd_check_fence(args, state):
    """run the editable-file fence and the harness freeze check"""
    campaign = Campaign(state)
    report = run_fence(campaign.lock, args.repo_dir, base_for(campaign.lock, args.base_commit, args.repo_dir))
    report["harness_drift"] = campaign.drift()
    report["clean"] = report["clean"] and not report["harness_drift"]
    emit(report)
    return 0 if report["clean"] else 2


def open_for_screening(campaign, events, attempt_id):
    facts = derived(campaign.lock, events)
    if facts["halt"]:
        raise Refusal("campaign halted: %s" % facts["halt"])
    if any(e["record"]["attempt_id"] == attempt_id for e in facts["attempts"]):
        raise Refusal("attempt id %s was already recorded" % attempt_id)
    return facts


def maybe_halt(campaign, events):
    """Record the derived halt once; refusals read the derivation, so a lost halt event loses nothing."""
    facts = derived(campaign.lock, events)
    if facts["halt"] and not facts["halt_recorded"]:
        events = campaign.append("halt", {"reason": facts["halt"], "attempts": len(facts["attempts"])})
    return derived(campaign.lock, events)


def classify(lock, facts, value, duration, baseline):
    """Effect-vs-noise proxy; reports a gain and a noise band, never a p-value."""
    sign = 1 if lock["direction"] == "higher" else -1
    mad = facts["noise_mad"]
    if baseline and len(baseline) >= 3:
        centre = statistics.median(baseline)
        mad = statistics.median(abs(v - centre) for v in baseline)
    band = max(lock["min_effect"], NOISE_WIDTH * MAD_SCALE * mad) if mad is not None else lock["min_effect"]
    reference = facts["best"] if facts["best"] is not None else (statistics.median(baseline) if baseline else None)
    out = {"noise_mad": mad, "noise_band": band, "reference": reference, "gain": None,
           "best_so_far": reference if facts["best"] is None else facts["best"]}
    if duration > lock["budget_seconds"] * lock["budget_grace"]:
        return dict(out, status="timeout", reasons=["duration %gs over budget %gs x %g" % (
            duration, lock["budget_seconds"], lock["budget_grace"])])
    if reference is None:
        return dict(out, status="flat", best_so_far=value, reasons=["first measurement sets the reference"])
    gain = (value - reference) * sign
    out["gain"] = gain
    if gain > 0 and gain >= band:
        return dict(out, status="advance", best_so_far=value, reasons=["gain %g clears noise band %g" % (gain, band)])
    if gain < 0 and -gain >= band:
        return dict(out, status="regress", reasons=["loss %g clears noise band %g" % (-gain, band)])
    return dict(out, status="flat", reasons=["gain %g inside noise band %g" % (gain, band)])


def cmd_record_screen(args, state):
    """record one fixed-budget screen attempt (no p-values, no decision.tsv row)"""
    campaign = Campaign(state)
    baseline = None
    if args.baseline_values_json:
        raw = load_input(args.baseline_values_json, "baseline values")
        if not isinstance(raw, list) or not raw:
            raise Refusal("baseline values must be a non-empty JSON list")
        baseline = [finite(v, "baseline value") for v in raw]
    value = finite(args.value, "--value")
    duration = finite(args.duration_s, "--duration-s", 0)
    payload = {"attempt_id": args.attempt_id, "commit": args.commit, "value": value, "duration_s": duration,
               "baseline_values": baseline, "notes": args.notes, "repo_dir": args.repo_dir,
               "base_commit": args.base_commit}
    key = args.intent_key or "screen:" + args.attempt_id
    events = campaign.events()
    prior = replay(events, ("screen", "crash"), key, payload)
    if prior:
        emit({"replayed": True, "event": prior})
        return 2 if prior["record"].get("status") == "fence_violation" else 0
    facts = open_for_screening(campaign, events, args.attempt_id)
    require_clean_harness(campaign)
    record = {"attempt_id": args.attempt_id, "commit": args.commit, "value": value, "duration_s": duration,
              "notes": args.notes, "baseline_values": baseline}
    violations = []
    if args.repo_dir:
        report = run_fence(campaign.lock, args.repo_dir, base_for(campaign.lock, args.base_commit, args.repo_dir))
        violations = report["violations"]
        record["fence"] = {"base_commit": report["base_commit"], "head": report["head"], "violations": violations}
    if violations:
        record.update(status="fence_violation", best_so_far=facts["best"], noise_mad=facts["noise_mad"],
                      reasons=["%d path(s) changed outside the editable allowlist" % len(violations)])
    else:
        record.update(classify(campaign.lock, facts, value, duration, baseline))
    events = campaign.append("screen", stamp(record, key, payload))
    facts = maybe_halt(campaign, events)
    emit({"event": events[-1], "halt": facts["halt"],
          "attempts": len(facts["attempts"]), "remaining_attempts": campaign.lock["max_attempts"] - len(facts["attempts"])})
    return 2 if violations else 0


def cmd_record_crash(args, state):
    """record a crashed attempt; the streak resets on the next measured screen"""
    campaign = Campaign(state)
    payload = {"attempt_id": args.attempt_id, "commit": args.commit, "reason": args.reason,
               "traceback_summary": args.traceback_summary}
    key = args.intent_key or "crash:" + args.attempt_id
    events = campaign.events()
    prior = replay(events, ("screen", "crash"), key, payload)
    if prior:
        emit({"replayed": True, "event": prior})
        return 0
    facts = open_for_screening(campaign, events, args.attempt_id)
    record = stamp(dict(payload, streak=facts["streak"] + 1), key, payload)
    events = campaign.append("crash", record)
    facts = maybe_halt(campaign, events)
    emit({"event": record, "halt": facts["halt"], "streak": facts["streak"]})
    return 0


def finalist_list(raw, lock):
    if not isinstance(raw, list) or not raw:
        raise Refusal("finalists must be a non-empty JSON list")
    out, seen = [], set()
    for f in raw:
        if not isinstance(f, dict):
            raise Refusal("each finalist must be a JSON object")
        for field in ("id", "commit", "baseline_commit", "hypothesis", "expected_limiter"):
            if not isinstance(f.get(field), str) or not f[field].strip():
                raise Refusal("finalist lacks a non-empty %s" % field)
        if f["id"] in seen or not SAFE_ID.match(f["id"]):
            raise Refusal("finalist id %r is repeated or not [A-Za-z0-9._-] (64 max)" % f["id"])
        seen.add(f["id"])
        extra = set(f) - {"id", "commit", "baseline_commit", "hypothesis", "expected_limiter", "sampling_unit", "claim_scope"}
        if extra:
            raise Refusal("finalist %s has unknown fields %s" % (f["id"], sorted(extra)))
        out.append(dict(f, sampling_unit=f.get("sampling_unit") or lock["sampling_unit"],
                        claim_scope=f.get("claim_scope") or lock["claim_scope"]))
    return out


def sealed_groups(args, lock, facts):
    """Salted fingerprints of --manifest and each --exclude-manifest, or None without --manifest."""
    if not args.manifest:
        if args.exclude_manifest:
            raise Refusal("--exclude-manifest needs --manifest")
        return None
    salt = lock.get("group_salt")
    if not salt:
        raise Refusal("this campaign.lock.json predates group sealing; start a fresh campaign to seal a manifest")
    try:
        read = lambda path: groups.fingerprint(groups.read_manifest(path, args.row_col, args.group_col), salt)  # noqa: E731
        holdout, excluded = read(args.manifest), [(path, read(path)) for path in args.exclude_manifest]
    except groups.GroupError as exc:
        raise Refusal(str(exc))
    for path, other in excluded:
        shared = set(holdout["group_hashes"]) & set(other["group_hashes"])
        if shared:
            raise Refusal("%d holdout group(s) also appear in --exclude-manifest %s; train/dev and holdout groups "
                          "must be disjoint" % (len(shared), path))
    return dict(holdout, row_col=args.row_col, group_col=args.group_col, salt_sha256=sha(salt.encode()),
                exclude_manifests=[{k: e[k] for k in ("canonical_manifest_sha256", "group_count", "row_count")}
                                   for _path, e in excluded])


def revealed_batches(facts):
    """Batches with a confirm_begin or confirm event: a begun slot may already have seen the holdout."""
    return {b for (b, _f) in list(facts["begun"]) + list(facts["done"])}


def check_group_disjoint(grouped, facts, revealed, holdout_id):
    """Refuse a holdout sharing any group with a revealed batch, whatever its id, file, order or subset.

    A revealed batch on the other side of the manifest line leaves disjointness unestablished, so it refuses too."""
    mine = set(grouped["group_hashes"]) if grouped else set()
    for s in facts["seals"]:
        theirs = s.get("holdout_groups")
        if grouped and theirs and s["holdout_id"] == holdout_id \
                and theirs["canonical_manifest_sha256"] != grouped["canonical_manifest_sha256"]:
            raise Refusal("holdout %s membership changed since batch %s sealed it" % (holdout_id, s["batch_id"]))
        if s["batch_id"] not in revealed:
            continue
        if bool(theirs) != bool(grouped):
            raise Refusal("holdout disjointness cannot be established: batch %s was revealed %s a group manifest" % (
                s["batch_id"], "without" if grouped else "with"))
        if not grouped:
            continue
        if theirs["canonical_manifest_sha256"] == grouped["canonical_manifest_sha256"]:
            raise Refusal("holdout already revealed: this manifest has the same members as batch %s" % s["batch_id"])
        shared = mine & set(theirs["group_hashes"])
        if shared:
            raise Refusal("holdout already revealed: %d group(s) overlap the holdout of batch %s; use a fresh "
                          "disjoint holdout" % (len(shared), s["batch_id"]))


def check_holdout_unrevealed(facts, holdout_id, holdout_sha256, grouped, revealed):
    """Refuse a holdout another revealed batch already showed, by id, digest or group."""
    for s in facts["seals"]:
        if s["batch_id"] in revealed and (holdout_id == s["holdout_id"] or holdout_sha256 == s["holdout_sha256"]):
            raise Refusal("holdout already revealed; use a fresh disjoint holdout (batch %s confirmed on holdout %s, "
                          "sha256 %s)" % (s["batch_id"], s["holdout_id"], s["holdout_sha256"]))
        if s["holdout_id"] == holdout_id and s["holdout_sha256"] != holdout_sha256:
            raise Refusal("holdout %s changed since batch %s sealed it" % (holdout_id, s["batch_id"]))
    check_group_disjoint(grouped, facts, revealed, holdout_id)


def check_reveal(facts, seal):
    """Seal checks only batches revealed by then; re-run it against every OTHER revealed batch before a reveal."""
    check_holdout_unrevealed(facts, seal["holdout_id"], seal["holdout_sha256"], seal.get("holdout_groups"),
                             revealed_batches(facts) - {seal["batch_id"]})


def cmd_seal(args, state):
    """seal finalists before any confirmation reveal; each reserves one of K slots"""
    campaign = Campaign(state)
    lock = campaign.lock
    if not SAFE_ID.match(args.batch_id):
        raise Refusal("batch id %r is not [A-Za-z0-9._-] (64 max)" % args.batch_id)
    finalists = finalist_list(load_input(args.finalists_json, "finalists"), lock)
    for name in ("holdout_sha256", "scorer_sha256"):
        value = getattr(args, name)
        if value is not None and not HEX64.match(value):
            raise Refusal("--%s must be 64 lowercase hex digits" % name.replace("_", "-"))
    payload = {"batch_id": args.batch_id, "finalists": finalists, "holdout_id": args.holdout_id,
               "holdout_sha256": args.holdout_sha256, "scorer_sha256": args.scorer_sha256}
    key = args.intent_key or "seal:" + args.batch_id
    events = campaign.events()
    facts = derived(lock, events)
    grouped = sealed_groups(args, lock, facts)
    if grouped:  # absent without --manifest, so earlier seals replay unchanged
        payload["holdout_groups"] = {k: grouped[k] for k in ("canonical_manifest_sha256", "row_col", "group_col")}
        payload["exclude_manifests"] = [e["canonical_manifest_sha256"] for e in grouped["exclude_manifests"]]
    prior = replay(events, ("seal",), key, payload)
    if prior:
        emit({"replayed": True, "event": prior})
        return 0
    if not grouped and any(s.get("holdout_groups") for s in facts["seals"]):
        raise Refusal("this campaign has sealed a group manifest; every later seal needs --manifest")
    require_clean_harness(campaign)
    if facts["halt"] == "HALTED_FENCE_VIOLATION":
        raise Refusal("campaign halted on repeat fence violations; nothing from it may be sealed")
    if any(s["batch_id"] == args.batch_id for s in facts["seals"]):
        raise Refusal("batch id %s is already sealed" % args.batch_id)
    remaining = facts["K"] - facts["sealed"]
    if len(finalists) > remaining:
        raise Refusal("batch of %d exceeds the %d remaining of K=%d confirmation slots" % (len(finalists), remaining, facts["K"]))
    check_holdout_unrevealed(facts, args.holdout_id, args.holdout_sha256, grouped, revealed_batches(facts))
    k = facts["K"]
    screened = {e["record"]["commit"]: e["record"]["attempt_id"] for e in facts["attempts"]}
    record = {"batch_id": args.batch_id, "finalists": [dict(f, screened_attempt=screened.get(f["commit"])) for f in finalists],
              "K": k, "alpha": frac(alpha(k)), "n_min": n_min(k), "runs_required": facts["runs_required"],
              "sampling_unit": lock["sampling_unit"], "claim_scope": lock["claim_scope"],
              "holdout_id": args.holdout_id, "holdout_sha256": args.holdout_sha256, "scorer_sha256": args.scorer_sha256,
              "scorer_mode": lock["scorer_mode"], "harness": lock["files"], "slots_before": facts["sealed"]}
    if grouped:
        record["holdout_groups"] = grouped
    events = campaign.append("seal", stamp(record, key, payload))
    emit({"event": events[-1], "remaining_slots": remaining - len(finalists)})
    return 0


def hillclimb(*argv):
    proc = subprocess.run([sys.executable, J(HERE, "hillclimb.py")] + [str(a) for a in argv],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if proc.returncode:
        raise Refusal("hillclimb.py %s refused: %s" % (argv[0], (proc.stderr or proc.stdout).strip()))
    return proc.stdout


def hillclimb_guardrails(lock, seal, paired):
    bound = float(Fraction(seal["alpha"]["numerator"], seal["alpha"]["denominator"]))  # Bonferroni 1/(20K)
    rails = list(lock["guardrails"]) + [
        {"name": "bonferroni_rank_sum_p", "op": "<", "threshold": bound},
        {"name": "runs_per_arm_min", "op": ">=", "threshold": float(seal["runs_required"])}]
    if paired:
        rails.append({"name": "paired_unit_p", "op": "<=", "threshold": bound})
    return rails


def check_hillclimb_lock(hstate, lock, rails):
    theirs = load_json(J(hstate, "harness.lock.json"))
    for field in ("files", "metric", "direction", "min_effect"):
        if theirs.get(field) != lock[field]:
            raise Refusal("hillclimb state %s differs from the campaign on %s" % (hstate, field))
    if canonical(sorted(theirs.get("guardrails", []), key=canonical)) != canonical(sorted(rails, key=canonical)):
        raise Refusal("hillclimb state guardrails %s differ from the required %s (paired-unit checks need their own "
                      "hillclimb state dir)" % (theirs.get("guardrails"), rails))


def same_decision_inputs(decision, runs, check, computed):
    """True when a recorded decision row was made from exactly these runs, checklist and guardrails."""
    mine = [{"arm": r["arm"], "value": r["value"], "errors": r.get("errors", 0)} for r in runs]
    return (canonical(decision.get("runs")) == canonical(mine) and canonical(decision.get("checklist")) == canonical(check)
            and canonical(decision.get("guardrails")) == canonical(computed))


def record_inputs(runs, check, seen, deltas):
    """The parse hillclimb.py record applies to its inputs, run before a slot is spent; returns (a, b, deltas)."""
    try:
        if not isinstance(runs, list) or not isinstance(seen, dict) or not isinstance(check, dict):
            raise TypeError("runs must be a JSON list; checklist and guardrails must be JSON objects")
        for r in runs:
            {"A": "A", "B": "B"}[r["arm"]]
            hc.num(r["value"])
            hc.num(r.get("errors", 0), 0, (int,))
        a = [finite(r["value"], "run value") for r in runs if r["arm"] == "A"]
        b = [finite(r["value"], "run value") for r in runs if r["arm"] == "B"]
        for v in seen.values():
            hc.num(v)
        if check.get("errors") is not None:
            hc.num(check["errors"], 0, (int,))
        if deltas is not None and (not isinstance(deltas, list) or not deltas):
            raise TypeError("paired deltas must be a non-empty JSON list")
        deltas = None if deltas is None else [finite(d, "paired delta") for d in deltas]
    except (TypeError, KeyError, AttributeError, ValueError) as exc:
        raise Refusal("malformed JSON input: %r" % exc)
    missing = [q for q in hc.BENCHMARK_QUESTIONS if not str(check.get(q) or "").strip()]
    if missing:
        raise Refusal("checklist lacks answers to: " + "; ".join(missing))
    if set(seen) & set(RESERVED):
        raise Refusal("guardrails JSON may not carry the computed fields %s" % ", ".join(RESERVED))
    return a, b, deltas


def hillclimb_state_ready(hstate, lock, rails, hid, runs, check, computed):
    """Refuse now whatever would make hillclimb.py refuse after confirm_begin; returns (initialized, decided rows)."""
    where = hc.worktree_of(hstate)
    if where:
        raise Refusal("hillclimb state dir is inside the Git worktree " + where)
    initialized, decided = os.path.lexists(J(hstate, "harness.lock.json")), []
    if initialized:
        check_hillclimb_lock(hstate, lock, rails)
        bad, _chain, rows = hc.read_log(hstate)
        if bad:
            raise Refusal("hillclimb decision log failed verification: " + "; ".join(bad))
        decided = [r for kind, r in rows if kind == "decision" and r["id"] == hid]
        if decided and not same_decision_inputs(decided[-1], runs, check, computed):
            raise Refusal("hillclimb decision %s was recorded from other inputs; refusing to adopt it" % hid)
        current = hc.open_hypothesis(rows)
        if not decided and current and current["id"] != hid:
            raise Refusal("hillclimb state has another open hypothesis %s" % current["id"])
        if not decided and not current and any(r["id"] == hid for _kind, r in rows):
            raise Refusal("hillclimb state already used id %s without a decision" % hid)
    else:
        stray = [name for name in ("decision.tsv", "state.json") if os.path.lexists(J(hstate, name))]
        if stray:
            raise Refusal("hillclimb state dir holds %s without harness.lock.json" % ", ".join(stray))
    os.makedirs(hstate, 0o700, exist_ok=True)
    if not os.access(hstate, os.W_OK | os.X_OK):
        raise Refusal("hillclimb state dir %s is not writable" % hstate)
    with open(J(hstate, ".lock"), "a") as held:  # released on close, before hillclimb.py takes it
        fcntl.flock(held, fcntl.LOCK_EX)
    return initialized, decided


def sealed_finalist(facts, batch_id, finalist_id):
    seal = next((s for s in facts["seals"] if s["batch_id"] == batch_id), None)
    finalist = next((f for f in (seal or {}).get("finalists", []) if f["id"] == finalist_id), None)
    if not finalist:
        raise Refusal("finalist %s is not in a sealed batch %s" % (finalist_id, batch_id))
    return seal, finalist


def receipt_list(args):
    """[(where, receipt)] in run order: --receipts-json lists paths or objects; --receipt-dir sorts *.json by name."""
    if args.receipt_dir:
        try:
            items = [n for n in sorted(os.listdir(args.receipt_dir)) if n.endswith(".json")]  # names, joined once below
        except OSError as exc:
            raise Refusal("cannot list --receipt-dir %s: %s" % (args.receipt_dir, exc))
        base = os.path.abspath(args.receipt_dir)
    else:
        items, base = load_input(args.receipts_json, "receipts"), os.path.dirname(os.path.abspath(args.receipts_json))
        if not isinstance(items, list):
            raise Refusal("--receipts-json must hold a JSON list of receipt paths or objects")
    out = []
    for i, item in enumerate(items, 1):
        if isinstance(item, str):
            path = J(base, item)
            out.append((path, load_input(path, "receipt")))
        elif isinstance(item, dict):
            out.append(("receipt %d" % i, item))
        else:
            raise Refusal("receipt %d is neither a path nor a JSON object" % i)
    if not out:
        raise Refusal("no scorer receipts given")
    return out


def prior_receipt_attempts(events, batch_id, finalist_id):
    return {a for e in events if e["kind"] in ("confirm_begin", "confirm_bind", "confirm")
            and (e["record"]["batch_id"], e["record"]["finalist_id"]) != (batch_id, finalist_id)
            for a in e["record"].get("receipt_attempts") or []}


def runs_from_receipts(receipts, lock, seal, finalist, used, scorer):
    """Verify every receipt against the sealed batch and derive the runs; never trusts a caller's run array."""
    want = {"batch_id": seal["batch_id"], "finalist_id": finalist["id"], "harness_sha256": harness_sha256(lock),
            "holdout_id": seal["holdout_id"], "holdout_sha256": seal["holdout_sha256"]}
    commits = {"A": finalist["baseline_commit"], "B": finalist["commit"]}
    runs, attempts, replicates, scorers = [], [], set(), set()
    for where, r in receipts:
        if not isinstance(r, dict) or r.get("schema") != RECEIPT_SCHEMA:
            raise Refusal("%s is not a %s object" % (where, RECEIPT_SCHEMA))
        for field, value in want.items():
            if r.get(field) != value:
                raise Refusal("%s: %s %r does not match the sealed %r" % (where, field, r.get(field), value))
        arm, attempt, replicate = r.get("arm"), r.get("attempt_id"), r.get("replicate_id")
        if arm not in commits:
            raise Refusal("%s: arm must be \"A\" or \"B\", got %r" % (where, arm))
        if r.get("commit") != commits[arm]:
            raise Refusal("%s: commit %r is not arm %s's sealed commit %r" % (where, r.get("commit"), arm, commits[arm]))
        if not isinstance(attempt, str) or not attempt.strip():
            raise Refusal("%s: attempt_id must be a non-empty string" % where)
        if attempt in attempts or attempt in used:
            raise Refusal("%s: attempt_id %r was already used; a receipt is spent once" % (where, attempt))
        if isinstance(replicate, bool) or not isinstance(replicate, (str, int)) or replicate == "":
            raise Refusal("%s: replicate_id must be a non-empty string or integer" % where)
        if (arm, canonical(replicate)) in replicates:
            raise Refusal("%s: replicate_id %r repeats on arm %s" % (where, replicate, arm))
        errors = r.get("errors")
        if isinstance(errors, bool) or not isinstance(errors, int) or errors < 0:
            raise Refusal("%s: errors must be a non-negative integer" % where)
        if scorer is not None and r.get("scorer_sha256") != scorer:
            raise Refusal("%s: scorer_sha256 %r is not %s" % (where, r.get("scorer_sha256"), scorer))
        attempts.append(attempt)
        replicates.add((arm, canonical(replicate)))
        scorers.add(r.get("scorer_sha256"))
        runs.append({"arm": arm, "value": finite(r.get("value"), where + " value"), "errors": errors})
    arms = [r["arm"] for r in runs]
    if any(x == y for x, y in zip(arms, arms[1:])):
        raise Refusal("receipts do not strictly alternate A/B in order")
    if len(scorers) > 1:
        raise Refusal("receipts name more than one scorer_sha256")
    if min(arms.count("A"), arms.count("B")) < seal["runs_required"]:
        raise Refusal("receipts give %d runs per arm; the seal requires %d" % (
            min(arms.count("A"), arms.count("B")), seal["runs_required"]))
    return runs, attempts


def unit_key(text, where):
    try:
        return groups.normalize_id(text, "unit id", where)
    except groups.GroupError as exc:
        raise Refusal(str(exc))


def deltas_from_receipts(receipts, runs, lock, seal, manifest):
    """Per-unit B - A deltas joining both arms on unit id (mean over replicates); None without unit_scores."""
    scores = [r.get("unit_scores") for _w, r in receipts]
    if all(u is None for u in scores):
        return None
    tables = []
    for (where, _r), u in zip(receipts, scores):
        if not isinstance(u, dict) or not u:
            raise Refusal("%s: unit_scores must be a non-empty object on every receipt or on none" % where)
        table = {unit_key(k, where): finite(v, where + " unit score") for k, v in u.items()}
        if len(table) != len(u):
            raise Refusal("%s: unit_scores repeats a unit id after whitespace/NFC normalization" % where)
        tables.append(table)
    if any(set(t) != set(tables[0]) for t in tables):
        raise Refusal("every receipt must score the same units; the A/B join would drop some")
    sealed = seal.get("holdout_groups")
    if manifest:  # row-keyed scores fold into their groups by the manifest the seal pinned
        if not sealed:
            raise Refusal("--manifest needs a batch sealed with --manifest")
        try:
            pairs = groups.read_manifest(manifest, sealed["row_col"], sealed["group_col"])
        except groups.GroupError as exc:
            raise Refusal(str(exc))
        if groups.fingerprint(pairs, lock["group_salt"])["canonical_manifest_sha256"] != sealed["canonical_manifest_sha256"]:
            raise Refusal("--manifest is not the manifest batch %s sealed" % seal["batch_id"])
        rows = dict(pairs)
        if set(tables[0]) != set(rows):
            raise Refusal("row-keyed unit_scores must cover exactly the sealed manifest's rows")
        folded = []
        for t in tables:
            by_group = {}
            for row, value in t.items():
                by_group.setdefault(rows[row], []).append(value)
            folded.append({g: statistics.mean(v) for g, v in by_group.items()})
        tables = folded
    if sealed and {groups.salted(lock["group_salt"], g) for g in tables[0]} != set(sealed["group_hashes"]):
        raise Refusal("unit_scores units are not exactly the sealed holdout groups (pass --manifest for row-keyed scores)")
    arm = [r["arm"] for r in runs]
    mean = lambda side, unit: statistics.mean(t[unit] for t, x in zip(tables, arm) if x == side)  # noqa: E731
    return [mean("B", unit) - mean("A", unit) for unit in sorted(tables[0])]


def cmd_confirm_promote(args, state):
    """confirm one sealed finalist through hillclimb.py; spends one slot whatever the outcome"""
    campaign = Campaign(state)
    lock = campaign.lock
    hstate = os.path.abspath(args.hillclimb_state_dir)
    if os.path.realpath(hstate) == os.path.realpath(state):
        raise Refusal("the hillclimb state dir must differ from the rapid state dir")
    sources = [x for x in (args.runs_json, args.receipts_json, args.receipt_dir) if x is not None]
    if len(sources) != 1:
        raise Refusal("pass exactly one of --runs-json, --receipts-json or --receipt-dir")
    by_receipt = args.runs_json is None
    if not by_receipt and lock.get("require_receipts"):
        raise Refusal("this campaign was initialized with --require-receipts; pass --receipts-json or --receipt-dir")
    if not by_receipt and (args.manifest or args.scorer_sha256):
        raise Refusal("--manifest and --scorer-sha256 apply to scorer receipts only")
    if by_receipt and args.paired_deltas_json:
        raise Refusal("with receipts, paired deltas derive from their unit_scores; --paired-deltas-json is refused")
    check = load_input(args.checklist_json, "checklist")
    seen = load_input(args.guardrails_json, "guardrails") if args.guardrails_json else {}
    events = campaign.events()
    facts = derived(lock, events)
    seal, finalist = sealed_finalist(facts, args.batch_id, args.finalist_id)
    attempts = digests = None
    if by_receipt:
        scorer = seal.get("scorer_sha256")
        if args.scorer_sha256 is not None and scorer is not None and args.scorer_sha256 != scorer:
            raise Refusal("--scorer-sha256 differs from the scorer batch %s sealed" % args.batch_id)
        receipts = receipt_list(args)
        runs, attempts = runs_from_receipts(receipts, lock, seal, finalist, prior_receipt_attempts(
            events, args.batch_id, args.finalist_id), scorer or args.scorer_sha256)
        deltas = deltas_from_receipts(receipts, runs, lock, seal, args.manifest)
        digests = [sha(canonical(r).encode()) for _w, r in receipts]
    else:
        runs = load_input(args.runs_json, "runs")
        deltas = load_input(args.paired_deltas_json, "paired deltas") if args.paired_deltas_json else None
    a, b, deltas = record_inputs(runs, check, seen, deltas)
    payload = {"batch_id": args.batch_id, "finalist_id": args.finalist_id, "hillclimb_state_dir": hstate,
               "runs": runs, "checklist": check, "guardrails": seen, "paired_deltas": deltas}
    if by_receipt:  # absent for --runs-json, so earlier confirmations replay unchanged
        payload["receipts_sha256"] = digests
    key = args.intent_key or "confirm:%s/%s" % (args.batch_id, args.finalist_id)
    hid = "%s/%s/%s" % (lock["campaign_id"], args.batch_id, args.finalist_id)  # campaign-bound hillclimb id
    done = replay(events, ("confirm",), key, payload)
    if done:
        emit({"replayed": True, "event": done})
        return 0
    begun = replay([e for e in events if not e["record"].get("reserved")], ("confirm_begin",), key, payload)
    slot = facts["begun"].get((args.batch_id, args.finalist_id))
    reserved = bool(slot and slot.get("reserved"))
    if not begun and slot and (not reserved or (args.batch_id, args.finalist_id) in facts["done"]):
        raise Refusal("slot for %s is already spent" % hid)
    if not begun and not slot and len(facts["begun"]) >= facts["K"]:
        raise Refusal("all K=%d confirmation slots are spent" % facts["K"])
    if not slot:
        check_reveal(facts, seal)
    receipt_facts = {} if not by_receipt else {"receipt_attempts": attempts, "receipts_sha256": digests,
                                                   "harness_sha256": harness_sha256(lock)}
    bind = {"receipt_digest": sha(canonical(receipt_facts).encode()) if by_receipt else None,
            "hillclimb_state_dir": hstate, "payload_sha256": sha(canonical(payload).encode())}
    prior_bind = next((e["record"] for e in events if e["kind"] == "confirm_bind"
                  and (e["record"]["batch_id"], e["record"]["finalist_id"]) == (args.batch_id, args.finalist_id)), None)
    if prior_bind and any(prior_bind.get(k) != v for k, v in bind.items()):
        raise Refusal("reserved slot for %s is bound to other inputs (%s); an interrupted settlement resumes only with "
                      "them" % (hid, ", ".join(k for k, v in bind.items() if prior_bind.get(k) != v)))
    require_clean_harness(campaign)
    k = seal["K"]
    bound = Fraction(seal["alpha"]["numerator"], seal["alpha"]["denominator"])
    paired = deltas is not None or finalist["claim_scope"] != "fixed_workload"
    if paired and deltas is None:
        raise Refusal("claim scope %s needs %s (paired-unit check)" % (
            finalist["claim_scope"], "unit_scores on every receipt" if by_receipt else "--paired-deltas-json"))
    rails = hillclimb_guardrails(lock, seal, paired)
    p = hc.rank_sum_p(a, b)
    n = min(len(a), len(b))
    pp, method = paired_unit_p(deltas) if paired else (None, None)
    computed = dict(seen, bonferroni_rank_sum_p=float(p), runs_per_arm_min=float(n))
    if paired:
        computed["paired_unit_p"] = float(pp)
    initialized, decided = hillclimb_state_ready(hstate, lock, rails, hid, runs, check, computed)
    work = J(state, "confirm")  # inputs are written before the slot is spent
    os.makedirs(work, 0o700, exist_ok=True)
    files = {}
    for name, data in (("runs", runs), ("checklist", check), ("guardrails", computed)):
        files[name] = J(work, "%s.%s.%s.json" % (args.batch_id, args.finalist_id, name))
        durable_save(files[name], data)
    if reserved and not prior_bind:  # bind before hillclimb.py runs, so an interruption cannot rebind or lend receipts
        events = campaign.append("confirm_bind", stamp(dict({"batch_id": args.batch_id, "finalist_id": args.finalist_id,
                                                             "hillclimb_id": hid}, **bind, **receipt_facts), key, payload))
    if not begun and not slot:
        events = campaign.append("confirm_begin", stamp(dict({"batch_id": args.batch_id, "finalist_id": args.finalist_id,
                                                               "hillclimb_id": hid, "hillclimb_state_dir": hstate,
                                                               "slot": len(facts["begun"]) + 1, "K": k}, **receipt_facts),
                                                          key, payload))
    if not initialized:  # NAME=value forms keep a leading '-' in free text from reading as a flag
        hillclimb("init", "--state-dir", hstate, "--harness", *sorted(lock["files"]), "--metric=" + lock["metric"],
                  "--direction", lock["direction"], "--min-effect", repr(lock["min_effect"]),
                  *["--guardrail=%s:%s:%r" % (g["name"], g["op"], g["threshold"]) for g in rails])
    if not decided:
        rows = hc.read_log(hstate)[2]
        if not any(kind == "hypothesis" and r["id"] == hid for kind, r in rows):
            hillclimb("hypothesize", "--state-dir", hstate, "--id", hid, "--hypothesis=" + finalist["hypothesis"],
                      "--expected-limiter=" + finalist["expected_limiter"])
        hillclimb("record", "--state-dir", hstate, "--id", hid, "--runs-json", files["runs"],
                  "--checklist-json", files["checklist"], "--guardrails-json", files["guardrails"])
        bad, chain, rows = hc.read_log(hstate)
        decided = [r for kind, r in rows if kind == "decision" and r["id"] == hid]
        if bad or not decided:
            raise Refusal("hillclimb decision log failed verification after record: %s" % "; ".join(bad))
    verdict = decided[-1]["verdict"]
    independent = p < bound and n >= seal["runs_required"] and (not paired or pp <= bound)
    outcome = {"keep": "confirmed_keep", "revert": "confirmed_revert", "inconclusive": "confirmed_inconclusive"}[verdict]
    if verdict == "keep" and not independent:
        outcome = "confirmed_revert"
    record = stamp({"batch_id": args.batch_id, "finalist_id": args.finalist_id, "hillclimb_id": hid,
                    "hillclimb_verdict": verdict, "hillclimb_reasons": decided[-1]["reasons"], "outcome": outcome,
                    "independent_check": independent, "rank_sum_p_exact": frac(p), "alpha": seal["alpha"], "K": k,
                    "runs_per_arm": n, "runs_required": seal["runs_required"],
                    "paired_unit_p_exact": frac(pp) if paired else None, "paired_method": method,
                    "commit": finalist["commit"], "baseline_commit": finalist["baseline_commit"],
                    "reserved_slot": reserved, **receipt_facts}, key, payload)
    events = campaign.append("confirm", record)
    emit({"event": events[-1]})
    return 2 if verdict == "keep" and not independent else 0


def cmd_reserve_confirm(args, state):
    """spend a confirmation slot (confirm_begin) before the scorer may see the holdout"""
    campaign = Campaign(state)
    lock = campaign.lock
    payload = {"batch_id": args.batch_id, "finalist_id": args.finalist_id}
    key = args.intent_key or "reserve:%s/%s" % (args.batch_id, args.finalist_id)
    events = campaign.events()
    facts = derived(lock, events)
    seal, finalist = sealed_finalist(facts, args.batch_id, args.finalist_id)
    prior = replay([e for e in events if e["record"].get("reserved")], ("confirm_begin",), key, payload)
    if not prior:
        hid = "%s/%s/%s" % (lock["campaign_id"], args.batch_id, args.finalist_id)
        if (args.batch_id, args.finalist_id) in facts["begun"]:
            raise Refusal("slot for %s is already spent" % hid)
        if len(facts["begun"]) >= facts["K"]:
            raise Refusal("all K=%d confirmation slots are spent" % facts["K"])
        check_reveal(facts, seal)
        require_clean_harness(campaign)
        prior = campaign.append("confirm_begin", stamp({
            "batch_id": args.batch_id, "finalist_id": args.finalist_id, "hillclimb_id": hid, "hillclimb_state_dir": None,
            "slot": len(facts["begun"]) + 1, "K": seal["K"], "reserved": True}, key, payload))[-1]
    emit({"event": prior, "receipt": {"schema": RECEIPT_SCHEMA, "batch_id": args.batch_id, "finalist_id": args.finalist_id,
                                      "harness_sha256": harness_sha256(lock), "holdout_id": seal["holdout_id"],
                                      "holdout_sha256": seal["holdout_sha256"], "scorer_sha256": seal["scorer_sha256"],
                                      "commit": {"A": finalist["baseline_commit"], "B": finalist["commit"]}}})
    return 0


def keep_rate(n, k, effect, trials, seed, min_effect):
    """Share of seeded Gaussian trials (unit sigma) where hillclimb.screen keeps and p < 1/(20K)."""
    rng, bound, kept = random.Random(seed), float(alpha(k)), 0
    for _ in range(trials):
        a, b = [rng.gauss(0, 1) for _ in range(n)], [rng.gauss(effect, 1) for _ in range(n)]
        runs = [{"arm": arm, "value": v} for pair in zip(a, b) for arm, v in zip("AB", pair)]
        verdict, _why, stats = hc.screen(runs, "higher", min_effect, [], {}, 0)
        kept += verdict == "keep" and stats["rank_sum_p"] < bound and n >= n_min(k)  # the reserved rails
    return kept / trials


def cmd_power_check(args):
    """advisory: estimated confirm keep-rate per effect size under the untouched screen rule"""
    k, needed = args.confirm_slots, n_min(args.confirm_slots)
    n = needed if args.runs_per_arm is None else args.runs_per_arm
    if not needed <= n <= hc.EXACT_MAX_N // 2:
        raise Refusal("--runs-per-arm must lie in n_min(K=%d) = %d .. %d" % (k, needed, hc.EXACT_MAX_N // 2))
    if args.trials > POWER_TRIALS_MAX:
        raise Refusal("--trials is capped at %d" % POWER_TRIALS_MAX)
    try:
        effects = [positive_float(x) for text in args.effect_sigma or ["1.5,2.0,3.0"] for x in text.split(",")]
    except ValueError:
        raise Refusal("--effect-sigma takes positive numbers, repeatable or comma-separated")
    rows, notes = [], []
    for d in effects:
        row = {"effect_sigma": d, "keep_rate": keep_rate(n, k, d, args.trials, args.seed, args.min_effect_sigma)}
        if n > needed:
            row["keep_rate_at_n_min"] = keep_rate(needed, k, d, args.trials, args.seed, args.min_effect_sigma)
            if row["keep_rate"] < row["keep_rate_at_n_min"]:
                notes.append("at %g sigma, %d runs per arm keep less often than n_min(K) = %d: the baseline-range guard "
                             "gain > max(A) - min(A) widens with n" % (d, n, needed))
        rows.append(row)
    report = {"advisory": True, "K": k, "alpha": frac(alpha(k)), "n_min": needed, "runs_per_arm": n,
              "trials": args.trials, "seed": args.seed, "min_effect_sigma": args.min_effect_sigma, "results": rows,
              "notes": notes, "rule": "hillclimb.screen keep (median gain >= min_effect and > max(A) - min(A), "
                                      "rank-sum p < 0.05, no errors) and rank-sum p < 1/(20K)"}
    if args.json:
        emit(report)
    else:
        print("\n".join(["advisory power pre-flight: K=%d alpha=1/%d n_min=%d runs_per_arm=%d trials=%d seed=%d" % (
            k, 20 * k, needed, n, args.trials, args.seed)] + ["  %g sigma: keep-rate %.3f%s" % (
                r["effect_sigma"], r["keep_rate"], " (%.3f at n_min)" % r["keep_rate_at_n_min"]
                if "keep_rate_at_n_min" in r else "") for r in rows] + ["  note: " + x for x in notes]))
    return 0


def summary_of(campaign):
    problems, events, _chain = campaign.read()
    lock = campaign.lock
    facts = derived(lock, events)
    curve, best = [], None
    for e in events:
        if e["kind"] not in ("screen", "crash"):
            continue
        r = e["record"]
        status = r["status"] if e["kind"] == "screen" else "crash"
        if status == "advance" or (status == "flat" and r.get("reference") is None and r.get("best_so_far") == r["value"]):
            best = {"attempt_id": r["attempt_id"], "commit": r["commit"], "value": r["value"]}
        curve.append({"seq": e["seq"], "attempt_id": r["attempt_id"], "value": r.get("value"),
                      "best_so_far": r.get("best_so_far"), "status": status})
    counts = {s: sum(c["status"] == s for c in curve) for s in MEASURED + ("fence_violation", "crash")}
    return {"schema": SCHEMA, "problems": problems + campaign.drift(), "metric": lock["metric"],
            "harness_sha256": harness_sha256(lock), "require_receipts": bool(lock.get("require_receipts")),
            "direction": lock["direction"], "attempts": len(facts["attempts"]), "counts": counts,
            "halt": facts["halt"], "crash_streak": facts["streak"], "best_candidate": best, "progress": curve,
            "remaining_attempts": lock["max_attempts"] - len(facts["attempts"]),
            "confirm_slots": {"K": facts["K"], "sealed": facts["sealed"], "spent": len(facts["begun"]),
                              "remaining_to_seal": facts["K"] - facts["sealed"], "runs_required": facts["runs_required"]},
            "sealed_batches": [{"batch_id": s["batch_id"], "holdout_id": s["holdout_id"],
                                "finalists": [f["id"] for f in s["finalists"]]} for s in facts["seals"]],
            "confirmations": [{"batch_id": r["batch_id"], "finalist_id": r["finalist_id"], "outcome": r["outcome"]}
                              for r in facts["done"].values()]}


def cmd_summary(args, state):
    """progress summary, progress curve and remaining budgets"""
    report = summary_of(Campaign(state))
    print(json.dumps(report, indent=1 if args.json else None, sort_keys=True))
    return 1 if report["problems"] else 0


def cmd_verify(args, state):
    """verify the screen.jsonl chain and the harness freeze"""
    campaign = Campaign(state)
    problems = campaign.read()[0] + campaign.drift()
    print("\n".join("PROBLEM " + p for p in problems) or "verify: ok")
    return 1 if problems else 0


def cmd_recover(args, state):
    """truncate a torn trailing line after a crash; refuses an edited prefix"""
    campaign = Campaign(state)
    path = J(state, LEDGER)
    data = read_bytes(path)
    size, want = load_json(J(state, STATE))
    if len(data) < size or sha(data[:size]) != want:
        raise Refusal("screen.jsonl prefix does not match screen.state.json; refusing to recover")
    recorded, chain, used, bad = parse_events(data[:size], campaign.genesis)
    if bad or used != size:
        raise Refusal("recorded prefix fails its chain (%s); refusing to recover" % (bad or "ends mid-event"))
    events, chain, tail_used, bad = parse_events(data[size:], chain, recorded)
    if bad:
        raise Refusal("a complete line after the recorded prefix fails the chain (%s); refusing" % bad)
    keep = size + tail_used
    if keep != len(data):
        with open(path, "r+b") as handle:
            handle.truncate(keep)
            handle.flush()
            os.fsync(handle.fileno())
    durable_save(J(state, STATE), [keep, sha(data[:keep])])
    emit({"removed_bytes": len(data) - keep, "adopted_events": len(events) - len(recorded), "events": len(events)})
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="rapid inner loop and sealed confirmation for brood-hillclimb")
    sub, req = parser.add_subparsers(dest="command", required=True), {"required": True}
    key = ("--intent-key", {"help": "idempotency key; an identical replay is a no-op, a different payload exits 2"})
    commands = (
        (cmd_init, "init", ("--harness", dict(req, nargs="+")), ("--editable", dict(req, nargs="+")),
         ("--metric", req), ("--direction", dict(req, choices=("higher", "lower"))),
         ("--min-effect", dict(req, type=hc.effect)), ("--budget-seconds", dict(req, type=positive_float)),
         ("--max-attempts", dict(req, type=positive_int)),
         ("--max-consecutive-crashes", dict(type=positive_int, default=3)),
         ("--confirm-slots", dict(type=positive_int, default=5)), ("--runs-per-arm", dict(type=positive_int)),
         ("--sampling-unit", dict(default="run_seed")), ("--claim-scope", dict(default="fixed_workload")),
         ("--scorer-mode", dict(default="two_process_frozen", choices=("two_process_frozen",))),
         ("--scorer-boundary", dict(default="same_uid_boundary", choices=("same_uid_boundary", "container_ro"))),
         ("--guardrail", dict(type=hc.guardrail, action="append", default=[], help="NAME:op:threshold")),
         ("--repo-dir", {}), ("--base-commit", {}), ("--group-salt-hex", {"help": "salt for group digests (default random)"}),
         ("--require-receipts", dict(action="store_true", help="confirm-promote refuses --runs-json")),
         ("--selftest-receipt", {"help": "PASS scorer_selftest.py receipt; a file-bound scorer must be a harness file"}),
         ("--judge-receipt", {"help": "PASS scorer_selftest.py judge-check receipt"}),
         ("--require-selftest", dict(action="store_true", help="refuse init without a harness-bound PASS selftest")),
         key),
        (cmd_check_fence, "check-fence", ("--repo-dir", req), ("--base-commit", {})),
        (cmd_record_screen, "record-screen", ("--attempt-id", req), ("--commit", req), ("--value", dict(req, type=float)),
         ("--duration-s", dict(req, type=float)), ("--repo-dir", {}), ("--base-commit", {}),
         ("--baseline-values-json", {}), ("--notes", {}), key),
        (cmd_record_crash, "record-crash", ("--attempt-id", req), ("--commit", req), ("--reason", req),
         ("--traceback-summary", {}), key),
        (cmd_seal, "seal", ("--batch-id", req), ("--finalists-json", req), ("--holdout-id", req),
         ("--holdout-sha256", req), ("--scorer-sha256", {}), ("--manifest", {"help": "TSV, CSV or JSONL row -> group map"}),
         ("--row-col", dict(default="row_id")), ("--group-col", dict(default="group_id")),
         ("--exclude-manifest", dict(action="append", default=[], help="train/dev manifest; groups must be disjoint")), key),
        (cmd_reserve_confirm, "reserve-confirm", ("--batch-id", req), ("--finalist-id", req), key),
        (cmd_confirm_promote, "confirm-promote", ("--batch-id", req), ("--finalist-id", req),
         ("--hillclimb-state-dir", req), ("--runs-json", {}), ("--receipts-json", {}), ("--receipt-dir", {}),
         ("--scorer-sha256", {}), ("--manifest", {"help": "fold row-keyed unit_scores into the sealed groups"}),
         ("--checklist-json", req), ("--guardrails-json", {}), ("--paired-deltas-json", {}), key),
        (cmd_summary, "summary", ("--json", dict(action="store_true"))),
        (cmd_verify, "verify"), (cmd_recover, "recover"))
    for func, name, *options in commands:
        command = sub.add_parser(name, help=func.__doc__)
        command.set_defaults(func=func)
        for flag, kwargs in [("--state-dir", req)] + list(options):
            command.add_argument(flag, **kwargs)
    power = sub.add_parser("power-check", help=cmd_power_check.__doc__)
    power.set_defaults(func=cmd_power_check)
    for flag, kwargs in (("--confirm-slots", dict(type=positive_int, default=5)), ("--runs-per-arm", dict(type=positive_int)),
                         ("--effect-sigma", dict(action="append", help="repeatable or comma-separated; default 1.5,2.0,3.0")),
                         ("--trials", dict(type=positive_int, default=1000)), ("--seed", dict(type=int, default=42)),
                         ("--min-effect-sigma", dict(type=hc.effect, default=0.0)), ("--json", dict(action="store_true"))):
        power.add_argument(flag, **kwargs)
    args = parser.parse_args(argv)
    try:
        if args.func is cmd_power_check:
            return cmd_power_check(args)
    except Refusal as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return 2
    state, init = args.state_dir, args.func is cmd_init
    try:
        if hc.worktree_of(state):
            raise Refusal("state dir is inside the Git worktree " + hc.worktree_of(state))
        if not init and not os.path.lexists(J(state, LOCK)):
            raise Refusal("state dir is not initialized")
        os.makedirs(state, 0o700, exist_ok=True)
        with open(J(state, ".lock"), "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            return args.func(args, state) or 0
    except (Refusal, OSError, ValueError) as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
