The panel's audit of phase `$phase_id` is over. You are $label. Vote on the moderator's joint statement: **approve**, **approve_with_reservations** (reservations recorded as dissent) or **object** (give the edits that would make you approve).

Check that each deterministic provenance failure and each defect is described accurately, each dissent is fair, and the statement claims no more than the evidence showed. Deterministic failures cannot be voted away; missing evidence is not a pass. You may re-open the snapshot, read-only. Do not name the model or the company you are.

## Deterministic checks and computed dispositions

$dispositions

## Statement

$statement

## Your position in the last round

$own

## Output format

Explain your vote briefly in markdown. End with exactly one fenced JSON block:

```json
{"vote": "approve", "reservations": ["..."], "edits": [{"find": "exact text", "replace": "replacement", "why": "..."}]}
```
