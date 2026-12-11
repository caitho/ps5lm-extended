"""ps5chat — extended-context orchestrator + terminal client for the PS5LM standalone server.

Stdlib only. Local-only by construction (see netguard.py). The model's native
window (16 384 tokens, 1 slot) is never pretended to be larger: long work is
split across several calls, each of which fits the window.
"""
VERSION = "1.0.0"
