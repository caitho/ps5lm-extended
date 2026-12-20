# PS5LM Extended roadmap

**Vibe-coded on Linux. Powered by a PlayStation. Driven by curiosity.**

PS5LM Extended is an experimental local-first AI ecosystem. The file bridge,
router, chat and local agent remain the starting point in v0.3.0. The milestones
below describe development priorities. Prototype
results are identified separately from functionality available in this repo.

## Development milestone — Agency & Experience

Development experiments have demonstrated native PS5-hosted
agent tool use, bounded local coding and persistent skill creation.

A separate PC GPU coordinator has successfully assigned a coding
task to a PS5-hosted model and validated its implementation using
isolated automated tests.

These results establish a development baseline. General reliability,
cross-session learning and portable deployment require further testing.

## v0.3.1 — Reliability & Portability (planned)

- Discover the served model and context dynamically. The current Relay discovers
  the model ID and uses a fixed 16,384-token planning budget.
- Make experimental scripts portable and document runtime and dependency
  discovery. Review the Relay's fixed CLI install locations while preserving
  its restricted process environment.
- Improve generated-code extraction and preserve independent container isolation
  for every candidate test. Check candidate stdout separately from Docker stderr.
- Handle missing allowlist files, bounded HTTP reads, cleanup failures and
  unavailable cgroup memory telemetry. Make experiment timeouts configurable.
  Verify supported reasoning settings before adding retries for rejected settings.
- Benchmark cache performance against a baseline and measure context management
  and token efficiency before changing caching behavior.

The affected coordinator, coding harness and probe utilities remain private
experiments. The reported `medium` reasoning retry was not reproduced from the
current release source.

## v0.4.0 — Reflection & Evolution (planned)

- Use PS5LM as the Student implementation agent and an RTX 2070 model as the
  independent Tutor. Use deterministic checks to verify their work.
- Allow an optional Codex Teacher to give strategic hints within strict cloud
  budgets. Run controlled offline benchmarks with the Teacher disabled.
- Store verified lessons in SQLite and retrieve relevant lessons across
  sessions. Evaluate evolutionary skill and prompt changes with automated
  correction, regression tests and held-out tasks.
- Investigate the Hermes Agent Self-Evolution toolkit and supervised autonomous
  repository maintenance. Use controlled comparisons to measure cross-session
  improvement. The current experiments do not establish such improvement.

### Proposed workflow

1. The Student attempts the task independently.
2. Deterministic verification evaluates the result.
3. The Tutor retrieves previously verified lessons.
4. The Tutor provides targeted corrective feedback.
5. The Student retries.
6. If local resources are insufficient, the optional online Teacher provides
   diagnostic hints within the authorized budget.
7. The workflow stores verified lessons for future retrieval.

Proposed verdicts are `PASS`, `NUDGE`, `ESCALATE`, `CLARIFY` and `HALT`.

Measure first-attempt success, local recovery, Teacher intervention,
false passes, lesson reuse effectiveness, token consumption and execution time.
Start with a repeatable Student-only offline baseline and acceptance tests, then
compare an independently verified Tutor with lesson retrieval enabled.

## Adaptive local intelligence — proposed architecture

The long-term objective is an agent that improves its working
procedures through verified experience while minimizing dependence
on external inference.

| Component | Proposed responsibility |
|---|---|
| Student — PS5LM | Implementation, reasoning and corrective attempts |
| Tutor — PC GPU | Independent evaluation and targeted feedback |
| Teacher — optional online model | Selective diagnosis and strategic hints |
| Librarian — local storage | Verified lessons, retrieval and performance history |

### Development priorities

- Establish repeatable offline benchmarks with independent acceptance tests.
- Implement bounded correction loops with explicit stopping conditions.
- Separate deterministic validation from model-based evaluation.
- Retrieve verified historical lessons before requesting external assistance.
- Evaluate revised skills against previously unseen tasks.
- Maintain versioned skills and support rollback after regressions.
- Track first-attempt success, recovery rate, false passes and teacher usage.
- Allow strictly local operation without automatic cloud escalation.
- Preserve sandbox isolation and independent human authorization.

### Evidence required

Improvement must be demonstrated through controlled comparisons
against an established baseline. Successful skill creation alone
does not establish improved performance.

## 1. Reliable native Hermes integration with PS5LM

- Validate and document the experimental native Hermes profile for PS5LM.
- Verify primary and auxiliary inference, context compaction, tool calls and
  session continuity; prevent silent fallback to online providers.
- Preserve sandbox restrictions and human control of sensitive host actions.

**Exit evidence:** repeatable local runtime tasks with recorded provider routes
and no unrequested cloud inference. The current private relay's direct model
adapter is not native Hermes integration.

## 2. Local-first programming and correction

- Let PS5LM explore, plan, generate code and tests, debug routine failures and
  implement reviewer corrections in bounded project workspaces.
- Use deterministic tests before optional specialist review. Send reviewers
  focused diffs and failures, then return precise feedback to the local model.
- Measure task completion and the quality of resulting changes.

**Exit evidence:** multiple small, independently testable tasks with preserved
diffs, test results, correction counts and clear human oversight. A private
one-task coding experiment is an early signal, not this milestone's completion.

## 3. PC GPU coordination and virtual context extension

- Extend the demonstrated PC GPU coordinator into a reusable local workflow.
- Use deterministic Python, bounded file retrieval, Git and tests to decompose
  work, construct prompts, combine results and assign corrections.
- Track retrieval fidelity, latency and failure modes. Virtual context means
  multiple bounded calls; it never changes a model's native context limit.

**Exit evidence:** measured task coverage and answer fidelity against direct
and existing `ps5chat` paths, including negative results.

## 4. Compare local, hybrid and online development

- Define comparable tasks and acceptance tests before running them.
- Record local and online requests, available token usage, review cycles,
  elapsed time, test success and failure rates in private metrics.
- Report subscription allowance only where directly observed. Avoid claims of
  savings without an appropriate baseline and controlled comparison.

**Exit evidence:** reproducible methods and aggregate results that do not
expose personal usage, private logs or credentials.

## 5. Local voice assistant integration

- Connect Open WebUI, local Faster-Whisper recognition, PS5LM inference and
  Kokoro ONNX synthesis through a small local audio interface.
- Verify latency, privacy, service isolation and a complete conversation loop.
- Keep individual component availability separate from a working integrated
  assistant; do not require paid speech services.

**Exit evidence:** a supervised end-to-end voice conversation with measured
latency and documented failure behavior.

## 6. Portable deployment

- Package reviewed components with example configuration, installation checks
  and rollback guidance, without embedding private endpoints or machine paths.
- Keep optional cloud review explicit. Fail closed when required isolation or
  authorization is absent.

**Exit evidence:** a clean-room setup reproduces the documented local path.

## 7. Security review and gradual public release

- Review agent permissions, trust boundaries, prompt-supplied documents,
  broker isolation and exact authorization of host operations.
- Release experimental components only after source, tests, history and
  packaging are checked for private data and machine-specific policy.
- Preserve independent development checkpoints and identify limitations in
  each public release.

**Exit evidence:** a scoped security review and a sanitized, reproducible
release candidate. The sanitized Relay preview excludes the private host broker.

This project is independent of Sony, OpenAI, Nous Research and the upstream
PS5LM developers. See [README.md](README.md) for current functionality and
[LICENSE](LICENSE) for this repository's license.
