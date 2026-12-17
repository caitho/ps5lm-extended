# Hermes Relay integration plan

This repository includes a contained, sanitized relay preview at
`integrations/hermes-relay/`. The upstream PS5LM app and existing
PS5LM-Extended bridge, router, chat, agent and release flows are unchanged.
The independent local Hermes Relay development Git repository remains the
source of truth for its full history, tests, and tags. This public snapshot is
derived from source commit `7bfd8f6`; it excludes operational state and the
machine-specific broker.

## What is in the candidate

- Standard-library relay core, CLI launcher, bounded local PS5LM reviewer and
  report adapters, Codex read-only reviewer adapter, and focused offline tests.
- A configurable private IPv4 PS5LM host in place of the source machine's
  fixed private address. Port 8081 and `/v1/models` remain the standalone API
  contract. The local adapter does not become native Hermes by this change.
- A deny-by-default shared executor. No independent host broker is included;
  all host execution through the snapshot is disabled.
- A Git-bound integrity baseline that works under this subdirectory. It must be
  initialized after the public commit is made.

Excluded: credentials, authentication files, private endpoints, user home
paths, operational journals, approval records, Docker identifiers, machine
specific disk scripts, fixed binary hashes, host permission policy and
security configuration. No source Git history was rewritten, and no releases
or tags were moved.

## Next steps after review

1. Review the staged diff, run the three component offline tests, and inspect
   the privacy scan. Do not push until the operator approves the exact public
   commit.
2. After publication, keep updating the component through reviewed snapshots
   or a deliberate subtree migration. If a subtree is chosen later, first
   audit the entire source history and tags for private data. Do not import
   private history directly into this public repository.
3. Configure a dedicated native Hermes profile against the standalone PS5LM
   API; verify primary and auxiliary inference, compaction, tool use, and no
   silent paid fallback before calling LOCAL development mode operational.
4. Preserve the independent authorization broker. A portable broker design
   requires a separate security review and explicit deployment procedure;
   the shared component must continue to fail closed in its absence.
5. Demonstrate a small reversible local engineering task. The preserved voice
   assistant is the first substantial practical assignment after that proof.

Current status: this is an experimental communication preview. Milestone 1 and
Milestone 2 were verified in the original local environment. Their host broker
test result does not establish portable host execution or native Hermes
development capability in this snapshot.
