"""Configuration: one JSON file, safe defaults, every field overridable by env/CLI."""
import json
import os
from dataclasses import dataclass, asdict, fields
from pathlib import Path

DEFAULT_URL = "http://192.168.1.50:8081"
DEFAULT_MODEL = "/srv/models/Huihui-Qwen3.8-27B-abliterated.IQ3_S.gguf"


def home_dir() -> Path:
    return Path(os.environ.get("PS5CHAT_HOME") or Path.home() / ".local" / "share" / "ps5chat")


@dataclass
class Config:
    base_url: str = DEFAULT_URL
    model: str = DEFAULT_MODEL
    n_ctx: int = 16384              # served window (n_ctx per slot, total_slots=1)
    safety_margin: int = 700        # tokens kept free: estimator error + template drift
    template_overhead: int = 60     # chat-template tokens added around any request (measured ~50)
    chars_per_token: float = 3.2    # conservative prior; recalibrated from server usage
    connect_timeout_s: float = 6.0
    min_read_timeout_s: float = 120.0
    max_retries: int = 5            # transport-level retries (refused / 503 / reset)
    retry_base_s: float = 1.5
    retry_max_wait_s: float = 20.0
    temperature: float = 0.6        # server default for this model family; planning uses 0.2
    think: bool = False             # False -> chat_template_kwargs enable_thinking=false
    max_answer_tokens: int = 1024   # extended-mode per-call answer target (excl. reasoning)
    direct_max_tokens: int = 2048   # direct mode generation cap (incl. reasoning)
    max_subtasks: int = 5
    max_chunks: int = 14
    max_continuations: int = 4
    stream: bool = True
    show_thinking: bool = False
    allow_external: bool = False    # explicit opt-in required for any non-private destination
    retrieval_scope: str = "session"  # session | all
    system_prompt: str = ("You are a careful, precise assistant. Answer directly and completely. "
                          "Keep concrete details (names, numbers, identifiers) exactly as given.")

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or home_dir() / "config.json"
        cfg = cls()
        if path.is_file():
            data = json.loads(path.read_text())
            known = {f.name for f in fields(cls)}
            for k, v in data.items():
                if k in known:
                    setattr(cfg, k, v)
        env = os.environ.get("PS5CHAT_URL")
        if env:
            cfg.base_url = env
        return cfg

    def save(self, path: Path | None = None):
        path = path or home_dir() / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2))
