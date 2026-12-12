#!/usr/bin/env python3
"""Offline tests for ps5chat (objective 3: faithful-combine orchestrator).

No network, no bridge traffic: the orchestrator runs against a scripted
FakeTransport; transports are exercised only through synthetic payloads and
fake stream readers. Wired into tests/test_all.py as section 6; can also run
standalone:  python3 tests/test_ps5chat.py
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ps5chat import config as cfgmod                      # noqa: E402
from ps5chat import textutil, tokens                      # noqa: E402
from ps5chat.config import Config                         # noqa: E402
from ps5chat.netguard import ExternalDestination, check_url  # noqa: E402
from ps5chat.orchestrator import Orchestrator             # noqa: E402
from ps5chat.store import Store, keywords                 # noqa: E402
from ps5chat.transport import HttpTransport, Reply, TransportError  # noqa: E402


class FakeTransport:
    """Scripted chat(): each script entry is a Reply, an Exception to raise,
    or a callable(call)->Reply. Records every call for assertions."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.lock = None
        self.base = "fake"

    def health(self, timeout=5.0):
        return {"ok": True, "status": None, "body": "fake"}

    def chat(self, messages, *, max_tokens, temperature=None, think=None, stream=False,
             on_content=None, on_reasoning=None, est_prompt_tokens=0, retries=None):
        rec = {"messages": messages, "max_tokens": max_tokens, "temperature": temperature}
        self.calls.append(rec)
        step = self.script.pop(0) if self.script else \
            Reply(content="FALLBACK", finish="stop", prompt_tokens=10, completion_tokens=5)
        if isinstance(step, Exception):
            raise step
        if callable(step):
            return step(rec)
        return step


def R(text, finish="stop", pt=100, ct=20, rc=None):
    return Reply(content=text, finish=finish, prompt_tokens=pt, completion_tokens=ct,
                 reasoning_chars=rc if rc is not None else 0, wall_s=1.0)


def small_cfg(**kw):
    c = Config()
    c.n_ctx, c.safety_margin = 4096, 700          # W = 3396
    c.max_answer_tokens, c.direct_max_tokens = 256, 512
    c.max_subtasks, c.max_chunks, c.max_continuations = 4, 6, 2
    c.stream = False
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def mk(check, script, **cfgkw):
    tmp = Path(tempfile.mkdtemp(prefix="ps5chat-t-"))
    cfg = small_cfg(**cfgkw)
    store = Store(tmp / "t.db")
    tr = FakeTransport(script)
    return Orchestrator(cfg, tr, store), tr, store


def user_text(tr, i=-1):
    return tr.calls[i]["messages"][-1]["content"]


def test_textutil(check):
    print("6a. ps5chat textutil")
    t = "A" * 5000 + "TAIL-MARKER"
    out = textutil.trim_middle(t, 100)
    check("trim_middle caps length + keeps head/tail", len(out) <= 100
          and out.startswith("AAAA") and out.endswith("TAIL-MARKER") and "omitted" in out)
    check("trim_middle short text untouched", textutil.trim_middle("abc", 10) == "abc")
    check("trim_tail keeps the END", textutil.trim_tail("0123456789", 4) == "6789")
    doc = "\n\n".join(f"para {i} " + "x" * 60 for i in range(8))
    parts = textutil.chunk_text(doc, 200)
    check("chunk_text lossless join", "".join(parts) == doc)
    check("chunk_text respects size (<= max+1 slack)", all(len(p) <= 201 for p in parts))
    check("chunk_text single small chunk passthrough", textutil.chunk_text("hi", 10) == ["hi"])
    j = textutil.extract_json('Sure! ```json\n{"steps":[{"id":"s1","task":"a{b}c","depends_on":[]}]}\n``` done')
    check("extract_json through fences + braces-in-strings", j and j["steps"][0]["task"] == "a{b}c")
    check("extract_json none on garbage", textutil.extract_json("no json { at all") is None)
    a = "The quick brown fox jumps"
    check("dedupe_overlap strips repeated tail",
          textutil.dedupe_overlap(a, "brown fox jumps over") == " over")
    check("dedupe_overlap keeps distinct text",
          textutil.dedupe_overlap(a, "totally different ending") == "totally different ending")
    items = textutil.split_enumerated("1. alpha one\n2. beta two\n- gamma three")
    check("split_enumerated mixed numbering/bullets", items == ["alpha one", "beta two", "gamma three"])
    check("split_enumerated multi-question", len(textutil.split_enumerated(
        "What is the capital of France? And its population in 2020?")) >= 2)
    check("split_enumerated plain sentence -> []", textutil.split_enumerated("just a sentence") == [])
    snip = textutil.snippet_around("intro " * 100 + "NEEDLE here" + " tail" * 100, ["needle"], 120)
    check("snippet_around centres the hit", "NEEDLE" in snip and len(snip) <= 120 + 10)  # brackets add <=10


def test_tokens(check):
    print("6b. ps5chat tokens")
    tc = tokens.TokenCounter()
    check("estimate: empty=0, monotonic", tc.estimate("") == 0 and tc.estimate("a" * 100) > tc.estimate("a" * 50))
    tc.calibrate(100, 40)                     # small prompt: must be ignored
    check("calibrate ignores uninformative samples", tc.ratio == 3.2)
    tc.calibrate(8000, 2000)                  # observed ~4.1 c/t: moves toward it, damped 0.85
    check("calibrate moves toward observation (damped)", 3.2 < tc.ratio <= 4.5 * 0.85)
    tc.calibrate(8000, 200)                   # observed 40 c/t -> clamp
    check("calibrate clamps absurd observations", 2.0 <= tc.ratio <= 4.5)
    rm = tokens.ReasoningModel()
    check("reserve has a floor", rm.reserve() >= 96)
    rm.observe(900)
    check("reserve grows after big reasoning sample", rm.reserve() > 300)
    check("difficulty scales reserve", rm.reserve(0.5) <= rm.reserve(1.0))


def test_netguard(check):
    print("6c. ps5chat netguard")
    check("private LAN literal accepted + trailing slash trimmed",
          check_url("http://192.168.1.50:8081/") == "http://192.168.1.50:8081")
    check("loopback accepted", check_url("http://127.0.0.1:8081") == "http://127.0.0.1:8081")
    check("localhost by NAME accepted (no DNS)", check_url("http://localhost:8081").endswith(":8081"))
    try:
        check_url("http://8.8.8.8:8081"); v = "PASSED"
    except ExternalDestination:
        v = "blocked"
    check("public IP literal blocked", v == "blocked")
    try:
        check_url("https://evil.example.com"); v = "PASSED"
    except ExternalDestination:
        v = "blocked"
    check("public hostname blocked (never resolved)", v == "blocked")
    check("allow_external=True lets an explicit opt-in through",
          check_url("https://api.example.com/v1", True) == "https://api.example.com/v1")
    try:
        check_url("ftp://192.168.1.50"); v = "PASSED"
    except ExternalDestination:
        v = "blocked"
    check("non-http scheme blocked", v == "blocked")


def test_config_store(check):
    print("6d. ps5chat config + store")
    tmp = Path(tempfile.mkdtemp(prefix="ps5chat-c-"))
    c = Config()
    c.model = "m-x"
    c.save(tmp / "sub" / "config.json")
    c2 = Config.load(tmp / "sub" / "config.json")
    check("config save/load roundtrip", c2.model == "m-x" and c2.n_ctx == 16384)
    import json as _json
    raw = _json.loads((tmp / "sub" / "config.json").read_text())
    raw["unknown_key"] = 1
    (tmp / "sub" / "config.json").write_text(_json.dumps(raw))
    check("unknown config keys ignored on load", Config.load(tmp / "sub" / "config.json").model == "m-x")
    import os
    os.environ["PS5CHAT_URL"] = "http://10.0.0.9:8081"
    try:
        check("PS5CHAT_URL env overrides base_url", Config.load(tmp / "missing.json").base_url == "http://10.0.0.9:8081")
    finally:
        os.environ.pop("PS5CHAT_URL")
    check("keywords filters stop words, ranks identifiers first",
          keywords("the capital of France was which one? alpha42-long") [0] == "alpha42-long")

    s = Store(tmp / "t.db")
    sid = s.session("unit")
    check("session idempotent by name", s.session("unit") == sid)
    m1 = s.add_message(sid, "user", "zebra facts: stripe count 42", "ask")
    m2 = s.add_message(sid, "assistant", "The zebra has 42 stripes.", "answer")
    check("recent order (oldest first) + limit",
          [m["id"] for m in s.recent(sid, 1)] == [m2])
    hits = s.search("zebra stripe 42", sid)
    check("search finds both zebra messages", {h["id"] for h in hits} == {m1, m2})
    check("search honours exclude_ids", s.search("zebra", sid, exclude_ids=(m1,))[0]["id"] == m2)
    s.fts = False
    check("LIKE fallback still retrieves", s.search("zebra", sid) != [])
    s.fts = True
    rep = R("hello", ct=7, rc=210)
    cid = s.add_call(sid, "single", "", rep, reasoning_tokens=3)
    s.link_calls(m2, (cid,))
    row = s.call(cid)
    import json as _j
    check("call persisted verbatim + linked", row["content"] == "hello"
          and row["msg_id"] == m2 and _j.loads(s.db.execute(
              "SELECT call_ids FROM messages WHERE id=?", (m2,)).fetchone()[0]) == [cid])
    check("reasoning_history returns ascending non-null", s.reasoning_history() == [3])
    s.close()


def test_http_transport_offline(check):
    print("6e. ps5chat HttpTransport (offline: synthetic payloads only)")
    cfg = small_cfg()
    tr = HttpTransport(cfg)                     # constructor only: check_url, zero sockets
    check("url derived from base", tr.url == cfg.base_url + "/v1/chat/completions")
    b = tr._body([{"role": "user", "content": "x"}], 300, None, False, False)
    check("body: think-off -> chat_template_kwargs + temperature default",
          b["chat_template_kwargs"] == {"enable_thinking": False} and b["stream"] is False
          and b["max_tokens"] == 300 and b["model"] == cfg.model)
    b = tr._body([{"role": "user", "content": "x"}], 10, 0.5, True, True)
    check("body: think-true omits kwargs; stream adds usage",
          "chat_template_kwargs" not in b and b["stream_options"] == {"include_usage": True}
          and b["temperature"] == 0.5)
    rep = tr._parse_full({"choices": [{"message": {"content": "Hi", "reasoning_content": "thinking"},
                                       "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 12, "completion_tokens": 8,
                                    "prompt_tokens_details": {"cached_tokens": 4}},
                          "timings": {"predicted_per_second": 17.3}}, 2.0)
    check("_parse_full maps content/reasoning/usage/cached + server tok_s",
          rep.content == "Hi" and rep.reasoning == "thinking" and rep.prompt_tokens == 12
          and rep.cached_tokens == 4 and rep.tok_s == 17.3 and rep.tok_s_source == "server")
    rep = tr._parse_full({"choices": [{"message": {"content": "x"}, "finish_reason": "length"}],
                          "usage": {"completion_tokens": 4}}, 2.0)
    check("_parse_full lower-bounds tok_s without timings",
          rep.finish == "length" and rep.tok_s == 2.0 and rep.tok_s_source == "lower-bound")

    class FakeResp:
        def __init__(self, lines): self.lines = lines
        def __iter__(self): return iter(self.lines)

    lines = [b'data: {"choices":[{"delta":{"reasoning_content":"th"}}]}\n', b'\n',
             b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n',
             b'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}],'
             b'"usage":{"prompt_tokens":9,"completion_tokens":3}}\n\n',
             b'data: [DONE]\n\n']
    got = []
    rep = tr._read_stream(FakeResp(lines), 0.0, lambda s: got.append(s), None)
    check("_read_stream reconstructs deltas + usage, streams content callback",
          rep.content == "Hello" and rep.reasoning == "th" and rep.finish == "stop"
          and rep.prompt_tokens == 9 and got == ["Hel", "lo"])
    rep = tr._read_stream(FakeResp([b'data: {"choices":[{"delta":{"content":"par"}}]}\n\n']), 0.0, None, None)
    check("stream without finish -> interrupted + error kept",
          rep.finish == "interrupted" and rep.error and rep.content == "par")
    tr._kwargs_ok = False
    try:
        tr._http_error(400, '{"error":{"message":"exceeds n_ctx","n_prompt_tokens":99999,"n_ctx":16384}}',
                       [], 1, None, False, False, None, None, 0)
        v = "PASSED"
    except TransportError as e:
        v = e.kind if e.kind == "overflow" and e.detail.get("n_prompt_tokens") == 99999 else "wrong"
    check("400 context-overflow -> overflow + exact token detail", v == "overflow")
    try:
        tr._http_error(503, "loading", [], 1, None, False, False, None, None, 0)
        v = "PASSED"
    except TransportError as e:
        v = "busy" if e.kind == "busy" else "wrong"
    check("503 -> busy (retryable by chat loop)", v == "busy")


def test_assess(check):
    print("6f. ps5chat assess gate")
    orch, _, _ = mk(check, [])
    check("short question -> simple", orch.assess("What is 2+2?")["kind"] == "simple")
    big = "Summarize this. " + ("word " * 3000)
    check("over-window input -> long", orch.assess(big)["kind"] == "long")
    multi_q = ("Why did the ROM fail? How would you redesign it? "
               "What trade-offs remain and compare the options in depth?")
    check("multi-question + markers -> multi", orch.assess(multi_q)["kind"] == "multi")
    check("force=single keeps simple", orch.assess("short?", "single")["kind"] == "simple")
    check("force=plan upgrades simple->multi", orch.assess("short?", "plan")["kind"] == "multi")
    check("force=single on huge input -> long (one call is impossible)",
          orch.assess(big, "single")["kind"] == "long")


def test_orchestrator(check):
    print("6g. ps5chat orchestrator paths")
    PLAN2 = ('{"steps":[{"id":"s1","task":"Gather exact numbers","depends_on":[]},'
             '{"id":"s2","task":"Integrate everything into the final answer","depends_on":["s1"]}]}')

    # --- simple happy path
    orch, tr, store = mk(check, [R("2 plus 2 is 4.")])
    ans = orch.ask(1, "What is 2+2?")
    check("simple: answer complete, 1 call stored",
          ans.kind == "simple" and ans.complete and ans.text == "2 plus 2 is 4."
          and ans.stats["calls"] == 1 and not ans.synthesized)
    msgs = tr.calls[0]["messages"]
    check("simple: system + user message shape", msgs[0]["role"] == "system"
          and "2+2" in msgs[1]["content"] and len(msgs) == 2)
    check("simple: physical call audited in calls table (purpose/finish/content)",
          store.db.execute("SELECT COUNT(*) FROM calls WHERE purpose='single' AND finish='stop' "
                           "AND content='2 plus 2 is 4.'").fetchone()[0] == 1)

    # --- continuation (dedupe on overlap)
    first = "Once upon a time there was a very long story indeed"
    orch, tr, _ = mk(check, [R(first, finish="length"), R(first[-12:] + ". The end.")])
    ans = orch.ask(1, "Tell a story")
    check("continuation: joined, overlap not duplicated, complete",
          ans.complete and ans.text == first + ". The end."
          and user_text(tr).find("Continue from exactly") >= 0)
    check("continuation: 2 calls (single + continue)",
          ans.stats["calls"] == 2 and "do NOT repeat" in user_text(tr))

    # --- reasoning ate the budget -> bigger reserve, no failure
    orch, tr, _ = mk(check, [R("", finish="length", ct=300, rc=1100), R("REAL ANSWER")])
    ans = orch.ask(1, "Explain X")
    check("reasoning-exhausted budget -> auto retry with boost",
          ans.complete and ans.text == "REAL ANSWER"
          and any("reasoning exhausted budget" in n for n in ans.notes))

    # --- server 400 overflow -> re-pack smaller, succeeds
    orch, tr, _ = mk(check, [TransportError("overflow", "prompt exceeds context window", 400,
                                            {"n_prompt_tokens": 5000, "n_ctx": 3396}),
                             R("after repack")])
    ans = orch.ask(1, "What is the airspeed of a swallow?")
    check("overflow 400 -> re-pack + succeed (never a hard failure)",
          ans.complete and ans.text == "after repack"
          and any("overflow" in n for n in ans.notes))

    # --- transport down -> paused Answer, no crash
    orch, tr, _ = mk(check, [TransportError("refused", "connection refused (PS5LM down)")])
    ans = orch.ask(1, "hello")
    check("backend down -> paused Answer surfaces error, complete=False",
          (not ans.complete) and ans.error and "refused" in ans.error and ans.job.status == "paused")

    # --- multi with dependency chain: integrating leaf, context carried
    orch, tr, _ = mk(check, [R(PLAN2, ct=60), R("N=42 (raw facts)", ct=15), R("FINAL: the value is 42.", ct=15)])
    ans = orch.ask(1, "Find N then answer fully about it?", force="plan")
    kinds = [t["messages"][-1]["content"].split("\n")[0] for t in tr.calls]
    check("multi deps: plan -> 2 subtasks, NO synthesis call",
          kinds == ["TASK-KIND: plan", "TASK-KIND: subtask s1", "TASK-KIND: subtask s2"])
    check("multi deps: dependent step receives prerequisite text verbatim",
          "N=42 (raw facts)" in user_text(tr, 2) and "PREREQUISITE STEP s1" in user_text(tr, 2))
    check("multi deps: leaf is the answer (raw), not synthesized",
          ans.text == "FINAL: the value is 42." and not ans.synthesized and len(ans.parts) == 2)

    # --- multi with two leaves -> synthesis call; original kept in parts
    PLAN2F = ('{"steps":[{"id":"s1","task":"alpha","depends_on":[]},'
              '{"id":"s2","task":"beta","depends_on":[]},{"id":"s3","task":"gamma","depends_on":[]}]}')
    orch, tr, _ = mk(check, [R(PLAN2F), R("A-resp"), R("B-resp"), R("C-resp"), R("SYNTH-ANSWER")])
    ans = orch.ask(1, "alpha? beta? gamma? compare in depth", force="plan")
    check("multi fan-out: synthesis call appended",
          user_text(tr).startswith("TASK-KIND: synthesize")
          and "A-resp" in user_text(tr) and "C-resp" in user_text(tr))
    check("multi fan-out: synthesized flag + originals in parts",
          ans.synthesized and ans.text == "SYNTH-ANSWER"
          and {p["text"] for p in ans.parts} == {"A-resp", "B-resp", "C-resp"})

    # --- max_subtasks truncation must warn, never claim silent full coverage
    orch, tr, _ = mk(check, [R(PLAN2F), R("A-resp"), R("B-resp"), R("SYNTH")], max_subtasks=2)
    ans = orch.ask(1, "1. alpha task\n2. beta task\n3. gamma task", force="plan")
    check("coverage warning: 3 enumerated items vs 2 capped steps -> loud note",
          any("coverage warning" in n for n in ans.notes)
          and len(ans.parts) == 2)   # plan JSON truncated to max_subtasks=2

    # --- plan garbage -> deterministic enumerated split
    orch, tr, _ = mk(check, [R("I will just answer in prose, no JSON."),
                             R("x1"), R("x2"), R("x3"), R("SYNTH2")])
    q = "1. alpha task\n2. beta task\n3. gamma task"
    ans = orch.ask(1, q, force="plan")
    check("unparsable plan -> deterministic enumerated split (3 subtasks + synth)",
          sum(1 for t in tr.calls if t["messages"][-1]["content"].startswith("TASK-KIND: subtask")) == 3
          and any("deterministic split" in n for n in ans.notes))

    # --- combine failure -> faithful concatenation, nothing paraphrased away
    orch, tr, _ = mk(check, [R(PLAN2F), R("A-resp"), R("B-resp"), R("C-resp"),
                             TransportError("reset", "connection reset mid-call")])
    ans = orch.ask(1, "alpha? beta? gamma?", force="plan")
    check("synthesis transport failure -> concatenation fallback keeps EVERY original verbatim",
          all(x in ans.text for x in ("A-resp", "B-resp", "C-resp"))
          and any("concatenat" in n for n in ans.notes) and not ans.synthesized)

    # --- long: map-reduce with rolling digest (last para >800 so the FIRST para wins as instruction)
    doc = "\n\n".join(f"Section {i}: fact-{i} plus padding " + ("y" * 700 if i < 11 else "y" * 2200)
                      for i in range(12))
    q = "List every fact number and name.\n\n" + doc
    orch, tr, _ = mk(check, [])               # empty script -> FALLBACK reply per call
    ans = orch.ask(1, q)
    n_chunks = sum(1 for t in tr.calls if t["messages"][-1]["content"].startswith("TASK-KIND: chunk"))
    check("long: input chunked (>=2 chunk calls) + synth over numbered notes",
          ans.kind == "long" and n_chunks >= 2
          and user_text(tr).startswith("TASK-KIND: synthesize"))
    check("long: later chunk sees earlier notes digest",
          any("NOTES FROM EARLIER PIECES" in t["messages"][-1]["content"] for t in tr.calls))
    check("long: instruction split from document",
          any("INSTRUCTION:\nList every fact number and name." in t["messages"][-1]["content"]
              for t in tr.calls))
    orch, tr, _ = mk(check, [R("N1"), R("N2"), R("N3"), R("N4"), R("N5"), R("N6"),
                             R("N7"), R("N8"), R("N9"), R("N10"), R("N11"), R("N12"),
                             R("N13"), R("N14"), R("N15"), R("N16"), R("MERGED")])
    ans2 = orch.ask(1, q)
    chunk_prompts = [t["messages"][-1]["content"] for t in tr.calls
                     if t["messages"][-1]["content"].startswith("TASK-KIND: chunk")]
    check("long: chunk 2 digest carries chunk 1 notes verbatim",
          len(chunk_prompts) >= 2 and "[c1] N1" in chunk_prompts[1])

    # --- long: exceeds max_chunks -> loud refusal, no partial burn
    orch, tr, _ = mk(check, [], max_chunks=1)
    ans = orch.ask(1, q)
    check("long: max_chunks exceeded -> NoRoom surfaced, zero inference calls",
          (not ans.complete) and "max_chunks" in (ans.error or ""))

    # --- direct_messages history packing
    orch, tr, store = mk(check, [])
    sid = store.session("dm")
    for i in range(6):
        store.add_message(sid, "user" if i % 2 == 0 else "assistant",
                          f"message {i} " + "z" * 3000, "ask")
    msgs, dropped = orch.direct_messages(sid, "newest question")
    check("direct: system first, user last", msgs[0]["role"] == "system"
          and msgs[-1]["content"] == "newest question")
    check("direct: older turns dropped to fit, newer kept verbatim", dropped >= 1
          and any("message 5" in m["content"] for m in msgs)
          and all(("message" not in m["content"]) or m["content"].endswith("z" * 50) for m in msgs[1:-1]))

    # --- context_for retrieval injection (old turn too big for recent-window, found via BM25)
    sid2 = store.session("ctx")
    store.add_message(sid2, "user", "old " * 1500 + " zebra-fact-42 anchor", "ask")
    store.add_message(sid2, "user", "completely unrelated chit chat", "ask")
    hist, ret, used = orch.context_for(sid2, "what did we say about zebras zebra-fact-42?", 900)
    check("context_for: BM25 retrieval surfaces the old fact",
          "zebra-fact-42" in ret and len(used) >= 1)


def test_cli_offline(check):
    print("6h. ps5chat cli wiring (no transport touched)")
    from ps5chat import cli
    a = cli.build_parser().parse_args(["--transport", "http", "--url", "http://192.168.1.50:8081",
                                       "--session", "s", "-q", "hi", "--json", "--stats"])
    check("cli parser: flags", a.transport == "http" and a.url.endswith(":8081")
          and a.question == "hi" and a.json and a.stats and a.force is None)
    check("cli exposes HELP + main", hasattr(cli, "main") and "/parts" in cli.HELP
          and "/resume" in cli.HELP)
    import ps5chat
    check("package version declared", ps5chat.VERSION.count(".") == 2)


def test_store_qol(check):
    print("6e. store delete/rename (webapp QoL)")
    tmp = Path(tempfile.mkdtemp(prefix="ps5chat-qol-"))
    s = Store(tmp / "qol.db")
    a = s.session("alpha")
    b = s.session("beta")
    ma = s.add_message(a, "user", "zebra quantum-flux fact 42", "ask")
    s.add_message(b, "user", "plain unrelated text", "ask")
    cid = s.add_call(a, "direct", "sub", R("reply"))
    if s.fts:
        check("search finds live text first", [m["id"] for m in s.search("quantum-flux")] == [ma])
    check("rename ok", s.rename_session(a, "Renamed") == "ok")
    check("rename persists", [x["name"] for x in s.sessions() if x["id"] == a] == ["Renamed"])
    check("rename to own current name is ok", s.rename_session(a, "Renamed") == "ok")
    check("rename collision refused", s.rename_session(b, "Renamed") == "collision")
    check("rename missing session", s.rename_session(9999, "x") == "missing")
    check("rename empty name", s.rename_session(a, "   ") == "bad_name")
    check("rename over 80 chars", s.rename_session(a, "z" * 81) == "bad_name")
    check("delete existing -> True", s.delete_session(b) is True)
    check("delete again -> False", s.delete_session(b) is False)
    check("delete removes messages", s.recent(b, 10) == [])
    check("delete removes session row", all(x["id"] != b for x in s.sessions()))
    check("delete with calls -> True", s.delete_session(a) is True)
    check("delete removes call rows", s.call(cid) is None)
    # rowid-reuse ghost hazard: with a broken/absent FTS delete trigger the
    # stale index entry for `ma` would surface on the NEW message that reuses
    # the freed rowids.
    g = s.session("gamma")
    m3 = s.add_message(g, "user", "totally different content here", "ask")
    check("freed rowids reused (hazard is live)", m3 <= ma + 2)
    check("no ghost search hit after delete",
          [m["id"] for m in s.search("quantum-flux")] == [])
    check("new session survives after deletes", s.session("delta") > 0)
    # guarded writes (delete-during-generation race): dead session -> None
    gone = s.session("gone")
    s.delete_session(gone)
    check("require_session skips dead session",
          s.add_message(gone, "user", "late", "ask", require_session=True) is None)
    g2 = s.session("gamma2")
    check("require_session writes live session row",
          s.add_message(g2, "user", "guarded ok", "ask", require_session=True) is not None)
    check("unguarded add still returns id (REPL path)",
          isinstance(s.add_message(g2, "user", "plain", "ask"), int))


def run(check):
    test_textutil(check)
    test_tokens(check)
    test_netguard(check)
    test_config_store(check)
    test_store_qol(check)
    test_http_transport_offline(check)
    test_assess(check)
    test_orchestrator(check)
    test_cli_offline(check)


if __name__ == "__main__":
    P = [0]
    F = [0]

    def _check(label, cond):
        P[0] += bool(cond)
        F[0] += not cond
        print(f"  [{'ok' if cond else 'FAIL'}] {label}")

    run(_check)
    print(f"PS5CHAT: {P[0]} passed, {F[0]} failed")
    sys.exit(1 if F[0] else 0)
