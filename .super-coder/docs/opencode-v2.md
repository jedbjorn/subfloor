# OpenCode 2 support

The managed conversation transport supports v2.6.3 through v2.6.x; earlier v2 and 2.7+ fail closed pending protocol verification. The existing v1 tested envelope remains unchanged. v2 support is protocol tested, not a maintained real-model canary.

Discovery uses GET /api/model, includes only enabled models, and preserves each providerID/id and variants[].id. The v2 API returns a location-scoped snapshot; it does not expose v1 connected provider state. No provider names or inferred reasoning tiers enter the projection.

Browser chats use /api/session, /prompt, /model, /agent, /interrupt, /compact and the /api/event native execution stream. Prompts are queued; success requires an execution terminal event. Compaction summary deltas and final summary text are hidden. Compaction reports the prior context size and native request usage (including cache), without treating summary input tokens as the post-compaction context. The selected model and variant are applied before compaction; harness-default routes retain the stored session model and variant. Lost event streams remain unknown rather than being replayed or resubmitted. CLI model variants use provider/model#variant on v2.

Evidence source: installed v2.6.3 GET /openapi.json via opencode api, and https://github.com/anomalyco/opencode/tree/v2.6.3. No provider inference was used. A minimal real-model prompt succeeded on ollama-cloud/deepseek-v4.1-flash:1214 with tools denied. Browser streaming, tool call, resume, interrupt and compaction live smoke tests remain necessary before declaring maintained canary assurance.
