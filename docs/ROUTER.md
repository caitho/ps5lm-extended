# Model routing architecture (v1 — wired; ps5lm enabled 2026-11-09 by user decision)

Goal: one decision layer that picks the right model/backend for a task across
local Ollama (via the file bridge), OpenRouter (cloud), and — eventually —
PS5LM, without ever weakening the bridge's security posture.

## Where it lives

`router.py` (project root): pure stdlib, zero I/O, zero network. It answers
"WHICH backend WOULD serve this" — it does not send anything. Callers today:
none, except tests. This is deliberate: routing decisions stay reviewable
before any traffic follows them.

## Backend registry (router.py BACKENDS)

| backend       | state            | path to model                                   | notes |
|---------------|------------------|--------------------------------------------------|-------|
| ollama-bridge | OPERATIONAL      | pending/ -> host_runner -> 127.0.0.1:11434       | the only sandbox-reachable route; models allowlisted in lmb.py AND host_runner.py |
| openrouter    | CONFIGURED, NOT WIRED | agent-side HTTP (Hermes tools have network; the exec sandbox does NOT) | API key must stay host-side (env / connector), never in this repo |
| ps5lm         | OPERATIONAL        | pending/ -> host_runner -> llama-server 127.0.0.1:8081 (fleet controller loopback) | Qwen2.5-14B split PS5+RTX2070; pinned exact id; RPC ports stay controller-private; enabled 2026-11-09 by explicit USER approval (RFC §5 step 5) |
| ps5lm_standalone | OPERATIONAL (exclusive mode) | pending/ -> host_runner -> PS5 llama-server 192.168.1.50:8081 (private LAN, PS5 has no internet) | 27B-class IQ3_S, ctx 16384, ~14-20 tok/s, 1 slot; pinned exact gguf-path id; hidden reasoning bills tokens even with enable_thinking:false; prompt <=40000 chars; `system` option allowed here only; enabled 2026-12-11 per user ("use PS5LM as the inference engine") — explicit alias/id ONLY, never a plan() default; fleet controller and standalone are mutually exclusive on the PS5 |

Rules:
1. Unknown model id => UnknownModel, no silent cloud fallback.
2. Disabled backend => BackendDisabled (raised even if the alias would map there).
3. In-sandbox code may ONLY route to sandbox_reachable=True backends. openrouter
   calls are made by the agent (host side), not from inside the exec sandbox.

## Routing policy v0 (evidence: live session 2026-11-06)

Task hints -> model (router.py TASK_HINTS):
- arithmetic / word-problem / reasoning -> qwen3:8b (3b: 3/5 arithmetic, genuine wrong answers)
- tool-call / structured-json / extraction / summarize -> qwen2.5:3b (3/3 tool-use at 2x the speed)
- aliases: fast / tooluse -> 3b; smart / reason -> 8b; large -> ps5lm 14B fleet;
  standalone -> PS5 standalone 27B (ps5lm_standalone)
- "large" is opt-in ONLY: no task hint auto-escalates to the fleet (plan()
  defaults to 3b; fleet is a capacity tier at ~15-20 tok/s, slower than both
  Ollama models — evidence: run_bench.py numbers, see README)

Cost model on the RTX 2070: 3b ~127 tok/s, 8b ~63 tok/s; cold loads 8b ~36s,
3b ~4s (reload). Prefer 3b, escalate to 8b on the task hints above or after a
verified failure.

## Upgrade path — status 2026-11-09

1. DONE: bridge_client `ask` resolves aliases via router (fast|smart|tooluse|
   reason|large); disabled routes still refuse loudly (rail regression test:
   a temporary disable re-raises BackendDisabled).
2. PARTIALLY DONE: PROTOCOL v2 landed for the ps5lm backend (backend field,
   per-backend allowlists, hardcoded endpoints). A cloud-relay via runner was
   NOT built and NOT approved — openrouter stays agent-side only.
3. DONE 2026-11-09: PS5LM integrated per RFC §5 (steps 1-6 complete) — live
   inference through the bridge (391, json, 408), 9/9 bench, parity suite 59/0,
   user-approved enablement. Keep forever: no wildcards, no cross-backend
   models, endpoint constants in host code only.
4. DONE: results/routing_log.jsonl appended per ask (ts, spec, model, backend,
   status, tok_s; ps5lm rows carry tok_s=null until the fleet server exposes
   per-request timings — server build dependent, see README).

## Routing policy v1 — health-aware fallback (2026-11-12, user-requested)

`bridge_client ask` now walks LOCAL-ONLY fallback chains on transport failure
(`router.FALLBACK_CHAINS`, asserted local-only by `router.fallback_for`):

| failure signature (runner error code) | meaning                  | action                                   |
|---------------------------------------|--------------------------|------------------------------------------|
| `ps5lm_http_error` + 503              | controller up, loading   | wait `LMB_RETRY_LOADING_S` (35 s), retry IN PLACE once |
| `ps5lm_standalone_http_error` + 503   | standalone loading/busy  | retry IN PLACE once (`LMB_RETRY_LOADING_S`, 10 s default for this backend) |
| `ps5lm_standalone_unreachable`        | PS5 down / not on LAN    | NO fallback chain exists — error surfaces (never silently rerouted) |
| still 503 / `*_unreachable`           | backend unavailable/down  | `large` -> `qwen3:8b` (smart) via chain; loud `# FALLBACK` on stderr; chain recorded in routing_log (`fallback:true`) |
| ollama `*_unreachable`                | host GPU stack down      | NO chain exists — error surfaces         |
| anything else (reject/timeout/model)  | not a transport failure  | surfaces unchanged, never rerouted       |

`--no-fallback` opts out per call (error surfaces instead).
Health state is also probeable on demand: `python3 healthcheck.py check`
fires one tiny real request per backend through the bridge (READY/LOADING/
DOWN/DEGRADED) and caches to results/health.json; `show` reads the cache.
Router.py itself remains I/O-free — chains are data, probes live in
healthcheck.py, rerouting lives in bridge_client.ask_routed.

## Non-goals

- No automatic cloud fallback for failed local runs (privacy + cost surprise).
  Fallback chains are asserted local-only at construction; OpenRouter stays
  agent-side and is NEVER a fallback target.
- No dynamic endpoints from request payloads — ever (protocol invariant).
- No secrets in this repo or the queue files.
