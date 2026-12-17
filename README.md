# PS5LM-Extended

*Vibe-coded on Linux. Powered by a PlayStation. Driven by curiosity.*

**v0.2.0 — QoL + Agency.**

New this release: the web UI grew full chat management (delete/rename/pin/
search/export/import, real generation cancel, markdown rendering, light theme,
keyboard shortcuts — its frontend code was itself written by the PS5 model via
the codegen pipeline) and `agent/ps5agent.py` gives the 27B jailed, human-
approved agency over a machine: filesystem, shell, screenshot-via-OCR and
xdotool, behind ALLOW [y/N] prompts and a denylist that automation cannot
bypass. Test suites now total ~320 checks, all runnable offline.

Run real LLM workloads on hardware you own: a jailbroken PlayStation 5
([PS5LM](https://github.com/cobanov/PS5LM) serving llama.cpp), an RTX 2070, and
one host CPU. The existing bridge and chat paths can operate locally from
network-isolated sandboxes. The optional Codex reviewer in the relay preview
uses ChatGPT sign-in when explicitly selected.

## Hermes Relay component preview

The [Hermes Relay preview](integrations/hermes-relay/README.md) is a modular,
standard-library component for local-first multi-agent work. Its local adapter
can send a report and a structured review to the model hosted by a PS5 in
standalone mode over its OpenAI-compatible API. It discovers the loaded model;
the private PS5 address is supplied by the operator. Codex can be selected as
an optional read-only specialist reviewer. The relay treats model output as
untrusted and never lets either agent approve a host operation.

**Verified in the original local project:** Hermes–Codex communication,
independent human-authorized execution of a narrowly fixed disk diagnostic,
and offline relay/broker regression tests. **Included here:** a sanitized
communication component whose shared host execution path fails closed. The
independent, machine-specific broker and approval records are excluded.
Native Hermes using PS5LM as its inference provider, full local software
development, portable host execution, and the local voice assistant are
planned and remain unverified. No silent cloud fallback is part of the relay.
See the [integration plan](docs/HERMES-RELAY-INTEGRATION.md) for provenance,
limits, and the proposed next steps.

Three layers, one repo:

1. **The file bridge** — a strict, auditable JSON request queue that lets a
   network-isolated sandbox (a container, a CI runner, an AI agent's exec
   environment) drive local models safely. Requests are *data, never code*:
   fixed endpoints, allowlisted models, hard size limits, quarantine lane.
2. **The router** — aliases, health-aware local-only fallback chains, and
   per-request telemetry.
3. **ps5chat** — an extended-context orchestrator + CLI + web UI that turns a
   16 384-token model into an assistant that handles work *larger than its
   window*, faithfully, across multiple calls.

```
 sandbox (no network)          host machine                    LAN
┌──────────────────┐  files   ┌───────────────────────┐      ┌──────────────────┐
│ bridge_client.py │ ─pending/▶│ host_runner.py        │      │ PS5 (PS5LM)      │
│ router.py        │          │  ├ validate+allowlist │─HTTP─▶│  llama-server    │
│ ps5chat          │ ◀results/─┤  ├ Ollama :11434      │      │  27B @ :8081     │
│ webapp (browser) │  files    │  └ fleet ctrl :8081   │──┐   └──────────────────┘
└──────────────────┘           └───────────────────────┘  │  ┌──────────────────┐
                                                          └─▶│ RTX 2070 worker  │
                                                             └──────────────────┘
```

## Why this exists

The project grew out of a practical problem: AI agent runtimes are increasingly
*deliberately* network-isolated, yet the interesting models are increasingly
*local* (a 27B running on a games console is faster than most people expect and
costs nothing per token). HTTP tunnels break the isolation guarantee and add a
trust surface. A shared filesystem queue does not: the sandbox writes JSON, an
operator-reviewed runner on the host executes it, and the entire attack surface
is one small validator that is mirrored, tested, and documented
([PROTOCOL.md](PROTOCOL.md)).

The second motivation is honesty about context. A model has 16 384 tokens; most
"long context" tricks pretend otherwise. ps5chat refuses to: it splits work
into calls that each fit, carries dependencies explicitly, never paraphrases
your data silently, and stores every original model reply in SQLite so a
synthesized answer can always be audited back to its sources.

## Hardware and software requirements

**Host (runs the bridge + UI):**
- Linux (systemd user units provided; works without systemd too), Python **3.10+**, standard library only — no pip installs anywhere in this repo.
- Any GPU box that runs Ollama (optional but recommended: two fast small models for routing), ~16 GB RAM.

**PS5 (optional, for the big models):**
- Jailbroken PS5 running the [PS5LM](https://github.com/cobanov/PS5LM) app
  (GPL-3.0; not affiliated with Sony — "PlayStation"/"PS5" are Sony trademarks).
- Standalone mode serves OpenAI-compatible HTTP on the LAN (:8081) with ~10 GB
  quant models (27B-class IQ3 quants tested); fleet mode splits a model between
  the PS5 GPU and a second llama.cpp worker on the host GPU.

**Measured reference rig:** Pop!_OS host, RTX 2070 8 GB, 15.5 GiB RAM, PS5 with
~10 GB GGUF on USB storage. Everything here was verified on exactly that rig —
your numbers will differ, the tooling measures them for you (`run_bench.py`).

## Architecture

**The bridge contract** ([PROTOCOL.md](PROTOCOL.md), v2.1): JSON requests in
`pending/`, responses in `results/`, rejected input in `quarantine/`. Enforced
*identically in two places* (sandbox-side `lmb.py` and host-side
`host_runner.py` — a parity matrix test proves they never diverge): model
allowlists per backend, prompt/options size limits, no endpoint/url/shell
fields ever, ≤196 KiB regular files, one request at a time, UTC-audited
`runner.log`. Bad input is quarantined before anything touches a model.

**Routing** ([docs/ROUTER.md](docs/ROUTER.md)): aliases (`fast`, `smart`,
`tooluse`, `reason`, `large`, `standalone`), task-hint planning, and
health-aware fallback chains that are **local-only by hard rule** — a dead
backend walks a chain whose every hop is asserted local, or the error surfaces
loudly. Transport failures are classified from response signatures (refused =
DOWN, instant 503 = LOADING with in-place retry, everything else = never
silently rerouted). Every decision is logged to `results/routing_log.jsonl`.

**ps5chat orchestrator** (`ps5chat/`): an input gate (no inference, pure
estimation) routes every request to one of three paths — see next section.
Token accounting is adaptive: a conservative chars/token estimator is
recalibrated from real `usage.prompt_tokens` after every call, and a learned
EMA of hidden-reasoning cost reserves budget for it (Qwen3-class models bill
reasoning tokens even when "thinking" is off — until you use the suppression
form that actually works; see below). Every physical call is stored verbatim in
SQLite (`sessions`, `messages`, `calls` + FTS5) — synthesized answers always
carry links back to their originals.

**Security model:** the PS5 keeps no internet route; the bridge host exposes
nothing (loopback Ollama/controller, private-LAN model endpoint pinned in host
code, overridable only to another private/loopback literal); the web UI binds
127.0.0.1 only; `ps5chat/netguard.py` refuses any non-private destination by
construction and never resolves hostnames (no DNS leak, no rebinding); model
output is rendered with `textContent`, never `innerHTML`. Requests stay data.

## Direct vs Extended modes

| | **Direct** | **Extended** |
|---|---|---|
| One call? | Yes (single generation, verbatim recent history packed to fit) | No — as many calls as the job needs |
| Best for | normal conversation, low latency | big documents, multi-part questions, research-style tasks |
| History | most recent turns verbatim, oldest dropped to fit | retrieval: recent turns + BM25 snippets from the whole stored conversation, carried per step |
| Output | exactly what the model streamed | plan/steps/merge/synthesis, each call stored; originals kept separate |

Extended mode's gate picks between:
- **simple** — fits one call (plus automatic *continuation* with overlap
  de-duplication if the model stops mid-answer at `finish=length`);
- **multi** — a plan call decomposes the request into dependency-ordered
  subtasks; context is carried explicitly in prompts; results are synthesized
  by one final call (or the plan's integrating leaf answers directly);
- **long** — map-reduce over the input: chunk, take notes per chunk with a
  rolling digest, hierarchically merge notes that don't fit, then synthesize.

**Faithfulness is a policy, not a vibe:** synthesis prompts forbid invention;
if the synthesis call fails, the system falls back to *verbatim concatenation*
of the originals instead of paraphrasing anything; when the plan step cap
would silently under-cover enumerated work, the answer carries a loud coverage
warning. Truncation, retries, and fallbacks all leave a trail in
`Answer.notes` and the `calls` table (`/parts` and `/show <call_id>` in the CLI,
message meta line in the web UI).

## Installation

```bash
git clone https://github.com/caitho/ps5lm-extended.git ps5lm-extended && cd ps5lm-extended
python3 tests/test_all.py          # must print: TOTAL: 192 passed, 0 failed (no network needed)
```

Then set the two knobs you own (search for `192.168.1.50` and `/srv/models/`
placeholders):
- model endpoint + allowlisted model paths: `lmb.py`, `host/host_runner.py`,
  `router.py` (all three must match — the test suite enforces parity),
- ps5chat defaults: `ps5chat/config.py`, or create `~/.local/share/ps5chat/config.json`.

## Launch

```bash
# 1. host runner (leave it running; systemd users: host/lmb-runner.service)
python3 host/host_runner.py --root .

# 2. one-shot queries (sandbox-side or any local shell)
python3 bridge_client.py ask smart "Reply with exactly: BRIDGE OK" -n 16
python3 bridge_client.py ask standalone "..." --no-fallback   # prove the PS5 answered
python3 healthcheck.py check                                   # READY/LOADING/DOWN per backend

# 3. chat CLI
python3 -m ps5chat --transport bridge -q "your question"      # via runner (works from a sandbox)
python3 -m ps5chat --transport http                           # host-side, direct + streaming

# 4. web UI (host; localhost only)
python3 host/webapp/server.py --port 8765                     # → http://127.0.0.1:8765

# 5. local agent — the model drives the machine (read-only by default;
#    every write/shell/GUI action prompts ALLOW [y/N], destructive patterns
#    are hard-denied; full journal under results/agent/<id>/)
python3 agent/ps5agent.py --brain http --mode read  --roots ~/Documents --task "what notes are here?"
python3 agent/ps5agent.py --brain http --mode write --roots ~/Documents --task "summarize todo.md into todo-summary.md"
python3 agent/ps5agent.py --brain bridge --task "..."         # sandbox-side over the file bridge
```

Benchmarks and evals: `python3 run_bench.py --runs 3`, `python3 run_evals.py`.
Multi-needle long-context retrieval (Direct vs Extended, host-side, ~1-2 h on a
PS5; `--fake` validates the whole harness offline in seconds):
`python3 bench/multi_needle.py` → JSON/CSV/Markdown/PNG in `results-bench/`.
`tools/stub_responder.py` runs the whole suite offline against a fake runner.

## Offline operation and privacy

- The original bridge, router, and ps5chat paths make no cloud calls. The
  OpenRouter *backend slot* in the router is `CONFIGURED, NOT WIRED`, and its
  fallback chains assert `kind == "local"` at every hop. The separate Hermes
  Relay preview can invoke Codex only when that reviewer is explicitly
  selected; its local reviewer has no paid-provider fallback.
- Conversation history, model calls, and raw responses live in one SQLite file
  under your home (`~/.local/share/ps5chat/`). Nothing leaves the LAN.
- The bridge is deliberately suited to hostile-content workloads (untrusted
  documents, scraped text): the isolated side can only submit allowlisted data;
  the host side is the single reviewed code path that talks to models.

## Verified performance (reference rig, real measurements)

| route | model | speed | notes |
|---|---|---|---|
| ollama | qwen2.5:3b | ~127 tok/s | 3/3 tool-use evals; genuinely bad at arithmetic (routed away) |
| ollama | qwen3:8b | ~63 tok/s | correct everywhere, verbose — auto-retry at 3× budget on truncation |
| ps5lm fleet | 14B Q4_K_M split PS5+2070 | ~15-20 tok/s | capacity tier; cold 503 → ready in ~35 s |
| ps5lm_standalone | 27B-class IQ3_S | **19-29 tok/s** | 22-call live session incl. 4-call plan DAG; exact arithmetic; verbatim multi-fact extraction |
| bridge overhead | — | +1.1-2.9 s | poll granularity; all numbers use server-side usage fields |

Test status: **192 checks, 0 failures** — validation parity matrix (incl.
the system-option rails and endpoint guards), grader logic, stub-driven
fallback e2e, quarantining, plus 81 ps5chat checks (token calibration, FTS
retrieval, gate routing, plan parsing, continuation dedupe, overflow
re-pack, reasoning-budget recovery, faithful-concat fallback, netguard).
Eval suite: 8 graded reasoning/tool-use cases with auto-retry semantics that
distinguish budget artifacts from genuine wrong answers.

## Known limitations

- **One request in flight** (by design — the PS5 serves 1 slot); queue depth is
  your concurrency budget.
- **Long-mode reach vs the bridge cap**: the `long` gate triggers above roughly
  13.3k estimated tokens, while the bridge validator caps prompts at 40k
  chars — from a sandbox, `long` mode is reachable when *output* demand (not
  input size) shrinks the fit limit; fully uncapped map-reduce is the
  host-side `--transport http` path.
- **Fleet and standalone are exclusive** on the PS5 (one model slot).
- **Plan coverage** is capped by `max_subtasks` (5 by default) — enumerated
  work beyond the cap warns, it does not silently drop.
- **Extended mode streams status events per step**; final-answer token streaming
  depends on the transport path (the web UI renders the full text on completion
  either way).
- No TLS/auth on LAN inference endpoints (upstream llama.cpp/PS5LM design —
  trusted-LAN assumption; keep the PS5 off the internet and the UI on loopback).
- Windows hosts are untested; the systemd unit has plain-process equivalents.

## Future improvements

Fleet/standalone auto-recovery polish as packaged units, per-backend eval
growth, streaming deltas for the full extended pipeline, a small auth layer if
you must cross the LAN, and multi-slot serving when hardware allows it.
PRs welcome on the boring parts first (tests, docs, packaging).

## Benchmark: multi-needle long-context retrieval

Full report: [bench/artifacts/PS5LM-Extended-Benchmark-Report.md](bench/artifacts/PS5LM-Extended-Benchmark-Report.md)
(raw data: [JSON](bench/results/multi_needle.json) · [CSV](bench/results/multi_needle.csv) ·
[reproduce](bench/multi_needle.py))

![accuracy](bench/artifacts/ps5lm_extended_accuracy.png)
![latency](bench/artifacts/ps5lm_extended_latency.png)

4 seeded needles per synthetic document, 3 trials per length, exact-match
scoring, real model over local HTTP — the **actual orchestration code paths**,
not the UI. Mean retrieval accuracy (%):

| Input (nominal tokens) | Direct | Extended |
|---|---|---|
| 4 096 | **100** | 75 |
| 8 192 | **100** | 25 |
| 12 288 | 100 | 100 |
| 16 384 | 100 | 100 |
| 24 576 | 100 | 100 |
| 32 768 | 0 (overflow, rejected) | **100** |

Honest reading — positives and negatives both stand:

- **Extended reaches beyond the window**: 100% at 32 768 nominal tokens where
  Direct is rejected outright. The model's native context is unchanged
  (16 384 tokens); Extended gets there by splitting the work into calls that
  each fit — orchestration, not magic.
- **Extended is worse below the window**: 75% at 4 k and 25% at 8 k. The
  plan/synthesize path loses needles that a single direct pass retrieves
  perfectly. This is a known v0.1 weakness, deliberately left un-optimized
  for this benchmark rather than tuned to pass it.
- **Direct only "survives" 24 576 because the synthetic filler compresses**:
  server-reported prompts stayed <= 15.7 k actual tokens. Real-world prose and
  code will not compress like repeated boilerplate — do not read that row as a
  24 k effective context claim.
- **Cost**: Extended used 4-9 model calls and roughly 2-3x the wall time per
  successful trial. Failures were counted, never excluded.

## Creator's note

This project was **entirely vibe-coded** — written by someone with no
professional programming experience, one prompt, error log and stubborn retry
at a time, on a Linux box, against a games console that now runs 27B language
models. Most of it should not work, and statistically, some of it probably
still doesn't. That is the whole reason it is labelled *Experimental Preview*.

Constructive criticism, bug reports and pull requests are genuinely welcome —
especially on the parts a trained engineer would have done differently.
Please tell me what is wrong; that is how v0.2 becomes better.

## Licensing

- This repository: **MIT** (see [LICENSE](LICENSE)). Third-party projects it
  talks to keep their own licenses: llama.cpp (MIT), Ollama (MIT),
  PS5LM (GPL-3.0-or-later — used as an external service; nothing from it is
  linked or bundled here), Qwen-derived GGUF weights (model licenses are yours
  to check; none are distributed here). Not affiliated with Sony Interactive
  Entertainment; "PlayStation" and "PS5" are trademarks of Sony.
