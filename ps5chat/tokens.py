"""Token accounting without a tokenizer dependency.

estimate() is deliberately conservative (chars/ratio, ratio starts at 3.2 — real English
is ~4, code ~3). The server's usage.prompt_tokens (exact) recalibrates the ratio after
every call, and a context-overflow 400 reports the exact count too, so an estimate
error costs at most one cheap rejected call, never a wrong answer.

ReasoningModel tracks hidden-reasoning cost: Qwen3-class models bill reasoning into
completion_tokens even when thinking is 'off' (verified 2026-12-11), so budgets must
reserve for it.
"""
import math


class TokenCounter:
    def __init__(self, chars_per_token=3.2, overhead=60):
        self.ratio = chars_per_token
        self.overhead = overhead
        self.samples = 0

    def estimate(self, text: str) -> int:
        return math.ceil(len(text) / self.ratio) if text else 0

    def estimate_prompt(self, *texts: str) -> int:
        return self.overhead + sum(self.estimate(t) + 4 for t in texts)

    def calibrate(self, chars: int, prompt_tokens: int):
        """Update from a real (chars sent, server prompt_tokens) pair. Only large prompts
        are informative (small ones are dominated by template overhead)."""
        body = prompt_tokens - self.overhead
        if chars < 800 or body < 100:
            return
        observed = chars / body
        # stay conservative: move toward the observation but never above 4.5 chars/token
        observed = min(observed, 4.5)
        self.ratio = observed * 0.85 if self.samples == 0 else 0.7 * self.ratio + 0.3 * observed * 0.85
        self.ratio = max(2.0, self.ratio)
        self.samples += 1


class ReasoningModel:
    """EMA of observed hidden-reasoning tokens per call (+ spread) -> reserve()."""

    def __init__(self, prior=256):
        self.mean = float(prior)
        self.dev = float(prior) / 2
        self.n = 0

    def observe(self, tokens: int):
        tokens = max(0, tokens)
        a = 0.3 if self.n else 1.0
        err = abs(tokens - self.mean)
        self.mean = (1 - a) * self.mean + a * tokens if self.n else float(tokens)
        self.dev = (1 - a) * self.dev + a * err if self.n else max(err, 32.0)
        self.n += 1

    def reserve(self, difficulty=1.0) -> int:
        """Tokens to set aside for hidden reasoning in one call."""
        return int(max(96, (self.mean + 2 * self.dev) * difficulty))
