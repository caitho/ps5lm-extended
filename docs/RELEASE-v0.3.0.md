# Agency & Experience

**Vibe-coded on Linux. Powered by a PlayStation. Driven by curiosity.**

PS5LM Extended v0.3.0 adds an experimental workflow for local model
delegation and structured review alongside the file bridge, router, chat,
web UI and local agent.

## Included in v0.3.0

- **Hermes Relay component preview.** Exchange reports and structured reviews
  using standalone PS5LM or a Hermes profile, with a choice of local or Codex
  review. The preview's host execution path fails closed. A bounded PS5LM
  worker script demonstrates the local report adapter.
  It honors the adapter's bounded timeout overrides.
  [Setup and usage](https://github.com/caitho/ps5lm-extended/tree/v0.3.0/integrations/hermes-relay)
- **A PS5-generated skill.** A PS5-hosted model reviewed its tool-use mistakes,
  wrote a reusable skill, and read it back. The repository preserves the skill
  and its provenance. Whether later sessions can retrieve the skill
  automatically and improve because of it remains an open question.
  [Skill and provenance](https://github.com/caitho/ps5lm-extended/tree/v0.3.0/skills/local-agent-efficiency)
- **Isolated regression runner.** `./tools/test-isolated.sh` runs all seven
  suites in rootless Docker with networking disabled. The run covers the
  Node.js web UI harness and verifies that the GUI absence test launches zero
  external processes. [Test setup](https://github.com/caitho/ps5lm-extended/blob/v0.3.0/README.md#isolated-regression-tests)

## Development experiments

In the development environment, native Hermes used a PS5-hosted model with a
configured 32,768-token window. In a separate experiment, an RTX 2070
coordinator with a 65,536-token allocation delegated a CSV deduplication task
to the PS5, and the result passed six predetermined tests on its first attempt.
The context sizes describe configuration and allocation. Full-window reasoning
quality and portable native Hermes deployment still need verification.

[Full changelog](https://github.com/caitho/ps5lm-extended/blob/v0.3.0/CHANGELOG.md)
