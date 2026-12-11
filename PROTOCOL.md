# Bridge protocol v2

Contract between sandbox-side code (lmb.py) and the host runner
(host/host_runner.py). Both enforce the same rules independently; if they
disagree, this document wins.

## v2.1 changelog (2026-12-11, PS5 standalone backend)

- Adds backend `"ps5lm_standalone"`: POST http://192.168.1.50:8081/v1/chat/completions
  (fixed in host_runner; the PS5 standalone llama-server serving
  /srv/models/Huihui-Qwen3.8-27B-abliterated.IQ3_S.gguf, n_ctx 16384).
  LAN-internal endpoint; the PS5 itself has no internet. Env override
  `PS5LM_STANDALONE_URL` must be exactly `http://<private-or-loopback IP>:<port>/v1/chat/completions`
  (validated by the runner; anything else raises before any socket is opened).
- Prompts/limits are now PER BACKEND (lmb.py/host_runner.py `LIMITS`):
  ollama and ps5lm keep prompt 1..16000, num_predict 1..2048;
  ps5lm_standalone allows prompt 1..40000, num_predict 1..4096
  (server ctx 16384 tokens; the 40k char budget assumes worst-case ~4 chars/token
  incl. a system message, still validated against the same fixed table).
- Adds ONE optional option key `"system"` (string 1..8000 chars), ONLY valid
  with backend ps5lm_standalone (it becomes a {role:"system"} message). On any
  other backend it rejects as bad_request. Requested/allowed in BOTH validators.
- `MAX_REQUEST_BYTES` raised 65536 -> 196608 to carry a 40000-char prompt.
- think=false for standalone maps to `chat_template_kwargs:{enable_thinking:false}`
  (the form llama-server honours); the runner retries once without the kwarg on
  HTTP 400. CAUTION (measured 2026-12-11): the switch is accepted but does NOT
  suppress reasoning tokens — reasoning still bills into completion_tokens; the
  runner reports `usage.reasoning_chars` (len of reasoning_content, 0 when the
  server hides it) so callers can budget for hidden reasoning.
- New runner error codes: `ps5lm_standalone_unreachable`, `ps5lm_standalone_http_error`.
- `empty_response` (status=error): HTTP was fine but content was empty — the
  known signature of reasoning consuming the whole budget (finish=length with no
  content). Clients treat it as retryable with a bigger allowance, never as a
  model-quality failure.

## v2 changelog (2026-11-09, per docs/PS5LM_RFC.md)

- Adds ONE optional top-level field: `"backend": "ollama" | "ps5lm"`.
  Absent == `"ollama"`; every v1 request stays valid with no changes. The
  request version field `"v"` stays 1 (v2 is a superset, not a bump).
- Model allowlists become PER-BACKEND (lmb.py / host_runner.py `ALLOWED`).
  No cross-backend fallback, no wildcards. The ps5lm id is LIVE-VERIFIED
  2026-11-09: "/srv/models/Qwen2.5-14B-Instruct-abliterated.Q4_K_M.gguf"
  (llama-server reports the full model path as the id).
- The runner now speaks two fixed, hardcoded, host-loopback endpoints selected
  by the backend field — requests still never carry any endpoint. The PS5 fleet
  RPC ports (PS5 :30052, host worker :30053) are never touched by the bridge.

## Transport

Shared queue directory (the sandbox's project dir mounted from the host, by
default `~/.ps5lm-extended/bridge`; the runner takes it as `--root`):

  pending/      sandbox writes request JSON here (atomic: tmp + rename)
  inflight/     runner moves a request here while processing (crash visible)
  done/         runner archives successfully-handled request files
  results/      runner writes response JSON here, name = request id
  quarantine/   rejected/unsafe inputs land here, never executed
  runner.log    appended by the runner only

File names: <id>.json, <id> = ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$.
The runner accepts only regular files, no symlinks, ≤196 608 bytes, in
pending/ top level. JSON must be UTF-8. Writes are atomic (tmp file +
os.replace) on both sides. One request at a time, oldest mtime first.

## Request object

  {
    "v": 1,                      integer, must equal 1
    "id": "bench-...",           string, see regex above; unique per bridge
    "model": "qwen3:8b",         per-backend allowlist (see "backend" below)
    "backend": "ollama"          OPTIONAL; exactly "ollama", "ps5lm" or
                                 "ps5lm_standalone" (case-sensitive);
                                 absent == "ollama"
    "prompt": "text",            string; 1..16000 chars (ollama/ps5lm) or
                                 1..40000 chars (ps5lm_standalone)
    "options": {                 object, only these keys:
      "temperature": 0.0,          number 0..2      (default 0.0)
      "top_p": 1.0,                number in (0..1] (default 1.0)
      "num_predict": 512,          int 1..2048 (1..4096 for ps5lm_standalone)
      "format": "json" | null,     model-enforced JSON output (default null)
      "seed": 7 | null,            non-negative integer (default null)
      "think": false               boolean, qwen3 thinking mode (default false)
      "system": "text"             OPTIONAL string 1..8000 chars;
                                   ps5lm_standalone ONLY (bad_request elsewhere)
    },
    "deadline_s": 120,           number 5..300; runner uses it as HTTP timeout
    "meta": {},                  object, ≤2048 bytes serialized, opaque, echoed
    "suite": "bench",            string 1..32 chars (bench|eval|adhoc|...)
    "note": "free text"          OPTIONAL string ≤200 chars
  }

Unknown top-level or options keys => rejected. "shell", "command", "script",
"endpoint", "url" and anything else have no meaning here and never will:
requests are data for one fixed POST chosen by the backend field only —
ollama            -> http://127.0.0.1:11434/api/generate
ps5lm             -> http://127.0.0.1:8081/v1/chat/completions
ps5lm_standalone  -> http://192.168.1.50:8081/v1/chat/completions
(all stream=false; first two host loopback, third fixed private-LAN IP,
env-overridable only to another private/loopback literal); nothing in a
request selects the endpoint or the model beyond the allowlist. An invalid or
wrong-type "backend" value rejects as bad_request; a model that is not on its
backend's list rejects as model_not_allowed (cross-backend requests are
invalid, never rerouted).

ps5lm option mapping (fixed table in host_runner.ps5lm_payload):
num_predict->max_tokens, temperature/top_p/seed direct, format json ->
response_format {"type":"json_object"}, think ignored (no thinking model),
prompt goes in as a single user message. Response normalization:
usage.prompt_tokens->prompt_eval_count, usage.completion_tokens->eval_count,
per_request_*_us -> *_duration_ms; finish_reason=="length" ->
output_incomplete=true (same eval-retry contract as ollama).

## Response object (results/<id>.json)

  {
    "v": 1, "id": ..., "model": ..., "backend": "ollama" | "ps5lm" | "ps5lm_standalone",
    "suite": ..., "note": ...,
    "status": "ok" | "truncated" | "timeout" | "error",
    "received_at": "2026-11-06T20:55:00Z",   (UTC, runner clock)
    "finished_at": "...",
    "output": "generated text",              capped at 32768 chars
    "truncated": false,
    "output_incomplete": true,               (only if Ollama stopped at length)
    "runner_wall_s": 12.34,
    "usage": {                               from Ollama; fields may be null
      "prompt_eval_count": 23,
      "prompt_eval_duration_ms": 140.2,
      "eval_count": 312,
      "eval_duration_ms": 11220.5,           => tokens/s = eval_count*1000/eval_duration_ms
      "load_duration_ms": 8123.0,            => nonzero on cold model load
      "total_duration_ms": 19800.1,
      "reasoning_chars": 431                 (ps5lm* backends; hidden-reasoning size)
    },
    "meta": {...echoed...},
    "error": {"code": "model_not_allowed|bad_request|bad_json|unsafe_file|
             ollama_unreachable|ollama_http_error|ps5lm_unreachable|
             ps5lm_http_error|ps5lm_standalone_unreachable|
             ps5lm_standalone_http_error|empty_response|timeout|internal_error",
             "message": "≤300 chars"},   (only on error/timeout)
    "stub": true                             (only from tools/stub_responder.py)
  }

Rejected requests (bad_request / bad_json / model_not_allowed) get NO
response file; the request file appears in quarantine/ with the reason.
Unsafe files (symlink, oversize, non-regular) are moved to
quarantine/<name>.unsafe and never parsed. A duplicate id whose result
already exists is skipped and archived in done/ only.

## Client behaviour (bridge_client.wait)

Polls results/<id>.json every LMB_POLL seconds (default 1.0, env var), giving
up at deadline_s + 15 s grace (max 900 s). Returns None if the request was
quarantined. Raises BridgeTimeout if the runner appears absent — the suites
turn that into a loud "start the host runner" message.
