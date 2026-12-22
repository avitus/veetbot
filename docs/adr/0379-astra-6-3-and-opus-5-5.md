# ADR-0379. Astra moves to GPT-6.3 and Opus to Claude Opus 5.5

Status: Accepted, 2026-12-12 (the owner asked to "Upgrade the Astra models to
6.3 and the Opus models to 5.5").

Amends the shipped profiles in [ADR-0119](0119-owner-chosen-models-and-reasoning-effort.md)
and [ADR-0335](0335-event-sourced-envelope-nonces.md). Formation stays on
GPT-5.6 Sol ([ADR-0093](0093-independent-memory-model-policy.md)).

The registry offered GPT-6 Astra as the default and GPT-6.2 Astra as a second
chat choice. Both now have one successor, so two choices would name one model.
Claude Opus 5 was registered without a policy that selected it. The capability
judge pinned it through `flagship`, which has selected Claude Fable 5.1 since
2026-09-11, so every scored suite would have stopped on a judge pin mismatch.

1. `astra` selects `gpt-6.3-astra`. It stays the production default, and
   incident repair now follows that default instead of naming `astra-6-2`.
2. `astra-6-2` also selects `gpt-6.3-astra` and leaves the list the owner
   chooses from. Chats created on it keep their recorded policy and continue
   on the new model. A saved choice of it is no longer offered, so the
   ADR-0119 fallback applies: new chats use `astra` at high effort.
3. `claude-opus-5-5` replaces `claude-opus-5`, and an `opus` policy selects
   it. The owner's chat list does not offer it.
4. The research suite is scored by `judge.v2`: the `judge.v1` prompt and rubric
   schema on Claude Opus 5.5. `judge.v1` is unchanged and retired. Production
   held no `judge.v1` score on 2026-12-12, so there is no recorded output for
   a bridge run to compare.

Prices, limits and efforts were read on 2026-12-12 from
[OpenAI](https://developers.openai.com/api/docs/models/gpt-6.3-astra) and
[Anthropic](https://platform.claude.com/docs/en/about-claude/pricing).
Both model endpoints answered for the project's keys. No generation request was
made. Astra keeps the 272,000-token window of ADR-0039's single-tier pricing.

The adapters already meet the stricter Opus 5.5 request rules: they send
adaptive thinking, and no caller forces a tool. Opus 5.5 defaults to medium
effort when a request names none, where Opus 5 defaulted to high.

The registry version changes. Runs pinned to the old one cannot resume, so
active and suspended runs must finish before the release, which the release
preflight enforces.
