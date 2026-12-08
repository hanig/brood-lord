#!/usr/bin/env python3
"""Scorer self-test and cross-family LLM-judge agreement gate, run before any compute.

selftest     run a scorer on known-good and deliberately broken fixtures; good must
             score strictly better than every broken fixture. A crash, timeout,
             traceback, non-JSON or non-finite score is INCONCLUSIVE (exit 3) and never
             counts as catching a broken fixture. Exit 0 PASS, 1 FAIL, 3 INCONCLUSIVE.
judge-check  require a judge from a model family disjoint from every arm, and exact
             unweighted Cohen's kappa (overall and per arm) against human labels.
             Exit 0 PASS, 1 FAIL.
verify       offline receipt check: schema, PASS, internal consistency, scorer hash.
             Exit 0 ok, 1 problems.
Refused input exits 2. Receipts are evidence a same-UID writer could forge, not proof.
"""
import argparse
import csv
import datetime
import decimal
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
from fractions import Fraction

SELFTEST_KIND, JUDGE_KIND = "brood_scorer_selftest.v1", "brood_judge_check.v1"
KINDS = {"selftest": SELFTEST_KIND, "judge": JUDGE_KIND}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
TRACEBACK = "Traceback (most recent call last)"
CANT_TELL = {"cant_tell", "cannot_tell", "can't tell", "can't_tell", "cant tell", "null", ""}
TRUTHY = {"1", "true", "yes", "y"}
# Family tokens, never model ids: matched against every separator-split word of a model route.
FAMILIES = {
    "openai": ("openai", "gpt", "chatgpt", "codex", "davinci"),
    "anthropic": ("anthropic", "claude", "opus", "sonnet", "haiku", "mythos"),
    "google": ("google", "gemini", "gemma", "palm", "bard"),
    "meta": ("meta", "llama", "muse", "facebook"),
    "moonshot": ("moonshot", "moonshotai", "kimi"),
    "deepseek": ("deepseek",),
    "mistral": ("mistral", "mistralai", "mixtral", "codestral", "ministral", "magistral", "devstral"),
    "xai": ("xai", "x-ai", "grok"),
    "alibaba": ("alibaba", "qwen", "qwq", "dashscope"),
    "zhipu": ("zhipu", "zhipuai", "z-ai", "glm", "chatglm"),
    "microsoft": ("microsoft", "phi"),
    "amazon": ("amazon", "nova", "titan"),
    "cohere": ("cohere",),
    "minimax": ("minimax",),
}
ROUTE_SEPARATORS = r"[/:\-_.@\s]+"
# Each alias as a word sequence, so a hyphenated alias such as x-ai matches the words x, ai.
ALIAS_WORDS = [(tuple(w for w in re.split(ROUTE_SEPARATORS, token) if w), family)
               for family, tokens in FAMILIES.items() for token in tokens]
# Exact margins: shortest-repr decimals of IEEE doubles need well under 1000 digits.
EXACT = decimal.Context(prec=1000, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)


class Refusal(Exception):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def file_sha(path):
    with open(path, "rb") as handle:
        return sha(handle.read())


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_receipt(path, receipt):
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        handle.write(json.dumps(receipt, sort_keys=True, indent=1, allow_nan=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def reject_constant(token):
    """json parse_constant hook: NaN and Infinity are never numbers here."""
    raise ValueError("non-finite constant " + token)


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def parse_range(text):
    try:
        low, high = (float(part) for part in text.split(":"))
    except ValueError:
        raise argparse.ArgumentTypeError("range must be MIN:MAX, got %r" % text)
    if not (math.isfinite(low) and math.isfinite(high) and low <= high):
        raise argparse.ArgumentTypeError("range must be finite with MIN <= MAX, got %r" % text)
    return [low, high]


def finite(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a finite number, got %r" % text)
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("must be a finite number, got %r" % text)
    return value


def non_negative(text):
    value = finite(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be a finite number >= 0, got %r" % text)
    return value


def kappa_arg(text):
    value = finite(text)
    if not -1 <= value <= 1:
        raise argparse.ArgumentTypeError("kappa must lie in [-1, 1], got %r" % text)
    return value


def positive_int(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer >= 1, got %r" % text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be an integer >= 1, got %r" % text)
    return value


def fraction_arg(text):
    value = non_negative(text)
    if value > 1:
        raise argparse.ArgumentTypeError("must lie in [0, 1], got %r" % text)
    return value


# ---------------------------------------------------------------- selftest
def fixtures(paths, what):
    found = []
    for path in paths:
        if os.path.isdir(path):
            found += sorted(os.path.join(path, name) for name in os.listdir(path)
                            if os.path.isfile(os.path.join(path, name)))
        elif os.path.isfile(path):
            found.append(path)
        else:
            raise Refusal("%s fixture %s is not a readable file or directory" % (what, path))
    if not found:
        raise Refusal("no %s fixtures found" % what)
    return [os.path.abspath(p) for p in found]


def score_one(argv, fixture, timeout, key):
    """(score, None) or (None, reason): every failure mode is inconclusive, never a low score."""
    cmd = [a.replace("{fixture}", fixture) for a in argv]
    if not any("{fixture}" in a for a in argv):
        cmd.append(fixture)
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timeout after %gs" % timeout
    except OSError as exc:
        return None, "could not run scorer: %s" % exc
    out = done.stdout.decode("utf-8", "replace")
    err = done.stderr.decode("utf-8", "replace")
    if TRACEBACK in out or TRACEBACK in err:
        return None, "scorer printed a Python traceback"
    if done.returncode != 0:
        return None, "scorer exited %d" % done.returncode
    lines = [line for line in out.splitlines() if line.strip()]
    if not lines:
        return None, "scorer printed nothing"
    try:
        value = json.loads(lines[-1], parse_constant=reject_constant)
    except ValueError as exc:
        return None, "last stdout line is not finite JSON (%s)" % exc
    if isinstance(value, dict):
        value = value.get(key)
    if not is_number(value):
        return None, "score is not a finite number: %r" % (value,)
    return float(value), None


def exact(value):
    """The decimal a finite float prints as; arithmetic on these never overflows to inf."""
    return decimal.Decimal(repr(float(value)))


def exact_margin(direction, good, broken):
    if not good or not broken or any(v is None for v in good + broken):
        return None
    high, low = (min(good), max(broken)) if direction == "higher" else (min(broken), max(good))
    return EXACT.subtract(exact(high), exact(low))


def margin_of(direction, good, broken):
    """Recorded margin: a float when it is finite as a float, else its exact decimal string."""
    margin = exact_margin(direction, good, broken)
    if margin is None:
        return None
    as_float = float(margin)
    return as_float if math.isfinite(as_float) else str(margin)


def verdict(direction, good, broken, min_margin, good_range=None, broken_range=None):
    """(status, reasons) from scores alone; shared by selftest and verify so a receipt is re-judged."""
    if not good or not broken or any(v is None for v in good + broken):
        return "INCONCLUSIVE", ["a fixture produced no usable score; a crash never catches a broken fixture"]
    reasons = []
    margin = exact_margin(direction, good, broken)
    if margin <= 0:
        reasons.append("good fixtures do not score strictly %s than every broken fixture (margin %s)"
                       % ("higher" if direction == "higher" else "lower", margin_of(direction, good, broken)))
    elif margin < exact(min_margin):
        reasons.append("margin %s is below --min-margin %r" % (margin_of(direction, good, broken), min_margin))
    for name, scores, bounds in (("good", good, good_range), ("broken", broken, broken_range)):
        if bounds and any(not bounds[0] <= v <= bounds[1] for v in scores):
            reasons.append("%s scores %s fall outside %g:%g" % (name, scores, bounds[0], bounds[1]))
    return ("FAIL" if reasons else "PASS"), reasons


def names_file(argv, path):
    """True when an argv token resolves to path: the program via PATH, arguments via the cwd."""
    target = os.path.realpath(path)
    for i, token in enumerate(argv):
        if "{fixture}" in token:
            continue
        if i == 0 and os.sep not in token:
            token = shutil.which(token)
            if token is None:
                continue
        if os.path.realpath(token) == target:
            return True
    return False


def cmd_selftest(args):
    argv = shlex.split(args.scorer_cmd)
    if not argv:
        raise Refusal("--scorer-cmd is empty")
    if args.scorer_file and not os.path.isfile(args.scorer_file):
        raise Refusal("--scorer-file %s is not a readable file" % args.scorer_file)
    if args.scorer_file and not names_file(argv, args.scorer_file):
        raise Refusal("--scorer-file must appear in --scorer-cmd (%s is not one of its arguments)"
                      % args.scorer_file)
    good_paths, broken_paths = fixtures(args.good, "good"), fixtures(args.broken, "broken")
    if args.scorer_file:
        scorer_sha, source = file_sha(args.scorer_file), "file"
    else:
        scorer_sha, source = sha(canonical(argv).encode()), "command"
    runs = {}
    for name, paths in (("good", good_paths), ("broken", broken_paths)):
        runs[name] = [score_one(argv, p, args.timeout, args.score_key) for p in paths]
    good = [s for s, _ in runs["good"]]
    broken = [s for s, _ in runs["broken"]]
    status, reasons = verdict(args.direction, good, broken, args.min_margin, args.good_range, args.broken_range)
    inconclusive = [{"set": name, "fixture": path, "reason": why}
                    for name, paths in (("good", good_paths), ("broken", broken_paths))
                    for path, (_, why) in zip(paths, runs[name]) if why]
    receipt = {"schema_version": 1, "kind": SELFTEST_KIND, "status": status, "scorer_cmd": args.scorer_cmd,
               "scorer_sha256": scorer_sha, "scorer_sha256_source": source, "direction": args.direction,
               "good_scores": good, "broken_scores": broken, "margin": margin_of(args.direction, good, broken),
               "min_margin": args.min_margin, "good_range": args.good_range, "broken_range": args.broken_range,
               "good_fixtures": good_paths, "broken_fixtures": broken_paths,
               "good_fixture_digests": [file_sha(p) for p in good_paths],
               "broken_fixture_digests": [file_sha(p) for p in broken_paths],
               "inconclusive": inconclusive, "reasons": reasons, "checked_at": now()}
    if args.out:
        write_receipt(args.out, receipt)
    print(json.dumps(dict(receipt, verdict="SELFTEST_" + status), sort_keys=True, indent=1))
    return {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 3}[status]


# ---------------------------------------------------------------- judge-check
def family_of(model):
    """Sorted recognized families named anywhere in a model route; empty when none is recognized.

    Only FAMILIES tokens ever become families: an unlisted vendor or router names nothing, so a
    route naming no recognized family is never disjoint. A word also matches by its leading letters
    (gpt4 -> gpt). Naming an extra family can only make disjointness fail, never pass."""
    words = [w for w in re.split(ROUTE_SEPARATORS, str(model).strip().lower()) if w]
    candidates = []
    for word in words:
        lead = re.match(r"[a-z]+", word)
        candidates.append({word, lead.group(0)} if lead else {word})
    found = set()
    for alias, family in ALIAS_WORDS:
        span = len(alias)
        if any(all(alias[k] in candidates[i + k] for k in range(span))
               for i in range(len(words) - span + 1)):
            found.add(family)
    if any(re.match(r"o\d", word) for word in words):
        found.add("openai")  # the o-series reasoning line
    return sorted(found)


def is_cant_tell(row):
    flag = row.get("cant_tell")
    if flag is True or str(flag).strip().lower() in TRUTHY:
        return True
    return any(row.get(k) is None or str(row.get(k)).strip().lower() in CANT_TELL
               for k in ("human_label", "judge_label"))


def read_labels(path):
    with open(path, "rb") as handle:
        data = handle.read()
    text = data.decode("utf-8")
    try:
        rows = json.loads(text)
        if isinstance(rows, dict):
            rows = rows.get("labels")
    except ValueError:
        rows = list(csv.DictReader(text.splitlines(), delimiter="\t"))
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        raise Refusal("--labels must be a non-empty JSON list (or {\"labels\": [...]}) or TSV with a header")
    seen = set()
    for i, row in enumerate(rows):
        for need in ("arm", "item_id"):
            if row.get(need) in (None, ""):
                raise Refusal("label row %d has no %s" % (i, need))
        key = (str(row["arm"]), str(row["item_id"]))
        if key in seen:
            raise Refusal("duplicate label row for arm %s item %s" % key)
        seen.add(key)
    return rows, sha(data)


def cohen_kappa(pairs):
    """Exact unweighted Cohen's kappa; None when chance agreement is 1 (constant labels)."""
    n = len(pairs)
    if not n:
        return None
    observed = Fraction(sum(1 for h, j in pairs if h == j), n)
    cats = {c for pair in pairs for c in pair}
    expected = sum(Fraction(sum(1 for h, _ in pairs if h == c), n) *
                   Fraction(sum(1 for _, j in pairs if j == c), n) for c in cats)
    if expected == 1:
        return None
    return float((observed - expected) / (1 - expected))


def judge_failures(disjoint, overall, per_arm, rate, n_scored, min_kappa, max_cant_tell, min_labels):
    reasons = []
    if not disjoint:
        reasons.append("judge family is unknown or shares a family with an arm")
    if n_scored < min_labels:
        reasons.append("only %d scored labels; --min-labels is %d" % (n_scored, min_labels))
    if overall is None or overall < min_kappa:
        reasons.append("overall kappa %s is below %g (None means constant labels)" % (overall, min_kappa))
    for arm, rec in sorted(per_arm.items()):
        if rec["kappa"] is None or rec["kappa"] < min_kappa:
            reasons.append("arm %s kappa %s is below %g" % (arm, rec["kappa"], min_kappa))
    if rate is None or rate > max_cant_tell:
        reasons.append("can't-tell rate %s exceeds %g" % (rate, max_cant_tell))
    return reasons


def disjoint_families(judge_family, arm_families):
    arms = [set(f) for f in arm_families]
    return bool(judge_family) and bool(arms) and all(arms) and not set(judge_family) & set().union(*arms)


def cmd_judge_check(args):
    rows, labels_sha = read_labels(args.labels)
    judge_family = family_of(args.judge_model)
    arm_families = [family_of(m) for m in args.arm_model]
    disjoint = disjoint_families(judge_family, arm_families)
    scored, by_arm, cant = [], {}, 0
    for row in rows:
        arm = str(row["arm"])
        by_arm.setdefault(arm, {"pairs": [], "cant_tell": 0})
        if is_cant_tell(row):
            cant += 1
            by_arm[arm]["cant_tell"] += 1
            continue
        pair = (str(row["human_label"]).strip(), str(row["judge_label"]).strip())
        scored.append(pair)
        by_arm[arm]["pairs"].append(pair)
    per_arm = {arm: {"kappa": cohen_kappa(v["pairs"]), "n_scored": len(v["pairs"]),
                     "cant_tell": v["cant_tell"]} for arm, v in sorted(by_arm.items())}
    overall, rate = cohen_kappa(scored), cant / len(rows)
    reasons = judge_failures(disjoint, overall, per_arm, rate, len(scored),
                             args.min_kappa, args.max_cant_tell, args.min_labels)
    status = "FAIL" if reasons else "PASS"
    receipt = {"schema_version": 1, "kind": JUDGE_KIND, "status": status, "judge_model": args.judge_model,
               "judge_family": "+".join(judge_family) or None, "judge_families": judge_family,
               "arm_models": args.arm_model, "arm_families": arm_families, "disjoint_family": disjoint,
               "overall_kappa": overall, "per_arm": per_arm, "cant_tell_rate": rate,
               "n_labels": len(rows), "n_scored": len(scored), "labels_sha256": labels_sha,
               "min_kappa": args.min_kappa, "max_cant_tell": args.max_cant_tell,
               "min_labels": args.min_labels, "reasons": reasons, "checked_at": now()}
    if args.out:
        write_receipt(args.out, receipt)
    print(json.dumps(dict(receipt, verdict="JUDGE_" + status), sort_keys=True, indent=1))
    return 0 if status == "PASS" else 1


# ---------------------------------------------------------------- verify
SELFTEST_FIELDS = ("status", "scorer_cmd", "scorer_sha256", "scorer_sha256_source", "direction",
                   "good_scores", "broken_scores", "margin", "min_margin", "good_fixture_digests",
                   "broken_fixture_digests", "checked_at")
JUDGE_FIELDS = ("status", "judge_model", "arm_models", "disjoint_family", "overall_kappa", "per_arm",
                "cant_tell_rate", "n_labels", "n_scored", "labels_sha256", "min_kappa",
                "max_cant_tell", "min_labels", "checked_at")


def valid_range(bounds):
    return bounds is None or (isinstance(bounds, list) and len(bounds) == 2 and all(map(is_number, bounds))
                              and bounds[0] <= bounds[1])


def recheck_selftest(r):
    if r["direction"] not in ("higher", "lower") or r["scorer_sha256_source"] not in ("file", "command"):
        return ["direction or scorer_sha256_source is invalid"]
    if not HEX64.match(str(r["scorer_sha256"])):
        return ["scorer_sha256 is not 64 lowercase hex digits"]
    scores = r["good_scores"] + r["broken_scores"]
    if not all(s is None or is_number(s) for s in scores):
        return ["scores must be finite numbers or null"]
    if not is_number(r["min_margin"]) or r["min_margin"] < 0:
        return ["min_margin must be a finite number >= 0"]
    if not (valid_range(r.get("good_range")) and valid_range(r.get("broken_range"))):
        return ["good_range and broken_range must be null or finite [MIN, MAX] with MIN <= MAX"]
    status, _ = verdict(r["direction"], r["good_scores"], r["broken_scores"], r["min_margin"],
                        r.get("good_range"), r.get("broken_range"))
    if status != r["status"] or r["margin"] != margin_of(r["direction"], r["good_scores"], r["broken_scores"]):
        return ["recorded status %s or margin disagrees with its own scores (%s)" % (r["status"], status)]
    if len(r["good_fixture_digests"]) != len(r["good_scores"]) or \
            len(r["broken_fixture_digests"]) != len(r["broken_scores"]):
        return ["fixture digests do not pair with scores"]
    return []


def recheck_judge(r):
    if not (is_number(r["min_kappa"]) and -1 <= r["min_kappa"] <= 1):
        return ["min_kappa must be a finite number in [-1, 1]"]
    if not (is_number(r["max_cant_tell"]) and 0 <= r["max_cant_tell"] <= 1):
        return ["max_cant_tell must be a finite number in [0, 1]"]
    if not (isinstance(r["min_labels"], int) and not isinstance(r["min_labels"], bool) and r["min_labels"] >= 1):
        return ["min_labels must be an integer >= 1"]
    families = family_of(r["judge_model"])
    arms = [family_of(m) for m in r["arm_models"]]
    if disjoint_families(families, arms) != r["disjoint_family"]:
        return ["disjoint_family disagrees with the recorded model routes"]
    if not isinstance(r["per_arm"], dict) or not all(isinstance(v, dict) for v in r["per_arm"].values()):
        return ["per_arm must map arm -> {kappa, n_scored, cant_tell}"]
    reasons = judge_failures(r["disjoint_family"], r["overall_kappa"], r["per_arm"], r["cant_tell_rate"],
                             r["n_scored"], r["min_kappa"], r["max_cant_tell"], r["min_labels"])
    if ("FAIL" if reasons else "PASS") != r["status"]:
        return ["recorded status %s disagrees with its own figures" % r["status"]]
    return []


def check_receipt(path, kind, scorer_file=None):
    """(receipt, problems); problems is empty only for a well-formed, self-consistent PASS receipt."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
        receipt = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
    except (OSError, ValueError) as exc:
        return None, ["receipt %s is unreadable: %s" % (path, exc)]
    if not isinstance(receipt, dict) or receipt.get("kind") != KINDS[kind] or receipt.get("schema_version") != 1:
        return None, ["receipt %s is not a %s schema_version 1 receipt" % (path, KINDS[kind])]
    missing = [f for f in (SELFTEST_FIELDS if kind == "selftest" else JUDGE_FIELDS) if f not in receipt]
    if missing:
        return receipt, ["receipt lacks " + ", ".join(missing)]
    try:
        problems = (recheck_selftest if kind == "selftest" else recheck_judge)(receipt)
    except (TypeError, ValueError, AttributeError, KeyError) as exc:
        problems = ["receipt fields are malformed: %s" % exc]
    if receipt["status"] != "PASS":
        problems.append("receipt status is %s, not PASS" % receipt["status"])
    if kind == "selftest" and scorer_file and not problems:
        if receipt["scorer_sha256_source"] != "file" or receipt["scorer_sha256"] != file_sha(scorer_file):
            problems.append("scorer_sha256 does not match %s" % scorer_file)
    receipt["receipt_sha256"] = sha(raw)
    return receipt, problems


def bind_receipts(selftest, judge, require, harness_digests, direction):
    """Lock fields for init's receipt flags; raises Refusal. Adds nothing when no flag is given."""
    fields = {}
    if require and not selftest:
        raise Refusal("--require-selftest needs --selftest-receipt")
    if selftest:
        r, problems = check_receipt(selftest, "selftest")
        if problems:
            raise Refusal("--selftest-receipt: " + "; ".join(problems))
        bound = r["scorer_sha256_source"] == "file"
        if bound and r["scorer_sha256"] not in harness_digests:
            raise Refusal("--selftest-receipt scorer_sha256 %s matches no frozen harness file" % r["scorer_sha256"])
        if require and not bound:
            raise Refusal("--require-selftest needs a receipt bound to a frozen scorer file (--scorer-file)")
        if r["direction"] != direction:
            raise Refusal("--selftest-receipt direction %s differs from campaign direction %s"
                          % (r["direction"], direction))
        fields["selftest"] = {k: r[k] for k in ("receipt_sha256", "scorer_sha256", "scorer_sha256_source",
                                                "margin", "direction", "checked_at")}
    if judge:
        r, problems = check_receipt(judge, "judge")
        if problems:
            raise Refusal("--judge-receipt: " + "; ".join(problems))
        fields["judge_check"] = {k: r.get(k) for k in ("receipt_sha256", "judge_model", "judge_family",
                                                       "arm_models", "overall_kappa", "n_scored",
                                                       "labels_sha256", "checked_at")}
    if require:
        fields["require_selftest"] = True
    return fields


def cmd_verify(args):
    receipt, problems = check_receipt(args.receipt, args.kind or (
        "judge" if _peek_kind(args.receipt) == JUDGE_KIND else "selftest"), args.scorer_file)
    print("\n".join("PROBLEM " + p for p in problems) or "verify: ok %s" % receipt["kind"])
    return 1 if problems else 0


def _peek_kind(path):
    try:
        with open(path, "rb") as handle:
            return json.loads(handle.read().decode("utf-8")).get("kind")
    except (OSError, ValueError, AttributeError):
        return None


def main(argv=None):
    top = argparse.ArgumentParser(description="scorer self-test and cross-family judge agreement gate")
    sub = top.add_subparsers(dest="command", required=True)
    st = sub.add_parser("selftest", help="good fixtures must beat every broken fixture")
    st.add_argument("--scorer-cmd", required=True, help="command; {fixture} is replaced, else appended")
    st.add_argument("--good", required=True, nargs="+")
    st.add_argument("--broken", required=True, nargs="+")
    st.add_argument("--direction", required=True, choices=("higher", "lower"))
    st.add_argument("--min-margin", type=non_negative, default=0.0)
    st.add_argument("--good-range", type=parse_range)
    st.add_argument("--broken-range", type=parse_range)
    st.add_argument("--scorer-file", help="bind the receipt to this file's SHA-256")
    st.add_argument("--score-key", default="score", help="key when the last stdout line is a JSON object")
    st.add_argument("--timeout", type=non_negative, default=60.0)
    st.add_argument("--out")
    jc = sub.add_parser("judge-check", help="validate an LLM judge against human labels")
    jc.add_argument("--judge-model", required=True)
    jc.add_argument("--arm-model", required=True, action="append")
    jc.add_argument("--labels", required=True)
    jc.add_argument("--min-labels", type=positive_int, default=100)
    jc.add_argument("--min-kappa", type=kappa_arg, default=0.6)
    jc.add_argument("--max-cant-tell", type=fraction_arg, default=0.15)
    jc.add_argument("--out")
    ve = sub.add_parser("verify", help="check a receipt offline")
    ve.add_argument("--receipt", required=True)
    ve.add_argument("--kind", choices=tuple(KINDS))
    ve.add_argument("--scorer-file")
    args = top.parse_args(argv)
    try:
        return {"selftest": cmd_selftest, "judge-check": cmd_judge_check, "verify": cmd_verify}[args.command](args)
    except (Refusal, OSError, UnicodeDecodeError) as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
