# Literature grounding details

The generated declarations in `../SKILL.md` are the decision surface. This file
explains the optional literature grounding workflow and its verification tiers. <!-- declaration: placement.reference-elaboration -->

## Workflow

Grounding is optional. An external producer such as Robin, PaperQA2, Biomni, an
MCP server or a web search writes a JSON packet of leads; brood-lord bundles no
retrieval tool and no model call. `literature.py` is standard-library Python.

```sh
L="$P/scripts/literature.py"
python3 "$L" ingest --input packet.json --output .swarm/literature.json --allow-missing
python3 "$L" resolve --input .swarm/literature.json --output .swarm/literature.json --online
python3 "$L" validate --input .swarm/literature.json
python3 "$L" render --input .swarm/literature.json --allow-missing >> design-input.md
```

Without a packet, `ingest --allow-missing` writes a `mode="unavailable"` artifact
and `render` prints the `not performed` block; neither opens a socket, both exit 0,
and the planning flow continues unchanged. <!-- declaration: plan.literature-grounding -->
The same rendered Markdown can be appended to a `brood-conclave` `brief.md`.

`resolve` is the one networked step and it opens no socket without `--online`. <!-- declaration: plan.literature-grounding -->
It sends only DOI, PMID and arXiv identifiers to an HTTPS allowlist (Crossref, <!-- declaration: plan.literature-grounding -->
OpenAlex, PubMed E-utilities, the arXiv API); query and project text stay local.
A timeout, HTTP error or rate limit leaves the source `unchecked` with <!-- declaration: plan.literature-grounding -->
`resolver_status` `UNVERIFIED_OFFLINE` and still exits 0. An HTTP 429 stops further
requests to that host for the run.

## Packet shape

```json
{"query": "kept local", "as_of": "2026-11-27T00:00:00Z", "mode": "packet",
 "producer": {"name": "paperqa2"},
 "sources": [{"source_id": "S1", "doi": "10.1234/example", "pmid": "31415926",
              "arxiv_id": "2101.01234", "title": "Cited title",
              "authors": ["Ada Example"], "year": 2020,
              "source_text": "optional text the producer pins"}],
 "claims": [{"claim_id": "C1", "relation": "supports",
             "exact_statement": "What the plan relies on.",
             "source_id": "S1", "exact_quote": "verbatim words"}]}
```

`relation` is `supports`, `contradicts`, `qualifies` or `context`. Ingest drops
every other field, including producer `verified`, `quote_status`, `eligibility` <!-- declaration: plan.literature-grounding -->
and `verification` claims, and lists them under `ingest.stripped_fields`;
producers are untrusted leads. It pins `source_text` by `source_text_sha256`.

## Three tiers

- `identity_status` (`matched`, `mismatch`, `not_found`, `unchecked`) compares the
  cited title, first author, year and identifier with each registry record. Titles
  compare as casefolded alphanumeric token sequences after HTML entities and tags
  are dropped; the registry's first-author family name has to appear as whole
  tokens in the cited first author; a versioned arXiv id is compared with that
  version. A source with no title on either side stays `unchecked`, and one
  disagreeing registry makes the source `mismatch`.
- `retraction_status` (`clear`, `retracted`, `corrected`, `unknown`) is what the
  registries reported at `checked_at`. Crossref `updated-by` on the cited work
  (where Retraction Watch records appear) and `update-to` on a notice record,
  a Crossref title prefixed `RETRACTED:` or `[Retracted]`, OpenAlex `is_retracted`
  and `is_pulled`, PubMed publication types and comment links, and a withdrawal
  comment on the latest arXiv version all count. An expression of concern, or a
  PubMed record whose efetch detail could not be read, makes the source `unknown`
  even when another registry reports `clear`.
- `quote_status` (`QUOTE_VERIFIED`, `QUOTE_UNVERIFIED`, `NO_QUOTE`) is <!-- declaration: plan.literature-grounding -->
  `QUOTE_VERIFIED` only for a verbatim substring of digest-checked text: a PubMed <!-- declaration: plan.literature-grounding -->
  or arXiv abstract fetched by `resolve`, or producer `source_text` pinned at
  ingest. Metadata and producer flags never grant it. `--normalize-whitespace` <!-- declaration: plan.literature-grounding -->
  collapses whitespace runs in both strings first, and the output says so.

## Eligibility

`validate` and `render` derive one eligibility per claim, first match wins:
`BLOCKED_DIGEST` (pinned or fetched text changed after its digest), then
`BLOCKED_RETRACTED`, `BLOCKED_MISMATCH`, `BLOCKED_NOT_FOUND`, `BLOCKED_STALE` (a
check older than `--max-age-days`, default 30), then `UNVERIFIED` (unchecked
identity, unknown or untimed retraction state, or no verified quote),
else `SUPPORTED`. A `corrected` source can still be `SUPPORTED`; the table shows
the status. `validate --strict` exits 1 when any claim is `BLOCKED_*`; malformed
JSON or a schema error exits 2.

`render` recomputes eligibility from the evidence and never reads a stored <!-- declaration: plan.literature-grounding -->
verdict. It prints a table of `SUPPORTED` claims with link, the three statuses and
a capped excerpt, then a `Quarantined / Unverified Leads` table that names every
other claim and flagged source with its reason and withholds its quote, and ends
with the artifact digest and assessment time.

## Known gaps

- `QUOTE_VERIFIED` on `producer-pinned` text proves fidelity to those bytes only, <!-- declaration: plan.literature-grounding -->
  not that they are the paper's text; the table names the basis.
- Registry observations sit in an editable file. They are attested by `resolve`
  at `checked_at`, like any receipt, and a hand edit can forge them.
- arXiv keeps no retraction registry, so `clear` from arXiv means the latest
  version carries no withdrawal comment.
- Publication years are compared exactly per registry, so a work whose
  online-first and issue years differ across registries can read as `mismatch`.
- Whether a verified quote supports its claim is never automated; the committee <!-- declaration: plan.literature-grounding -->
  or the owner judges it.
