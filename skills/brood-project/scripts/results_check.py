#!/usr/bin/env python3
"""Check declared comparative results against their Source Data TSVs.

report.py does not interpret result columns, and must not: it has no idea
what a column means. This validator is where column-level checks live. It
reads a pre-run declaration (SPEC.json) naming, for each claim, the Source
Data TSV, the columns and the preregistered arms, recomputes what it can from
the raw rows, and writes a `brood_results_check.v1` verdict whose every input
is bound by SHA-256. report.py only validates and renders that verdict.

Usage:
  results_check.py check --spec SPEC.json [--out VERDICT.json] [--json]
  results_check.py verify --receipt VERDICT.json

Two kinds of declared check:

comparisons[]  A candidate arm against a preregistered baseline arm on one
               metric column. Both arms must be present with finite numeric
               values. `paired` designs match rows on `unit_column` exactly
               (no duplicate (arm, unit) rows, no unit present in only one
               of the two arms) and judge the uncertainty interval of the
               DIFFERENCE, never two marginal intervals. `independent`
               designs never invent a pairing; they use a Welch interval.
               The interval is always computed here (paired Student t or
               Welch, 95%), which needs at least two paired units (or two
               rows per independent arm); otherwise RESULTS_NO_INTERVAL. A
               supplied summary TSV must carry, per candidate arm (no baseline
               row is needed: the baseline is checked in the source TSV), a
               finite delta inside its own ordered 95% interval; the delta
               must agree with the raw rows within `tol` (default 1e-4) and
               each bound with the computed interval within `ci_tol`
               (default `tol`), else RESULTS_SUMMARY_MISMATCH or
               RESULTS_SUMMARY_INTERVAL_MISMATCH.

zero_diagnostics[]  A diagnostic declared to report zero (leakage, overlap,
               contamination). Only declared diagnostics are examined;
               ordinary numeric zeros elsewhere are never flagged. A nonzero
               observed count refutes the declared zero
               (RESULTS_NONZERO_DIAGNOSTIC). A zero is accepted only beside a
               planted positive: a distinct fixture file on which the SAME
               detector id and version found at least `min_detected`
               (default 1). Otherwise RESULTS_UNPLANTED_ZERO.

What a PASS does not prove: that the declaration is the one preregistered
(bind it by committing it before the run), that the metric is the right one,
or that the candidate is better -- the verdict records whether the interval
excludes zero, it does not judge the claim's direction. `receipt_sha256` is
tamper evidence for accidental edits, not authentication: anyone can
recompute it. A receipt is bound to the spec's `project`; report.py refuses
one whose project is not the plan's.

Exit codes: check -- 0 PASS, 1 FAIL, 2 usage/schema/unreadable spec.
verify -- 0 PASS and fresh, 1 FAIL or STALE, 2 INVALID or unreadable.

Python 3.9+, stdlib only.
"""
import argparse
import csv
import datetime as _dt
import hashlib
import io
import json
import math
import os
import re
import statistics
import sys

KIND = "brood_results_check.v1"
SCHEMA_VERSION = 1
DEFAULT_TOL = 1e-4
CONFIDENCE = 0.95
DESIGNS = ("paired", "independent")
SUMMARY_DEFAULTS = {
    "summary_arm_column": "arm",
    "summary_diff_column": "delta_vs_baseline",
    "summary_ci_low_column": "ci95_low",
    "summary_ci_high_column": "ci95_high",
}
STATUSES = ("PASS", "FAIL")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# A decimal number and nothing else: float() also accepts "nan", "inf",
# "infinity" and "1_000", none of which is a measured value in a TSV cell.
_NUMBER = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


class SpecError(Exception):
    """The declaration cannot be checked at all (exit 2)."""


class CheckFailure(Exception):
    """One declared check failed with a stable code."""

    def __init__(self, code, message):
        Exception.__init__(self, message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------
# small helpers


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    with open(path, "rb") as fh:
        return sha256_bytes(fh.read())


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")


def receipt_digest(receipt):
    """SHA-256 over the canonical receipt with `receipt_sha256` removed."""
    body = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    return sha256_bytes(_canonical(body))


def parse_number(text):
    """A finite float from a TSV cell, or None. The cell is not altered
    before the decision beyond trimming surrounding whitespace."""
    if text is None:
        return None
    s = text.strip()
    if not _NUMBER.match(s):
        return None
    value = float(s)
    return value if math.isfinite(value) else None


def _finite_positive(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _now():
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# Student t quantile (stdlib has none). Regularized incomplete beta by the
# Lentz continued fraction; the quantile by bisection on the CDF.


def _betacf(a, b, x):
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return h


def _betai(a, b, x):
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                     + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_cdf(t, df):
    tail = 0.5 * _betai(df / 2.0, 0.5, df / (df + t * t))
    return 1.0 - tail if t >= 0 else tail


def t_quantile(p, df):
    """Upper quantile of Student t for 0.5 < p < 1 and df > 0."""
    lo, hi = 0.0, 1.0
    while t_cdf(hi, df) < p:
        hi *= 2.0
        if hi > 1e12:
            break
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if t_cdf(mid, df) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def paired_interval(diffs):
    n = len(diffs)
    mean = statistics.fmean(diffs)
    sd = statistics.stdev(diffs)
    se = sd / math.sqrt(n)
    df = n - 1
    q = t_quantile(0.5 + CONFIDENCE / 2.0, df)
    return {"method": "paired Student t, 95%", "estimate": mean,
            "median": statistics.median(diffs), "se": se, "df": df,
            "ci_low": mean - q * se, "ci_high": mean + q * se}


def welch_interval(base, cand):
    mb, mc = statistics.fmean(base), statistics.fmean(cand)
    vb, vc = statistics.variance(base), statistics.variance(cand)
    nb, nc = len(base), len(cand)
    diff = mc - mb
    wb, wc = vb / nb, vc / nc
    se = math.sqrt(wb + wc)
    scale = max(wb, wc)
    if scale == 0.0:
        return {"method": "Welch t, 95% (zero variance: degenerate)",
                "estimate": diff, "se": 0.0, "df": None,
                "ci_low": diff, "ci_high": diff}
    # Normalize before squaring: tiny variances underflow to 0 when squared.
    a, b = wb / scale, wc / scale
    df = (a + b) ** 2 / (a * a / (nb - 1) + b * b / (nc - 1))
    q = t_quantile(0.5 + CONFIDENCE / 2.0, df)
    return {"method": "Welch t, 95%", "estimate": diff, "se": se, "df": df,
            "ci_low": diff - q * se, "ci_high": diff + q * se}


# --------------------------------------------------------------------------
# declaration


def _req_str(obj, key, where):
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SpecError("%s: %r must be a non-empty string" % (where, key))
    return value


def _opt_str(obj, key, where, default=None):
    if key not in obj:
        return default
    return _req_str(obj, key, where)


def _str_map(value, where):
    if not isinstance(value, dict) or not value:
        raise SpecError("%s must be a non-empty JSON object" % where)
    for k, v in value.items():
        if not isinstance(v, str):
            raise SpecError("%s[%r] must be a string" % (where, k))
    return dict(value)


def _validate_comparison(c, where):
    if not isinstance(c, dict):
        raise SpecError("%s must be a JSON object" % where)
    out = {k: _req_str(c, k, where) for k in (
        "id", "claim", "source_tsv", "arm_column", "metric_column",
        "baseline_arm")}
    design = c.get("design")
    if design not in DESIGNS:
        raise SpecError("%s: design must be one of %s, got %r"
                        % (where, "/".join(DESIGNS), design))
    out["design"] = design
    arms = c.get("candidate_arms")
    if not isinstance(arms, list) or not arms:
        raise SpecError("%s: candidate_arms must be a non-empty JSON list"
                        % where)
    for arm in arms:
        if not isinstance(arm, str) or not arm.strip():
            raise SpecError("%s: every candidate arm must be a non-empty "
                            "string" % where)
    if len(set(arms)) != len(arms):
        raise SpecError("%s: candidate_arms repeats an arm" % where)
    if out["baseline_arm"] in arms:
        raise SpecError("%s: the baseline arm is also listed as a candidate"
                        % where)
    out["candidate_arms"] = list(arms)
    if design == "paired":
        out["unit_column"] = _req_str(c, "unit_column", where)
    else:
        out["unit_column"] = _opt_str(c, "unit_column", where)
    if "interval_columns" in c:
        ic = _str_map(c["interval_columns"], where + ".interval_columns")
        if set(ic) != {"low", "high"}:
            raise SpecError("%s.interval_columns must name exactly 'low' and "
                            "'high'" % where)
        out["interval_columns"] = ic
    if "summary_tsv" in c:
        out["summary_tsv"] = _req_str(c, "summary_tsv", where)
        for key, default in SUMMARY_DEFAULTS.items():
            out[key] = _opt_str(c, key, where, default)
    else:
        stray = sorted(k for k in SUMMARY_DEFAULTS if k in c)
        if stray:
            raise SpecError("%s: %s given without summary_tsv"
                            % (where, ", ".join(stray)))
    if "min_detectable_difference" in c:
        mdd = c["min_detectable_difference"]
        if not _finite_positive(mdd):
            raise SpecError("%s: min_detectable_difference must be a finite "
                            "positive number" % where)
        out["min_detectable_difference"] = float(mdd)
    tol = c.get("tol", DEFAULT_TOL)
    if not _finite_positive(tol):
        raise SpecError("%s: tol must be a finite positive number" % where)
    out["tol"] = float(tol)
    ci_tol = c.get("ci_tol", tol)
    if not _finite_positive(ci_tol):
        raise SpecError("%s: ci_tol must be a finite positive number" % where)
    out["ci_tol"] = float(ci_tol)
    return out


def _validate_planted(p, where, default_count):
    if not isinstance(p, dict):
        raise SpecError("%s must be a JSON object" % where)
    out = {k: _req_str(p, k, where) for k in (
        "fixture_tsv", "detector_id", "detector_version")}
    out["count_column"] = _opt_str(p, "count_column", where, default_count)
    md = p.get("min_detected", 1)
    if (not isinstance(md, int) or isinstance(md, bool) or md < 1):
        raise SpecError("%s: min_detected must be an integer >= 1" % where)
    out["min_detected"] = md
    if "filter" in p:
        out["filter"] = _str_map(p["filter"], where + ".filter")
    return out


def _validate_diagnostic(d, where):
    if not isinstance(d, dict):
        raise SpecError("%s must be a JSON object" % where)
    out = {k: _req_str(d, k, where) for k in (
        "id", "claim", "source_tsv", "count_column", "detector_id",
        "detector_version")}
    if "expected_zero_filter" in d:
        out["expected_zero_filter"] = _str_map(
            d["expected_zero_filter"], where + ".expected_zero_filter")
    if "planted_positive" in d and d["planted_positive"] is not None:
        out["planted_positive"] = _validate_planted(
            d["planted_positive"], where + ".planted_positive",
            out["count_column"])
    return out


def load_spec(path):
    """Parse and validate SPEC.json; raise SpecError on anything unusable."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise SpecError("cannot read spec %s: %s" % (path, exc))
    try:
        spec = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SpecError("spec %s is not UTF-8 JSON: %s" % (path, exc))
    if not isinstance(spec, dict):
        raise SpecError("spec must be a JSON object")
    if spec.get("schema_version") != SCHEMA_VERSION or isinstance(
            spec.get("schema_version"), bool):
        raise SpecError("spec schema_version must be %d" % SCHEMA_VERSION)
    project = _req_str(spec, "project", "spec")
    comparisons = spec.get("comparisons", [])
    diagnostics = spec.get("zero_diagnostics", [])
    for key, value in (("comparisons", comparisons),
                       ("zero_diagnostics", diagnostics)):
        if not isinstance(value, list):
            raise SpecError("spec %s must be a JSON list" % key)
    if not comparisons and not diagnostics:
        raise SpecError("spec declares no comparisons and no zero "
                        "diagnostics: a PASS would check nothing")
    comps = [_validate_comparison(c, "comparisons[%d]" % i)
             for i, c in enumerate(comparisons)]
    diags = [_validate_diagnostic(d, "zero_diagnostics[%d]" % i)
             for i, d in enumerate(diagnostics)]
    ids = [x["id"] for x in comps + diags]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise SpecError("spec repeats check id(s): %s" % ", ".join(dupes))
    return {"project": project, "comparisons": comps,
            "zero_diagnostics": diags, "sha256": sha256_bytes(raw),
            "path": os.path.abspath(path)}


# --------------------------------------------------------------------------
# Source Data


class Inputs:
    """Reads each TSV once; the digest is of the very bytes parsed."""

    def __init__(self, base_dir):
        self.base_dir = base_dir
        self.digests = {}
        self._cache = {}

    def resolve(self, path):
        return os.path.abspath(os.path.join(self.base_dir, path))

    def table(self, path, code="RESULTS_SOURCE_UNREADABLE"):
        full = self.resolve(path)
        if full in self._cache:
            return self._cache[full]
        try:
            with open(full, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            raise CheckFailure(code, "cannot read %s: %s" % (full, exc))
        self.digests[full] = sha256_bytes(raw)
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise CheckFailure(code, "%s is not UTF-8: %s" % (full, exc))
        reader = csv.DictReader(io.StringIO(text, newline=""),
                                delimiter="\t")
        header = reader.fieldnames
        if not header:
            raise CheckFailure(code, "%s has no header row" % full)
        if len(set(header)) != len(header):
            raise CheckFailure(code, "%s repeats a column name in its header"
                               % full)
        rows = []
        for lineno, row in enumerate(reader, start=2):
            if None in row or any(v is None for v in row.values()):
                raise CheckFailure(code, "%s line %d has a different number "
                                   "of fields than the header"
                                   % (full, lineno))
            rows.append(row)
        result = (full, list(header), rows)
        self._cache[full] = result
        return result


def _need_columns(full, header, columns):
    missing = [c for c in columns if c not in header]
    if missing:
        raise CheckFailure("RESULTS_MISSING_COLUMN", "%s lacks column(s) %s"
                           % (full, ", ".join(missing)))


def _arm_values(full, rows, arm_column, metric_column, arm, unit_column,
                missing_code):
    """[(unit, value)] for one arm; every row must carry a finite metric."""
    out = []
    for row in rows:
        if row[arm_column] != arm:
            continue
        value = parse_number(row[metric_column])
        if value is None:
            raise CheckFailure(
                "RESULTS_NONFINITE_METRIC",
                "%s: arm %r has a non-numeric or non-finite %s value %r"
                % (full, arm, metric_column, row[metric_column]))
        out.append((row[unit_column] if unit_column else None, value))
    if not out:
        raise CheckFailure(missing_code, "%s: arm %r has no rows in column %s"
                           % (full, arm, arm_column))
    return out


def _pairs(base, cand, cand_arm):
    def index(values, arm):
        seen = {}
        for unit, value in values:
            if not unit.strip():
                # "" == "" would pair two unidentified rows as one unit.
                raise CheckFailure(
                    "RESULTS_MISSING_UNIT",
                    "arm %r has a row with an empty unit id" % arm)
            if unit in seen:
                raise CheckFailure(
                    "RESULTS_DUPLICATE_UNIT",
                    "arm %r has more than one row for unit %r" % (arm, unit))
            seen[unit] = value
        return seen
    b = index(base, "baseline")
    c = index(cand, cand_arm)
    only_b = sorted(set(b) - set(c))
    only_c = sorted(set(c) - set(b))
    matched = [u for u in b if u in c]
    if not matched or only_b or only_c:
        raise CheckFailure(
            "RESULTS_UNMATCHED_PAIRS",
            "%d unit(s) matched between baseline and %r; %d only in the "
            "baseline, %d only in the candidate%s" % (
                len(matched), cand_arm, len(only_b), len(only_c),
                (" (e.g. %r)" % (only_b + only_c)[0]) if only_b or only_c
                else ""))
    return [c[u] - b[u] for u in matched]


def _summary_rows(inputs, comp):
    full, header, rows = inputs.table(comp["summary_tsv"],
                                      code="RESULTS_SUMMARY_UNREADABLE")
    arm_col = comp["summary_arm_column"]
    _need_columns(full, header, [arm_col])
    by_arm = {}
    for row in rows:
        by_arm.setdefault(row[arm_col], []).append(row)
    return full, header, by_arm


def _check_summary_row(full, header, by_arm, comp, arm, estimate, computed):
    cols = [comp["summary_diff_column"], comp["summary_ci_low_column"],
            comp["summary_ci_high_column"]]
    _need_columns(full, header, cols)
    found = by_arm.get(arm) or []
    if len(found) != 1:
        raise CheckFailure(
            "RESULTS_SUMMARY_MISSING_ROW",
            "%s: expected exactly one summary row for arm %r, found %d"
            % (full, arm, len(found)))
    delta, low, high = (parse_number(found[0][c]) for c in cols)
    if delta is None or low is None or high is None:
        raise CheckFailure(
            "RESULTS_SUMMARY_INVALID_INTERVAL",
            "%s: arm %r needs finite %s" % (full, arm, ", ".join(cols)))
    if not (low <= delta <= high):
        raise CheckFailure(
            "RESULTS_SUMMARY_INVALID_INTERVAL",
            "%s: arm %r reports delta %r outside or with an unordered "
            "interval [%r, %r]" % (full, arm, delta, low, high))
    if abs(delta - estimate) > comp["tol"]:
        raise CheckFailure(
            "RESULTS_SUMMARY_MISMATCH",
            "%s: arm %r reports delta %r, the raw Source Data gives %r "
            "(tolerance %g)" % (full, arm, delta, estimate, comp["tol"]))
    if (abs(low - computed["ci_low"]) > comp["ci_tol"]
            or abs(high - computed["ci_high"]) > comp["ci_tol"]):
        raise CheckFailure(
            "RESULTS_SUMMARY_INTERVAL_MISMATCH",
            "%s: arm %r reports interval [%r, %r], the raw Source Data gives "
            "[%r, %r] by %s (tolerance %g)" % (
                full, arm, low, high, computed["ci_low"], computed["ci_high"],
                computed["method"], comp["ci_tol"]))
    return {"delta": delta, "ci_low": low, "ci_high": high}


def _check_row_intervals(full, header, rows, comp, arms):
    """Per-row interval columns, if declared: well-formed, never the
    difference interval this check is judged on."""
    ic = comp["interval_columns"]
    _need_columns(full, header, [ic["low"], ic["high"]])
    checked = 0
    for row in rows:
        if row[comp["arm_column"]] not in arms:
            continue
        lo, hi = row[ic["low"]], row[ic["high"]]
        if not lo.strip() and not hi.strip():
            continue
        lo_v, hi_v = parse_number(lo), parse_number(hi)
        if lo_v is None or hi_v is None or lo_v > hi_v:
            raise CheckFailure(
                "RESULTS_ROW_INTERVAL_INVALID",
                "%s: row interval [%r, %r] is not an ordered finite pair"
                % (full, lo, hi))
        checked += 1
    return checked


def check_comparison(inputs, comp):
    result = {"id": comp["id"], "claim": comp["claim"],
              "design": comp["design"], "source_tsv": None,
              "source_sha256": None, "baseline_arm": comp["baseline_arm"],
              "candidates": [], "status": "FAIL", "errors": []}
    if "min_detectable_difference" in comp:
        result["min_detectable_difference"] = comp["min_detectable_difference"]
    try:
        full, header, rows = inputs.table(comp["source_tsv"])
        result["source_tsv"] = full
        result["source_sha256"] = inputs.digests[full]
        cols = [comp["arm_column"], comp["metric_column"]]
        if comp["unit_column"]:
            cols.append(comp["unit_column"])
        _need_columns(full, header, cols)
        unit_col = comp["unit_column"] if comp["design"] == "paired" else None
        base = _arm_values(full, rows, comp["arm_column"],
                           comp["metric_column"], comp["baseline_arm"],
                           unit_col, "RESULTS_MISSING_BASELINE")
        result["n_baseline"] = len(base)
        if "interval_columns" in comp:
            result["row_intervals_checked"] = _check_row_intervals(
                full, header, rows, comp,
                set(comp["candidate_arms"]) | {comp["baseline_arm"]})
        summary = (_summary_rows(inputs, comp) if "summary_tsv" in comp
                   else None)
        if summary is not None:
            result["summary_tsv"] = summary[0]
            result["summary_sha256"] = inputs.digests[summary[0]]
    except CheckFailure as exc:
        result["errors"].append({"code": exc.code, "message": exc.message})
        return result

    for arm in comp["candidate_arms"]:
        cand_result = {"arm": arm}
        result["candidates"].append(cand_result)
        try:
            cand = _arm_values(full, rows, comp["arm_column"],
                               comp["metric_column"], arm, unit_col,
                               "RESULTS_MISSING_CANDIDATE")
            if comp["design"] == "paired":
                diffs = _pairs(base, cand, arm)
                cand_result["n_paired"] = len(diffs)
                estimate = statistics.fmean(diffs)
                cand_result["mean_delta"] = estimate
                cand_result["median_delta"] = statistics.median(diffs)
                interval = (paired_interval(diffs) if len(diffs) >= 2
                            else None)
            else:
                b = [v for _, v in base]
                c = [v for _, v in cand]
                cand_result["n_baseline"] = len(b)
                cand_result["n_candidate"] = len(c)
                estimate = statistics.fmean(c) - statistics.fmean(b)
                cand_result["mean_delta"] = estimate
                interval = (welch_interval(b, c)
                            if len(b) >= 2 and len(c) >= 2 else None)
            if interval is None:
                # A summary interval cannot stand in: with nothing computed
                # to compare it to, any reported bounds would pass.
                raise CheckFailure(
                    "RESULTS_NO_INTERVAL",
                    "arm %r: %s, so no uncertainty interval for the "
                    "difference can be formed" % (arm, (
                        "%d paired unit(s)" % cand_result.get("n_paired", 0))
                        if comp["design"] == "paired" else
                        "each independent arm needs at least 2 rows"))
            cand_result["computed"] = interval
            if summary is not None:
                cand_result["reported"] = _check_summary_row(
                    summary[0], summary[1], summary[2], comp, arm, estimate,
                    interval)
                cand_result["interval_source"] = "summary_tsv"
                low = cand_result["reported"]["ci_low"]
                high = cand_result["reported"]["ci_high"]
            else:
                cand_result["interval_source"] = "computed"
                low, high = interval["ci_low"], interval["ci_high"]
            cand_result["ci_low"] = low
            cand_result["ci_high"] = high
            # Both must agree: ci_tol jitter in a reported bound cannot
            # turn an interval the raw rows say spans zero into one that
            # excludes it.
            cand_result["interval_excludes_zero"] = (
                (low > 0 or high < 0)
                and (interval["ci_low"] > 0 or interval["ci_high"] < 0))
            cand_result["status"] = "PASS"
        except CheckFailure as exc:
            cand_result["status"] = "FAIL"
            result["errors"].append({"code": exc.code, "arm": arm,
                                     "message": exc.message})
    if not result["errors"]:
        result["status"] = "PASS"
    return result


def _filtered_counts(full, header, rows, count_column, flt):
    _need_columns(full, header, [count_column] + sorted(flt or {}))
    kept = [r for r in rows
            if all(r[k] == v for k, v in (flt or {}).items())]
    if not kept:
        raise CheckFailure("RESULTS_DIAGNOSTIC_EMPTY",
                           "%s: no rows%s" % (full, (
                               " match filter %s" % json.dumps(
                                   flt, sort_keys=True)) if flt else ""))
    counts = []
    for row in kept:
        value = parse_number(row[count_column])
        if value is None or value < 0:
            raise CheckFailure(
                "RESULTS_DIAGNOSTIC_INVALID_COUNT",
                "%s: %s value %r is not a finite non-negative number"
                % (full, count_column, row[count_column]))
        counts.append(value)
    return counts


def _same_file(a, b):
    if os.path.realpath(a) == os.path.realpath(b):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def check_diagnostic(inputs, diag):
    result = {"id": diag["id"], "claim": diag["claim"],
              "detector_id": diag["detector_id"],
              "detector_version": diag["detector_version"],
              "source_tsv": None, "source_sha256": None,
              "status": "FAIL", "errors": []}
    try:
        full, header, rows = inputs.table(diag["source_tsv"])
        result["source_tsv"] = full
        result["source_sha256"] = inputs.digests[full]
        counts = _filtered_counts(full, header, rows, diag["count_column"],
                                  diag.get("expected_zero_filter"))
        observed = sum(counts)
        result["n_rows"] = len(counts)
        result["observed_count"] = observed
        result["reports_zero"] = observed == 0
        if observed != 0:
            # The declaration claims zero; the source data refutes it.
            raise CheckFailure(
                "RESULTS_NONZERO_DIAGNOSTIC",
                "%s: diagnostic is declared to report zero, but %s sums to "
                "%r over %d row(s)" % (full, diag["count_column"], observed,
                                       len(counts)))
        result["planted_positive"] = _check_planted(inputs, diag, full)
    except CheckFailure as exc:
        result["errors"].append({"code": exc.code, "message": exc.message})
        return result
    result["status"] = "PASS"
    return result


def _check_planted(inputs, diag, source_full):
    planted = diag.get("planted_positive")
    code = "RESULTS_UNPLANTED_ZERO"
    if not planted:
        raise CheckFailure(code, "diagnostic reports zero with no planted "
                           "positive: a detector that cannot fire also "
                           "reports zero")
    fixture = inputs.resolve(planted["fixture_tsv"])
    if _same_file(fixture, source_full):
        raise CheckFailure(code, "planted positive %s is the diagnostic's own "
                           "source file" % fixture)
    for key in ("detector_id", "detector_version"):
        if planted[key] != diag[key]:
            raise CheckFailure(
                code, "planted positive ran %s %r, the diagnostic %r: not "
                "the same detector" % (key, planted[key], diag[key]))
    try:
        full, header, rows = inputs.table(planted["fixture_tsv"], code=code)
        counts = _filtered_counts(full, header, rows, planted["count_column"],
                                  planted.get("filter"))
    except CheckFailure as exc:
        raise CheckFailure(code, "planted positive unusable: %s"
                           % exc.message)
    detected = sum(counts)
    if detected < planted["min_detected"]:
        raise CheckFailure(code, "detector found %r on the planted positive "
                           "%s, fewer than min_detected %d"
                           % (detected, full, planted["min_detected"]))
    return {"fixture_tsv": full, "fixture_sha256": inputs.digests[full],
            "detected": detected, "min_detected": planted["min_detected"]}


def run_check(spec_path):
    """Build the receipt for SPEC; raises SpecError when uncheckable."""
    spec = load_spec(spec_path)
    inputs = Inputs(os.path.dirname(spec["path"]))
    comps = [check_comparison(inputs, c) for c in spec["comparisons"]]
    diags = [check_diagnostic(inputs, d) for d in spec["zero_diagnostics"]]
    errors = []
    for kind, items in (("comparison", comps), ("zero_diagnostic", diags)):
        for item in items:
            for err in item["errors"]:
                errors.append(dict(err, check_id=item["id"], check=kind))
    receipt = {
        "schema_version": SCHEMA_VERSION, "kind": KIND,
        "project": spec["project"], "spec_path": spec["path"],
        "spec_sha256": spec["sha256"],
        "status": "PASS" if not errors else "FAIL",
        "comparisons": comps, "zero_diagnostics": diags,
        "input_digests": dict(sorted(inputs.digests.items())),
        "errors": errors, "checked_at": _now(),
    }
    receipt["receipt_sha256"] = receipt_digest(receipt)
    return receipt


# --------------------------------------------------------------------------
# receipt validation (this is all report.py calls)


def unchecked_result():
    return {"status": "UNCHECKED", "path": None,
            "detail": "no --results-check receipt supplied; declared "
                      "comparative claims, if any, are unchecked",
            "n_comparisons": 0, "n_zero_diagnostics": 0, "claims": [],
            "errors": [], "stale": [], "notes": []}


def _shape_errors(receipt):
    problems = []
    if not isinstance(receipt, dict):
        return ["receipt is not a JSON object"]
    if receipt.get("kind") != KIND:
        problems.append("kind is %r, not %r" % (receipt.get("kind"), KIND))
    if (receipt.get("schema_version") != SCHEMA_VERSION
            or isinstance(receipt.get("schema_version"), bool)):
        problems.append("schema_version is not %d" % SCHEMA_VERSION)
    if receipt.get("status") not in STATUSES:
        problems.append("status %r is not PASS or FAIL"
                        % (receipt.get("status"),))
    for key in ("comparisons", "zero_diagnostics", "errors"):
        if not isinstance(receipt.get(key), list):
            problems.append("%s is not a JSON list" % key)
    digests = receipt.get("input_digests")
    if not isinstance(digests, dict) or not digests:
        problems.append("input_digests is not a non-empty JSON object")
    else:
        for path, digest in digests.items():
            if not os.path.isabs(path) or not (
                    isinstance(digest, str) and _SHA256.match(digest)):
                problems.append("input_digests entry %r is not an absolute "
                                "path with a SHA-256" % path)
    for key in ("spec_sha256", "receipt_sha256"):
        if not (isinstance(receipt.get(key), str)
                and _SHA256.match(receipt[key])):
            problems.append("%s is not a SHA-256" % key)
    if not isinstance(receipt.get("spec_path"), str):
        problems.append("spec_path is not a string")
    if problems:
        return problems
    for key in ("comparisons", "zero_diagnostics"):
        for item in receipt[key]:
            if not (isinstance(item, dict) and isinstance(item.get("id"), str)
                    and item.get("status") in STATUSES
                    and isinstance(item.get("errors"), list)):
                problems.append("%s entry is malformed" % key)
                break
    if problems:
        return problems
    try:
        digest = receipt_digest(receipt)
    except ValueError:
        digest = None
    if digest != receipt["receipt_sha256"]:
        problems.append("receipt_sha256 does not match the receipt body")
    failing = (bool(receipt["errors"]) or any(
        i["status"] != "PASS"
        for i in receipt["comparisons"] + receipt["zero_diagnostics"]))
    if receipt["status"] == "PASS" and failing:
        problems.append("status PASS contradicts the recorded failures")
    if receipt["status"] == "FAIL" and not failing:
        problems.append("status FAIL records no failure")
    if not receipt["comparisons"] and not receipt["zero_diagnostics"]:
        problems.append("receipt checks nothing")
    return problems


def validate_receipt(receipt, path=None, expected_project=None):
    """PASS | FAIL | STALE | INVALID, from schema, digests and status.

    With `expected_project`, a receipt written for any other project is
    INVALID: a fresh PASS for one project says nothing about another."""
    out = {"path": path, "status": "INVALID", "detail": "",
           "n_comparisons": 0, "n_zero_diagnostics": 0, "claims": [],
           "errors": [], "stale": [], "notes": []}
    problems = _shape_errors(receipt)
    if (not problems and expected_project
            and receipt.get("project") != expected_project):
        problems.append("receipt project %r does not match plan project %r"
                        % (receipt.get("project"), expected_project))
    if problems:
        out["detail"] = "; ".join(problems)
        return out
    out.update({
        "project": receipt.get("project"),
        "receipt_sha256": receipt["receipt_sha256"],
        "checked_at": receipt.get("checked_at"),
        "n_comparisons": len(receipt["comparisons"]),
        "n_zero_diagnostics": len(receipt["zero_diagnostics"]),
        "errors": [{"code": e.get("code"), "check_id": e.get("check_id"),
                    "message": e.get("message")}
                   for e in receipt["errors"] if isinstance(e, dict)],
        "claims": [{"id": i["id"], "claim": i.get("claim"),
                    "kind": kind, "status": i["status"],
                    "codes": [e.get("code") for e in i["errors"]
                              if isinstance(e, dict)]}
                   for kind, key in (("comparison", "comparisons"),
                                     ("zero_diagnostic", "zero_diagnostics"))
                   for i in receipt[key]],
    })
    stale = []
    for p, digest in sorted(receipt["input_digests"].items()):
        try:
            now = sha256_file(p)
        except OSError:
            stale.append("%s: unreadable or missing" % p)
            continue
        if now != digest:
            stale.append("%s: content changed since the check" % p)
    spec_path = receipt["spec_path"]
    if os.path.exists(spec_path):
        try:
            if sha256_file(spec_path) != receipt["spec_sha256"]:
                stale.append("%s: spec changed since the check" % spec_path)
        except OSError:
            stale.append("%s: spec unreadable" % spec_path)
    else:
        out["notes"].append("spec %s not present; its digest was not "
                            "re-checked" % spec_path)
    out["stale"] = stale
    if stale:
        out["status"] = "STALE"
        out["detail"] = "inputs changed after the receipt was written"
    else:
        out["status"] = receipt["status"]
        out["detail"] = ("every declared check passed against unchanged "
                         "inputs" if receipt["status"] == "PASS" else
                         "one or more declared checks failed")
    return out


def validate_receipt_file(path, expected_project=None):
    try:
        with open(path, "rb") as fh:
            receipt = json.loads(fh.read().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        out = validate_receipt(None, path=path)
        out["detail"] = "cannot read receipt %s: %s" % (path, exc)
        return out
    return validate_receipt(receipt, path=path,
                            expected_project=expected_project)


# --------------------------------------------------------------------------
# CLI


def _summary_lines(receipt):
    lines = ["results check %s: %s (%d comparison(s), %d zero diagnostic(s))"
             % (receipt["project"], receipt["status"],
                len(receipt["comparisons"]), len(receipt["zero_diagnostics"]))]
    for err in receipt["errors"]:
        lines.append("  %s %s: %s" % (err["code"], err["check_id"],
                                      err["message"]))
    return lines


def _write_json(path, obj):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, sort_keys=True, allow_nan=False)
        fh.write("\n")
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Check declared comparative results against Source "
                    "Data TSVs and write a brood_results_check.v1 receipt.")
    sub = ap.add_subparsers(dest="command")
    c = sub.add_parser("check", help="run the declared checks")
    c.add_argument("--spec", required=True)
    c.add_argument("--out", default=None, help="write the receipt here")
    c.add_argument("--json", action="store_true",
                   help="print the receipt as JSON on stdout")
    v = sub.add_parser("verify", help="re-validate a receipt's schema, "
                                      "status and input digests")
    v.add_argument("--receipt", required=True)
    v.add_argument("--json", action="store_true")
    try:
        args = ap.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    if args.command is None:
        ap.print_usage(sys.stderr)
        return 2

    if args.command == "check":
        try:
            receipt = run_check(args.spec)
        except SpecError as exc:
            sys.stderr.write("error: %s\n" % exc)
            return 2
        if args.out:
            _write_json(args.out, receipt)
        if args.json:
            json.dump(receipt, sys.stdout, indent=1, sort_keys=True,
                      allow_nan=False)
            sys.stdout.write("\n")
        else:
            sys.stdout.write("\n".join(_summary_lines(receipt)) + "\n")
        return 0 if receipt["status"] == "PASS" else 1

    result = validate_receipt_file(args.receipt)
    if args.json:
        json.dump(result, sys.stdout, indent=1, sort_keys=True)
        sys.stdout.write("\n")
    else:
        sys.stdout.write("%s: %s\n" % (result["status"], result["detail"]))
        for line in result["stale"] + [
                "%s %s: %s" % (e["code"], e["check_id"], e["message"])
                for e in result["errors"]] + result["notes"]:
            sys.stdout.write("  %s\n" % line)
    return {"PASS": 0, "FAIL": 1, "STALE": 1}.get(result["status"], 2)


if __name__ == "__main__":
    sys.exit(main())
