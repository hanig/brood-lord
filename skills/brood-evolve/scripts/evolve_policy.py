#!/usr/bin/env python3
"""Pure deterministic policy for brood-evolve: no I/O, clock, network or model.

Every draw uses random.Random("<seed>:<gen>:<slot>"). String seeds are hashed
with SHA-512, so draws depend on neither PYTHONHASHSEED nor the Python minor
version. Callers pass plain dicts; nothing here reads or writes files.
"""
import ast
import bisect
import builtins
import fnmatch
import hashlib
import keyword
import math
import posixpath
import random
import re
import textwrap

TRANSITIONS = {
    None: ("DRAFTED",), "DRAFTED": ("MUTATED",),
    "MUTATED": ("DUPLICATE", "NEAR_SKIPPED", "FENCE_VIOLATION", "QUEUED_EVAL"),
    "QUEUED_EVAL": ("EVALUATING",),
    "EVALUATING": ("SCORED", "BUGGY", "TIMEOUT", "EVAL_INFRA_FAILED", "INVALID_EVAL"),
    "SCORED": ("ELITE", "ARCHIVED", "DOMINATED", "PROMOTION_REQUESTED"),
    "ELITE": ("PROMOTION_REQUESTED",), "BUGGY": ("DEAD",),
    "PROMOTION_REQUESTED": ("CONFIRMED_KEEP", "CONFIRMED_REVERT"),
}
EVAL_RESULTS = TRANSITIONS["EVALUATING"]
STYLES = ("diff", "rewrite", "crossover", "merge")
PAIRED = ("crossover", "merge")  # need another node, so never a draft's arm
SELECTORS = ("weighted", "ucb_offspring", "pareto")
MAX_SLICES, MAX_DIAG_CHARS, MAX_DIAG_KEY, MAX_DIAG_VALUE = 64, 1200, 64, 200
NOVELTY_MODES = ("audit_sample", "redirect")
DIRECTIVES = "## Directives"
HEX40, HEX64 = re.compile(r"[0-9a-f]{40}\Z"), re.compile(r"[0-9a-f]{64}\Z")
DEFAULTS = {
    "islands": {"count": 4, "migration_interval": 20},
    "debug": {"max_consecutive": 2, "max_total": 3, "max_children": 2,
              "max_fraction": 0.25, "probability": 0.5},
    "novelty": {"mode": "audit_sample", "threshold": 0.85, "audit_rate": 5,
                "audit_ratio": 9, "skeleton_cap": 3, "redirect_base_cap": 2},
    "parent_selector": {"mode": "weighted", "lambda": 1.0, "exploration": 0.2, "ucb_c": 1.0},
    "meta": {"cadence": 10, "max_chars": 2000, "min_citations": 3},
}
REQUIRED = ("base_commit", "editable", "harness", "objective", "descriptors", "arms",
            "budgets", "seed")
SCALARS = {"arm_ucb_c": 1.0, "inspirations": 2}
BOUNDS = {  # (section, key): (low, high, integer); debug caps are the ratified ceilings
    ("islands", "count"): (1, 64, True), ("islands", "migration_interval"): (1, None, True),
    ("debug", "max_consecutive"): (0, 2, True), ("debug", "max_total"): (0, 3, True),
    ("debug", "max_children"): (0, 2, True), ("debug", "max_fraction"): (0, 0.30, False),
    ("debug", "probability"): (0, 1, False), ("novelty", "threshold"): (0.05, 1, False),
    ("novelty", "audit_rate"): (1, None, True), ("novelty", "audit_ratio"): (0, None, True),
    ("novelty", "skeleton_cap"): (0, None, True),
    ("novelty", "redirect_base_cap"): (0, None, True),
    ("parent_selector", "lambda"): (0, None, False),
    ("parent_selector", "exploration"): (0, 1, False),
    ("parent_selector", "ucb_c"): (0, None, False), ("meta", "cadence"): (1, None, True),
    ("meta", "max_chars"): (1, None, True), ("meta", "min_citations"): (3, None, True),
    ("arm_ucb_c", ""): (0, None, False), ("inspirations", ""): (0, 8, True),
}


class ConfigError(ValueError):
    pass


def walk(status, path):
    """Return the final status after `path`, refusing any illegal transition."""
    for nxt in path:
        if nxt not in TRANSITIONS.get(status, ()):
            raise ValueError("illegal transition %s -> %s" % (status, nxt))
        status = nxt
    return status


def _num(value, name, low=None, high=None, integer=False):
    kinds = (int,) if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds) or not finite(value):
        raise ConfigError("%s must be a finite %s" % (name, "integer" if integer else "number"))
    if (low is not None and value < low) or (high is not None and value > high):
        raise ConfigError("%s must be in [%s, %s]" % (name, low, high))
    return value


def normalize_config(raw):
    """Validate a campaign config and return it with every default pinned."""
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    known = set(REQUIRED) | set(DEFAULTS) | set(SCALARS) | {"schema"}
    extra = sorted(set(raw) - known)
    if extra:
        raise ConfigError("unknown config keys: %s" % ", ".join(extra))
    missing = [k for k in REQUIRED if k not in raw]
    if missing:
        raise ConfigError("missing config keys: %s" % ", ".join(missing))
    cfg = {k: raw[k] for k in REQUIRED}
    for key, default in DEFAULTS.items():
        given = raw.get(key, {})
        if not isinstance(given, dict) or set(given) - set(default):
            raise ConfigError("%s accepts only %s" % (key, ", ".join(sorted(default))))
        cfg[key] = dict(default, **given)
    for key, default in SCALARS.items():
        cfg[key] = raw.get(key, default)
    if not isinstance(cfg["base_commit"], str) or not HEX40.match(cfg["base_commit"]):
        raise ConfigError("base_commit must be a lowercase 40-hex commit SHA")
    if (not isinstance(cfg["editable"], list) or not cfg["editable"]
            or not all(canonical_relpath(g) for g in cfg["editable"])):
        raise ConfigError("editable must be a non-empty JSON list of canonical relative globs")
    if (not isinstance(cfg["harness"], dict) or not cfg["harness"]
            or not all(canonical_relpath(k) for k in cfg["harness"])
            or not all(isinstance(v, str) and HEX64.match(v) for v in cfg["harness"].values())):
        raise ConfigError("harness must map each canonical relative path to its SHA-256")
    if not isinstance(cfg["seed"], str) or not cfg["seed"]:
        raise ConfigError("seed must be a non-empty string")
    obj = cfg["objective"]
    if not isinstance(obj, dict) or set(obj) - {"metric", "direction", "min_delta", "guardrails"}:
        raise ConfigError("objective accepts metric, direction, min_delta, guardrails")
    if not isinstance(obj.get("metric"), str) or obj.get("direction") not in ("higher", "lower"):
        raise ConfigError("objective needs metric and direction higher|lower")
    cfg["objective"] = obj = dict({"min_delta": 0.0, "guardrails": []}, **obj)
    _num(obj["min_delta"], "objective.min_delta", 0)
    if not isinstance(obj["guardrails"], list):
        raise ConfigError("objective.guardrails must be a JSON list")
    for g in obj["guardrails"]:
        if (not isinstance(g, dict) or set(g) != {"metric", "op", "threshold"}
                or g["op"] not in OPS or not isinstance(g["metric"], str)):
            raise ConfigError("guardrail must be {metric, op (<=,>=,<,>), threshold}")
        _num(g["threshold"], "guardrail threshold")
    validate_axes(cfg["descriptors"], obj["metric"])
    arms = cfg["arms"]
    if not isinstance(arms, list) or not arms:
        raise ConfigError("arms must be a non-empty JSON list")
    seen = set()
    for arm in arms:
        if (not isinstance(arm, dict) or set(arm) != {"arm_id", "route", "style", "enabled"}
                or not isinstance(arm["arm_id"], str) or not arm["arm_id"]
                or not isinstance(arm["route"], str) or arm["style"] not in STYLES
                or not isinstance(arm["enabled"], bool) or arm["arm_id"] in seen):
            raise ConfigError("each arm is {arm_id (unique), route, style "
                              "diff|rewrite|crossover|merge, enabled}")
        seen.add(arm["arm_id"])
    if not any(a["enabled"] and a["style"] not in PAIRED for a in arms):
        raise ConfigError("at least one enabled arm must be diff or rewrite (drafts have no inspirations)")
    b = cfg["budgets"]
    if not isinstance(b, dict) or set(b) != {"max_nodes", "max_evals"}:
        raise ConfigError("budgets must be {max_nodes, max_evals}")
    for k in b:
        _num(b[k], "budgets." + k, 1, integer=True)
    for (sec, key), (low, high, integer) in sorted(BOUNDS.items(), key=str):
        _num(cfg[sec][key] if key else cfg[sec], ".".join(filter(None, (sec, key))),
             low, high, integer)
    m = cfg["meta"]
    if m["cadence"] < m["min_citations"]:
        raise ConfigError("meta.cadence must be >= meta.min_citations, or the scratchpad deadlocks")
    # Room for the directives line, min_citations ids (each plus a separator) and 16 more.
    id_width = max(5, len("n%04d" % cfg["budgets"]["max_nodes"]))
    need = len(DIRECTIVES + "\n") + (id_width + 1) * m["min_citations"] + 16
    if m["max_chars"] < need:
        raise ConfigError("meta.max_chars must be >= %d to fit '%s' and %d node ids, or "
                          "record-meta deadlocks" % (need, DIRECTIVES, m["min_citations"]))
    if cfg["novelty"]["mode"] not in NOVELTY_MODES:
        raise ConfigError("novelty.mode must be audit_sample or redirect")
    if cfg["parent_selector"]["mode"] not in SELECTORS:
        raise ConfigError("parent_selector.mode must be weighted, ucb_offspring or pareto")
    return cfg


def validate_axes(axes, metric):
    if not isinstance(axes, list) or not axes:
        raise ConfigError("descriptors must be a non-empty JSON list")
    names = set()
    for axis in axes:
        if not isinstance(axis, dict) or set(axis) != {"name", "edges"}:
            raise ConfigError("descriptor is {name, edges}")
        name, edges = axis["name"], axis["edges"]
        if not isinstance(name, str) or not name or name in names:
            raise ConfigError("descriptor names must be unique strings")
        if name == metric:
            raise ConfigError("descriptor %r is the objective; fitness cannot be a behavior axis" % name)
        if not isinstance(edges, list) or not edges:
            raise ConfigError("descriptor %s needs fixed bin edges" % name)
        for e in edges:
            _num(e, "descriptor %s edge" % name)
        if any(b <= a for a, b in zip(edges, edges[1:])):
            raise ConfigError("descriptor %s edges must strictly increase" % name)
        names.add(name)


OPS = {"<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b,
       "<": lambda a, b: a < b, ">": lambda a, b: a > b}


def finite(value):
    """A non-bool int or float that is a finite double; a too-large int is not."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def cell_of(axes, behavior):
    """Bin a behavior vector with bisect_right; refuse missing or non-finite values."""
    idx = []
    for axis in axes:
        value = behavior.get(axis["name"]) if isinstance(behavior, dict) else None
        if not finite(value):
            raise ValueError("descriptor %s is not a finite number" % axis["name"])
        idx.append(str(bisect.bisect_right(axis["edges"], value)))
    return ",".join(idx)


def fitness(value, direction):
    return float(value) if direction == "higher" else -float(value)


def guardrails_ok(guardrails, metrics):
    return all(finite(metrics.get(g["metric"])) and OPS[g["op"]](metrics[g["metric"]], g["threshold"])
               for g in guardrails)


def zscores(fits):
    """Population z-scores; math.fsum keeps them independent of dict order.

    Values are first scaled by a power of two so |u| < 1: exact for normal
    floats, so ordinary inputs give the same bits, and no finite input overflows.
    """
    if not fits:
        return {}
    n = len(fits)
    shift = math.frexp(max(abs(v) for v in fits.values()))[1]
    u = {k: math.ldexp(v, -shift) for k, v in fits.items()}
    mean = math.fsum(u.values()) / n
    sd = math.sqrt(math.fsum((v - mean) ** 2 for v in u.values()) / n)
    return {k: 0.0 if sd == 0 else (v - mean) / sd for k, v in u.items()}


def median(values):
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0


def sigmoid(x):
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def rng_for(seed, gen, slot):
    return random.Random("%s:%s:%s" % (seed, gen, slot))


def weighted_draw(rng, items, weights):
    total = math.fsum(weights)
    if total <= 0:
        return items[int(rng.random() * len(items))]
    u, acc = rng.random() * total, 0.0
    for item, w in zip(items, weights):
        acc += w
        if u < acc:
            return item
    return items[-1]


def shinka_weights(pool, z, offspring, lam):
    """sigmoid(lambda * (z_i - median z)) * 1 / (1 + offspring_i)."""
    med = median([z[c] for c in pool])
    return [sigmoid(lam * (z[c] - med)) / (1.0 + offspring[c]) for c in pool]


def select_parent(rng, pool, z, offspring, occupants, sel, slices=None, direction="higher"):
    """Return (parent, how) from a sorted pool, or (None, None) when empty.

    `pareto` draws from the pool's per-slice non-dominated front, weighted by
    (1 + slices won) / (1 + offspring), with the same rng; with fewer than two
    sliced candidates it is `weighted`. `slices` maps node id -> slice_scores.
    """
    if not pool:
        return None, None
    if sel["mode"] == "pareto":
        sliced = {c: {"slice_scores": (slices or {}).get(c)} for c in pool
                  if (slices or {}).get(c)}
        if len(sliced) >= 2:
            front = pareto_front(sliced, direction) or sorted(sliced)
            wins = slice_win_counts(sliced, direction)
            return weighted_draw(rng, front, [(1.0 + wins[c]) / (1.0 + offspring[c])
                                              for c in front]), "pareto"
        sel = dict(sel, mode="weighted")
    if sel["mode"] == "ucb_offspring":
        total = sum(offspring[c] for c in pool) + 1
        def score(c):
            return z[c] + sel["ucb_c"] * math.sqrt(math.log(total + 1) / (1.0 + offspring[c]))
        return sorted(pool, key=lambda c: (-score(c), c))[0], "ucb_offspring"
    explore = [c for c in occupants if c in pool]
    if explore and rng.random() < sel["exploration"]:
        return explore[int(rng.random() * len(explore))], "uniform_cell"
    return weighted_draw(rng, pool, shinka_weights(pool, z, offspring, sel["lambda"])), "weighted"


def select_arm(arms, stats, planned, c, inspirations, merge_pair=False):
    """UCB1 over enabled arms: unpulled first, ties broken by arm_id.

    `planned` counts pulls already assigned earlier in this batch; they count as
    pulls at the arm's current mean so one batch spreads across arms. A
    crossover arm is never chosen without inspirations, a merge arm never
    without a complementary pair; no eligible arm raises.
    """
    eligible = sorted(a["arm_id"] for a in arms
                      if (a["style"] != "crossover" or inspirations)
                      and (a["style"] != "merge" or merge_pair))
    if not eligible:
        raise ValueError("no enabled non-crossover arm for a slot without inspirations")
    eff = {}
    for arm in eligible:
        n, s = stats.get(arm, (0, 0.0))
        k = planned.get(arm, 0)
        eff[arm] = (n + k, s + k * (s / n if n else 0.0))
    fresh = [a for a, (n, _) in eff.items() if n == 0]
    if fresh:
        return fresh[0]
    total = sum(n for n, _ in eff.values())
    return sorted(eff, key=lambda a: (-(eff[a][1] / eff[a][0]
                                        + c * math.sqrt(2 * math.log(total) / eff[a][0])), a))[0]


# ---- GEPA-style per-slice Pareto front: slice_scores is {slice: raw metric value} ----
def _oriented(nodes, direction):
    """{node id: {slice: direction-adjusted score}} for nodes that carry slice_scores."""
    return {nid: {k: fitness(v, direction) for k, v in n["slice_scores"].items()}
            for nid, n in nodes.items() if n.get("slice_scores")}


def dominates(a, b):
    """a, b oriented {slice: score}: a measures every slice b does, is >= on each, and is > on
    one or covers more slices. A strict partial order, so a front is never empty."""
    if not set(b) <= set(a) or not all(a[k] >= b[k] for k in b):
        return False
    return len(a) > len(b) or any(a[k] > b[k] for k in b)


def pareto_front(nodes, direction):
    """Sorted ids no other node dominates (see `dominates`).

    `nodes` maps id -> {"slice_scores"?, "fitness"?}. With no slice_scores at all
    the front is every node tied at the best scalar fitness; once any node has
    slices, nodes without them are left off the front.
    """
    vec = _oriented(nodes, direction)
    if not vec:
        fits = {k: n["fitness"] for k, n in nodes.items() if finite(n.get("fitness"))}
        best = max(fits.values()) if fits else None
        return sorted(k for k, f in fits.items() if f == best)
    return sorted(a for a in vec if not any(dominates(vec[b], vec[a]) for b in vec if b != a))


def pareto_slice_winners(nodes, direction):
    """{slice: sorted ids holding the best score on that slice} (GEPA's per-instance front)."""
    vec, out = _oriented(nodes, direction), {}
    for key in sorted({k for v in vec.values() for k in v}):
        best = max(v[key] for v in vec.values() if key in v)
        out[key] = sorted(nid for nid, v in vec.items() if v.get(key) == best)
    return out


def slice_win_counts(nodes, direction):
    wins = {nid: 0 for nid in nodes}
    for ids in pareto_slice_winners(nodes, direction).values():
        for nid in ids:
            wins[nid] += 1
    return wins


def slice_split(a, b, direction):
    """(slices where a strictly beats b, slices where b strictly beats a), shared keys only."""
    va = {k: fitness(v, direction) for k, v in a.items()}
    vb = {k: fitness(v, direction) for k, v in b.items()}
    shared = sorted(set(va) & set(vb))
    return [k for k in shared if va[k] > vb[k]], [k for k in shared if vb[k] > va[k]]


def complementary_pair(nodes, direction):
    """(parent_a, parent_b) that each strictly win a shared slice, or None.

    Maximizes the disjoint wins (len(a wins) + len(b wins)), then the weaker side's
    wins, then the smaller (id, id). parent_a is the fitter of the two (ties: smaller id).
    """
    best = None
    ids = sorted(nid for nid, n in nodes.items() if n.get("slice_scores"))
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            wa, wb = slice_split(nodes[a]["slice_scores"], nodes[b]["slice_scores"], direction)
            if wa and wb:
                key = (-(len(wa) + len(wb)), -min(len(wa), len(wb)), a, b)
                if best is None or key < best[0]:
                    best = (key, a, b)
    if best is None:
        return None
    a, b = best[1], best[2]
    fa, fb = nodes[a].get("fitness"), nodes[b].get("fitness")
    return (b, a) if finite(fa) and finite(fb) and fb > fa else (a, b)


def check_slice_scores(value):
    """Refuse anything but a non-empty {printable name: finite number} of at most 64 slices."""
    if (not isinstance(value, dict) or not value or len(value) > MAX_SLICES
            or not all(isinstance(k, str) and k.strip() and len(k) <= MAX_DIAG_KEY
                       and k.isprintable() for k in value)
            or not all(finite(v) for v in value.values())):
        raise ValueError("slice_scores must map 1..%d printable names (at most %d characters) "
                         "to finite numbers" % (MAX_SLICES, MAX_DIAG_KEY))
    return value


def _short(v):
    return v is None or isinstance(v, bool) or finite(v) or (
        isinstance(v, str) and len(v) <= MAX_DIAG_VALUE and v.isprintable())


def check_diagnostics(value, size):
    """Refuse diagnostics that are not printable text or a flat dict of short scalars.

    `size(value)` is the caller's serialized length; at most 1200 characters.
    """
    ok = (isinstance(value, str) and value.isprintable()) or (
        isinstance(value, dict) and all(isinstance(k, str) and k and len(k) <= MAX_DIAG_KEY
                                        and k.isprintable() and _short(v)
                                        for k, v in value.items()))
    if not ok or size(value) > MAX_DIAG_CHARS:
        raise ValueError("diagnostics must be printable text or a flat object of short scalars, "
                         "at most %d characters serialized" % MAX_DIAG_CHARS)
    return value


def arm_reward(z_child, z_parent):
    """(exp(min(max(z_child - max(z_parent, 0), 0), 5)) - 1) / (e^5 - 1), in [0, 1]."""
    gain = min(max(z_child - max(z_parent, 0.0), 0.0), 5.0)
    return (math.exp(gain) - 1.0) / (math.exp(5.0) - 1.0)


# ---- novelty: incremental parent->child diff hunks, never whole files ----
TOKEN = re.compile(r"[A-Za-z_]\w*|\d+(?:\.\d*)?(?:[eE][-+]?\d+)?|\S")
KEEP = set(keyword.kwlist) | set(dir(builtins))


def _changed_lines(diff):
    """'+'/'-' lines of a unified diff. Inside a hunk the header's line counts decide,
    so a removed `--1` (`---1`) or added `++x` (`+++x`) is content, not a file header."""
    out, left = [], [0, 0]
    for line in diff.split("\n"):
        tag = line[:1]
        if tag not in (" ", "-", "+", "", "\\"):
            left = [0, 0]  # malformed body: diff_paths refuses it, features stay lenient
        if left[0] > 0 or left[1] > 0:
            if tag == "\\":
                continue
            left[0] -= tag in (" ", "-", "")
            left[1] -= tag in (" ", "+", "")
            if tag in ("+", "-"):
                out.append(line)
            continue
        m = HUNK.match(line)
        if m:
            left = [int(m.group(1) or 1), int(m.group(2) or 1)]
        elif tag in ("+", "-") and not line.startswith(("+++", "---")):
            out.append(line)  # headerless fragment: the old prefix rule
    return out


def canonical_hunks(diff):
    """Changed lines of a unified diff with local names alpha-renamed by first use.

    Attribute names (after '.') and builtins keep their spelling, so
    `x.mean()` and `x.median()` stay distinct edits.
    """
    names, lines = {}, []
    for line in _changed_lines(diff):
        toks, prev = [line[0]], ""
        for t in TOKEN.findall(line[1:]):
            if (t[0].isalpha() or t[0] == "_") and t not in KEEP and prev != ".":
                t = names.setdefault(t, "v%d" % len(names))
            toks.append(t)
            prev = t
        lines.append(toks)
    return lines


def _h(parts):
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:16]


def hunk_features(diff):
    """Token 5-shingles and AST 3-grams of the canonicalized changed hunks."""
    flat = [t for toks in canonical_hunks(diff) for t in toks + ["\n"]]
    shingles = {_h(flat[i:i + 5]) for i in range(max(1, len(flat) - 4))} if flat else set()
    added = "\n".join(l[1:] for l in _changed_lines(diff) if l[0] == "+")
    grams = set()
    try:
        types = [type(n).__name__ for n in ast.walk(ast.parse(textwrap.dedent(added)))]
        grams = {_h(types[i:i + 3]) for i in range(len(types) - 2)}
    except (SyntaxError, ValueError, RecursionError, MemoryError):  # parser limits
        pass
    return {"shingles": sorted(shingles), "astgrams": sorted(grams)}


def jaccard(a, b):
    a, b = set(a), set(b)
    return len(a & b) / float(len(a | b)) if a | b else 0.0


def similarity(f1, f2):
    """min(token, AST) Jaccard when both parse, else token Jaccard (conservative)."""
    tok = jaccard(f1["shingles"], f2["shingles"])
    if f1["astgrams"] and f2["astgrams"]:
        return min(tok, jaccard(f1["astgrams"], f2["astgrams"]))
    return tok


def nearest(features, others, threshold):
    """Most similar (id, score) at or above threshold; ties go to the smaller id."""
    best = None
    for oid in sorted(others):
        s = similarity(features, others[oid])
        if s >= threshold and (best is None or s > best[1]):
            best = (oid, round(s, 6))
    return best


class _Canon(ast.NodeTransformer):
    def __init__(self, mask_numbers):
        self.names, self.mask = {}, mask_numbers

    def rename(self, name):
        if name in KEEP:
            return name
        return self.names.setdefault(name, "v%d" % len(self.names))

    def visit_Name(self, node):
        node.id = self.rename(node.id)
        return node

    def visit_arg(self, node):
        node.arg = self.rename(node.arg)
        self.generic_visit(node)
        return node

    def visit_FunctionDef(self, node):
        node.name = self.rename(node.name)
        self.generic_visit(node)
        return node

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Constant(self, node):
        if self.mask and isinstance(node.value, (int, float, complex)) \
                and not isinstance(node.value, bool):
            node.value = 0
        return node


def _dump(node):
    """Version-tolerant AST serialization: empty fields and contexts are dropped."""
    if isinstance(node, ast.AST):
        parts = []
        for name, value in ast.iter_fields(node):
            if name in ("ctx", "type_comment", "kind") or value in (None, []):
                continue
            parts.append("%s=%s" % (name, _dump(value)))
        return "%s(%s)" % (type(node).__name__, ",".join(parts))
    if isinstance(node, list):
        return "[%s]" % ",".join(_dump(v) for v in node)
    return repr(node)


def program_hashes(sources):
    """(canonical_ast_sha256, skeleton_sha256) over {path: text}.

    Canonical = alpha-renamed AST; skeleton additionally masks numeric literals.
    Neither is a receipt identity: an alpha-renamed twin can break keyword callers.
    """
    canon, skel = [], []
    for path in sorted(sources):
        text = sources[path]
        for mask, out in ((False, canon), (True, skel)):
            try:
                body = _dump(_Canon(mask).visit(ast.parse(text)))
            except (SyntaxError, ValueError, RecursionError, MemoryError):  # too deep: tokens
                body = "text:" + " ".join(text.split())
            out.append(path + "\0" + body)
    return (hashlib.sha256("\n".join(canon).encode()).hexdigest(),
            hashlib.sha256("\n".join(skel).encode()).hexdigest())


def canonical_relpath(p):
    """True for a relative POSIX path already in normpath form inside the repo.

    Refused, never rewritten: './eval.py', 'a//b', 'sub/../x', '.', '..', '../x',
    '/abs'. Deciding on the raw spelling keeps one path one string.
    """
    return (isinstance(p, str) and bool(p) and "\0" not in p and not p.startswith("/")
            and posixpath.normpath(p) == p and p != "." and ".." not in p.split("/"))


HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _git_path(text):
    """Split one git path off `text`: (path, rest); C-quoted when it starts with '"'."""
    if not text.startswith('"'):
        return text, ""
    out, i = bytearray(), 1
    while i < len(text):
        ch = text[i]
        if ch == '"':
            return out.decode("utf-8"), text[i + 1:]
        if ch == "\\":
            nxt, octal = text[i + 1:i + 2], text[i + 1:i + 4]
            if nxt in C_ESCAPES:
                out.append(C_ESCAPES[nxt])
                i += 2
            elif re.match(r"[0-3][0-7]{2}\Z", octal):
                out.append(int(octal, 8))
                i += 4
            else:
                raise ValueError("bad escape in quoted path")
            continue
        out.extend(ch.encode("utf-8"))
        i += 1
    raise ValueError("unterminated quoted path")


def _only_path(text):
    """A whole header field: one path, then nothing or a tab-led timestamp."""
    path, rest = _git_path(text.split("\t", 1)[0] if not text.startswith('"') else text)
    if rest and not rest.startswith("\t"):
        raise ValueError("text after quoted path")
    return path


def _strip(path, prefix):
    if path == "/dev/null":
        return None
    if not path.startswith(prefix) or path == prefix:
        raise ValueError("path %r lacks the %r prefix" % (path, prefix))
    return path[len(prefix):]


def _pair(rest, sep):
    """Split 'a/X<sep>b/Y'; equal X and Y, or exactly one '<sep>b/', else ambiguous.

    A side that is `/dev/null` (an added or deleted file) is split off first.
    """
    null = "/dev/null"
    if rest.startswith(null + sep):
        return null, _only_path(rest[len(null + sep):])
    if rest.endswith(sep + null):
        return _only_path(rest[:-len(sep + null)]), null
    if rest.startswith('"'):
        old, tail = _git_path(rest)
        if not tail.startswith(sep):
            raise ValueError("no separator after quoted path")
        return old, _only_path(tail[len(sep):])
    if rest.endswith('"') and rest.count(sep + '"') == 1:
        old, new = rest.split(sep + '"', 1)
        return old, _only_path('"' + new)
    half = (len(rest) - len(sep)) // 2  # 'a/X' and 'b/X' have equal length
    if rest[half:half + len(sep)] == sep and rest[2:half] == rest[half + len(sep) + 2:]:
        return rest[:half], rest[half + len(sep):]
    if rest.count(sep + "b/") != 1:
        raise ValueError("ambiguous paths in header")
    old, new = rest.split(sep + "b/", 1)
    return old, "b/" + new


def diff_paths(diff):
    """Every path a unified diff's file headers name, outside hunk bodies.

    Reads `diff --git`, `---`, `+++`, `rename from|to` and `copy from|to`;
    `/dev/null` is skipped and `a/`/`b/` prefixes are required and stripped.
    Hunk bodies are skipped by their line counts, so a removed `-- x` line is
    content, not a header. Anything malformed or ambiguous raises ValueError.
    """
    found, left = [], [0, 0]
    for n, line in enumerate(diff.split("\n"), 1):
        try:
            if left[0] > 0 or left[1] > 0:
                tag = line[:1]
                if tag == "\\":
                    continue
                if tag not in (" ", "-", "+", ""):
                    raise ValueError("hunk ends early")
                for i, hit in ((0, tag in (" ", "-", "")), (1, tag in (" ", "+", ""))):
                    left[i] -= hit
                if min(left) < 0:
                    raise ValueError("hunk overruns its line counts")
                continue
            paths = []
            if line.startswith("@@"):
                m = HUNK.match(line)
                if not m:
                    raise ValueError("bad hunk header")
                left = [int(m.group(1) or 1), int(m.group(2) or 1)]
            elif line.startswith("diff --git "):
                old, new = _pair(line[len("diff --git "):], " ")
                paths = [_strip(old, "a/"), _strip(new, "b/")]
            elif line.startswith(("--- ", "+++ ")):
                paths = [_strip(_only_path(line[4:]), "a/" if line[0] == "-" else "b/")]
            elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
                paths = [_only_path(line.split(" ", 2)[2])]
            elif line.startswith("Binary files ") and line.endswith(" differ"):
                old, new = _pair(line[len("Binary files "):-len(" differ")], " and ")
                paths = [_strip(old, "a/"), _strip(new, "b/")]
        except (ValueError, IndexError, UnicodeDecodeError) as exc:
            raise ValueError("diff line %d: %s" % (n, exc))
        for p in paths:
            if p is not None and p not in found:
                found.append(p)
    if left[0] > 0 or left[1] > 0:
        raise ValueError("diff ends inside a hunk")
    return found


def fence_violations(paths, editable, harness):
    """Changed paths outside the allowlist, inside the harness, or not canonical relative."""
    bad = []
    for p in paths:
        if (not canonical_relpath(p) or p in harness
                or not any(fnmatch.fnmatchcase(p, g) for g in editable)):
            bad.append(p)
    return bad


def audit_draw(seed, cluster):
    """One deterministic lottery value per near-duplicate cluster."""
    return random.Random("%s:audit:%s" % (seed, cluster)).random()


def audit_funded(ordinary_spent, audit_units, ratio):
    """Admit one more audit unit only if ratio units of ordinary compute were spent per unit."""
    return ordinary_spent >= ratio * (audit_units + 1)


def debug_allowed(node, cfg, children_planned):
    d = cfg["debug"]
    return (node["status"] == "BUGGY" and node["debug_depth"] + 1 <= d["max_consecutive"]
            and node["lineage_debug"] + 1 <= d["max_total"]
            and children_planned < d["max_children"])


def ring_migrants(islands, nodes):
    """Per island, the best native elite not already on its clockwise neighbour."""
    moves = []
    for i, isl in enumerate(islands):
        dest = (i + 1) % len(islands)
        natives = [nid for nid in isl["cells"].values()
                   if nodes[nid]["island"] == i and nid not in islands[dest]["members"]]
        if natives and dest != i:
            best = sorted(natives, key=lambda nid: (-nodes[nid]["fitness"], nid))[0]
            moves.append((i, dest, best))
    return moves


def island_best(island, nodes):
    held = list(island["cells"].values())
    return sorted(held, key=lambda nid: (-nodes[nid]["fitness"], nid))[0] if held else None
