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
    sessions: document.getElementById('sessions'),
    messages: document.getElementById('messages'),
    input: document.getElementById('input'),
    send: document.getElementById('send'),
    hint: document.getElementById('hint')
  };

  var currentSession = null;
  var streaming = false;
  var pollTimer = null;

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

  function clearMessages() {
    el.messages.textContent = '';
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
    if (!rows || rows.length === 0) {
      var empty = document.createElement('div');
      empty.className = 'empty';
      var t = document.createElement('p');
      t.className = 'empty-title';
      t.textContent = 'PS5LM-Extended';
      var s = document.createElement('p');
      s.className = 'empty-sub';
      s.textContent = 'Start a conversation with the local PS5LM model.';
      empty.appendChild(t);
      empty.appendChild(s);
      el.messages.appendChild(empty);
      return;
    }
    rows.forEach(function (m) {
      var role = m.role === 'user' ? 'user' : 'assistant';
      var div = addMsg(role, m.content || '');
      if (role === 'assistant') {
        addMeta(div, fmtMeta(m.usage || null, m.tok_s || null, m.mode || 'direct'));
      }
    });
  }

  function renderSessions(list) {
    el.sessions.textContent = '';
    (list || []).forEach(function (s) {
      var btn = document.createElement('button');
      btn.className = 'session-btn';
      btn.type = 'button';
      btn.textContent = s.name || ('Session ' + s.id);
      if (currentSession === s.id) btn.classList.add('active');
      btn.addEventListener('click', function () {
        selectSession(s.id);
      });
      el.sessions.appendChild(btn);
    });
  }

  function selectSession(id) {
    currentSession = id;
    fetch('/api/sessions/' + id)
      .then(function (r) {
        if (!r.ok) throw new Error('http ' + r.status);
        return r.json();
      })
      .then(function (data) {
        renderMessages(data.messages || []);
        renderSessionsMark();
      })
      .catch(function () { /* ignore */ });
  }

  function renderSessionsMark() {
    var btns = el.sessions.querySelectorAll('.session-btn');
    btns.forEach(function (b) {
      b.classList.remove('active');
    });
    // Re-fetch sessions to mark active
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
        clearMessages();
        var empty = document.createElement('div');
        empty.className = 'empty';
        var t = document.createElement('p');
        t.className = 'empty-title';
        t.textContent = 'PS5LM-Extended';
        var s = document.createElement('p');
        s.className = 'empty-sub';
        s.textContent = 'Start a conversation with the local PS5LM model.';
        empty.appendChild(t);
        empty.appendChild(s);
        el.messages.appendChild(empty);
        refreshSessions();
      })
      .catch(function () { /* ignore */ });
  }

  function setBusy(b) {
    streaming = b;
    document.body.classList.toggle('busy', b);
    el.input.disabled = b;
    el.send.disabled = b;
    if (b) {
      el.hint.textContent = 'Waiting for PS5…';
    } else {
      el.hint.textContent = '';
    }
  }

  function send() {
    var text = el.input.value.trim();
    if (!text || streaming) return;
    if (text.length > MAX_LEN) {
      el.hint.textContent = 'Message too long (max ' + MAX_LEN + ')';
      return;
    }
    if (currentSession == null) {
      // Auto-create session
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
          doSend(text);
        })
        .catch(function () {
          el.hint.textContent = 'Failed to create session';
        });
      return;
    }
    doSend(text);
  }

  function doSend(text) {
    el.input.value = '';
    addMsg('user', text);
    setBusy(true);

    var mode = getMode();
    var url = '/api/chat';
    var body = JSON.stringify({
      session: currentSession,
      text: text,
      mode: mode
    });

    fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: body
    }).then(function (resp) {
      if (!resp.ok) {
        return resp.json().then(function (j) {
          addError(j.error || 'Request failed');
          setBusy(false);
        }).catch(function () {
          addError('Request failed');
          setBusy(false);
        });
      }
      var reader = resp.body.getReader();
      var decoder = new TextDecoder('utf-8');
      var buffer = '';
      var assistantDiv = null;
      var done = false;

      function pump() {
        return reader.read().then(function (result) {
          if (result.done) {
            if (!done) {
              setBusy(false);
            }
            return;
          }
          buffer += decoder.decode(result.value, { stream: true });
          var parts = buffer.split('\n\n');
          buffer = parts.pop();
          parts.forEach(function (chunk) {
            if (!chunk) return;
            var lines = chunk.split('\n');
            lines.forEach(function (line) {
              if (line.indexOf('data: ') === 0) {
                var payload = line.slice(6);
                try {
                  var obj = JSON.parse(payload);
                  handleEvent(obj, function (d) {
                    if (!assistantDiv) {
                      assistantDiv = addMsg('assistant', '');
                    }
                    assistantDiv.querySelector('.body').textContent += d;
                    el.messages.scrollTop = el.messages.scrollHeight;
                  }, function (err) {
                    addError(err);
                    setBusy(false);
                  }, function (doneObj) {
                    done = true;
                    if (!assistantDiv && doneObj.text) {
                      assistantDiv = addMsg('assistant', '');   // extended w/o deltas
                    }
                    if (assistantDiv) {
                      var body = assistantDiv.querySelector('.body');
                      if (!body.textContent && doneObj.text) {
                        body.textContent = doneObj.text;
                      }
                      addMeta(assistantDiv, fmtMeta(doneObj.usage, doneObj.tok_s, doneObj.mode));
                    }
                    setBusy(false);
                    refreshSessions();
                  });
                } catch (e) { /* ignore parse errors */ }
              }
            });
          });
          return pump();
        }).catch(function () {
          if (!done) {
            setBusy(false);
          }
        });
      }

      function handleEvent(obj, onDelta, onError, onDone) {
        if (obj.delta != null) {
          onDelta(obj.delta);
        } else if (obj.error != null) {
          onError(obj.error);
        } else if (obj.done) {
          onDone(obj);
        }
        // status events are ignored for display
      }

      pump();
    }).catch(function () {
      addError('Network error');
      setBusy(false);
    });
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
          el.modelName.textContent = data.model;
        }
      })
      .catch(function () {
        el.statusDot.className = 'dot down';
        el.statusText.textContent = 'down';
      });
  }

  function init() {
    var mode = getMode();
    setMode(mode);

    el.newChat.addEventListener('click', newChat);
    el.send.addEventListener('click', send);
    el.input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        send();
      }
    });
    el.modeDirect.addEventListener('click', function () {
      setMode('direct');
    });
    el.modeExtended.addEventListener('click', function () {
      setMode('extended');
    });

    refreshSessions();
    pollStatus();
    pollTimer = setInterval(pollStatus, POLL_MS);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init
    );
  } else {
    init();
  }
})();
