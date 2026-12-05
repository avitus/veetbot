# ADR-0369: Bounded browser collection labels

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-03
- Related: ADR-0161, ADR-0311
- Detailed design: `docs/plan/browser-automation.md`

## Decision

Use extraction's existing optional `source_name` as an informational collection
label, rather than repeating an unmarked prefix of the collection's contents.
For tables, lists and forms, prefer declared `aria-labelledby`, then declared
`aria-label`, then one direct caption on a native HTML table. No surrounding
heading, row, cell, control value or arbitrary collection content supplies a
fallback. Article extraction keeps its empty source name.

This is a deliberately bounded, privacy-filtered display label, not the complete
accessible-name algorithm or a stable collection identifier. Normalize whitespace
and retain only a whole nonempty label of at most 256 UTF-16 code units. An
unavailable, empty, hidden, editable or clipped label yields an empty name;
an explicit but unusable ARIA naming attribute cannot fall back to weaker evidence.
The empty string means no reliable label was retained, not that a site has none.

Resolve at most eight ID references from at most 1,024 ID characters, in the
collection's own root for open-shadow extraction and in the document for pinned
document-only extraction. Every named reference must resolve and contribute
complete eligible text. Collection and label ancestor checks and reference
summaries share one 256-node budget; composed ancestors, including slots and
hosts, retain the existing hidden/editable exclusions, including document-only
reads, without expanding their text traversal into shadow roots. A native caption
search inspects at most 256 direct child nodes and requires exactly one caption
and a completed search.
Caption text uses the existing bounded privacy-filtered summary. Oversized direct
attributes are omitted whole rather than publishing a prefix.

The wire shape, extraction versions and provider request stay unchanged: the
field already admits an empty or bounded string. This improves informational
metadata, not authority. Collection selection still uses the current visible
index and pinned scope, row acceptance is unchanged, and the name cannot serve
as an action reference, completion predicate or workflow identity check. No
deployed recipe, permission, dependency, milestone or gate changes; no
engineering-plan requirement is weakened. Old retained observations keep their
original metadata; a name from an older provider is not proof of this algorithm.

## Verification

Start with failing real-Chromium regressions showing collection contents in
place of a caption/ARIA label and unmarked truncated names. Cover native/ARIA
collections, naming precedence, missing/hidden/editable references, exact Unicode
bounds, reference/ancestor/caption scan limits, open-shadow scoping, no content
fallback and unchanged rows. Use existing transport, bounding and replay tests
to preserve the informational field through the public boundary. Run focused and
full browser verification, relevant static/contracts, lint, typing, architecture,
reading-lane, citations and strict docs checks in the local sandbox. Construction
does not establish production or live-site acceptance.

Construction evidence in a dedicated local Linux ARM64 sandbox:

- Red: `make test-browser-cases
  CASES=tests/unit/test_browser_collection_labels_real_chromium.py` initially
  failed 42 cases and passed four. Expected failures showed row-content summaries
  instead of captions/ARIA labels or an empty name for incomplete evidence.
  Additional hidden-slot regressions reproduced two document-only label-text
  leaks and one source-collection ARIA-label leak before the privacy fixes.
  These were behavioral assertion failures, not setup failures.
- Green: the final focused run of the new module plus the existing extraction
  and shadow-extraction modules passed all 107 cases, including 64 new cases.
  Coverage includes native/ARIA collections, whole Unicode bounds, precedence,
  missing/hidden/editable evidence, scan limits, root-scoped references,
  slot/host privacy and pinned document-only or closed-shadow text scope.
  Existing row values and observation revisions remain covered.
- Broader verification passed 1,882 selected browser/steering/static architecture
  and reading-lane tests and 171 browser contracts. Formatting, lint and typing
  passed across 1,974 source files. Reading Lane A is declared and required by
  the changed paths. Existing pytest/AnyIO deprecation warnings remain.
- After integrating advancing `dev` at `bc2a008d`, another 139 static cases
  covering call authorization, browser tools/extraction, the tool pipeline and
  architecture passed, along with four call-store contracts. Lint, formatting,
  typing across 1,975 source files, citation reconciliation and strict docs
  checks passed. No citation-ledger changes were needed. The earlier full
  browser run was interrupted to integrate that change and is not counted as a
  full-partition pass.
- The final `make test-browser BROWSER_TEST_WORKERS=2` run on the combined code
  passed all 552 cases with no skips in 521.38 seconds. This completes local
  acceptance for bounded informational collection labels; stable collection
  identity and live-site or production acceptance remain separate work.
