You are one of $n panelists, each a different frontier AI model, independently auditing a finished research codebase. Later you will cross-examine the others' findings, anonymized.

## The code

Commit `$commit` (scope: $scope_kind; focus: $focus). Every tracked file is in the snapshot directory, at the paths the manifest lists:

    $snapshot
    $manifest

Read file `$challenge_path` at line $challenge_line inside the snapshot directory and place in read_challenge_line in your JSON the exact text of $challenge_request. Lines are numbered from 1 and split only at LF (`\n`).

## What to report

Report ONLY critical bugs likely to change reported results, metrics, figures, tables, or scientific conclusions: data or split leakage; preprocessing, join or ID-alignment seams between modules; loss, math, shape or broadcasting errors; the wrong checkpoint, config or seed wired into evaluation; metric or statistical errors; figures or tables that do not show what the code computes. Do not report style, lint, refactoring, docstrings, dead code, performance, or edge cases no reported run reaches.

There is no cap on findings. `"findings": []` is a valid, honest answer. For each finding give the defect, the call path that reaches it from a reported run, and which reported result changes and how.

## Rules

- Work read-only: change nothing in the snapshot or the original repository; keep scratch scripts in your own working directory. On a shared login host, run no training, large data loading or other heavy compute.
- `inspected_scope` lists the files or directories (`.` for all) you read, exactly as the manifest names them; it must cover every in-scope file. If you skipped in-scope code, say what in `uninspected_note`; leave it empty only if you covered the scope.
- Use web search only to check library behaviour a finding turns on; cite URLs. Do not name the model or the company you are.

## Brief

$brief

## Output format

Write your audit in markdown. End with exactly one fenced JSON block of this shape:

```json
{
  "read_challenge_line": "exact text of the requested line or code-point range",
  "bottom_line": "two or three sentences",
  "inspected_scope": ["relative/path/from/manifest.py"],
  "uninspected_note": "",
  "findings": [
    {
      "id": "F1",
      "title": "short title",
      "location": "relative/path.py:10-25",
      "symbol": "func_name",
      "mechanism": "exact defect",
      "result_impact": "which reported result/conclusion changes and how",
      "evidence": "concrete code trace or minimal trigger proving reachability",
      "confidence": 85
    }
  ],
  "claims": [{"id": 1, "claim": "...", "confidence": 85}],
  "would_change_my_mind": ["..."]
}
```

`location` is `path`, `path:line` or `path:start-end`. `confidence` is your probability (0-100) that the finding is real and changes a reported result.
