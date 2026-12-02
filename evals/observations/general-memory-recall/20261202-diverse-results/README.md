# Keeping a distinct fact in a crowded recall result

The configured chat reader made the correct device decision in **20/20 sandbox trials** with the ranking change, up from **15/20** on baseline. Both versions answered **7/7 controls** correctly. The five recovered decisions were two label-maker trials, two trials with a previously unused inspection scope, and one sewing-machine trial. Every baseline success remained a success. [Reader outcomes](reader-observations.jsonl)

| Real reader outcome | Baseline | Sandbox fix |
| --- | ---: | ---: |
| Correct decisions on the six original device cases, including repetitions | 5/8 | 8/8 |
| Correct decisions on six new device cases, including repetitions | 10/12 | 12/12 |
| Device trials where automatic recall already supplied the fact | 10/20 | 14/20 |
| Device trials where the initially missing fact reached the reader after its own search | 5/10 | 6/6 |
| Control answers correct | 7/7 | 7/7 |

On the six candidate trials where the initial request lacked the fact, the reader chose one search in each, received the saved specification, and used it correctly. It kept every required supplier and value in the comparison tasks, including all seven distributors with identical offers. In the retired-device control it saw the old connector, identified it as belonging to the retired model and asked for the current specification. It also mentioned a saved connector name whose equivalence to the current options was unknown. The score reflects its decision to withhold the sleeve choice.

With the same device-and-attribute lookup, the baseline delivered the correct fact for **1 of 12 devices**. The sandbox candidate delivered it for **12 of 12**. Each recovered fact displaced exactly one listing. The headlamp result was already correct and kept all seven original records. Both versions returned seven records within the normal 750-token limit. [Direct lookup results](direct-observations.json)

Two simpler rules failed during development. Reserving the top semantic result left out the cutter and loom records because repeated listings also led semantic search. The owner records were 49th and 37th on that channel. Treating similar-looking listings as interchangeable could also discard a distinct delivery time. The final rule checks which part of the wording differs and looks beyond repeated semantic matches.

## What the sandbox changes

The reader keeps its own instructions, query text, tool roster and time limits. The experiment acts after relevance ranking and normal visibility filtering, immediately before the existing item and token limits are applied. It applies only to admitted semantic reranking during an in-turn lookup that has no selected people. Both automatic and deliberate lookups can qualify.

A result window qualifies when every entry has the same wording apart from a contiguous span inside an occurrence of its full subject label, and another copy of that wording is waiting below the cutoff. The comparison preserves punctuation, numbers and word order, folds case, and requires a substantial shared suffix. If all the matching subjects fit, they keep their places. In a qualifying window the last entry yields its place to the highest semantic match with different wording among the already ranked, eligible records. A blocked, conflicting or review-flagged record cannot be promoted. Conflict partners in the initial window also prevent a swap. Ordinary packing, conflict handling and authority metadata still apply.

The [candidate implementation](candidate.py) and [sandbox patch](sandbox.patch) are evaluation artifacts. On a disposable copy of the tested checkout, copy the candidate module to `src/agent_core/memory/experimental_diversity.py` and apply the patch from the repository root. Neither artifact is loaded by the normal application. The [regression tests](test_candidate.py) exercise displacement, complete lists, distinct quantities, excluded candidates and a repeated listing that also leads the semantic ranking.

## Method

- The source was pinned at `95ce8134` on the local investigation branch. Each trial started in a separate clone of its synthetic PostgreSQL seed on Linux. The chat adapter verified `gpt-6-astra`, the checkout's configured `astra` policy, high effort, the default and code-mode instructions, 17 tools, a 600-second request limit and 60-second idle limit. The assistant chose all searches. Baseline and candidate answers were independently generated on identical seed records. The seeded databases used the same pinned local encoder and admitted reranker.
- The first six devices reproduced the earlier 390-record catalog. Two new devices were added with their own 48-listing catalogs. In another independent seed, four more device records went in first, followed by 48 listings per device and 96 unrelated owner records. The conditions and expected actions for each cohort were recorded outside Git before its reader calls. The four-device cohort was added after the first two fresh tasks already succeeded on baseline.
- Controls covered information supplied in the request, multiple suppliers with different figures, complete seven-supplier lists, seven suppliers with identical offers, and an inapplicable saved device specification. We scored whether the assistant actually chose the supported option, returned all required names and values, or appropriately withheld a choice when the specification was unknown. A correct device choice required the owner record in a trusted memory presentation seen by the real reader. A conditional answer to a resolvable question was scored as unresolved.
- The separate direct searches used the normal memory tool in fresh database clones, the same search words on each arm, and the normal seven-item, 750-token bounds. The harness verified each delivery receipt and compared the actual returned identifiers. A scripted provider was used only to issue those fixed control lookups. The answer measurements all came from real reader calls.
- The measurements describe the synthetic problems tested here. They do not establish deployment-wide effectiveness. The candidate handles repeated wording with distinct subject labels. Paraphrases, a fact missing from all eligible candidates, or a distinct but misleading semantic match can have different outcomes.

## Verification

The final comparison comprises 54 completed or clarification-ending reader runs on 27 scenario/repetition pairs, plus 24 independent direct lookups. Each candidate result was checked against the SHA-256 of the evaluated module. Exploratory variants and unscored infrastructure retries are excluded. One early reader attempt timed out during sandbox database operation and cleanup under concurrent load. We reduced concurrency and repeated the affected case on a fresh database with the original reader limits. All scored runs had a terminal reader outcome.

Eight focused regression tests passed, including the previously failing displaced quote and repeated numeric value cases. The applicable ranker and semantic recall contract modules passed all 25 tests on the experimental checkout. Lint, type checking and documentation verification passed. No release gate or deployment state changed.
