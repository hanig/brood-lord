#!/usr/bin/env python3
"""Pre-baseline seeding check: a screen, not proof, of replicate independence.

Two modes. `--scan-only` parses Python sources with `ast` (comments, docstrings and
string literals never match) and lists advisory suspects: constant seeds, unseeded
RNGs and unseedable entropy. It always exits 0 unless a named path is missing or unreadable.

`--cmd "... {seed} ..."` runs the harness four times in the interleaved order
A, B, A, C, each with a fresh empty cache dir (`{cache_dir}`, plus NUMBA_CACHE_DIR,
TRITON_CACHE_DIR and TORCHINDUCTOR_CACHE_DIR), and compares the same-seed spread
with the between-seed spread. Exit 0 OK (or DETERMINISTIC_TIMING), 1
WARN_UNSEEDED_NOISE, 2 FAIL_IDENTICAL_ACROSS_SEEDS, 3 refused input or failed run.
The command is split with shlex and run without a shell; wrap pipes in `sh -c`.
A pass means only that this screen found no fault with four runs.
"""
import argparse
import ast
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

SCHEMA = "brood_hillclimb_check_seeding.v1"
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".tox", ".pytest_cache"}
CACHE_ENV = ("NUMBA_CACHE_DIR", "TRITON_CACHE_DIR", "TORCHINDUCTOR_CACHE_DIR")
SEED_CALLS = {"random.seed", "random.Random", "numpy.random.seed", "numpy.random.default_rng",
              "numpy.random.RandomState", "numpy.random.SeedSequence", "torch.manual_seed",
              "torch.cuda.manual_seed", "torch.cuda.manual_seed_all", "tensorflow.random.set_seed",
              "jax.random.PRNGKey", "jax.random.key"}
NO_ARG_UNSEEDED = {"numpy.random.default_rng", "random.Random", "numpy.random.RandomState"}
NO_ARG_ENTROPY = {"random.seed", "numpy.random.seed", "numpy.random.SeedSequence"}
FAMILY_SEED = {"random": "random.seed", "numpy": "numpy.random.seed", "torch": "torch.manual_seed"}
RANDOM_FNS = {"random", "randint", "randrange", "choice", "choices", "shuffle", "sample", "uniform",
              "gauss", "normalvariate", "lognormvariate", "expovariate", "betavariate", "gammavariate",
              "triangular", "vonmisesvariate", "paretovariate", "weibullvariate", "getrandbits", "randbytes"}
NUMPY_NOT_GLOBAL = {"seed", "default_rng", "RandomState", "Generator", "SeedSequence", "BitGenerator",
                    "PCG64", "PCG64DXSM", "MT19937", "Philox", "SFC64", "get_state", "set_state",
                    "get_bit_generator", "set_bit_generator"}
TORCH_FNS = {"rand", "randn", "randint", "randperm", "rand_like", "randn_like", "randint_like",
             "bernoulli", "multinomial", "normal", "poisson"}
SKLEARN = {"train_test_split", "KFold", "StratifiedKFold", "ShuffleSplit", "RandomForestClassifier",
           "RandomForestRegressor", "KMeans", "TSNE", "UMAP"}
ENTROPY = {"os.urandom", "random.SystemRandom", "uuid.uuid4", "uuid.uuid1", "torch.seed",
           "torch.cuda.seed", "torch.cuda.seed_all"}
CLOCKS = {"time.time", "time.time_ns", "time.perf_counter", "time.perf_counter_ns", "time.monotonic",
          "time.monotonic_ns", "datetime.datetime.now", "datetime.datetime.utcnow", "os.getpid"}
SEED_KWARGS = ("seed", "random_state")
SEED_METHODS = {"seed", "manual_seed", "manual_seed_all", "set_seed"}
NUMBER = re.compile(r"(?<![\w.])[-+]?(?:(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|(?:nan|inf(?:inity)?)(?!\w))",
                    re.IGNORECASE)


class Refusal(Exception):
    """Invalid input or a failed run: exit 3."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refusal(message)


# ---------------------------------------------------------------- static scan

def aliases(tree):
    """Local name -> canonical dotted name, from every import in the file."""
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    out[a.asname] = a.name
                else:
                    top = a.name.split(".")[0]
                    out[top] = top
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                if a.name != "*":
                    out[a.asname or a.name] = node.module + "." + a.name
    return out


def resolve(expr, names):
    parts = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if isinstance(expr, ast.Name) and expr.id in names:
        return ".".join([names[expr.id]] + parts[::-1])
    return None


def int_literal(node):
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    return isinstance(node, ast.Constant) and type(node.value) is int


def seed_literal(node, sink):
    """'integer', 'string' or 'bytes' for a constant seed literal, else None.

    Strings and bytes count only as the argument of a seeding call: a `seed="auto"`
    keyword elsewhere is more often a mode name than a seed.
    """
    if int_literal(node):
        return "integer"
    if sink and isinstance(node, ast.Constant) and type(node.value) in (str, bytes):
        return "string" if type(node.value) is str else "bytes"
    return None


def is_none(node):
    return isinstance(node, ast.Constant) and node.value is None


def seed_args(call, name):
    """Expressions that carry the seed of this call."""
    kw = {k.arg: k.value for k in call.keywords if k.arg}
    out = [kw[k] for k in SEED_KWARGS if k in kw]
    if name == "random.seed" and "a" in kw:
        out.append(kw["a"])
    if name in SEED_CALLS and call.args:
        out.insert(0, call.args[0])
    return out


def scan_file(path, display, explicit=False):
    """(findings, notes, seeded families, global RNG calls this file never seeds).

    A walked file that cannot be read is an advisory `unreadable_file` finding; an
    explicitly named one is refused.
    """
    try:
        with open(path, "rb") as handle:
            source = handle.read()
    except OSError as exc:
        if explicit:
            raise Refusal("cannot read scan path %s: %s" % (display, exc))
        return [_row(display, 0, "unreadable_file", "", str(exc))], [], set(), []
    try:
        tree = ast.parse(source, filename=display)
    except (SyntaxError, ValueError, UnicodeDecodeError) as exc:
        line = getattr(exc, "lineno", None) or 0
        return [], [_row(display, line, "syntax_error", "", "not parsed: %s" % exc)], set(), []
    names = aliases(tree)
    found, seeded, pending, constants, parameterized = {}, set(), [], [], False

    def add(node, category, symbol, detail):
        key = (node.lineno, node.col_offset, category, symbol, detail)
        found.setdefault(key, _row(display, node.lineno, category, symbol, detail))

    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        name = resolve(call.func, names) or ""
        leaf = name.rsplit(".", 1)[-1]
        kw = {k.arg: k.value for k in call.keywords if k.arg}
        splat = any(k.arg is None for k in call.keywords)
        carriers = seed_args(call, name)
        sink = name in SEED_CALLS or (isinstance(call.func, ast.Attribute) and call.func.attr in SEED_METHODS)
        has_seed = any(not is_none(v) for v in carriers)
        for value in carriers:
            literal = seed_literal(value, sink)
            if literal:
                constants.append((call, name or "%s=" % _kwname(call, value), literal))
            elif not is_none(value):
                parameterized = True
        if has_seed and name in FAMILY_SEED.values():
            seeded.add(name)
        if name in NO_ARG_UNSEEDED and not has_seed and not splat:
            add(call, "unseeded_rng", name, "constructed without a seed; draws OS entropy")
        if name in NO_ARG_ENTROPY and not has_seed and not splat:
            add(call, "unseedable_entropy", name, "called without a seed; seeds from OS entropy")
        if name in ENTROPY or name.startswith("secrets."):
            add(call, "unseedable_entropy", name, "entropy source cannot be replayed from a seed")
        for root in ([call] if sink else []) + [kw[k] for k in SEED_KWARGS if k in kw]:
            for inner in ast.walk(root):
                inner_name = isinstance(inner, ast.Call) and resolve(inner.func, names)
                if inner_name in CLOCKS:
                    add(inner, "unseedable_entropy", inner_name, "clock or pid value feeds a seed")
        if leaf == "DataLoader" and name.startswith("torch.") and not splat:
            shuffle = kw.get("shuffle")
            if isinstance(shuffle, ast.Constant) and shuffle.value is True and "generator" not in kw:
                add(call, "unseeded_rng", name, "shuffle=True without generator=")
            workers = kw.get("num_workers")
            if workers is not None and int_literal(workers) and ast.literal_eval(workers) > 0 \
                    and "worker_init_fn" not in kw:
                add(call, "unseeded_rng", name, "num_workers > 0 without worker_init_fn=")
        if leaf in SKLEARN and name.split(".")[0] in ("sklearn", "umap") and not splat \
                and _shuffles(leaf, kw.get("shuffle")):
            if "random_state" not in kw or is_none(kw["random_state"]):
                add(call, "unseeded_rng", name, "random_state omitted or None")
        parts = name.split(".")
        family = None
        if len(parts) == 2 and parts[0] == "random" and parts[1] in RANDOM_FNS:
            family = "random"
        elif len(parts) == 3 and parts[:2] == ["numpy", "random"] and parts[2] not in NUMPY_NOT_GLOBAL:
            family = "numpy"
        elif len(parts) == 2 and parts[0] == "torch" and parts[1] in TORCH_FNS:
            family = "torch"
        if family:
            pending.append((family, _row(display, call.lineno, "unseeded_rng", name, "")))
    note = ("parameterized seeding also present in this file" if parameterized
            else "no parameterized seeding in this file")
    for call, symbol, literal in constants:
        add(call, "constant_seed", symbol, "%s literal seed; %s" % (literal, note))
    pending = [(family, row) for family, row in pending if FAMILY_SEED[family] not in seeded]
    return [found[k] for k in sorted(found)], [], seeded, pending


def _shuffles(leaf, shuffle):
    """Whether this sklearn call draws randomness given its literal `shuffle=` argument.

    KFold and StratifiedKFold default to shuffle=False and refuse a random_state then,
    so they are judged only with an explicit shuffle=True; train_test_split defaults to
    shuffling and is skipped only with an explicit shuffle=False.
    """
    literal = shuffle.value if isinstance(shuffle, ast.Constant) else None
    if leaf in ("KFold", "StratifiedKFold"):
        return literal is True
    if leaf == "train_test_split":
        return literal is not False
    return True


def _kwname(call, value):
    return next((k.arg for k in call.keywords if k.value is value), "seed")


def _row(path, line, category, symbol, detail):
    return {"file": path, "line": line, "category": category, "symbol": symbol, "detail": detail}


def iter_sources(paths):
    """Yield (path, explicit, None) per source file and (path, False, OSError) per
    walked directory that could not be listed. A named directory that cannot be
    listed is refused rather than read as empty."""
    for root in paths:
        if not os.path.exists(root):
            raise Refusal("scan path does not exist: %s" % root)
        if not (os.path.isfile(root) or os.path.isdir(root)):
            raise Refusal("scan path is not a file or directory: %s" % root)
        if os.path.isdir(root):
            try:
                os.listdir(root)
            except OSError as exc:
                raise Refusal("cannot list scan path %s: %s" % (root, exc))
    for root in paths:
        if os.path.isfile(root):
            yield root, True, None
            continue
        errors = []
        for current, dirs, files in os.walk(root, onerror=errors.append):
            while errors:
                exc = errors.pop(0)
                yield exc.filename or current, False, exc
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for name in sorted(files):
                path = os.path.join(current, name)
                # A dangling link is yielded (and reported unreadable); a FIFO or device is not opened.
                if name.endswith(".py") and (os.path.isfile(path) or not os.path.exists(path)):
                    yield path, False, None
        for exc in errors:
            yield exc.filename or root, False, exc


def scan(paths):
    """Global RNG seeding is judged per file; a seed elsewhere in the scan is noted, not trusted."""
    findings, notes, seeded, pending, count = [], [], set(), [], 0
    for path, explicit, error in iter_sources(paths):
        if error is not None:
            findings.append(_row(os.fspath(path), 0, "unreadable_dir", "", str(error)))
            continue
        count += 1
        f, n, s, p = scan_file(path, path, explicit)
        findings += f
        notes += n
        seeded |= s
        pending += p
    for family, row in pending:
        call = FAMILY_SEED[family]
        row["detail"] = "global %s RNG; no %s(...) in this file; %s" % (
            family, call, "seeded in another file; confirm entrypoint runs it" if call in seeded
            else "none in the scanned paths either")
        findings.append(row)
    findings.sort(key=lambda r: (r["file"], r["line"], r["category"], r["symbol"]))
    return {"schema": SCHEMA, "mode": "scan", "advisory": True, "files_scanned": count,
            "note": "advisory suspects from a static screen, not a verdict on independence",
            "findings": findings, "notes": notes}


def render_scan(report):
    lines = ["advisory seeding suspects (static screen, not a verdict): %d in %d file(s)"
             % (len(report["findings"]), report["files_scanned"])]
    for row in report["findings"] + report["notes"]:
        lines.append("%s:%s:%s: %s - %s" % (row["file"], row["line"], row["category"],
                                            row["symbol"] or "-", row["detail"]))
    return "\n".join(lines)


# ---------------------------------------------------------------- live probe

def extract(stdout, json_key=None, pattern=None):
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise Refusal("run printed no output")
    if json_key is not None:
        value = None
        for text in (lines[-1], stdout):
            try:
                doc = json.loads(text)
            except ValueError:
                continue
            if isinstance(doc, dict) and json_key in doc:
                value = doc[json_key]
                break
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise Refusal("no numeric JSON key %r in output" % json_key)
    elif pattern is not None:
        matches = list(pattern.finditer(stdout))
        if not matches or matches[-1].group(1) is None:
            raise Refusal("--metric-regex did not match the output")
        value = matches[-1].group(1)
    else:
        tokens = NUMBER.findall(lines[-1])
        if not tokens:
            raise Refusal("no numeric token on the last output line: %r" % lines[-1][:200])
        value = tokens[-1]
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise Refusal("metric %r is not a number" % (value,))
    if not math.isfinite(number):
        raise Refusal("metric %r is not finite" % (value,))
    return number


def run_once(argv, env, timeout):
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, start_new_session=True)
    except OSError as exc:
        raise Refusal("cannot start %s: %s" % (shlex.join(argv), exc))
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, AttributeError):
            proc.kill()
        proc.communicate()
        raise Refusal("run timed out after %ss: %s" % (timeout, shlex.join(argv)))
    if proc.returncode != 0:
        tail = err.decode("utf-8", "replace").strip()[-400:]
        raise Refusal("run exited %d: %s\n%s" % (proc.returncode, shlex.join(argv), tail))
    return out.decode("utf-8", "replace")


def verdict(values, kind, tol, warn_ratio):
    # Decide on values scaled by an exact power of two when large, so no midpoint,
    # difference or ratio of finite doubles overflows; report at the original scale.
    shift = 2 if max(abs(v) for v in values) > 1e150 else 0
    a1, b, a2, c = [math.ldexp(v, -shift) for v in values]
    tol = math.ldexp(tol, -shift)
    a_med = a1 / 2.0 + a2 / 2.0
    same, between = abs(a2 - a1), max(a_med, b, c) - min(a_med, b, c)
    spread = max(a1, b, a2, c) - min(a1, b, a2, c)
    ratio, note = None, ""
    identical = spread <= tol or (between <= tol and same <= tol)
    if identical and kind == "stochastic":
        status, code = "FAIL_IDENTICAL_ACROSS_SEEDS", 2
        note = ("different seeds gave identical values within tol: the seed is ignored or the "
                "metric is deterministic, so replicates buy nothing")
    elif identical:
        status, code = "DETERMINISTIC_TIMING", 0
        note = "identical values on a timing or deterministic metric: replicates buy nothing"
    elif between <= tol:
        status, code = "WARN_UNSEEDED_NOISE", 1
        note = "between-seed spread is zero while same-seed runs differ: unseeded noise dominates"
    else:
        ratio = same / between
        if ratio >= warn_ratio:
            status, code = "WARN_UNSEEDED_NOISE", 1
            note = "same-seed spread is at least %g of the between-seed spread" % warn_ratio
        else:
            status, code = "OK", 0
            note = "same-seed spread is small next to between-seed spread; a screen, not proof"
    if kind == "timing" and status == "WARN_UNSEEDED_NOISE":
        note += "; timing variance often exceeds seed variance"
    # A spread wider than the largest double, or a ratio past it, has no finite
    # report value and is given as null; the verdict above is unaffected.
    return {"a_median": _unscaled(a_med, shift), "same_seed_spread": _unscaled(same, shift),
            "between_seed_spread": _unscaled(between, shift), "all_spread": _unscaled(spread, shift),
            "ratio": _unscaled(ratio, 0), "status": status, "exit_code": code, "note": note}


def _unscaled(value, shift):
    """value * 2**shift, or None when that is not a finite double."""
    if value is None:
        return None
    try:
        value = math.ldexp(value, shift)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def probe(args):
    if "{seed}" not in args.cmd:
        raise Refusal("--cmd must contain {seed}")
    seeds = list(args.seeds)
    if len(set(seeds)) != 3:
        raise Refusal("--seeds needs three distinct integers, got %s" % seeds)
    if not all(math.isfinite(v) for v in (args.timeout, args.tol, args.warn_ratio)):
        raise Refusal("--timeout, --tol and --warn-ratio must be finite")
    if not (args.timeout > 0 and args.tol >= 0 and args.warn_ratio > 0):
        raise Refusal("--timeout and --warn-ratio must be positive and --tol non-negative")
    try:
        template = shlex.split(args.cmd)
    except ValueError as exc:
        raise Refusal("--cmd does not parse: %s" % exc)
    pattern = None
    if args.metric_regex is not None:
        try:
            pattern = re.compile(args.metric_regex, re.MULTILINE)
        except re.error as exc:
            raise Refusal("--metric-regex does not compile: %s" % exc)
        if pattern.groups < 1:
            raise Refusal("--metric-regex needs a capture group")
    scan_report = scan(args.scan) if args.scan else None
    owned = args.cache_dir is None
    base = tempfile.mkdtemp(prefix="check-seeding-") if owned else os.path.abspath(args.cache_dir)
    order = [seeds[0], seeds[1], seeds[0], seeds[2]]
    runs = []
    try:
        for index, seed in enumerate(order):
            cache = os.path.join(base, "run-%d-s%d" % (index, seed))
            try:
                os.makedirs(base, exist_ok=True)
                os.mkdir(cache)
            except OSError as exc:
                raise Refusal("cannot create a fresh empty cache dir (choose a new --cache-dir): %s" % exc)
            argv = [t.replace("{seed}", str(seed)).replace("{cache_dir}", cache) for t in template]
            env = dict(os.environ)
            env.update({name: cache for name in CACHE_ENV})
            started = time.monotonic()
            stdout = run_once(argv, env, args.timeout)
            value = extract(stdout, args.metric_json_key, pattern)
            runs.append({"index": index, "seed": seed, "value": value, "cache_dir": cache,
                         "elapsed_s": round(time.monotonic() - started, 3)})
    finally:
        if owned and not args.keep_cache:
            shutil.rmtree(base, ignore_errors=True)
    report = {"schema": SCHEMA, "mode": "probe", "metric_kind": args.metric_kind, "seeds": seeds,
              "order": order, "runs": runs, "tol": args.tol, "warn_ratio": args.warn_ratio,
              "cache_root": base if (args.keep_cache or not owned) else None, "scan": scan_report}
    report.update(verdict([r["value"] for r in runs], args.metric_kind, args.tol, args.warn_ratio))
    return report


def render_probe(report):
    ratio = report["ratio"]
    if ratio is None:
        ratio_text = "inf" if report["status"] == "WARN_UNSEEDED_NOISE" else "n/a"
    else:
        ratio_text = "%.4g" % ratio
    lines = ["seeding probe (%s metric), order %s:" % (report["metric_kind"], report["order"])]
    lines += ["  run %d seed %d -> %r" % (r["index"], r["seed"], r["value"]) for r in report["runs"]]
    spreads = ["beyond the largest double" if report[k] is None else "%.6g" % report[k]
               for k in ("same_seed_spread", "between_seed_spread", "all_spread")]
    lines.append("same-seed spread %s, between-seed spread %s, all spread %s, ratio %s"
                 % tuple(spreads + [ratio_text]))
    lines.append("%s: %s" % (report["status"], report["note"]))
    if report["cache_root"]:
        lines.append("cache dirs kept under %s" % report["cache_root"])
    if report["scan"] is not None:
        lines.append(render_scan(report["scan"]))
    return "\n".join(lines)


def build_parser():
    p = Parser(prog="check_seeding.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--scan-only", action="store_true", help="static AST screen only (default path: .)")
    p.add_argument("--scan", nargs="+", metavar="PATH", help="files or directories to screen")
    p.add_argument("--cmd", help='harness command containing {seed} (and optionally {cache_dir})')
    p.add_argument("--seeds", nargs=3, type=int, default=[101, 202, 303], metavar=("A", "B", "C"))
    p.add_argument("--cache-dir", help="parent for per-run cache dirs (default: a removed temp dir)")
    p.add_argument("--keep-cache", action="store_true", help="keep the temporary cache dirs")
    p.add_argument("--timeout", type=float, default=300.0, help="seconds per run (default 300)")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--metric-json-key", help="numeric key in the last JSON line or whole stdout")
    group.add_argument("--metric-regex", help="regex whose group 1 (last match) is the metric")
    p.add_argument("--metric-kind", choices=("stochastic", "timing"), default="stochastic")
    p.add_argument("--tol", type=float, default=1e-12)
    p.add_argument("--warn-ratio", type=float, default=0.5)
    p.add_argument("--json", action="store_true", help="print one JSON document")
    return p


def main(argv=None):
    as_json = "--json" in (sys.argv[1:] if argv is None else argv)
    try:
        args = build_parser().parse_args(argv)
        if args.scan_only:
            if args.cmd is not None:
                raise Refusal("--scan-only takes no --cmd")
            report = scan(args.scan or ["."])
            print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) if args.json else render_scan(report))
            return 0
        if args.cmd is None:
            raise Refusal("give --cmd for a live probe or --scan-only for a static screen")
        report = probe(args)
    except (Refusal, OSError) as exc:
        if as_json:
            print(json.dumps({"schema": SCHEMA, "status": "ERROR", "exit_code": 3, "error": str(exc)}, allow_nan=False))
        print("check_seeding: refused: %s" % exc, file=sys.stderr)
        return 3
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) if args.json else render_probe(report))
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
