This is round $round of a phase-end audit of phase `$phase_id` by $n frontier AI models. A neutral, non-voting moderator has turned the candidate defects into cruxes; each claims a defect is real, sits in what actually ran, and changes a promoted result. The snapshot is `$snapshot`; its index is `$manifest`. Deterministic provenance failures stand whatever the panel decides.

## Rules

- For every crux, open the cited executed driver, the matching `repo/` code, the receipt fields and the artifacts; check the defect exists, ran, and changes the claimed result.
- Take a stance on every crux (agree: real and result-changing; disagree; uncertain), confidence 0-100. A disagreement needs `counter_evidence`: a `path:line`, receipt value or SHA-256 that refutes it.
- Change position only for a named argument or evidence; head counts are not evidence. Read-only; no heavy compute on a shared login host. Do not name the model or the company you are.
- Report any new defect in `new_findings`, in the round-0 `findings` format.
$red_team

## Cruxes

$cruxes

## Your previous answer

$own

## The other panelists' previous answers (anonymized)

$others

## The brief, for reference

$brief

## Output format

Write your cross-examination in markdown, crux by crux. End with exactly one fenced JSON block of this shape:

```json
{
  "positions": [{"crux": "C1", "stance": "disagree", "confidence": 70, "changed": false, "moved_by": "", "reason": "one or two sentences", "counter_evidence": "receipts/run-a/verification.json:provenance.observed_counts.n_rows = 5000"}],
  "new_findings": [],
  "bottom_line": "your updated conclusion in two or three sentences"
}
```

`changed` is true only if your stance or confidence moved 15 points or more; then `moved_by` names what moved you.
