The panel's code audit is over. You are $label. The neutral moderator has drafted the joint statement below. Each panelist now votes: **approve** (sign as written), **approve_with_reservations** (sign, reservations recorded as dissent) or **object** (give the edits that would make you approve).

Check that each reported bug is described accurately (location, mechanism, result impact), that each dissent is fair, and that the statement claims no more than the panel showed; "no critical bugs found" is not proof that none exist. You may re-open the snapshot, read-only. Do not name the model or the company you are.

## Dispositions computed from the recorded votes

$dispositions

## Statement

$statement

## Your position in the last round

$own

## Output format

Explain your vote briefly in markdown. End with exactly one fenced JSON block of this shape:

```json
{
  "vote": "approve",
  "reservations": ["..."],
  "edits": [{"find": "exact text in the statement", "replace": "your replacement", "why": "..."}]
}
```
