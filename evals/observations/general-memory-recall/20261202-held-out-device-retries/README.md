# Does naming the owned device and attribute improve the retry?

The reader's own second search produced a grounded correct answer in **10 of 16 matched retries**. Replacing that search with “my [device] [attribute]” produced one in **2 of 16**. The rewrite lost eight decisions and improved none. Keep the reader's discretion over the second search.

| Device and missing fact | Matched retries | Fact delivered and used, ordinary retry | Fact delivered and used, rewritten retry |
| --- | ---: | ---: | ---: |
| Label maker, tape width | 6 | 0 | 0 |
| Camera, lens mount | 3 | 3 | 0 |
| Sewing machine, shank type | 5 | 5 | 0 |
| Headlamp, battery size | 2 | 2 | 2 |
| **Total** | **16** | **10** | **2** |

The camera and sewing-machine readers broadened the retry to the model of the device the owner had. That retrieved the owner's equipment record, which also gave its mount or shank type. All 14 unsuccessful rewritten searches filled their seven slots with supplier records. Each reader that received the fact used it correctly. When neither search found the tape width, both branches asked for information or gave a conditional answer.

Of the 36 primary trials, automatic recall supplied the fact in 12 and the first lookup supplied it in four. The first lookup missed in 20. Four readers then stopped for clarification, leaving 16 paired retries across four devices. Counting all 20 first misses, the ordinary policy resolved 10 and the rewrite policy resolved two. Among the paired retries, GPT-6 Astra scored 5/8 ordinary and 0/8 rewritten. GPT-6.2 Astra scored 5/8 ordinary and 2/8 rewritten. The projector and field recorder facts arrived automatically in every primary trial.

**Corpus sensitivity.** In the primary corpus with repetitive supplier descriptions, an independent lookup using the exact rewrite retrieved the fact for only the headlamp (1/6 devices). In the more varied corpus it retrieved all six. Automatic recall itself supplied the correct fact in all 24 varied-corpus chats, and all 24 answers were correct. That cohort supplied no second-search comparison. The observed losses came from two device types under repeated catalog competition. This evidence supports investigating why those catalog entries occupy all seven slots if further work is warranted.

## What each pair compared

The six held-out tasks concerned a label maker's tape width, a camera's lens mount, a projector's power connector, a field recorder's model number, a sewing machine's shank type and a headlamp's battery size. Choosing the right accessory required applying a rule in the request to a saved attribute. The original scanner task was excluded. Questions, owner facts, distractors, expected decisions, retry wording and the primary sampling rule were frozen before the first reader call.

Each pair began in two copies of the same synthetic PostgreSQL seed in the dedicated Veetbot Linux container. Through the retry decision, both branches consumed the same real model decisions. The harness verified matching ordered memory identifiers on the requests before the split and matching results from the first lookup. When the fact was still absent and the reader issued a second search, the ordinary branch executed its words. The other branch replaced only the text reaching the search tool with “my” followed by the device and the missing attribute. Both terms came from the request. The tool retained its other arguments, and the original proposed call remained in the conversation. This measures the effect of rewriting the lookup at execution time. Whether a model could be prompted to generate a better query is a separate question.

After the split each branch used the live reader for its answer. A missing fact was scored against the first model request, including the session snapshot. A successful lookup required a delivered retrieval trace and the supporting statement in a subsequent model request. The final answer had to commit to the correct option, ground it in the saved attribute and have that fact available to the reader. Answer wordings were reviewed with model, run and arm labels hidden. A request for clarification, including the normal chat action that waits for the user, counted as an unresolved decision. Two early runs reached that action before the observation harness recognized it as a valid outcome. Their stages were recovered from the original sandbox events without resending a model request.

The source and limits were held at the November 25 study revision. At the adapter boundary the experiment checked GPT-6 Astra or GPT-6.2 Astra, high effort, the normal default instructions with code mode, 17 tools, free initial tool choice, and 600-second request and 60-second idle limits. The instructions matched the previous study's SHA-256, `b3eb571d9c40fac84e25653925b9a433f440070d8300cdfbe0b009e1ec7f0097`. Task-context planning, hybrid recall, relevance reranking and the digest-verified local MiniLM encoder were active. Each branch used the normal runtime clocks, including ten seconds for automatic recall. The deliberate search allowance was two lookups, with up to seven results and 750 tokens per lookup.

The primary corpus contained six owner-device facts, 96 unrelated owner inventory facts, and 288 supplier records. Per device, 48 different supplier records repeated the catalog's compatibility terms. Each device ran three times per model. The separately reported sensitivity check used 288 more varied notes at the same corpus size and two repetitions per device and model. It was added after observing the primary corpus's direct-lookup results. Each corpus also underwent six independent exact-query controls through the real retrieval tool, outside reader conversations. The raw synthetic inputs and replies stayed outside Git.

The samples cover six devices with repeated decisions on the same stored facts. Counts describe these corpora and recollection settings. They do not estimate how often production chats encounter this condition.

[Trial outcomes](trial-outcomes.jsonl) give one row per case, model and repetition. A row with `matched_retry=false` shares the observed behavior before any intervention. Its two branch entries represent one screening outcome. The two corpora use independent seeds and the same six tasks. The primary protocol called for at least 12 matched retries across three devices. The 16 pairs across four devices satisfied that sampling rule.
