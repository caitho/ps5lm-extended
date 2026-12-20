# Hermes Relay component preview

This is a sanitized snapshot of the communication relay from the independent
Hermes Relay development repository, source commit `7bfd8f6`. The source
repository retains its complete history and checkpoint tags
`relay-m2-verified`, `ps5lm-reviewer-preview`, and
`relay-end-session-2026-12-17`. This snapshot is a separate public commit; it
does not import private operational history.

The relay exchanges text reports between a Hermes profile or local PS5LM
completion and an optional Codex or local reviewer. The local completion adapter
is a preview; it does not run the native Hermes Agent tools or memory. The
reviewer's structured response is validated. Model output never authorizes a
host operation. The shared relay's `execute` path deliberately fails closed.
The independent, machine-specific Milestone 2 host broker is not bundled here;
there is no portable host execution path in this preview.

Requires Linux, Python 3.10+, Git, and a separately installed Hermes or Codex
CLI for the corresponding selected provider. No Python package installation is
required. Initialize a fresh state and integrity baseline after committing the
snapshot in its destination Git repository:

```sh
cd integrations/hermes-relay
bin/hermes-relay --state state/local init
bin/hermes-relay --state state/local init-baseline
```

For the local provider, set `HERMES_RELAY_PS5LM_HOST` to the private IPv4
address of your PS5LM standalone server. The adapter uses port 8081 and
discovers the loaded model through `/v1/models`. It refuses an unset, public,
loopback, link-local, or hostname target. Its transport still depends on the
operator's sandbox and network policy. For example:

```sh
export HERMES_RELAY_PS5LM_HOST=192.168.50.4  # replace with your private address
bin/hermes-relay --state state/local --mode observe --hermes-provider local --reviewer local run "Summarize the task."
```

`--reviewer codex` explicitly selects Codex through ChatGPT sign-in. There is
no automatic paid-provider fallback. Provider defaults remain the historical
Hermes profile and Codex reviewer; select both local roles explicitly.

The `ps5lm_worker.py` experiment script uses the same confined local report
adapter on Linux with Landlock network support (ABI 4 or newer). With
`HERMES_RELAY_PS5LM_HOST` set as above, run a synthetic delegation check or
pass one UTF-8 task on standard input. The worker returns a JSON result with
token usage when available. It calls the standalone PS5LM server directly.
Set `HERMES_RELAY_LOCAL_REQUEST_TIMEOUT_SECONDS` or
`HERMES_RELAY_LOCAL_AGENT_DEADLINE_SECONDS` to override the worker's defaults
within the adapter's existing bounds.

```sh
python3 ps5lm_worker.py --smoke
printf '%s\n' 'Write a Python function that deduplicates a list.' | python3 ps5lm_worker.py --coding
```

Offline regression checks for this portable component:

```sh
python3 tests/test_relay.py
python3 tests/test_local.py
python3 tests/test_context.py
```

The local adapter's default output budget is 2048 tokens; its per-request
timeout is 300 seconds and its per-agent deadline is 660 seconds. Its context
budget assumes a server context of at least 16,384 tokens. Model ID discovery
does not discover the context size. Live inference, native Hermes tools,
complete offline operation, and supervised host execution remain unverified
for this public snapshot. Do not infer process isolation from a same-user Git
or file hash check. See [the integration plan](../../docs/HERMES-RELAY-INTEGRATION.md).
