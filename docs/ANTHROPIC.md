# Anthropic Messages API

Set `model.provider` to `anthropic` in the run configuration. Use `base_url_env`, `model_env` and `api_key_env` to name the environment variables containing the HTTPS origin, model ID and API key. The adapter uses the native /v1/messages endpoint. Secrets stay in the controller.

The request places ephemeral cache breakpoints on stable tools, system instructions and earlier conversation when available. Structured thinking and signatures from streamed responses accompany subsequent tool results. The ledger counts ordinary input, cache creation and cache reads once each. Pricing uses the configured rates. Missing usage is recorded separately from measured usage.

With structured_summary, a compacted prefix is reused until appending history would exceed the context limit. Optional context.observation_masking archives large retained tool results at a compaction boundary. A read_ref in the placeholder points to the original result.

Protocol references: [Streaming](https://platform.claude.com/docs/en/build-with-claude/streaming) and [prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching).
