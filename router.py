"""router.py — model-routing architecture for the bridge project (DESIGN-STAGE).

Pure decision layer: given a model spec or a task hint, it says WHICH backend
WOULD serve the call and WHY. It never sends a request, never opens a socket,
never touches the queue — wiring a route through is an explicit later step.

Backends
  ollama-bridge   OPERATIONAL. The only backend reachable from this sandbox
                  today (file bridge -> host runner -> loopback Ollama).
                  Models: qwen3:8b, qwen2.5:3b (allowlist lives in lmb.py).
  openrouter      CONFIGURED, NOT WIRED. Cloud fallback. The exec sandbox has
                  zero egress, so this route is for agent-side execution
                  (Hermes' own networked tools) or a future host-runner relay;
                  never callable from router.py in-sandbox. Key material must
                  stay outside the project dir (env on the host side).
  ps5lm           OPERATIONAL since 2026-11-09 (RFC §5 step 5, explicit user
                  approval). Fleet = Qwen2.5-14B-Instruct-abliterated Q4_K_M
                  layer-split across the PS5 Vulkan worker and the host CUDA
                  worker; served by the controller's llama-server on HOST
                  LOOPBACK :8081 through the file bridge exactly like Ollama.
                  Evidence: live bridge inference + 9/9 bench (~15-20 tok/s,
                  benchmarks: results/ + README). Reached ONLY via alias "large"
                  or the exact pinned id; never wildcard, never auto-escalated
                  from plan() defaults (user directive: fast/smart stay Ollama,
                  no automatic cloud fallback).

Routing evidence (live session 2026-11-06, RTX 2070):
  qwen2.5:3b  ~127 tok/s, tool-use 3/3, arithmetic 3/5  -> cheap/format tasks
  qwen3:8b    ~ 63 tok/s, tool-use 3/3, arithmetic 5/5(with budget>=300) -> reasoning
Model load cost: 8b ~36 s cold, 3b ~4 s reload; batch per model (see NEXT_SESSION.md).

CLI (no side effects):
  python3 router.py resolve qwen3:8b
  python3 router.py resolve fast --json
  python3 router.py plan --task arithmetic
"""
import argparse
import json


class BackendDisabled(Exception):
    pass


class UnknownModel(Exception):
    pass


BRIDGE_MODELS = ("qwen3:8b", "qwen2.5:3b")
PS5LM_MODEL = "/srv/models/Qwen2.5-14B-Instruct-abliterated.Q4_K_M.gguf"  # live-verified 2026-11-09 (/v1/models + real inference)

PS5_STANDALONE_MODEL = "/srv/models/Huihui-Qwen3.8-27B-abliterated.IQ3_S.gguf"  # live-verified 2026-12-11

BACKENDS = {
    "ollama-bridge": {
        "kind": "local",
        "enabled": True,
        "sandbox_reachable": True,
        "transport": "file bridge (pending/->results/) via host/host_runner.py",
        "endpoint": "127.0.0.1:11434 (host loopback, allowlisted models only)",
        "models": list(BRIDGE_MODELS),
        "cost": "free",
        "privacy": "local-only",
        "perf": {"qwen2.5:3b": "127 tok/s", "qwen3:8b": "63 tok/s"},
    },
    "openrouter": {
        "kind": "cloud",
        "enabled": True,           # enabled for agent-side use, not in-sandbox
        "sandbox_reachable": False,  # exec sandbox has no network egress
        "transport": "agent-side HTTP (Hermes tools) — NOT routable from this file",
        "models": ["*"],
        "cost": "api-metered",
        "privacy": "external",
    },
    "ps5lm": {
        "kind": "local",
        "enabled": True,           # USER APPROVED 2026-11-09 (RFC §5 step 5)
        "sandbox_reachable": True, # reachable ONLY via file bridge -> host runner, like ollama
        "transport": "file bridge (pending/->results/) via host/host_runner.py "
                     "-> llama-server 127.0.0.1:8081 (fleet controller on host loopback)",
        "endpoint": "127.0.0.1:8081 (host loopback only; RPC ports :30052/:30053 stay controller-private)",
        "models": [PS5LM_MODEL],
        "cost": "free",
        "privacy": "local-only",
        "perf": {"14B fleet": "~15-20 tok/s measured 2026-11-09 (runner-wall lower bound; capacity tier)"},
    },
    "ps5lm_standalone": {
        "kind": "local",
        "enabled": True,           # USER REQUESTED 2026-12-11 ("use PS5LM as the inference engine");
                                   # explicit alias/id only — never in plan() defaults
        "sandbox_reachable": True, # ONLY via file bridge -> host runner -> PS5 LAN :8081
        "transport": "file bridge (pending/->results/) via host/host_runner.py "
                     "-> PS5 standalone llama-server http://192.168.1.50:8081 (LAN only, no internet)",
        "endpoint": "192.168.1.50:8081 (fixed in host_runner.py; request data never selects it)",
        "models": [PS5_STANDALONE_MODEL],
        "cost": "free",
        "privacy": "local-only",
        "perf": {"27B IQ3_S standalone": "~14-20 tok/s, ctx 16384, 1 slot; hidden reasoning bills tokens"},
    },
}

# Explicit model -> backend routes (bridge models are the only enabled ones).
MODEL_ROUTES = {m: "ollama-bridge" for m in BRIDGE_MODELS}
MODEL_ROUTES[PS5LM_MODEL] = "ps5lm"
MODEL_ROUTES[PS5_STANDALONE_MODEL] = "ps5lm_standalone"

# Convenience aliases used by the planner and future callers.
ALIASES = {
    "fast":   ("qwen2.5:3b", "cheap, 127 tok/s; reliable for tool-formatted output"),
    "smart":  ("qwen3:8b",   "correct on arithmetic; allow num_predict>=300 for word problems"),
    "tooluse": ("qwen2.5:3b", "both models scored 3/3 tool-use; prefer the cheaper one"),
    "reason": ("qwen3:8b",   "3b failed 2/5 arithmetic cases (genuine wrong answers)"),
    "standalone": (PS5_STANDALONE_MODEL, "PS5 standalone 27B (ctx 16384); exclusive with the fleet 'large'"),
    "large":  (PS5LM_MODEL,  "Qwen2.5 14B across PS5 + RTX 2070; capacity play, gated until live-verified"),
}

# Fallback chains (routing policy v1, user-requested 2026-11-12).
# LOCAL-ONLY by hard rule: a chain may never contain a cloud backend —
# ROUTER.md non-goal "no automatic cloud fallback" stays inviolate.
# Direction: capacity tier (fleet 14B) -> quality tier (8b on the 2070).
# fast/smart/tooluse/reason all live on ollama-bridge: if Ollama is down
# there is no local fallback left, so the chain is empty and the error is
# surfaced loudly instead of silently rerouting.
FALLBACK_CHAINS = {
    "ps5lm": {"backend": "ollama-bridge", "model": "qwen3:8b",
              "reason": "fleet unreachable/loading -> smart (qwen3:8b, local)"},
    "ollama-bridge": None,
}

# Error codes that mean "this backend could not serve at all" (transport-level,
# from host_runner). These are the ONLY codes that may trigger a fallback.
# HTTP 503 (ps5lm_http_error with 503) is transient-loading: retry, not fall back.
FALLBACK_TRIGGER_CODES = ("ps5lm_unreachable", "ollama_unreachable",
                          "ps5lm_standalone_unreachable")


def fallback_for(backend_id):
    """Pure: next hop for a failed backend, or None. Never returns a cloud
    backend (asserted — a future edit adding one fails loudly at import-use)."""
    fb = FALLBACK_CHAINS.get(backend_id)
    if fb and BACKENDS[fb["backend"]]["kind"] != "local":
        raise AssertionError(f"fallback chain for {backend_id} points at non-local backend")
    return fb


# Task-hint -> preferred model (routing policy v0, evidence-based).
TASK_HINTS = {
    "arithmetic": "qwen3:8b",
    "word-problem": "qwen3:8b",
    "reasoning": "qwen3:8b",
    "tool-call": "qwen2.5:3b",
    "structured-json": "qwen2.5:3b",
    "extraction": "qwen2.5:3b",
    "summarize": "qwen2.5:3b",
    "default": "qwen2.5:3b",
}


def resolve(model_spec):
    """Return (model, backend_id, backend, why). Raises on bad/disabled routes."""
    spec = (model_spec or "").strip()
    if spec in ALIASES:
        model, why = ALIASES[spec]
    elif spec in MODEL_ROUTES:
        model, why = spec, "explicit bridge model"
    elif spec.startswith("ps5lm") and spec != "ps5lm_standalone" or spec in ("ps5", "ps5:lm"):
        b = BACKENDS["ps5lm"]
        if not b["enabled"]:
            raise BackendDisabled("ps5lm: disabled (RFC §5 step 5 not approved)")
        return b["models"][0], "ps5lm", b, "ps5lm family spec -> sole pinned fleet model"
    elif spec == "ps5lm_standalone":
        model, why = PS5_STANDALONE_MODEL, "ps5lm_standalone family spec -> sole pinned model"
    elif ":" in spec or "/" in spec:  # looks like an unknown concrete model id
        raise UnknownModel(f"'{spec}' is not in the allowlist ({list(BRIDGE_MODELS)}) "
                           f"or aliases ({list(ALIASES)})")
    else:
        raise UnknownModel(f"unknown spec '{spec}'")
    backend = MODEL_ROUTES[model]
    b = BACKENDS[backend]
    if not b["enabled"]:
        raise BackendDisabled(f"{backend} is disabled")
    return model, backend, b, why


def plan(task_hint=None):
    model = TASK_HINTS.get((task_hint or "default").lower(), TASK_HINTS["default"])
    return resolve(model)


def main():
    ap = argparse.ArgumentParser(description="route planner (read-only)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("resolve")
    r.add_argument("spec", help="model id (qwen3:8b) or alias (fast|smart|tooluse|reason)")
    r.add_argument("--json", action="store_true")
    p = sub.add_parser("plan")
    p.add_argument("--task", default="default",
                   help="hint: " + ", ".join(sorted(k for k in TASK_HINTS if k != "default")))
    p.add_argument("--json", action="store_true")
    args = ap.parse_args()

    try:
        model, backend, b, why = (plan(args.task) if args.cmd == "plan" else resolve(args.spec))
    except (BackendDisabled, UnknownModel) as e:
        print(f"ROUTE-REFUSED: {e}")
        raise SystemExit(2)
    out = {"model": model, "backend": backend, "why": why,
           "transport": b["transport"], "sandbox_reachable": b["sandbox_reachable"],
           "note": "decision only — nothing was sent"}
    print(json.dumps(out, indent=2) if args.json
          else f"{model} -> {backend}  ({why})\n{b['transport']}\n"
               f"sandbox-reachable: {b['sandbox_reachable']} — decision only, nothing sent")


if __name__ == "__main__":
    main()
