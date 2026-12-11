"""Extended-context orchestrator.

The model window stays 16 384 tokens. Work that does not fit is split across several
calls that EACH fit, with dependencies carried explicitly in the prompts:

  assess()  no-inference gate: simple | multi (plan) | long (map-reduce)
  simple    ONE call (+ continuation if truncated). Never plans, never synthesizes.
  multi     plan call -> steps in dependency order -> (synthesis call unless a single
            integrating leaf already answers the whole request)
  long      chunk the document, take notes chunk by chunk with a rolling digest, then
            (hierarchically if needed) combine; raw per-chunk notes are kept.

Every call: dynamic token budget = window - prompt - (answer target + learned reasoning
reserve); truncation (finish=length / interrupted stream) triggers continuation; an
empty answer after length (reasoning ate the budget) triggers a bigger reasoning
allowance; a server context-overflow 400 re-packs the prompt smaller. All ORIGINAL
replies are stored in the calls table; the returned Answer keeps them in .parts,
separate from the synthesized .text.
"""
import time
from dataclasses import dataclass, field

from .textutil import (chunk_text, dedupe_overlap, extract_json, snippet_around,
                       split_enumerated, trim_middle, trim_tail)
from .tokens import ReasoningModel, TokenCounter
from .transport import TransportError
from .store import keywords

MARKERS = ("step by step", "compare", "design", "implement", "analy", "pros and cons", "in depth",
           "in detail", "comprehensive", "report", "roadmap", "trade-off", "tradeoff", "architecture",
           "evaluate", "outline")


class NoRoom(Exception):
    """Even after shrinking, the prompt leaves no useful room for an answer."""


class StepFailed(Exception):
    def __init__(self, step, err):
        super().__init__(f"step {step} failed: {err}")
        self.step, self.err = step, err


@dataclass
class Gen:
    text: str
    pieces: list
    call_ids: list
    complete: bool
    finish: str
    notes: list = field(default_factory=list)


@dataclass
class Job:
    question: str
    kind: str = "simple"            # simple | multi | long
    steps: list = field(default_factory=list)    # [{id, task, deps, text, call_ids, done}]
    chunks: list = field(default_factory=list)   # long: [{id, text, notes, call_ids, done}]
    instruction: str = ""
    plan_call_ids: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    status: str = "new"             # new | running | paused | done
    final: "Gen | None" = None
    t0: float = field(default_factory=time.monotonic)


@dataclass
class Answer:
    text: str
    kind: str
    complete: bool
    parts: list                     # ORIGINAL replies: [{id, task, text, call_ids}]
    call_ids: list
    notes: list
    stats: dict
    job: "Job | None" = None
    error: str | None = None
    synthesized: bool = False


class Orchestrator:
    def __init__(self, cfg, transport, store, log=None, progress=None):
        self.cfg, self.tr, self.store = cfg, transport, store
        self.counter = TokenCounter(cfg.chars_per_token, cfg.template_overhead)
        self.reason = ReasoningModel()
        for r in store.reasoning_history():
            self.reason.observe(r)
        self.W = cfg.n_ctx - cfg.safety_margin
        self.log = log or (lambda *_: None)
        self.progress = progress or (lambda *_: None)
        self._calls = []      # call stats for the current ask()

    # ================================================================ public
    def ask(self, sid, question, *, force=None, on_content=None, on_reasoning=None, job=None):
        """force: None (auto) | 'single' | 'plan'. Returns Answer (never raises on transport loss:
        returns complete=False with whatever finished, and a resumable Job)."""
        self._calls = []
        if job is None:
            job = Job(question=question)
            a = self.assess(question, force)
            job.kind = a["kind"]
            job.notes.append(f"gate: {a['kind']} ({a['why']})")
            self.progress(f"gate: {a['kind']} — {a['why']}")
        job.status = "running"
        try:
            if job.kind == "simple":
                self._run_simple(sid, job, on_content, on_reasoning)
            elif job.kind == "multi":
                self._run_multi(sid, job, on_content, on_reasoning)
            else:
                self._run_long(sid, job, on_content, on_reasoning)
            job.status = "done"
            return self._answer(job, error=None)
        except (StepFailed, TransportError, NoRoom) as e:
            job.status = "paused"
            job.notes.append(f"PAUSED: {e}")
            return self._answer(job, error=str(e))

    def direct_messages(self, sid, user_text):
        """Verbatim recent history that fits (oldest dropped first) + new user turn. For direct mode."""
        sysmsg = {"role": "system", "content": self.cfg.system_prompt}
        out_reserve = self.cfg.direct_max_tokens
        budget = self.W - out_reserve - self.counter.estimate_prompt(self.cfg.system_prompt, user_text)
        hist, dropped = [], 0
        for m in reversed(self.store.recent(sid, 200)):
            cost = self.counter.estimate(m["content"]) + 6
            if cost > budget:
                dropped += 1
                continue_dropping = True
                budget = -1  # once something does not fit, drop everything older (keep order sane)
                continue
            if budget < 0:
                dropped += 1
                continue
            budget -= cost
            hist.append({"role": m["role"], "content": m["content"]})
        hist.reverse()
        return [sysmsg, *hist, {"role": "user", "content": user_text}], dropped

    # ============================================================ assessment
    def assess(self, q, force=None):
        t = self.counter.estimate(q)
        out_total = self.cfg.max_answer_tokens + self.reason.reserve()
        fit_limit = self.W - out_total - 1200 - self.counter.overhead  # leave room for history/instruction
        if force == "single":
            return {"kind": "simple" if t <= fit_limit else "long",
                    "why": "forced single call" if t <= fit_limit else f"forced single but ~{t} tok > {fit_limit}"}
        if t > fit_limit:
            return {"kind": "long", "why": f"input ~{t} tok exceeds single-call limit {fit_limit}"}
        if force == "plan":
            return {"kind": "multi", "why": "forced plan"}
        score, why = 0, []
        qm = q.count("?")
        if qm >= 3:
            score += 2 + (qm - 3)
            why.append(f"{qm} questions")
        enum = len(split_enumerated(q)) if "\n" in q else 0
        if enum >= 3:
            score += 2
            why.append(f"{enum} enumerated items")
        marks = [m for m in MARKERS if m in q.lower()]
        if marks:
            score += min(2, len(marks)) + (1 if t > 120 else 0)
            why.append("markers " + ",".join(marks[:3]))
        if t > 600:
            score += 1
            why.append(f"~{t} tok")
        if score >= 3:
            return {"kind": "multi", "why": f"score {score}: " + "; ".join(why)}
        return {"kind": "simple", "why": f"score {score}" + (": " + "; ".join(why) if why else "")}

    # ============================================================== context
    def context_for(self, sid, question, budget_tokens):
        """(history_text, retrieved_text, ids_used) packed to budget_tokens. Last turns verbatim
        (trimmed), older relevant turns via BM25 over the whole stored conversation."""
        if budget_tokens < 120:
            return "", "", []
        recent = self.store.recent(sid, 6)
        used, h_lines, h_budget = [], [], int(budget_tokens * 0.5)
        for m in reversed(recent):
            body = trim_middle(m["content"], int(min(h_budget, 450) * self.counter.ratio))
            cost = self.counter.estimate(body) + 6
            if cost > h_budget:
                break
            h_budget -= cost
            h_lines.append(f"{m['role']}: {body}")
            used.append(m["id"])
        h_lines.reverse()
        scope = sid if self.cfg.retrieval_scope == "session" else None
        r_budget = budget_tokens - (int(budget_tokens * 0.5) - h_budget)
        hits = self.store.search(question, scope, exclude_ids=used, limit=6)
        words = keywords(question)
        r_lines = []
        for m in hits:
            body = snippet_around(m["content"], words, int(min(r_budget, 320) * self.counter.ratio))
            cost = self.counter.estimate(body) + 14
            if cost > r_budget:
                break
            r_budget -= cost
            r_lines.append(f"[#{m['id']} {m['ts'][:16]} {m['role']}] {body}")
            used.append(m["id"])
        return "\n".join(h_lines), "\n".join(r_lines), used

    # ================================================================ simple
    def _run_simple(self, sid, job, on_c, on_r):
        def build(pb):
            fixed = 40 + self.counter.estimate(job.question)
            hist, ret, _ = self.context_for(sid, job.question, max(0, pb - fixed - 60))
            parts = []
            if ret:
                parts.append("Possibly relevant earlier messages (retrieved from this conversation):\n" + ret)
            if hist:
                parts.append("Recent conversation:\n" + hist)
            parts.append(("Current request:\n" if parts else "") + job.question)
            return self._fit("\n\n".join(parts), pb)
        g = self.gen(sid, build, purpose="single", answer_tokens=self.cfg.max_answer_tokens,
                     on_content=on_c, on_reasoning=on_r, notes=job.notes)
        job.final = g
        job.steps = [{"id": "answer", "task": job.question, "text": g.text, "call_ids": g.call_ids,
                      "done": True, "deps": []}]

    # ================================================================== multi
    def _run_multi(self, sid, job, on_c, on_r):
        if not job.steps:
            self._plan(sid, job)
            if job.kind != "multi":     # plan collapsed to one step -> simple path
                return self._run_simple(sid, job, on_c, on_r)
        order = self._topo(job.steps)
        leaves = self._leaves(job.steps)
        integrating_leaf = len(leaves) == 1
        for st in order:
            if st["done"]:
                continue
            is_final = integrating_leaf and st["id"] == leaves[0]
            self.progress(f"step {st['id']}: {st['task'][:70]}")
            try:
                self._run_step(sid, job, st, final=is_final, on_c=on_c if is_final else None,
                               on_r=on_r if is_final else None)
            except TransportError as e:
                raise StepFailed(st["id"], e)
        if integrating_leaf:
            leaf = next(s for s in job.steps if s["id"] == leaves[0])
            job.final = Gen(leaf["text"], [leaf["text"]], leaf["call_ids"], True, "stop",
                            ["no synthesis call: single integrating leaf step is the answer"])
            job.notes.append("synthesis skipped (single integrating leaf)")
        else:
            self.progress("synthesizing")
            job.final = self._combine(sid, job.question, [(s["id"], s["task"], s["text"]) for s in job.steps],
                                      job, on_c, on_r)

    def _plan(self, sid, job):
        self.progress("planning")
        q = job.question

        def build(pb):
            body = ("TASK-KIND: plan\nBreak the REQUEST into 2 to [[N]] self-contained steps that together "
                    "answer it completely. A step may depend on earlier steps (use their ids in depends_on). "
                    "Do not add steps that only restate or summarise. Make the LAST step integrate whatever "
                    "it needs from earlier steps so it can serve as the final answer. Reply with ONLY JSON: "
                    '{"steps":[{"id":"s1","task":"...","depends_on":[]}]}\n\nREQUEST:\n'
                    ).replace("[[N]]", str(self.cfg.max_subtasks))
            return body + self._fit(q, pb - 150)
        steps = None
        try:
            g = self.gen(sid, build, purpose="plan", answer_tokens=420, difficulty=1.0, temperature=0.2,
                         notes=job.notes)
            job.plan_call_ids = g.call_ids
            steps = self._parse_plan(g.text)
        except TransportError:
            raise
        except NoRoom:
            steps = None
        if not steps:
            fb = split_enumerated(q)
            if len(fb) >= 2:
                steps = [{"id": f"s{i + 1}", "task": t, "deps": []} for i, t in enumerate(fb[: self.cfg.max_subtasks])]
                job.notes.append("plan unparsable -> deterministic split of enumerated items")
        if not steps or len(steps) < 2:
            job.kind = "simple"
            job.notes.append("plan has <2 steps -> single call")
            return
        for s in steps:
            s.update(text="", call_ids=[], done=False)
        job.steps = steps
        job.notes.append(f"plan: {len(steps)} steps")
        enum = len(split_enumerated(q))
        if enum > len(steps):
            job.notes.append(f"coverage warning: request lists {enum} items but only "
                             f"{len(steps)} planned steps (max_subtasks cap) — later items "
                             "may go unhandled; raise max_subtasks or re-run per item")

    def _parse_plan(self, text):
        from .textutil import extract_json
        j = extract_json(text)
        raw = (j or {}).get("steps") if isinstance(j, dict) else None
        if not isinstance(raw, list):
            return None
        steps, ids = [], set()
        for i, s in enumerate(raw[: self.cfg.max_subtasks]):
            if not isinstance(s, dict) or not str(s.get("task", "")).strip():
                continue
            sid_ = str(s.get("id") or f"s{i + 1}")
            if sid_ in ids:
                sid_ = f"s{i + 1}"
            deps = [str(d) for d in (s.get("depends_on") or []) if str(d) in ids]  # only EARLIER ids -> acyclic
            ids.add(sid_)
            steps.append({"id": sid_, "task": str(s["task"]).strip(), "deps": deps})
        return steps if steps else None

    @staticmethod
    def _topo(steps):
        done, order, left = set(), [], list(steps)
        while left:
            ready = [s for s in left if all(d in done for d in s["deps"])] or [left[0]]
            s = ready[0]
            order.append(s)
            done.add(s["id"])
            left.remove(s)
        return order

    @staticmethod
    def _leaves(steps):
        needed = {d for s in steps for d in s["deps"]}
        return [s["id"] for s in steps if s["id"] not in needed]

    def _run_step(self, sid, job, st, *, final, on_c, on_r):
        deps = [s for s in job.steps if s["id"] in st["deps"]]

        def build(pb):
            fixed = 120 + self.counter.estimate(st["task"])
            q_budget = min(self.counter.estimate(job.question), max(200, int(pb * 0.18)))
            avail = pb - fixed - q_budget
            dep_budget = int(avail * 0.55) if deps else 0
            hist, ret, _ = self.context_for(sid, st["task"] + " " + job.question[:300],
                                            max(0, avail - dep_budget) // 2)
            sec = ["TASK-KIND: subtask " + st["id"] + "\nYou are performing ONE step of a larger job. "
                   "Do only this step, completely, and keep exact details."
                   + (" Your answer is the final answer to the OVERALL REQUEST, so integrate the prerequisite "
                      "results fully." if final else ""),
                   "OVERALL REQUEST:\n" + trim_middle(job.question, int(q_budget * self.counter.ratio))]
            if ret:
                sec.append("Possibly relevant earlier messages:\n" + ret)
            if hist:
                sec.append("Recent conversation:\n" + hist)
            if deps:
                per = max(80, dep_budget // len(deps))
                for d in deps:
                    sec.append(f"RESULT OF PREREQUISITE STEP {d['id']} ({d['task'][:120]}):\n"
                               + trim_middle(d["text"], int(per * self.counter.ratio)))
            sec.append(f"YOUR STEP {st['id']}:\n{st['task']}")
            return self._fit("\n\n".join(sec), pb)
        g = self.gen(sid, build, purpose="subtask", subtask=st["id"], answer_tokens=self.cfg.max_answer_tokens,
                     on_content=on_c, on_reasoning=on_r, notes=job.notes)
        st.update(text=g.text, call_ids=g.call_ids, done=g.complete)
        if not g.complete:
            job.notes.append(f"step {st['id']} incomplete after {self.cfg.max_continuations} continuations")
            st["done"] = True   # keep what we have; the Answer is flagged incomplete via notes

    # =================================================================== long
    def _run_long(self, sid, job, on_c, on_r):
        if not job.chunks:
            instr, doc = self._split_instruction(job.question)
            job.instruction = instr
            out_total = 700 + self.reason.reserve()
            chunk_tok = max(800, min(5500, self.W - out_total - 1900 - self.counter.overhead))
            texts = chunk_text(doc, int(chunk_tok * self.counter.ratio))
            if len(texts) > self.cfg.max_chunks:
                raise NoRoom(f"input needs {len(texts)} chunks > max_chunks={self.cfg.max_chunks}")
            job.chunks = [{"id": f"c{i + 1}", "text": t, "notes": "", "call_ids": [], "done": False}
                          for i, t in enumerate(texts)]
            job.notes.append(f"long input: {len(doc)} chars -> {len(texts)} chunks of <= ~{chunk_tok} tok")
        n = len(job.chunks)
        for i, ch in enumerate(job.chunks):
            if ch["done"]:
                continue
            self.progress(f"chunk {i + 1}/{n}")
            digest = "\n".join(f"[{c['id']}] {c['notes']}" for c in job.chunks[:i] if c["notes"])

            def build(pb, ch=ch, digest=digest, i=i):
                d_budget = min(1100, max(0, pb - self.counter.estimate(ch["text"]) - 300))
                dtxt = trim_tail(digest, int(d_budget * self.counter.ratio)) if digest else ""
                sec = [f"TASK-KIND: chunk {i + 1}/{n}\nYou are reading a long document piece by piece. "
                       "Write NOTES on everything in THIS piece that matters for the INSTRUCTION: exact facts, "
                       "names, numbers, quotes, definitions, conclusions. Do not answer the instruction yet. "
                       "Do not repeat earlier notes.",
                       "INSTRUCTION:\n" + trim_middle(job.instruction, 1500)]
                if dtxt:
                    sec.append("NOTES FROM EARLIER PIECES (most recent kept):\n" + dtxt)
                sec.append(f"DOCUMENT PIECE {i + 1}/{n}:\n" + ch["text"])
                return "\n\n".join(sec)
            try:
                g = self.gen(sid, build, purpose="chunk", subtask=ch["id"], answer_tokens=700,
                             notes=job.notes, shrinkable=False)
            except TransportError as e:
                raise StepFailed(ch["id"], e)
            ch.update(notes=g.text, call_ids=g.call_ids, done=True)
        self.progress("combining")
        job.final = self._combine(sid, job.instruction, [(c["id"], f"notes on document piece {c['id']}", c["notes"])
                                                         for c in job.chunks], job, on_c, on_r)

    @staticmethod
    def _split_instruction(text):
        paras = [p for p in text.strip().split("\n\n") if p.strip()]
        for cand, rest in ((paras[-1], paras[:-1]), (paras[0], paras[1:])):
            if rest and len(cand) <= 800 and sum(map(len, rest)) >= 5 * len(cand):
                return cand.strip(), "\n\n".join(rest)
        return "Summarize the document faithfully and extract its key facts.", text

    # ================================================================ combine
    def _combine(self, sid, request, items, job, on_c, on_r):
        """items: [(id, label, text)]. Model synthesis; hierarchical merge when the material does
        not fit; plain concatenation as the last resort (nothing is lost, nothing is invented)."""
        material = items
        level = 0
        out_total = self.cfg.max_answer_tokens + self.reason.reserve(0.7)
        cap = self.W - out_total - 500 - self.counter.overhead
        while sum(self.counter.estimate(t) + 12 for _, _, t in material) > cap and len(material) > 1 and level < 4:
            level += 1
            groups, cur, cost = [], [], 0
            for it in material:
                c = self.counter.estimate(it[2]) + 12
                if cur and cost + c > cap * 0.8:
                    groups.append(cur)
                    cur, cost = [], 0
                cur.append(it)
                cost += c
            groups.append(cur)
            self.progress(f"merge level {level}: {len(groups)} group(s)")
            merged = []
            for gi, grp in enumerate(groups):
                body = "\n\n".join(f"[{i}] {lab}:\n{t}" for i, lab, t in grp)
                if len(grp) == 1:
                    merged.append(grp[0])
                    continue

                def build(pb, body=body):
                    return ("TASK-KIND: merge\nMerge the following notes into ONE consolidated set of notes for "
                            "the REQUEST. Lose no concrete fact (names, numbers, quotes, conclusions); remove only "
                            "exact repetition.\n\nREQUEST:\n" + trim_middle(request, 1500) + "\n\nNOTES:\n"
                            + self._fit(body, pb - 400))
                try:
                    g = self.gen(sid, build, purpose="merge", subtask=f"m{level}.{gi}",
                                 answer_tokens=self.cfg.max_answer_tokens, notes=job.notes)
                    merged.append((f"m{level}.{gi}", "merged notes " + "+".join(i for i, _, _ in grp), g.text))
                except (TransportError, NoRoom) as e:
                    job.notes.append(f"merge failed ({e}); keeping group unmerged")
                    merged.extend(grp)
            if len(merged) >= len(material) and all(a is b for a, b in zip(merged, material)):
                break
            material = merged

        body = "\n\n".join(f"[{i}] {lab}:\n{t}" for i, lab, t in material)

        def build(pb):
            return ("TASK-KIND: synthesize\nWrite the FINAL answer to the REQUEST using only the material below. "
                    "Be faithful: keep every relevant concrete detail, do not invent anything, resolve overlaps, "
                    "and write it as one coherent answer (not a list of parts unless the request asks for one)."
                    "\n\nREQUEST:\n" + trim_middle(request, 1800) + "\n\nMATERIAL:\n" + self._fit(body, pb - 450))
        try:
            return self.gen(sid, build, purpose="synth", answer_tokens=self.cfg.max_answer_tokens,
                            difficulty=0.7, on_content=on_c, on_reasoning=on_r, notes=job.notes)
        except (TransportError, NoRoom) as e:
            job.notes.append(f"synthesis failed ({e}) -> concatenated raw results instead")
            text = "\n\n".join(f"## {lab}\n{t}" for _, lab, t in items)
            return Gen(text, [text], [], False, "concat-fallback", ["synthesis fallback: concatenation"])

    # ================================================================ engine
    def _fit(self, text, budget_tokens):
        return trim_middle(text, int(max(200, budget_tokens) * self.counter.ratio))

    def gen(self, sid, build, *, purpose, answer_tokens, subtask="", difficulty=1.0, temperature=None,
            on_content=None, on_reasoning=None, notes=None, shrinkable=True):
        """One logical generation = 1..n physical calls. build(prompt_budget_tokens) -> user text."""
        notes = notes if notes is not None else []
        system = self.cfg.system_prompt
        scale, boost, call_ids = 1.0, 1.0, []
        reply = None
        pb = 0
        for attempt in range(7):
            reserve = int(self.reason.reserve(difficulty) * boost)
            pb = int((self.W - (answer_tokens + reserve)) * scale)
            user = build(pb)
            est = self.counter.estimate_prompt(system, user)
            max_t = min(answer_tokens + reserve, self.W - est)
            if max_t < max(160, answer_tokens // 3):
                if scale > 0.4 and shrinkable:
                    scale *= 0.75
                    notes.append(f"{purpose} {subtask}: prompt ~{est} tok leaves {max_t}; shrinking context")
                    continue
                raise NoRoom(f"{purpose} {subtask}: ~{est} prompt tokens leaves only {max_t} for output")
            try:
                reply = self._call(sid, system, user, max_t, purpose, subtask, temperature, est,
                                   on_content, on_reasoning, call_ids)
            except TransportError as e:
                if e.kind == "overflow":
                    n_prompt = (e.detail or {}).get("n_prompt_tokens")
                    if n_prompt:
                        self.counter.calibrate(len(system) + len(user), n_prompt)
                    scale *= 0.75
                    notes.append(f"{purpose} {subtask}: server reported overflow ({n_prompt}); re-packing at x{scale:.2f}")
                    continue
                raise
            if reply.finish == "length" and not reply.content.strip():
                boost *= 2.0
                notes.append(f"{purpose} {subtask}: reasoning exhausted budget {max_t}; retrying with reserve x{boost:.0f}")
                if attempt >= 3:
                    scale *= 0.8
                continue
            break
        else:
            raise NoRoom(f"{purpose} {subtask}: no usable answer after retries")

        text, pieces = reply.content, [reply.content]
        n_cont = 0
        while reply.finish in ("length", "interrupted") and n_cont < self.cfg.max_continuations:
            n_cont += 1
            notes.append(f"{purpose} {subtask}: {reply.finish} -> continuation {n_cont}")
            tail = trim_tail(text, int(350 * self.counter.ratio))
            reserve = self.reason.reserve(difficulty)
            pbc = int((self.W - (answer_tokens + reserve) - 450) * 0.85 * scale)
            cont = (build(pbc) + "\n\n[Your answer so far (do NOT repeat it) ends with:]\n" + tail
                    + "\n\n[Continue from exactly where it stopped, in the same format, and finish the answer.]")
            est = self.counter.estimate_prompt(system, cont)
            max_t = min(answer_tokens + reserve, self.W - est)
            if max_t < 160:
                notes.append(f"{purpose} {subtask}: no room to continue")
                break
            try:
                reply = self._call(sid, system, cont, max_t, "continue", subtask or purpose, temperature, est,
                                   on_content, on_reasoning, call_ids)
            except TransportError as e:
                notes.append(f"{purpose} {subtask}: continuation failed ({e})")
                raise
            piece = dedupe_overlap(text, reply.content)
            text += piece
            pieces.append(piece)
        complete = reply.finish == "stop"
        return Gen(text, pieces, call_ids, complete, reply.finish, notes)

    def _call(self, sid, system, user, max_tokens, purpose, subtask, temperature, est, on_c, on_r, call_ids):
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        stream = bool(self.cfg.stream and (on_c or on_r))
        rep = self.tr.chat(msgs, max_tokens=max_tokens, temperature=temperature, stream=stream,
                           on_content=on_c, on_reasoning=on_r, est_prompt_tokens=est)
        if rep.prompt_tokens:
            self.counter.calibrate(len(system) + len(user), rep.prompt_tokens)
        reasoning_tok = self._reasoning_tokens(rep)
        if reasoning_tok is not None and rep.finish != "interrupted":
            self.reason.observe(reasoning_tok)
        cid = self.store.add_call(sid, purpose, subtask, rep, reasoning_tok)
        call_ids.append(cid)
        self._calls.append({"id": cid, "purpose": purpose, "subtask": subtask, "prompt": rep.prompt_tokens,
                            "completion": rep.completion_tokens, "reasoning": reasoning_tok,
                            "wall": rep.wall_s, "tok_s": rep.tok_s, "finish": rep.finish, "attempts": rep.attempts})
        return rep

    @staticmethod
    def _reasoning_tokens(rep):
        ct = rep.completion_tokens
        if not ct:
            return None
        rc, cc = rep.reasoning_chars, len(rep.content)
        if rc is not None and rc + cc > 0:
            return int(round(ct * rc / (rc + cc)))
        return max(0, ct - int(cc / 3.8))

    # =============================================================== results
    def _answer(self, job, error):
        parts = []
        if job.kind == "long":
            parts = [{"id": c["id"], "task": "notes on document piece", "text": c["notes"], "call_ids": c["call_ids"]}
                     for c in job.chunks if c["done"]]
        else:
            parts = [{"id": s["id"], "task": s["task"], "text": s["text"], "call_ids": s["call_ids"]}
                     for s in job.steps if s.get("done")]
        done_all = (job.status == "done" and job.final is not None)
        if done_all:
            text, complete = job.final.text, job.final.complete
        else:   # paused: expose finished raw parts so nothing is lost
            text = "\n\n".join(f"## {p['id']}: {p['task'][:80]}\n{p['text']}" for p in parts)
            complete = False
        all_ids = list(job.plan_call_ids)
        for s in job.steps:
            all_ids += s.get("call_ids", [])
        for c in job.chunks:
            all_ids += c.get("call_ids", [])
        if job.final:
            all_ids += [i for i in job.final.call_ids if i not in all_ids]
        calls = self._calls
        ptok = sum(c["prompt"] or 0 for c in calls)
        ctok = sum(c["completion"] or 0 for c in calls)
        rtok = sum(c["reasoning"] or 0 for c in calls)
        wall = sum(c["wall"] or 0 for c in calls)
        stats = {"calls": len(calls), "prompt_tokens": ptok, "completion_tokens": ctok,
                 "reasoning_tokens": rtok, "wall_s": round(wall, 1),
                 "tok_s": round(ctok / wall, 1) if wall else None,
                 "max_prompt_tokens": max((c["prompt"] or 0 for c in calls), default=0),
                 "per_call": calls}
        synthesized = job.kind != "simple" and done_all and job.final is not None and \
            job.final.finish != "concat-fallback" and len(job.final.call_ids) > 0 and \
            not (len(job.steps) and job.final.call_ids == (job.steps[-1].get("call_ids") if job.steps else None))
        return Answer(text=text, kind=job.kind, complete=complete and done_all, parts=parts,
                      call_ids=all_ids, notes=job.notes, stats=stats, job=job, error=error,
                      synthesized=synthesized)
