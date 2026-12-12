(function () {
  'use strict';

  var MODE_KEY = 'ps5chat.mode';
  var POLL_MS = 10000;
  var MAX_LEN = 30000;

  var el = {
    statusDot: document.getElementById('status-dot'),
    statusText: document.getElementById('status-text'),
    modelName: document.getElementById('model-name'),
    modeDirect: document.getElementById('mode-direct'),
    modeExtended: document.getElementById('mode-extended'),
    newChat: document.getElementById('new-chat'),
    exportChat: document.getElementById('export-chat'),
    sessions: document.getElementById('sessions'),
    messages: document.getElementById('messages'),
    input: document.getElementById('input'),
    send: document.getElementById('send'),
    stopGen: document.getElementById('stop-gen'),
    hint: document.getElementById('hint'),
    search: document.getElementById('search'),
    searchResults: document.getElementById('search-results'),
    statsLine: document.getElementById('stats-line'),
    exportAll: document.getElementById('export-all'),
    clearChat: document.getElementById('clear-chat'),
    deleteAll: document.getElementById('delete-all'),
    regen: document.getElementById('regen'),
    themeToggle: document.getElementById('theme-toggle'),
    charcount: document.getElementById('charcount'),
    importAll: document.getElementById('import-all'),
    importFile: document.getElementById('import-file')
  };

  var currentSession = null;
  var currentName = '';
  var streaming = false;
  var drafts = {};            // per-session unsent input text
  var lastUserText = null;    // for Regenerate
  var searchTimer = null;
  var lastSessions = [];
  var stickBottom = true;
  var THEME_KEY = 'ps5chat.theme';
  var pollTimer = null;
  var abortCtrl = null;
  var cachedMessages = [];

  function esc(s) {
    return String(s == null ? '' : s);
  }

  function setMode(mode) {
    var direct = mode === 'direct';
    el.modeDirect.setAttribute('aria-pressed', direct ? 'true' : 'false');
    el.modeExtended.setAttribute('aria-pressed', direct ? 'false' : 'true');
    try {
      localStorage.setItem(MODE_KEY, mode);
    } catch (e) { /* ignore */ }
  }

  function getMode() {
    var m = 'direct';
    try {
      m = localStorage.getItem(MODE_KEY) || 'direct';
    } catch (e) { /* ignore */ }
    return m === 'extended' ? 'extended' : 'direct';
  }

  function fmtNum(n) {
    if (n == null || isNaN(n)) return '?';
    return String(n);
  }

  function fmtTokS(v) {
    if (v == null || isNaN(v)) return '?';
    return v.toFixed(1);
  }

  function fmtMeta(usage, tokS, mode) {
    var p = usage && usage.prompt != null ? usage.prompt : null;
    var c = usage && usage.completion != null ? usage.completion : null;
    var r = usage && usage.reasoning != null ? usage.reasoning : null;
    var think = r == null ? '~0' : '~' + r;
    return fmtNum(p) + ' in · ' + fmtNum(c) + ' out · ' + think +
      ' · ' + fmtTokS(tokS) + ' tok/s · ' + (mode || 'direct');
  }

  function relTime(isoStr) {
    if (!isoStr) return '';
    var d = new Date(isoStr);
    if (isNaN(d.getTime())) return '';
    var now = new Date();
    var diff = now.getTime() - d.getTime();
    if (diff < 0) diff = 0;
    var sec = Math.floor(diff / 1000);
    if (sec < 90) return 'now';
    var min = Math.floor(sec / 60);
    if (min < 60) return min + 'm';
    var hr = Math.floor(min / 60);
    if (hr < 24) return hr + 'h';
    var day = Math.floor(hr / 24);
    if (day < 7) return day + 'd';
    var months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    return months[d.getMonth()] + ' ' + d.getDate();
  }

  function clearMessages() {
    el.messages.textContent = '';
    cachedMessages = [];
  }

  function addMsg(role, text) {
    var div = document.createElement('div');
    div.className = 'msg ' + role;
    var body = document.createElement('div');
    body.className = 'body';
    body.textContent = text;
    div.appendChild(body);
    el.messages.appendChild(div);
    el.messages.scrollTop = el.messages.scrollHeight;
    return div;
  }

  function addMeta(div, text) {
    var meta = document.createElement('div');
    meta.className = 'meta';
    meta.textContent = text;
    div.appendChild(meta);
    el.messages.scrollTop = el.messages.scrollHeight;
  }

  function addError(text) {
    var div = document.createElement('div');
    div.className = 'msg error';
    var body = document.createElement('div');
    body.className = 'body';
    body.textContent = text;
    div.appendChild(body);
    el.messages.appendChild(div);
    el.messages.scrollTop = el.messages.scrollHeight;
  }

  function renderMessages(rows) {
    clearMessages();
    stickBottom = true;
    if (!rows || rows.length === 0) {
      var empty = document.createElement('div');
      empty.className = 'empty';
      var t = document.createElement('p');
      t.className = 'empty-title';
      t.textContent = 'ps5chat';
      var s = document.createElement('p');
      s.className = 'empty-sub';
      s.textContent = 'Start a conversation with the local PS5LM model.';
      empty.appendChild(t);
      empty.appendChild(s);
      el.messages.appendChild(empty);
      return;
    }
    cachedMessages = [];
    rows.forEach(function (m) {
      var role = m.role === 'user' ? 'user' : 'assistant';
      var div = addMsg(role, m.content || '');
      if (m.id != null) div.dataset.mid = m.id;
      div.title = m.ts || '';
      if (role === 'assistant') {
        renderMd(div.querySelector('.body'), m.content || '');
        addMeta(div, fmtMeta(m.usage || null, m.tok_s || null, m.mode || 'direct'));
        addCopyBtn(div, function () { return m.content || ''; });
      }
      cachedMessages.push({
        role: m.role || 'user',
        content: m.content || '',
        ts: m.ts || '',
        usage: m.usage || null,
        tok_s: m.tok_s || null,
        mode: m.mode || 'direct'
      });
    });
    for (var i = rows.length - 1; i >= 0; i--) {
      if (rows[i] && rows[i].role === 'user') { lastUserText = rows[i].content || null; break; }
    }
    updateRegen();
  }

  function renderSessions(list) {
    el.sessions.textContent = '';
    lastSessions = list || [];
    (list || []).forEach(function (s) {
      var item = document.createElement('div');
      item.className = 'session-item';

      var btn = document.createElement('button');
      btn.className = 'session-btn';
      btn.type = 'button';

      var nameSpan = document.createElement('span');
      nameSpan.className = 'session-name';
      nameSpan.textContent = s.name || ('Session ' + s.id);
      btn.appendChild(nameSpan);

      var metaSpan = document.createElement('span');
      metaSpan.className = 'session-meta';
      metaSpan.textContent = (s.messages || 0) + ' msgs · ' + relTime(s.created);
      btn.appendChild(metaSpan);

      if (currentSession === s.id) btn.classList.add('active');
      if (s.pinned) { item.classList.add('pinned'); btn.title = 'Pinned'; }
      btn.addEventListener('click', function () {
        selectSession(s.id);
      });
      item.appendChild(btn);

      var pinBtn = document.createElement('button');
      pinBtn.className = 'session-action';
      pinBtn.type = 'button';
      pinBtn.textContent = s.pinned ? '📌' : '⚬';
      pinBtn.title = s.pinned ? 'Unpin' : 'Pin to top';
      pinBtn.setAttribute('aria-label', 'Pin session');
      pinBtn.addEventListener('click', function (e) {
        e.stopPropagation();
        fetch('/api/sessions/' + s.id + '/pin', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ pinned: !s.pinned })
        }).then(function () { refreshSessions(); }).catch(function () {});
      });
      item.appendChild(pinBtn);

      var renameBtn = document.createElement('button');
      renameBtn.className = 'session-action';
      renameBtn.type = 'button';
      renameBtn.textContent = '✎';
      renameBtn.setAttribute('aria-label', 'Rename session');
      renameBtn.addEventListener('click', function (e) {
        e.stopPropagation();
        startRename(item, s);
      });
      item.appendChild(renameBtn);

      var delBtn = document.createElement('button');
      delBtn.className = 'session-action';
      delBtn.type = 'button';
      delBtn.textContent = '✕';
      delBtn.setAttribute('aria-label', 'Delete session');
      delBtn.addEventListener('click', function (e) {
        e.stopPropagation();
        deleteSession(s);
      });
      item.appendChild(delBtn);

      el.sessions.appendChild(item);
    });
  }

  function startRename(item, s) {
    var btn = item.querySelector('.session-btn');
    if (!btn) return;
    var existing = item.querySelector('.rename-input');
    if (existing) return;

    var input = document.createElement('input');
    input.className = 'rename-input';
    input.type = 'text';
    input.value = s.name || '';
    input.maxLength = 80;

    var saved = false;
    function cancel() {
      if (saved) return;
      saved = true;
      input.remove();
      btn.style.display = '';
    }
    function save() {
      if (saved) return;
      saved = true;
      var name = input.value.trim();
      if (name.length < 1 || name.length > 80) {
        el.hint.textContent = 'Name taken or too long (1-80)';
        cancel();
        return;
      }
      fetch('/api/sessions/' + s.id + '/rename', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: name })
      })
        .then(function (r) {
          if (r.status === 400 || r.status === 409) {
            el.hint.textContent = 'Name taken or too long (1-80)';
            cancel();
            return null;
          }
          if (!r.ok) throw new Error('http ' + r.status);
          return r.json();
        })
        .then(function (data) {
          if (data == null) return;
          input.remove();
          refreshSessions();
        })
        .catch(function () {
          el.hint.textContent = 'Rename failed';
          cancel();
        });
    }

    input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') {
        e.preventDefault();
        save();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        cancel();
      }
    });
    input.addEventListener('blur', function () {
      cancel();
    });

    btn.style.display = 'none';
    item.insertBefore(input, btn);
    input.focus();
    input.select();
  }

  function deleteSession(s) {
    var name = s.name || ('Session ' + s.id);
    if (!confirm('Delete chat "' + name + '"? This cannot be undone.')) return;
    fetch('/api/sessions/' + s.id, { method: 'DELETE' })
      .then(function (r) {
        if (!r.ok) {
          return r.json().then(function (j) {
            el.hint.textContent = j.error || 'Delete failed';
          }).catch(function () {
            el.hint.textContent = 'Delete failed';
          });
        }
        return r.json();
      })
      .then(function (data) {
        if (data == null) return;
        if (currentSession === s.id) {
          fetch('/api/sessions')
            .then(function (r) {
              if (!r.ok) throw new Error('http ' + r.status);
              return r.json();
            })
            .then(function (d) {
              var list = d.sessions || [];
              if (list.length > 0) {
                selectSession(list[0].id);
              } else {
                currentSession = null;
                clearMessages();
                var empty = document.createElement('div');
                empty.className = 'empty';
                var t = document.createElement('p');
                t.className = 'empty-title';
                t.textContent = 'ps5chat';
                var sub = document.createElement('p');
                sub.className = 'empty-sub';
                sub.textContent = 'Start a conversation with the local PS5LM model.';
                empty.appendChild(t);
                empty.appendChild(sub);
                el.messages.appendChild(empty);
                el.exportChat.disabled = true;
              }
              refreshSessions();
            })
            .catch(function () {
              el.hint.textContent = 'Could not load sessions';
            });
        } else {
          refreshSessions();
        }
      })
      .catch(function () {
        el.hint.textContent = 'Delete failed';
      });
  }

  function selectSession(id, jumpMid) {
    if (currentSession != null && el.input.value) {
      drafts[currentSession] = el.input.value;
    }
    if (!streaming) el.input.value = (drafts[id] != null ? drafts[id] : '');
    autoGrow();
    currentSession = id;
    el.exportChat.disabled = false;
    fetch('/api/sessions/' + id)
      .then(function (r) {
        if (!r.ok) throw new Error('http ' + r.status);
        return r.json();
      })
      .then(function (data) {
        currentName = data.name || '';
        renderMessages(data.messages || []);
        renderSessionsMark();
        if (jumpMid != null) flashMessage(jumpMid);
      })
      .catch(function () { /* ignore */ });
  }

  function renderSessionsMark() {
    fetch('/api/sessions')
      .then(function (r) {
        if (!r.ok) throw new Error('http ' + r.status);
        return r.json();
      })
      .then(function (data) {
        renderSessions(data.sessions || []);
      })
      .catch(function () { /* ignore */ });
  }

  function refreshSessions() {
    fetch('/api/sessions')
      .then(function (r) {
        if (!r.ok) throw new Error('http ' + r.status);
        return r.json();
      })
      .then(function (data) {
        renderSessions(data.sessions || []);
        refreshStats();
      })
      .catch(function () { /* ignore */ });
  }

  function newChat() {
    fetch('/api/sessions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({})
    })
      .then(function (r) {
        if (!r.ok) throw new Error('http ' + r.status);
        return r.json();
      })
      .then(function (data) {
        currentSession = data.id;
        currentName = '';
        el.exportChat.disabled = false;
        lastUserText = null;
        updateRegen();
        clearMessages();
        var empty = document.createElement('div');
        empty.className = 'empty';
        var t = document.createElement('p');
        t.className = 'empty-title';
        t.textContent = 'ps5chat';
        var s = document.createElement('p');
        s.className = 'empty-sub';
        s.textContent = 'Start a conversation with the local PS5LM model.';
        empty.appendChild(t);
        empty.appendChild(s);
        el.messages.appendChild(empty);
        refreshSessions();
      })
      .catch(function () {
        el.hint.textContent = 'Failed to create session';
      });
  }

  function setBusy(b) {
    streaming = b;
    document.body.classList.toggle('busy', b);
    el.input.disabled = b;
    el.send.disabled = b;
    updateRegen();
    if (b) {
      el.hint.textContent = 'Waiting for PS5…';
    } else {
      el.hint.textContent = '';
    }
  }

  function deriveTitle(text, sessionId) {
    var s = String(text || '').replace(/\s+/g, ' ').trim();
    if (!s) return null;
    var cut = null;
    var sentEnd = -1;
    for (var i = 0; i < s.length; i++) {
      var ch = s.charAt(i);
      if (ch === '.' || ch === '!' || ch === '?') {
        sentEnd = i;
        break;
      }
    }
    if (sentEnd >= 0 && sentEnd < s.length) {
      cut = s.slice(0, sentEnd + 1);
    } else {
      if (s.length > 48) {
        cut = s.slice(0, 48) + '…';
      } else {
        cut = s;
      }
    }
    return cut;
  }

  function autoTitle(sessionId, firstUserText) {
    fetch('/api/sessions/' + sessionId)
      .then(function (r) {
        if (!r.ok) throw new Error('http ' + r.status);
        return r.json();
      })
      .then(function (data) {
        var name = data.name || '';
        if (name.indexOf('web-') !== 0) return;
        var title = deriveTitle(firstUserText, sessionId);
        if (!title) return;
        fetch('/api/sessions/' + sessionId + '/rename', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: title })
        })
          .then(function (r) {
            if (r.status === 409) {
              return fetch('/api/sessions/' + sessionId + '/rename', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name: title + ' #' + sessionId })
              }).then(function (r2) {
                if (r2.ok) refreshSessions();
              });
            }
            if (r.ok) refreshSessions();
          })
          .catch(function () { /* ignore */ });
      })
      .catch(function () { /* ignore */ });
  }

  function scrollStick() {
    if (stickBottom) el.messages.scrollTop = el.messages.scrollHeight;
  }

  function inlineInto(parent, text) {
    var re = /(`[^`]+`|\*\*[^*]+\*\*)/g, last = 0, mm;
    while ((mm = re.exec(text))) {
      if (mm.index > last) parent.appendChild(document.createTextNode(text.slice(last, mm.index)));
      var tok = mm[0];
      var sp = document.createElement('span');
      if (tok.charAt(0) === '`') { sp.className = 'ic'; sp.textContent = tok.slice(1, -1); }
      else { sp.className = 'b'; sp.textContent = tok.slice(2, -2); }
      parent.appendChild(sp);
      last = mm.index + tok.length;
    }
    if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
  }

  function renderMd(container, text) {
    container.textContent = '';
    container.classList.add('md');
    var inFence = false, codeLines = null;
    String(text == null ? '' : text).split('\n').forEach(function (line) {
      if (/^```/.test(line.trim())) {
        if (inFence) {
          var pre = document.createElement('pre');
          pre.className = 'code';
          pre.textContent = codeLines.join('\n');
          container.appendChild(pre);
          codeLines = null; inFence = false;
        } else { inFence = true; codeLines = []; }
        return;
      }
      if (inFence) { codeLines.push(line); return; }
      var div = document.createElement('div');
      div.className = 'ln';
      var m = line.match(/^(\s*)([-*\u2022]|\d+\.)\s+/);
      if (m) {
        var b = document.createElement('span');
        b.className = 'bullet';
        b.textContent = m[2] + ' ';
        div.appendChild(b);
        line = line.slice(m[0].length);
      }
      inlineInto(div, line);
      container.appendChild(div);
    });
    if (inFence && codeLines) {
      var pre2 = document.createElement('pre');
      pre2.className = 'code';
      pre2.textContent = codeLines.join('\n');
      container.appendChild(pre2);
    }
  }

  function addCopyBtn(div, getText) {
    var cp = document.createElement('button');
    cp.className = 'copy-btn';
    cp.type = 'button';
    cp.textContent = '⧉';
    cp.title = 'Copy message';
    cp.setAttribute('aria-label', 'Copy message');
    cp.addEventListener('click', function (e) {
      e.stopPropagation();
      copyText(getText());
    });
    div.appendChild(cp);
    return cp;
  }

  function copyText(t) {
    function ok() {
      el.hint.textContent = 'Copied';
      setTimeout(function () { if (!streaming) el.hint.textContent = ''; }, 1500);
    }
    function fallback() {
      var ta = document.createElement('textarea');
      ta.value = t;
      document.body.appendChild(ta);
      if (typeof document.execCommand === 'function' && ta.select) {
        ta.select();
        try { document.execCommand('copy'); } catch (e) { /* ignore */ }
      }
      document.body.removeChild(ta);
      ok();
    }
    if (typeof navigator !== 'undefined' && navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(t).then(ok, fallback);
    } else {
      fallback();
    }
  }

  function findMsgDiv(mid) {
    var kids = el.messages.children || [];
    for (var i = 0; i < kids.length; i++) {
      if (kids[i].dataset && String(kids[i].dataset.mid) === String(mid)) return kids[i];
    }
    return null;
  }

  function flashMessage(mid) {
    var d = findMsgDiv(mid);
    if (!d) return;
    d.classList.add('flash');
    if (typeof d.scrollIntoView === 'function') d.scrollIntoView({ block: 'center' });
    setTimeout(function () { d.classList.remove('flash'); }, 2500);
  }

  function autoGrow() {
    if (!el.input || typeof el.input.scrollHeight !== 'number') return;
    el.input.style.height = 'auto';
    el.input.style.height = Math.min(200, el.input.scrollHeight + 2) + 'px';
  }

  function runSearch(q) {
    fetch('/api/search?q=' + encodeURIComponent(q))
      .then(function (r) {
        if (!r.ok) throw new Error('http ' + r.status);
        return r.json();
      })
      .then(function (data) {
        var list = data.results || [];
        el.searchResults.textContent = '';
        el.searchResults.hidden = false;
        el.sessions.hidden = true;
        if (!list.length) {
          var none = document.createElement('div');
          none.className = 'res none';
          none.textContent = 'no matches';
          el.searchResults.appendChild(none);
          return;
        }
        list.forEach(function (res) {
          var d = document.createElement('div');
          d.className = 'res';
          var t = document.createElement('div');
          t.className = 'res-title';
          t.textContent = res.session_name + ' · ' + res.role;
          var sn = document.createElement('div');
          sn.className = 'res-snippet';
          sn.textContent = res.snippet;
          d.appendChild(t);
          d.appendChild(sn);
          d.addEventListener('click', function () {
            el.input.value = '';
            el.hint.textContent = '';
            selectSession(res.session_id, res.msg_id);
          });
          el.searchResults.appendChild(d);
        });
      })
      .catch(function () { /* ignore */ });
  }

  function clearSearch() {
    el.search.value = '';
    el.searchResults.hidden = true;
    el.searchResults.textContent = '';
    el.sessions.hidden = false;
  }

  function refreshStats() {
    fetch('/api/stats')
      .then(function (r) { if (!r.ok) throw new Error('http ' + r.status); return r.json(); })
      .then(function (d) {
        var bits = [(d.sessions || 0) + ' chats', (d.messages || 0) + ' msgs',
                    (d.calls || 0) + ' calls'];
        if (d.avg_tok_s != null) bits.push('~' + d.avg_tok_s + ' tok/s');
        el.statsLine.textContent = bits.join(' · ');
      })
      .catch(function () { el.statsLine.textContent = ''; });
  }

  function downloadText(filename, text, mime) {
    var blob = new Blob([text], { type: mime || 'application/octet-stream' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.download = filename;
    a.href = url;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }

  function exportAll() {
    fetch('/api/export')
      .then(function (r) { if (!r.ok) throw new Error('http ' + r.status); return r.json(); })
      .then(function (data) {
        var ts = localTs().replace(/[:T]/g, '-');
        downloadText('ps5chat-backup-' + ts + '.json', JSON.stringify(data, null, 1), 'application/json');
        el.hint.textContent = 'Backup downloaded';
      })
      .catch(function () { el.hint.textContent = 'Export failed'; });
  }

  function importBackup() {
    var file = el.importFile.files && el.importFile.files[0];
    if (!file) return;
    var reader = new FileReader();
    reader.onload = function () {
      var data;
      try { data = JSON.parse(String(reader.result)); }
      catch (e) { el.hint.textContent = 'Not a valid JSON backup'; return; }
      fetch('/api/import', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data)
      })
        .then(function (r) {
          return r.json().then(function (j) { return { ok: r.ok, j: j }; });
        })
        .then(function (res) {
          if (!res.ok) { el.hint.textContent = (res.j && res.j.error) || 'Import failed'; return; }
          el.hint.textContent = 'Imported ' + (res.j.imported || 0) + ' chats';
          el.importFile.value = '';
          refreshSessions();
        })
        .catch(function () { el.hint.textContent = 'Import failed'; });
    };
    reader.readAsText(file);
  }

  function clearCurrentChat() {
    if (currentSession == null) { el.hint.textContent = 'No chat open'; return; }
    var name = currentName || ('chat ' + currentSession);
    if (!confirm('Clear all messages of "' + name + '"? The chat itself stays.')) return;
    fetch('/api/sessions/' + currentSession + '/clear', { method: 'POST' })
      .then(function (r) {
        if (!r.ok) throw new Error('http ' + r.status);
        return r.json();
      })
      .then(function () {
        delete drafts[currentSession];
        selectSession(currentSession);
        refreshSessions();
      })
      .catch(function () { el.hint.textContent = 'Clear failed'; });
  }

  function deleteAllChats() {
    if (!confirm('Delete ALL chats? This cannot be undone.')) return;
    if (!confirm('Really sure? Everything goes away.')) return;
    fetch('/api/sessions/delete-all', { method: 'POST' })
      .then(function (r) {
        if (!r.ok) throw new Error('http ' + r.status);
        return r.json();
      })
      .then(function () {
        currentSession = null;
        currentName = '';
        lastUserText = null;
        drafts = {};
        updateRegen();
        clearMessages();
        clearSearch();
        refreshSessions();
      })
      .catch(function () { el.hint.textContent = 'Delete-all failed'; });
  }

  function updateCharcount() {
    var n = (el.input.value || '').length;
    el.charcount.textContent = n > 20000 ? (Math.round(n / 100) / 10) + 'k / 30k' : '';
  }

  function updateRegen() {
    if (!el.regen) return;
    el.regen.disabled = streaming || !lastUserText || currentSession == null;
  }

  function exportChat() {
    if (currentSession == null || !cachedMessages.length) return;
    var name = currentName || ('chat-' + currentSession);
    var lines = ['# ' + name, ''];
    cachedMessages.forEach(function (m) {
      lines.push('## ' + m.role + ' \u2014 ' + (m.ts || ''));
      lines.push(m.content || '');
      if (m.role === 'assistant' && m.usage) {
        lines.push('> _' + (m.usage.prompt || 0) + ' in \u00b7 ' + (m.usage.completion || 0) + ' out\u00b7 ' +
          '~' + (m.usage.reasoning || 0) + ' \u00b7 ' +
          (m.tok_s != null ? Number(m.tok_s).toFixed(1) : '?') + ' tok/s \u00b7 ' + (m.mode || 'direct') + '_');
      }
      lines.push('');
    });
    downloadText(String(name).replace(/[^A-Za-z0-9._-]+/g, '_').slice(0, 80) + '.md',
      lines.join('\n'), 'text/markdown');
  }

  function stopGen() {
    var wasStreaming = streaming;
    fetch('/api/chat/stop', { method: 'POST' }).catch(function () { /* ignore */ });
    if (abortCtrl) { abortCtrl.abort(); abortCtrl = null; }
    setBusy(false);
    if (wasStreaming) {
      el.hint.textContent = 'Stopped — the partial answer is discarded, nothing was saved.';
      setTimeout(function () {
        refreshSessions();
        if (currentSession != null) selectSession(currentSession);
      }, 1500);
    }
  }

  function localTs() {
    var d = new Date();
    function p(n) { return (n < 10 ? '0' : '') + n; }
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) +
      'T' + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }

  function send() {
    var text = el.input.value.trim();
    if (!text || streaming) return;
    if (text.length > MAX_LEN) {
      el.hint.textContent = 'Message too long (max ' + MAX_LEN + ')';
      return;
    }
    if (currentSession == null) {
      fetch('/api/sessions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({})
      })
        .then(function (r) {
          if (!r.ok) throw new Error('http ' + r.status);
          return r.json();
        })
        .then(function (data) {
          currentSession = data.id;
          currentName = '';
          el.exportChat.disabled = false;
          doSend(text, data.id);
        })
        .catch(function () {
          el.hint.textContent = 'Failed to create session';
        });
      return;
    }
    doSend(text, currentSession);
  }

  function doSend(text, sessionId) {
    el.input.value = '';
    setBusy(true);
    var empty = el.messages.querySelector('.empty');
    if (empty) el.messages.removeChild(empty);

    var ts = localTs();
    lastUserText = text;
    updateRegen();
    var userDiv = addMsg('user', text);
    userDiv.title = ts;
    cachedMessages.push({ role: 'user', content: text, ts: ts });
    var assistantDiv = addMsg('assistant', '');
    var bodyEl = assistantDiv.querySelector('.body');

    abortCtrl = new AbortController();
    fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session: sessionId, text: text, mode: getMode() }),
      signal: abortCtrl.signal
    }).then(function (resp) {
      if (!resp.ok) {
        return resp.json().then(function (j) {
          throw new Error(j.error || 'http ' + resp.status);
        });
      }
      var reader = resp.body.getReader();
      var decoder = new TextDecoder('utf-8');
      var buffer = '';
      var done = false;
      var aborted = false;

      function processEvent(payload) {
        var obj;
        try { obj = JSON.parse(payload); } catch (e) { return; }
        if (obj.delta != null) {
          bodyEl.textContent += obj.delta;
          scrollStick();
        } else if (obj.status != null) {
          el.hint.textContent = obj.status;
        } else if (obj.error != null) {
          addError(obj.error);
          setBusy(false);
        } else if (obj.done) {
          done = true;
          if (!bodyEl.textContent && obj.text) {
            bodyEl.textContent = obj.text;         // extended w/o deltas
          }
          renderMd(bodyEl, bodyEl.textContent);
          addMeta(assistantDiv, fmtMeta(obj.usage || null, obj.tok_s || null, obj.mode || getMode()));
          addCopyBtn(assistantDiv, function () { return bodyEl.textContent; });
          cachedMessages.push({
            role: 'assistant', content: bodyEl.textContent, ts: localTs(),
            usage: obj.usage || null, tok_s: obj.tok_s || null, mode: obj.mode || getMode()
          });
          setBusy(false);
          refreshSessions();
          autoTitle(sessionId, text);
        }
      }

      function pump() {
        return reader.read().then(function (result) {
          if (result.done) {
            if (buffer.indexOf('data: ') === 0) processEvent(buffer.slice(6));
            if (!done && !aborted) setBusy(false);
            return;
          }
          buffer += decoder.decode(result.value, { stream: true });
          var parts = buffer.split('\n\n');
          buffer = parts.pop();
          parts.forEach(function (chunk) {
            chunk.split('\n').forEach(function (line) {
              if (line.indexOf('data: ') === 0) processEvent(line.slice(6));
            });
          });
          return pump();
        });
      }
      return pump().catch(function (err) {
        if (err && err.name === 'AbortError') { aborted = true; return; }
        if (!done) setBusy(false);
      });
    }).catch(function (err) {
      if (err && err.name === 'AbortError') return;   // stopGen handles the hint
      addError(err && err.message ? err.message : 'Network error');
      setBusy(false);
    }).then(function () { abortCtrl = null; });
  }

  function pollStatus() {
    fetch('/api/status')
      .then(function (r) {
        if (!r.ok) throw new Error('http ' + r.status);
        return r.json();
      })
      .then(function (data) {
        var state = data.ps5 || 'down';
        el.statusDot.className = 'dot ' + state;
        el.statusText.textContent = state;
        if (data.model) {
          el.modelName.textContent = data.model +
            (data.last_tok_s != null ? ' · ' + fmtTokS(data.last_tok_s) + ' tok/s' : '');
        }
      })
      .catch(function () {
        el.statusDot.className = 'dot down';
        el.statusText.textContent = 'down';
      });
  }

  function applyTheme(t) {
    document.body.classList.toggle('light', t === 'light');
    try { localStorage.setItem(THEME_KEY, t); } catch (e) { /* ignore */ }
  }
  function getTheme() {
    var t = 'dark';
    try { t = localStorage.getItem(THEME_KEY) || 'dark'; } catch (e) { /* ignore */ }
    return t === 'light' ? 'light' : 'dark';
  }

  function init() {
    setMode(getMode());
    applyTheme(getTheme());
    el.themeToggle.addEventListener('click', function () {
      applyTheme(getTheme() === 'light' ? 'dark' : 'light');
    });
    el.newChat.addEventListener('click', newChat);
    el.send.addEventListener('click', send);
    el.stopGen.addEventListener('click', stopGen);
    el.exportChat.addEventListener('click', exportChat);
    el.input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        send();
      }
    });
    el.modeDirect.addEventListener('click', function () {
      setMode('direct');
      if (!streaming) el.hint.textContent = '';
    });
    el.modeExtended.addEventListener('click', function () {
      setMode('extended');
      if (!streaming) {
        el.hint.textContent = 'Extended is for long multi-part inputs; Direct is best for normal chats.';
      }
    });

    // QoL: regenerate / footer actions
    el.regen.addEventListener('click', function () {
      if (lastUserText && !streaming && currentSession != null) doSend(lastUserText, currentSession);
    });
    el.exportAll.addEventListener('click', exportAll);
    el.importAll.addEventListener('click', function () { el.importFile.click(); });
    el.importFile.addEventListener('change', importBackup);
    el.clearChat.addEventListener('click', clearCurrentChat);
    el.deleteAll.addEventListener('click', deleteAllChats);

    // QoL: search with 250 ms debounce
    el.search.addEventListener('input', function () {
      var q = el.search.value.trim();
      if (searchTimer) clearTimeout(searchTimer);
      if (!q) { clearSearch(); return; }
      searchTimer = setTimeout(function () { runSearch(q); }, 250);
    });
    el.search.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { clearSearch(); el.search.blur(); }
    });

    // QoL: per-session draft + auto-grow
    el.input.addEventListener('input', function () {
      if (currentSession != null) drafts[currentSession] = el.input.value;
      autoGrow();
      updateCharcount();
    });
    el.messages.addEventListener('scroll', function () {
      stickBottom = (el.messages.scrollHeight - el.messages.scrollTop -
        el.messages.clientHeight) < 80;
    });

    // QoL: keyboard shortcuts
    document.addEventListener('keydown', function (e) {
      var mod = e.ctrlKey || e.metaKey;
      if (mod && (e.key === 'k' || e.key === 'K')) {
        e.preventDefault();
        el.search.focus();
        if (el.search.select) el.search.select();
      } else if (e.altKey && (e.key === 'n' || e.key === 'N')) {
        e.preventDefault();
        newChat();
      } else if (e.altKey && (e.key === 's' || e.key === 'S')) {
        e.preventDefault();
        if (streaming) stopGen();
      } else if (e.altKey && (e.key === 'e' || e.key === 'E')) {
        e.preventDefault();
        exportChat();
      } else if (e.altKey && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
        if (streaming || lastSessions.length < 2) return;
        e.preventDefault();
        var idx = -1;
        lastSessions.forEach(function (x, i) { if (x.id === currentSession) idx = i; });
        var n = e.key === 'ArrowDown' ? idx + 1 : idx - 1;
        if (n < 0) n = lastSessions.length - 1;
        if (n >= lastSessions.length) n = 0;
        selectSession(lastSessions[n].id);
      }
    });

    // QoL: drop a .txt/.md file to insert it into the composer
    document.addEventListener('dragover', function (e) {
      if (e.preventDefault) e.preventDefault();
      document.body.classList.add('dragging');
    });
    document.addEventListener('dragleave', function (e) {
      if (e.relatedTarget === null) document.body.classList.remove('dragging');
    });
    document.addEventListener('drop', function (e) {
      if (e.preventDefault) e.preventDefault();
      document.body.classList.remove('dragging');
      var files = e.dataTransfer && e.dataTransfer.files;
      if (!files || !files.length) return;
      var file = files[0];
      if (!/\.(txt|md|markdown|log|csv|json)$/i.test(file.name)) {
        el.hint.textContent = 'Unsupported file type';
        return;
      }
      var reader = new FileReader();
      reader.onload = function () {
        var text = String(reader.result || '');
        if (text.length > MAX_LEN) {
          el.hint.textContent = 'File too large (' + text.length + ' chars, max ' + MAX_LEN + ')';
          return;
        }
        el.input.value = (el.input.value ? el.input.value + '\n\n' : '') +
          '--- ' + file.name + ' ---\n' + text;
        if (currentSession != null) drafts[currentSession] = el.input.value;
        autoGrow();
        el.input.focus();
      };
      reader.readAsText(file);
    });

    refreshSessions();
    refreshStats();
    pollStatus();
    pollTimer = setInterval(pollStatus, POLL_MS);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
