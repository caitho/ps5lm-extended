---
name: local-agent-efficiency
description: Use on tool-heavy tasks. Reuse verified execution lessons.
---

# Local Agent Efficiency

## When to Use

Use at the start of any multi-step, tool-heavy task, or when recovering from failed tool calls.

Verified lessons from the Fibonacci capability verification (2026-12-20):

## Principles

- Inspect unfamiliar tool schemas before invocation (tool_describe). The todo_list schema requires `content` even when only updating `status` via merge.
- Use correct parameters when updating task lists: merge updates need full item fields (id, content, status), not just id+status.
- Avoid assuming skill categories from skill names: `skills_list(category=...)` with a skill's own name returns empty; call it unfiltered and locate the skill by name instead.
- Avoid repeating unsuccessful tool calls unchanged: when a call fails validation, fix the arguments (the observed cause) rather than re-sending identical input.
- Prefer deterministic verification: recompute results with a second independent algorithm (e.g., memoized recursion vs. iteration) and assert equality instead of eyeballing output.
- Minimize unnecessary terminal output: limit diagnostic output to the lines you need (e.g. `df -h / | tail -1`); one combined diagnostic command beats many separate calls.
- Avoid redundant reasoning and repeated exploration: batch independent read-only calls (diagnostic + skill listing + session browse) in a single turn.
- Reuse verified knowledge from previous sessions: session_search confirms what was already established before re-running checks.
- Distinguish sandbox limitations from host limitations: terminal/read_file/write_file operate in the docker sandbox (root, overlay fs), which may differ from the user's host environment.
- Never fabricate successful tool execution: report only what tool output actually returned; a rejected call is reported as a failure, then recovered.

## Facts observed (verified)

- todo_list merge rejects items missing `content`.
- skills_list category filter does not match skills whose category is null.
- Fibonacci first 20: 0,1,1,2,3,5,8,13,21,34,55,89,144,233,377,610,987,1597,2584,4181 — confirmed by two algorithms.
