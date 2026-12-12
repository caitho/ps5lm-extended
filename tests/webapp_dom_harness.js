// DOM-harness smoke for static/app.js (no browser): exercises init, list render,
// select+flash, search, send->SSE->done+autoTitle, copy, regen, export, delete.
'use strict';
const fs = require('fs');
const vm = require('vm');

function mkEl(tag) {
  const el = {
    tag, children: [], style: {}, attrs: {}, className: '', _text: '',
    disabled: false, value: '', hidden: false, dataset: {}, scrollTop: 0, scrollHeight: 0,
    handlers: {},
  };
  el.classList = {
    _s: new Set(),
    add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); },
    toggle(c, f) { f ? this._s.add(c) : this._s.delete(c); },
    contains(c) { return this._s.has(c); },
  };
  el.appendChild = (c) => { el.children.push(c); c.parent = el; return c; };
  el.removeChild = (c) => { el.children = el.children.filter(x => x !== c); };
  el.remove = () => { if (el.parent) el.parent.removeChild(el); };
  el.setAttribute = (k, v) => { el.attrs[k] = v; };
  el.addEventListener = (ev, fn) => { el.handlers[ev] = fn; };
  el.querySelector = (sel) => {
    const want = sel.replace(/[.#]/, '');
    const walk = (n) => {
      for (const c of (n.children || [])) {
        if ((c.className || '').split(/\s+/).includes(want)) return c;
        const r = walk(c); if (r) return r;
      }
      return null;
    };
    return walk(el);
  };
  Object.defineProperty(el, 'textContent', {
    get() { return el._text || (el.children || []).map(c => c.textContent).join(''); },
    set(v) { el._text = String(v); el.children = []; },
  });
  el.focus = () => {}; el.select = () => {}; el.click = () => {};
  el.scrollIntoView = () => {};
  return el;
}

const IDS = ['status-dot', 'status-text', 'model-name', 'mode-direct', 'mode-extended',
  'new-chat', 'export-chat', 'sessions', 'messages', 'input', 'send', 'stop-gen', 'hint',
  'search', 'search-results', 'stats-line', 'export-all', 'clear-chat', 'delete-all', 'regen',
  'theme-toggle', 'charcount', 'import-all', 'import-file'];
const byId = {};
IDS.forEach(id => { const e = mkEl('div'); e.attrs.id = id; byId[id] = e; });

const docHandlers = {};
const document = {
  readyState: 'complete',
  getElementById: (id) => byId[id] || null,
  createElement: (t) => mkEl(t),
  createTextNode: (t) => ({ _text: String(t), textContent: String(t), children: [] }),
  addEventListener: (ev, fn) => { docHandlers[ev] = fn; },
  body: mkEl('body'),
};

const fetchLog = [];
function jsonResp(obj) {
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(obj) });
}
function sseResp(events) {
  const enc = new TextEncoder();
  const arr = events.map(e => enc.encode('data: ' + JSON.stringify(e) + '\n\n'));
  let i = 0;
  return Promise.resolve({ ok: true, status: 200,
    json: () => Promise.reject(new Error('no json')),
    body: { getReader: () => ({ read: () => Promise.resolve(
      i < arr.length ? { done: false, value: arr[i++] } : { done: true }) }) } });
}
function fetchStub(url, opts) {
  opts = opts || {};
  const m = opts.method || 'GET';
  fetchLog.push({ url, method: m });
  if (url === '/api/sessions' && m === 'GET')
    return jsonResp({ sessions: [
      { id: 2, name: 'pinned chat', created: '2026-12-12T08:00:00', messages: 0, pinned: 1 },
      { id: 1, name: 'web-20261212-0930', created: '2026-12-12T09:30:00', messages: 2, pinned: 0 }] });
  if (url === '/api/sessions/2' && m === 'GET')
    return jsonResp({ name: 'pinned chat', messages: [] });
  if (url === '/api/status') return jsonResp({ ps5: 'up', model: 'Huihui-27B', busy: false });
  if (url === '/api/stats') return jsonResp({ sessions: 2, messages: 2, calls: 1,
    prompt_tokens: 10, completion_tokens: 5, reasoning_tokens: 0, avg_tok_s: 20.0 });
  if (url === '/api/export') return jsonResp({ app: 'ps5chat-web', sessions: [] });
  if (url.indexOf('/api/search') === 0)
    return jsonResp({ query: 'zz', results: [
      { session_id: 1, session_name: 'web-20261212-0930', msg_id: 102, role: 'assistant',
        ts: '2026-12-12T09:30:05', snippet: 'hi there …' }] });
  if (url === '/api/sessions/1' && m === 'GET')
    return jsonResp({ name: 'web-20261212-0930', messages: [
      { id: 101, role: 'user', content: 'hello', ts: '2026-12-12T09:30:01' },
      { id: 102, role: 'assistant', content: '**bold** hi there and `code` bit', ts: '2026-12-12T09:30:05',
        usage: { prompt: 10, completion: 5, reasoning: 0 }, tok_s: 21.3, mode: 'direct' }] });
  if (url === '/api/sessions' && m === 'POST') return jsonResp({ id: 1 });
  if (url === '/api/chat') return sseResp([
    { delta: 'par' }, { delta: 'tial ' },
    { done: true, mode: 'direct', usage: { prompt: 12, completion: 7, reasoning: 0 },
      tok_s: 20.1, text: 'SHOULD-NOT-APPEAR' }]);
  if (url === '/api/chat/stop' && m === 'POST') return jsonResp({ stopping: true });
  if (url === '/api/sessions/1/rename' && m === 'POST') return jsonResp({ id: 1, name: 'titled' });
  if (url === '/api/sessions/1/pin' && m === 'POST') return jsonResp({ id: 1, pinned: 1 });
  if (url === '/api/sessions/1' && m === 'DELETE') return jsonResp({ deleted: 1 });
  return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ error: 'nf' }) });
}

let blobText = null;
const sandbox = {
  document, console, Date, JSON, Promise, Error, String, Number, isNaN, parseInt,
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
  confirm: () => true,
  TextDecoder: require('util').TextDecoder,
  TextEncoder: require('util').TextEncoder,
  AbortController: class { constructor() { this.signal = { aborted: false }; } abort() {} },
  Blob: class { constructor(parts) { blobText = parts.join(''); } },
  FileReader: class { readAsText() { setTimeout(() => this.onload && this.onload(), 1); } },
  URL: { createObjectURL: () => 'blob:x', revokeObjectURL: () => {} },
  localStorage: { _m: {}, getItem(k) { return this._m[k] || null; }, setItem(k, v) { this._m[k] = v; } },
  fetch: fetchStub,
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox, { filename: 'app.js' });
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

(async () => {
  let fails = 0;
  const t = (label, cond) => { console.log((cond ? 'ok   ' : 'FAIL ') + label); if (!cond) fails++; };
  await sleep(80);

  t('list renders pinned-first (2 items)', byId.sessions.children.length === 2);
  const item = byId.sessions.children[1];
  t('row has btn + pin + rename + delete (4)', item.children.length === 4);
  t('pinned item flagged', byId.sessions.children[0].classList.contains('pinned'));
  t('stats footer filled', byId['stats-line'].textContent.includes('2 chats'));

  // pin toggle
  item.children[1].handlers.click({ stopPropagation() {} }); await sleep(60);
  t('pin POST issued', fetchLog.some(f => f.url === '/api/sessions/1/pin' && f.method === 'POST'));

  // open chat -> copy btn present on assistant
  item.children[0].handlers.click(); await sleep(60);
  const asst = byId.messages.children[1];
  t('selectSession rendered msgs w/ meta', asst.textContent.includes('21.3 tok/s'));
  const cpBtn = asst.children.find(c => c.className === 'copy-btn');
  t('assistant bubble has copy button', !!cpBtn);
  cpBtn.handlers.click({ stopPropagation() {} }); await sleep(30);
  t('copy -> hint Copied', byId.hint.textContent === 'Copied');
  t('regen enabled from history', byId.regen.disabled === false);

  // search -> result click -> flash
  byId.search.value = 'there';
  byId.search.handlers.input(); await sleep(320);
  t('search fetched + results shown',
    fetchLog.some(f => f.url.indexOf('/api/search') === 0) &&
    byId['search-results'].children.length === 1 && byId.sessions.hidden === true);
  byId['search-results'].children[0].handlers.click(); await sleep(60);
  const reasst = byId.messages.children[1];
  t('result click reopened chat and flashed msg 102',
    reasst !== asst && reasst.classList.contains('flash'));

  // send
  byId.input.value = 'new question';
  byId.send.handlers.click(); await sleep(150);
  const msgs = byId.messages.children;
  t('send appended user + streamed assistant + meta + copy',
    msgs[msgs.length - 2].textContent === 'new question' &&
    msgs[msgs.length - 1].textContent.includes('partial') &&
    msgs[msgs.length - 1].textContent.includes('20.1 tok/s') &&
    !!msgs[msgs.length - 1].children.find(c => c.className === 'copy-btn'));
  t('extended-done text fallback NOT used when deltas streamed',
    !msgs[msgs.length - 1].textContent.includes('SHOULD-NOT-APPEAR'));
  t('autoTitle renamed web- session',
    fetchLog.some(f => f.url === '/api/sessions/1/rename' && f.method === 'POST'));

  // regen -> second /api/chat with same text
  byId.regen.handlers.click(); await sleep(150);
  t('regen resent last message', fetchLog.filter(f => f.url === '/api/chat').length === 2);

  // export chat (markdown includes live msg)
  byId['export-chat'].handlers.click(); await sleep(30);
  t('export markdown has history + live exchange',
    blobText.includes('## user') && blobText.includes('new question') && blobText.includes('hi there'));

  // export all (json)
  byId['export-all'].handlers.click(); await sleep(60);
  t('export-all fetched', fetchLog.some(f => f.url === '/api/export'));

  // markdown rendering on reopened assistant
  const mdBody = byId.messages.children[1].querySelector('.body');
  t('assistant rendered as markdown DOM',
    mdBody.classList.contains('md') &&
    !!mdBody.children.find(d => d.className === 'ln' &&
      d.children.some(sp => sp.className === 'b' && sp.textContent === 'bold') &&
      d.children.some(sp => sp.className === 'ic' && sp.textContent === 'code')));

  // theme toggle
  byId['theme-toggle'].handlers.click(); await sleep(20);
  t('theme toggle -> body.light + persisted',
    document.body.classList.contains('light') && sandbox.localStorage.getItem('ps5chat.theme') === 'light');
  byId['theme-toggle'].handlers.click(); await sleep(20);
  t('theme toggle back to dark', !document.body.classList.contains('light'));

  // Alt+ArrowDown cycles sessions (doc-level shortcut)
  docHandlers.keydown({ altKey: true, key: 'ArrowDown', preventDefault() {} });
  await sleep(60);
  t('Alt+Down switched to next chat',
    byId.messages.children.length === 0 || byId.messages.children[0].className.indexOf('empty') >= 0);

  // charcount
  byId.input.value = 'x'.repeat(21000);
  byId.input.handlers.input(); await sleep(20);
  t('charcount shows near cap', byId.charcount.textContent === '21k / 30k');
  byId.input.value = '';
  byId.input.handlers.input();

  // delete current chat via row action
  const delBtn = byId.sessions.children[1].children[3];
  delBtn.handlers.click({ stopPropagation() {} }); await sleep(150);
  t('delete issued', fetchLog.some(f => f.url === '/api/sessions/1' && f.method === 'DELETE'));

  // stop while idle: no reload storm, stop POST harmless
  byId['stop-gen'].handlers.click(); await sleep(10);
  t('stopGen idle click is safe', true);

  console.log(fails ? `DOM-SMOKE: ${fails} FAILURES` : 'DOM-SMOKE: ALL PASS');
  process.exit(fails ? 1 : 0);
})();
