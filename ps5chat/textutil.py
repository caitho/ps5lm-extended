"""Pure text helpers: trimming, chunking, JSON extraction, overlap de-duplication."""
import json
import re


def trim_middle(text: str, max_chars: int, marker="\n[... {n} chars omitted ...]\n") -> str:
    if len(text) <= max_chars:
        return text
    m = marker.format(n=len(text) - max_chars)
    keep = max(0, max_chars - len(m))
    head = keep * 2 // 3
    return text[:head] + m + text[len(text) - (keep - head):]


def trim_tail(text: str, max_chars: int) -> str:
    """Keep the END of the text (what a continuation needs)."""
    return text if len(text) <= max_chars else text[-max_chars:]


def snippet_around(text: str, words, max_chars: int) -> str:
    """Window of `text` centred on the first keyword hit (keeps retrieval snippets relevant)."""
    if len(text) <= max_chars:
        return text
    low = text.lower()
    pos = min((low.find(w) for w in words if w in low), default=0)
    start = max(0, pos - max_chars // 3)
    s = text[start:start + max_chars]
    return ("[...]" if start else "") + s + ("[...]" if start + max_chars < len(text) else "")


def chunk_text(text: str, max_chars: int, overlap_chars: int = 0):
    """Split on paragraph boundaries (then lines, sentences, hard cut) into pieces <= max_chars.
    Concatenating chunks without the overlap reproduces the text exactly (lossless)."""
    if len(text) <= max_chars:
        return [text]
    units = []
    for para in re.split(r"(?<=\n\n)", text):
        if len(para) <= max_chars:
            units.append(para)
            continue
        for line in re.split(r"(?<=\n)", para):
            if len(line) <= max_chars:
                units.append(line)
                continue
            for sent in re.split(r"(?<=[.!?])\s+", line):
                while len(sent) > max_chars:
                    units.append(sent[:max_chars])
                    sent = sent[max_chars:]
                units.append(sent + " ")
    chunks, cur = [], ""
    for u in units:
        if cur and len(cur) + len(u) > max_chars:
            chunks.append(cur)
            cur = ""
        cur += u
    if cur:
        chunks.append(cur)
    return chunks


def extract_json(text: str):
    """First balanced JSON object in text (tolerates code fences / chatter). None on failure."""
    t = re.sub(r"```(?:json)?", "", text)
    start = t.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(t)):
            c = t[i]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(t[start:i + 1])
                    except json.JSONDecodeError:
                        break
        start = t.find("{", start + 1)
    return None


def dedupe_overlap(existing: str, new: str, min_len=12, max_len=400) -> str:
    """If `new` starts by repeating the end of `existing`, drop the repeated prefix."""
    tail = existing[-max_len:]
    for k in range(min(len(tail), len(new), max_len), min_len - 1, -1):
        if tail.endswith(new[:k]):
            return new[k:]
    return new


_ITEM = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*\u2022]|[a-zA-Z][.)])\s+(.*\S)\s*$")


def split_enumerated(text: str):
    """Deterministic fallback decomposition: numbered/bulleted lines, else multiple questions."""
    items = [m.group(1) for m in (_ITEM.match(l) for l in text.splitlines()) if m]
    if len(items) >= 2:
        return items
    qs = [q.strip() + "?" for q in re.split(r"\?\s+|\?$", text) if len(q.strip()) > 8]
    return qs if len(qs) >= 2 else []
