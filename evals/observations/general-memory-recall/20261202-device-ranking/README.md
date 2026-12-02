# Why supplier listings filled the second search

In the [held-out reader comparison](../20261202-held-out-device-retries/README.md), using the assistant's own retry produced 10 grounded decisions in 16 paired trials. Replacing its words with the owned device and missing attribute produced two. Six of the eight losses repeated the first failed lookup verbatim. The other two losses used different words and still missed. All eight losses concerned camera mounts or sewing-machine shanks.

## Where the fact went

We replayed the six device-and-attribute lookups through Veetbot's memory tool. In every case the correct equipment record entered the candidate pool and was the first semantic match. In five cases the final ranking put at least seven supplier listings ahead of it. Each set of seven used one compatibility description and seven distinct supplier subjects. The reader received all seven listings. The headlamp record reached the reader at rank one.

| Device | Owner rank with 48 listings per device | Suppliers ahead, tied on final score | Suppliers ahead, higher score | Owner rank with one listing per device |
| --- | ---: | ---: | ---: | ---: |
| Camera | 23 | 22 | 0 | 2 |
| Label maker | 49 | 0 | 48 | 2 |
| Projector | 17 | 16 | 0 | 1 |
| Recorder | 49 | 48 | 0 | 1 |
| Sewing machine | 49 | 0 | 48 | 2 |
| Headlamp | 1 | 0 | 0 | 1 |

The [reranker](../../../../src/agent_core/memory/retrieval.py) takes the strongest of semantic similarity, structured match and query-word coverage, then combines that with the record's prior score. All five misses had supplier listings with full word coverage. For the camera, the owner and the first supplier both had full coverage. Their semantic similarities were 0.633 and 0.383, respectively, but their final scores tied exactly. The ranker orders ties by record ID. For the sewing machine, the owner had the higher semantic similarity (0.766 versus 0.736), but its word coverage was 0.75. The supplier scored 0.972 and the owner 0.785. In this synthetic seed the owner and supplier records had the same source authority.

The near-duplicate penalty compares records within one subject and belief type. The per-subject limit also operates on one subject at a time. Each lot in the fixture has a different subject, so parallel listings can occupy every slot. The tool returned seven supplier records in each miss while the owner ranked 17th or lower. Raising the token budget would leave that order intact.

## Tests of the explanation

- **Same ranked list.** Count only the first listing from each known fixture template and preserve the order of everything else. All five missed owner records move to second. This uses the fixture labels and gives an upper bound on what recognizing these repetitions could recover.
- **Same tool and budget, fewer repeated listings.** Keep the six device facts, 96 other owner facts, and 390 total records. Replace 47 of the 48 listings per device with off-topic supplier inventory. Actual tool delivery rises from 1/6 to 6/6. The two independently seeded databases assign new record IDs, so individual tie positions can vary. The fixed-list check above holds those IDs constant.
- **Break exact ties by semantic similarity.** Reordering only records with exactly equal final scores in the observed ranked lists would deliver 4/6, including the existing headlamp hit. The label maker and sewing machine still have 48 strictly higher-scoring competitors.
- **Replay the eight reader losses.** We ran both observed two-search sequences in fresh copies of the repetitive database, using the recorded search text and model-policy identity. All eight first searches missed. The eight ordinary retries delivered the fact at rank one or two. The eight rewritten retries missed, with the owner ranked 23rd for the camera and 49th for the sewing machine. These are retrieval replays. The earlier paired study supplies the evidence about real reader choices and final answers.

## What to test next

Keep the reader's choice of retry. Test whether reserving one of the existing seven slots for the best semantic candidate when repeated listings fill the result improves answers. All five missing facts were already available in that position. Include cases where the owner asks to compare multiple suppliers and where the top semantic match belongs to the wrong device. Measure which useful record would be displaced and whether the final decision improves before considering a ranking change.

## Method and evidence

The retrieval replays used the source at `c0290215`, local pinned embeddings, admitted relevance reranking, normal automatic recall, and the composed `memory.search` tool. Every run used its own clone of one of two disposable Linux PostgreSQL databases. Both seeds indexed all 390 synthetic records. The Linux containers used an internal network with no model credentials. A scripted provider replayed only the recorded or control lookups. The observer read the real retriever's intermediate scores and verified delivery against the tool trace, rendered owner fact and delivery receipt. The measurements describe these synthetic devices and listing templates.

The [observations](ranking-observations.jsonl) contain one row per lookup or two-search sequence. Each step records candidate membership, semantic and final ranks, score components, the number of suppliers and supplier templates returned, and receipt-checked delivery. Null ranks mean the owner record was absent at that stage. The field `oracle_rank` counts one result per known supplier template. The field `dense_tie_rank` changes only the order within an exact score tie. Questions, search text, statements and answers are kept outside Git.
