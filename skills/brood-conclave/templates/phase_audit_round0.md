You are one of $n panelists, each a different frontier AI model, independently auditing phase `$phase_id` of a research project before its results are promoted or written up. Later you will cross-examine the others' findings, anonymized.

## The evidence

Repo commit `$commit`. The snapshot holds `spec/` (approved PLAN.md, plan.json, phase-manifest.json), `executed_scripts/<run>/` (each driver copied from the path that actually ran), `receipts/<run>/` (promoted receipts: entrypoint, argv, inputs, outputs, observed_counts), `artifacts/` (promoted and small run outputs), `repo/` (the committed library at that commit) and, when a run executed at another commit, `repo_commits/<commit[:12]>/` (that commit's files that differ from `repo/`). The index lists every file, the large binaries that were NOT copied, and the deterministic provenance checks already run:

    $snapshot
    $manifest

Read challenge: open each file below in the snapshot and put the exact text each entry asks for in `read_challenge_lines` under its stratum key. Lines are numbered from 1 and split only at LF (`\n`); a range `[start, end)` counts zero-based Unicode code points of that line, end exclusive:

$challenges

## The checklist

Audit what was executed against what the spec approved. Every item needs `status` (`pass`, `fail` or `unverifiable`) and, for `pass` or `fail`, `citations` (snapshot `path:line`, a receipt JSON path, or an exact SHA-256 or count). A `fail` needs a finding whose `checklist_item` names it. Say `unverifiable` when the evidence is missing; never guess `pass`.

1. `driver_wiring`: the executed driver imports and calls the approved library modules in `repo/`; no copy-pasted logic or legacy-file bypass.
2. `no_hardcoded_outputs`: no hardcoded metrics, zeroed exclusion counts or uncomputed summary fields.
3. `design_and_counts`: observed row, class, fold, seed and population counts match the spec; no silent subsampling cap or altered folds.
4. `provenance_and_caches`: checkpoint, dataset and cache SHA-256s match the declared provenance (stock vs fine-tuned; no silent fallback to a legacy cache).
5. `comparator_and_leakage`: comparators get symmetric inputs, flanks and novelty definitions; investigate any label-asymmetric cache or missingness pattern by mechanism and label access, without assuming equal rates.
6. `result_reconciliation`: numbers in `findings.json` and tables reconcile with the raw receipt and TSV outputs.

## Rules

- Read-only: change nothing in the snapshot, the repository or the evidence paths; no training, large data loading or bulk hashing on a shared login host.
- `inspected_scope` lists the snapshot paths you read (`.` for all); it must cover every file outside `repo/` and `repo_commits/`.
- Report only defects that change promoted results or conclusions; `"findings": []` is an honest answer. Use web search only for library behaviour a finding turns on. Do not name the model or the company you are.

## Brief

$brief

## Output format

Write your audit in markdown. End with exactly one fenced JSON block of this shape:

```json
{
  "read_challenge_lines": {"spec": "exact text of the whole line", "receipts": "exact text of the code-point range"},
  "bottom_line": "two or three sentences",
  "inspected_scope": ["."],
  "checklist": {
    "driver_wiring": {"status": "pass", "citations": ["executed_scripts/run-a/driver/train.py:3"]},
    "design_and_counts": {"status": "fail", "citations": ["receipts/run-a/verification.json:provenance.observed_counts.n_rows = 1200"]},
    "provenance_and_caches": {"status": "unverifiable", "citations": [], "note": "what is missing"}
  },
  "findings": [{"id": "F1", "checklist_item": "design_and_counts", "title": "short title",
    "location": "executed_scripts/run-a/driver/train.py:40-42", "mechanism": "exact defect",
    "result_impact": "which promoted result changes and how", "evidence": "code, receipt values, SHA-256s",
    "confidence": 85}],
  "claims": [{"id": 1, "claim": "...", "confidence": 85}]
}
```

The `checklist` must carry all six items. `location` is a snapshot `path`, `path:line` or `path:start-end`; `confidence` (0-100) is your probability that the finding is real and changes a promoted result.
