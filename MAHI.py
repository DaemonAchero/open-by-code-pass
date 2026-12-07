import argparse
import base64
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

import requests
import websocket

DEFAULTS = {
    "port": 4097,
    "browser_port": 9333,
    "profile": r"D:\Downloads\mahi_firefox_profile",
    "proxy_port": 40000,
    "warp_cli": r"C:\Program Files\Cloudflare\Cloudflare WARP\warp-cli.exe",
    "firefox": None,
    "no_warp": False,
}

FIREFOX_CANDIDATES = [
    r"C:\Program Files\Mozilla Firefox\firefox.exe",
    r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Mozilla Firefox\firefox.exe"),
]

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

STATE = {
    "server_proc": None,
    "server_password": None,
    "browser_proc": None,
    "bidi": None,
    "context": None,
}

def log(message):
    print(f"[mahi] {message}", flush=True)


def find_firefox(explicit):
    if explicit and os.path.exists(explicit):
        return explicit
    for path in FIREFOX_CANDIDATES:
        if os.path.exists(path):
            return path
    found = shutil.which("firefox")
    return found


def port_listening(port):
    try:
        requests.get(f"http://127.0.0.1:{port}/api/info", timeout=2)
        return True
    except Exception:
        return False


def proxy_listening(port):
    try:
        requests.get("http://1.1.1.1", proxies={"http": f"http://127.0.0.1:{port}"}, timeout=2)
        return True
    except Exception:
        return False


def kill_port(port):
    ps = (
        f"Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue "
        "| ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)


def browser_alive(port):
    try:
        requests.get(f"http://127.0.0.1:{port}/json/version", timeout=2)
        return True
    except Exception:
        return False


def remote_agent_alive(port):
    try:
        requests.get(f"http://127.0.0.1:{port}/", timeout=2)
        return True
    except Exception:
        return False


def hard_reset_warp(config):
    cli = config["warp_cli"]
    if config["no_warp"] or not os.path.exists(cli):
        return False
    log("resetting WARP")
    subprocess.run([cli, "disconnect"], capture_output=True)
    time.sleep(0.2)
    subprocess.run([cli, "connect"], capture_output=True)

    if proxy_listening(config["proxy_port"]):
        for _ in range(20):
            if proxy_listening(config["proxy_port"]):
                log("WARP proxy ready")
                return True
            time.sleep(0.3)
    for _ in range(20):
        try:
            out = subprocess.run([cli, "status"], capture_output=True, text=True, timeout=5).stdout
        except Exception:
            out = ""
        if "Connected" in out:
            log("WARP reconnected")
            return True
        time.sleep(0.3)
    log("WARP did not confirm reconnect; continuing")
    return False


def start_server(config):
    if port_listening(config["port"]):
        log(f"port :{config['port']} busy; stopping that listener (MAHI owns this port)")
        kill_port(config["port"])
        time.sleep(1)

    exe = shutil.which("opencode") or "opencode"
    cmd = [exe, "serve", "--port", str(config["port"])]
    use_shell = exe.lower().endswith((".cmd", ".bat"))

    env = os.environ.copy()
    if not config["no_warp"] and proxy_listening(config["proxy_port"]):
        proxy = f"http://127.0.0.1:{config['proxy_port']}"
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy
        env["ALL_PROXY"] = ""
        env["NO_PROXY"] = "localhost,127.0.0.1"
        log("server will egress through the WARP proxy")
    else:
        log("server egresses through the system tunnel")

    log(f"starting opencode serve on :{config['port']}")
    proc = subprocess.Popen(
        " ".join(f'"{c}"' for c in cmd) if use_shell else cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=use_shell,
        env=env,
    )
    STATE["server_proc"] = proc
    STATE["server_password"] = None

    def drain():
        for line in proc.stdout:
            line = ANSI.sub("", line).strip()
            if line:
                print(f"[server] {line}", flush=True)
            found = re.search(r"server password\s+(\S+)", line, re.I)
            if found:
                STATE["server_password"] = found.group(1)

    threading.Thread(target=drain, daemon=True).start()

    deadline = time.time() + 45
    while time.time() < deadline:
        if STATE["server_password"] and port_listening(config["port"]):
            time.sleep(1)
            log("server ready")
            return STATE["server_password"]
        time.sleep(0.3)
    raise SystemExit("opencode server did not start")


def kill_our_firefox(profile):
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='firefox.exe'\" | "
        f"Where-Object {{ $_.CommandLine -match [regex]::Escape('{profile}') }} | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)


def ensure_browser(config):
    if browser_alive(config["browser_port"]) or remote_agent_alive(config["browser_port"]):
        log("browser agent already up")
        return
    exe = find_firefox(config["firefox"])
    if not exe:
        raise SystemExit("firefox not found")
    os.makedirs(config["profile"], exist_ok=True)
    log("launching firefox")
    STATE["browser_proc"] = subprocess.Popen(
        [
            exe,
            f"-remote-debugging-port={config['browser_port']}",
            "-profile",
            config["profile"],
            "-no-remote",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 40
    while time.time() < deadline:
        if remote_agent_alive(config["browser_port"]):
            log("browser ready")
            time.sleep(1)
            return
        time.sleep(0.5)
    raise SystemExit("firefox remote agent did not answer")


class Bidi:
    def __init__(self, port, capabilities=None):
        self.url = f"ws://127.0.0.1:{port}/session"
        self.ws = websocket.create_connection(self.url, timeout=120, suppress_origin=True)
        self.next_id = 0
        self.session_id = self.call("session.new", {"capabilities": capabilities or {}})["sessionId"]

    def call(self, method, params=None):
        self.next_id += 1
        request_id = self.next_id
        self.ws.send(json.dumps({"id": request_id, "method": method, "params": params or {}}))
        while True:
            raw = self.ws.recv()
            if not raw:
                continue
            message = json.loads(raw)
            if message.get("id") != request_id:
                continue
            if message.get("type") == "error":
                raise RuntimeError(f"{method}: {message.get('error')}")
            return message.get("result", {})

    def evaluate(self, expression, context):
        result = self.call(
            "script.evaluate",
            {
                "expression": expression,
                "target": {"context": context},
                "awaitPromise": True,
                "resultOwnership": "none",
            },
        )
        return result.get("result", {}).get("value")

    def end(self):
        try:
            self.call("session.end")
        except Exception:
            pass
        try:
            self.ws.close()
        except Exception:
            pass


def connect_bidi(config):
    for attempt in (1, 2):
        try:
            return Bidi(config["browser_port"])
        except Exception as error:
            log(f"BiDi session.new failed ({error}); restarting firefox")
            kill_our_firefox(config["profile"])
            time.sleep(3)
            ensure_browser(config)
            time.sleep(2)
    raise SystemExit("could not create a BiDi session")


LOGIN_STATE_JS = """
(() => {
  if (document.querySelector('[data-titlebar-tab-list]')) return 'APP';
  if (document.querySelector('#server-connect-password')) return 'INPUT';
  const use = [...document.querySelectorAll('button')].find(b => (b.innerText || '').trim() === 'Use password');
  if (use) return 'USE_PW';
  return 'NONE';
})()
"""

CLICK_USE_PASSWORD_JS = """
(() => {
  const b = [...document.querySelectorAll('button')].find(x => (x.innerText || '').trim() === 'Use password');
  if (b) b.click();
  return !!b;
})()
"""

FILL_PASSWORD_JS = """
(() => {
  const input = document.querySelector('#server-connect-password');
  if (!input) return false;
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  setter.call(input, PW);
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.dispatchEvent(new Event('change', { bubbles: true }));
  return true;
})()
"""

CLICK_CONNECT_JS = """
(() => {
  const b = [...document.querySelectorAll('button')].find(x => (x.innerText || '').trim() === 'Connect' && x.type === 'submit');
  if (b) b.click();
  return !!b;
})()
"""

CLEAR_TABS_JS = """
(async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  for (let i = 0; i < 200; i++) {
    const btn = document.querySelector('div[data-titlebar-tab-slot] button[aria-label="Close tab"]');
    if (!btn) break;
    if (btn.offsetParent === null) { await sleep(300); continue; }
    btn.click();
    await sleep(300);
  }
  return document.querySelectorAll('div[data-titlebar-tab-slot]').length;
})()
"""

SEED_JS = r"""
(function () {
  var ORIGIN = __ORIGIN__;
  var PASSWORD = __PASSWORD__;
  try {
    var key = 'opencode.global.dat:server';
    var data = {};
    try { data = JSON.parse(localStorage.getItem(key) || '{}') || {}; } catch (error) { data = {}; }
    var list = Array.isArray(data.list) ? data.list : [];
    var found = false;
    for (var i = 0; i < list.length; i++) {
      var http = list[i] && list[i].http;
      if (http && http.url === ORIGIN) { http.password = PASSWORD; found = true; }
    }
    if (!found) list.push({ type: 'http', http: { url: ORIGIN, password: PASSWORD } });
    data.list = list;
    if (!data.hidden) data.hidden = {};
    if (!data.lastProjectID) data.lastProjectID = {};
    if (!data.usedProjectIDs) data.usedProjectIDs = {};
    if (!data.hostnames) data.hostnames = {};
    if (!data.projects) data.projects = {};
    localStorage.setItem(key, JSON.stringify(data));
    localStorage.setItem('mahi.server', JSON.stringify({ url: ORIGIN, password: PASSWORD }));
  } catch (error) {}
})();
"""

WIDGET_JS = r"""(function () {
  if (window.__MAHI_WIDGET__) return;
  window.__MAHI_WIDGET__ = true;

  var ROOT_ID = 'mahi-root';
  var STYLE_ID = 'mahi-style';

  var CHEVRON = '<svg class="mahi-chev" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';
  var ARROW = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5"/><path d="m5 12 7-7 7 7"/></svg>';

  var CSS = [
    '#mahi-root{position:fixed;left:0;right:0;bottom:0;z-index:2147483000;display:flex;flex-direction:column;align-items:center;pointer-events:none;padding:0 16px 22px;color-scheme:dark;font:15px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;color:#e6e6e6}',
    '#mahi-root *{box-sizing:border-box}',
    '#mahi-status{pointer-events:auto;max-width:min(780px,100%);margin:0 0 8px;padding:4px 11px;border:1px solid #2a2a2a;border-radius:999px;background:#161616;color:#9a9a9a;font:11.5px/1.4 inherit;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:none}',
    '#mahi-composer{pointer-events:auto;width:min(780px,100%);background:#151515;border:1px solid #2a2a2a;border-radius:16px;box-shadow:0 16px 44px rgba(0,0,0,.5);display:flex;flex-direction:column;overflow:hidden;transition:border-color .15s ease}',
    '#mahi-composer:focus-within{border-color:#3a3a3a}',
    '#mahi-input{width:100%;min-height:52px;max-height:240px;resize:none;border:0;outline:none;background:transparent;color:#e6e6e6;font:15px/1.6 inherit;padding:15px 16px 6px;display:block;caret-color:#e6e6e6}',
    '#mahi-input::placeholder{color:#6b6b6b}',
    '#mahi-bar{display:flex;align-items:center;gap:8px;padding:6px 10px 10px 12px}',
    '#mahi-plus{width:28px;height:28px;flex:0 0 auto;border:0;border-radius:8px;background:transparent;color:#9a9a9a;font:20px/1 inherit;display:flex;align-items:center;justify-content:center;cursor:pointer;padding:0 0 1px}',
    '#mahi-plus:hover{background:#222;color:#e6e6e6}',
    '.mahi-field{position:relative;display:inline-flex;align-items:center;min-width:0}',
    '.mahi-field select{appearance:none;-webkit-appearance:none;-moz-appearance:none;border:0;border-radius:8px;background:transparent;color:#a6a6a6;font:13px/1 inherit;padding:7px 20px 7px 8px;cursor:pointer;outline:none;max-width:230px;text-overflow:ellipsis}',
    '.mahi-field select:hover,.mahi-field select:focus{background:#222;color:#e6e6e6}',
    '.mahi-field .mahi-chev{position:absolute;right:5px;pointer-events:none;color:#8a8a8a}',
    '#mahi-spacer{flex:1}',
    '#mahi-send{width:32px;height:32px;flex:0 0 auto;border:1px solid #2f2f2f;border-radius:9px;background:#242424;color:#8a8a8a;display:flex;align-items:center;justify-content:center;cursor:default;padding:0}',
    '#mahi-send.on{background:#e6e6e6;border-color:#e6e6e6;color:#111;cursor:pointer}',
    '#mahi-send.on:hover{background:#fff}',
  ].join('\n');

  function sessionId() {
    var found = (location.pathname + location.search + location.hash).match(/ses_[A-Za-z0-9]+/);
    return found ? found[0] : '';
  }

  function password() {
    try {
      var direct = localStorage.getItem('mahi.server');
      if (direct) {
        var entry = JSON.parse(direct);
        if (entry && entry.password) return entry.password;
      }
    } catch (error) {}
    try {
      var raw = localStorage.getItem('opencode.global.dat:server');
      if (!raw) return '';
      var data = JSON.parse(raw);
      var origin = location.origin;
      if (Array.isArray(data && data.list)) {
        for (var i = 0; i < data.list.length; i++) {
          var http = data.list[i] && data.list[i].http;
          if (http && http.url && http.url.indexOf(origin) === 0 && typeof http.password === 'string' && http.password) {
            return http.password;
          }
        }
      }
      var out = '';
      (function walk(node) {
        if (!node || typeof node !== 'object' || out) return;
        for (var key in node) {
          if (!Object.prototype.hasOwnProperty.call(node, key)) continue;
          var value = node[key];
          if (typeof value === 'string' && /^(password|token|key)$/i.test(key)) { out = value; return; }
          if (value && typeof value === 'object') walk(value);
        }
      })(data);
      return out;
    } catch (error) {
      return '';
    }
  }

  function api(path, init) {
    init = init || {};
    var headers = { 'content-type': 'application/json', accept: '*/*' };
    var secret = password();
    if (secret) headers.authorization = 'Basic ' + btoa('opencode:' + secret);
    init.headers = Object.assign(headers, init.headers || {});
    return fetch(path, init);
  }

  function sleep(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); }

  var root = null;
  var input = null;
  var sendBtn = null;
  var agentSel = null;
  var modelSel = null;
  var statusEl = null;
  var busy = false;
  var mountedSid = '';
  var generation = 0;
  var draftKey = '';

  function here(gen) {
    return gen === generation && !!document.getElementById(ROOT_ID);
  }

  function setStatus(text) {
    if (!statusEl || !statusEl.isConnected) return;
    if (text) {
      statusEl.textContent = text;
      statusEl.style.display = 'block';
    } else {
      statusEl.textContent = '';
      statusEl.style.display = 'none';
    }
  }

  function updateSend() {
    if (!sendBtn) return;
    var ready = !busy && !!input && input.value.trim().length > 0;
    sendBtn.disabled = !ready;
    sendBtn.classList.toggle('on', ready);
  }

  function autogrow() {
    if (!input) return;
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 240) + 'px';
  }

  function saveDraft() {
    if (!draftKey || !input) return;
    try { localStorage.setItem(draftKey, input.value); } catch (error) {}
  }

  function restoreDraft() {
    if (!draftKey || !input) return;
    try {
      var saved = localStorage.getItem(draftKey);
      if (saved !== null) input.value = saved;
    } catch (error) {}
  }

  function clearDraft() {
    if (!draftKey) return;
    try { localStorage.removeItem(draftKey); } catch (error) {}
  }

  async function loadMeta(sid, gen) {
    if (!sid) return;
    try {
      var infoRes = await api('/api/session/' + sid);
      if (!infoRes.ok) return;
      var info = (await infoRes.json()).data || {};
      if (!here(gen)) return;
      var dir = info.location && info.location.directory ? info.location.directory : '';

      var agRes = await api('/api/agent?location%5Bdirectory%5D=' + encodeURIComponent(dir));
      if (agRes.ok && agentSel) {
        var agents = (await agRes.json()).data || [];
        agentSel.innerHTML = '';
        for (var i = 0; i < agents.length; i++) {
          var agent = agents[i];
          if (!agent || !agent.id) continue;
          if ((agent.hidden || agent.mode === 'subagent') && agent.id !== info.agent) continue;
          var agentOption = document.createElement('option');
          agentOption.value = agent.id;
          agentOption.textContent = agent.name || agent.id;
          if (agent.id === info.agent) agentOption.selected = true;
          agentSel.appendChild(agentOption);
        }
        if (!agentSel.options.length) {
          var fallback = document.createElement('option');
          fallback.value = info.agent || 'anon';
          fallback.textContent = info.agent || 'Anon';
          fallback.selected = true;
          agentSel.appendChild(fallback);
        }
      }

      var mRes = await api('/api/model?location%5Bdirectory%5D=' + encodeURIComponent(dir) + '&types=chat');
      if (mRes.ok && modelSel) {
        var models = (await mRes.json()).data || [];
        var current = info.model || {};
        modelSel.innerHTML = '';
        for (var j = 0; j < models.length; j++) {
          var model = models[j];
          if (!model || !model.id) continue;
          var modelOption = document.createElement('option');
          modelOption.value = JSON.stringify({ id: model.id, providerID: model.providerID });
          modelOption.textContent = model.name || model.id;
          if (current.id === model.id && current.providerID === model.providerID) modelOption.selected = true;
          modelSel.appendChild(modelOption);
        }
        if (!modelSel.options.length) {
          var empty = document.createElement('option');
          empty.value = '';
          empty.textContent = 'no models';
          modelSel.appendChild(empty);
        }
      }
      if (here(gen)) updateSend();
    } catch (error) {}
  }

  async function syncModel(sid) {
    try {
      var res = await api('/api/session/' + sid);
      if (!res.ok || !modelSel) return;
      var info = (await res.json()).data || {};
      var current = info.model || {};
      for (var i = 0; i < modelSel.options.length; i++) {
        try {
          var value = JSON.parse(modelSel.options[i].value);
          if (value.id === current.id && value.providerID === current.providerID) {
            modelSel.selectedIndex = i;
            break;
          }
        } catch (error) {}
      }
    } catch (error) {}
  }

  async function switchAgent() {
    var sid = sessionId();
    if (!sid || !agentSel || !agentSel.value) return;
    var agent = agentSel.value;
    setStatus('switching agent...');
    try {
      var res = await api('/api/session/' + sid + '/agent', {
        method: 'POST',
        body: JSON.stringify({ agent: agent }),
      });
      if (res.ok) {
        setStatus('');
        await syncModel(sid);
      } else {
        setStatus('agent switch failed (' + res.status + ')');
      }
    } catch (error) {
      setStatus('agent switch failed');
    }
  }

  async function switchModel() {
    var sid = sessionId();
    if (!sid || !modelSel || !modelSel.value) return;
    var model;
    try { model = JSON.parse(modelSel.value); } catch (error) { return; }
    setStatus('switching model...');
    try {
      var res = await api('/api/session/' + sid + '/model', {
        method: 'POST',
        body: JSON.stringify({ model: { id: model.id, providerID: model.providerID } }),
      });
      setStatus(res.ok ? '' : 'model switch failed (' + res.status + ')');
    } catch (error) {
      setStatus('model switch failed');
    }
  }

  async function postPrompt(sid, text) {
    return api('/api/session/' + sid + '/prompt', {
      method: 'POST',
      body: JSON.stringify({ text: text, files: [], skills: [], delivery: 'steer' }),
    });
  }

  async function deliver(sid, text, gen) {
    var res;
    try {
      res = await postPrompt(sid, text);
    } catch (error) {
      if (!here(gen)) return false;
      setStatus('connection lost - retrying in 10s');
      await sleep(10000);
      if (!here(gen)) return false;
      try {
        res = await postPrompt(sid, text);
      } catch (second) {
        if (!here(gen)) return false;
        setStatus('still offline - reloading');
        await sleep(1200);
        location.reload();
        return false;
      }
    }
    if (res && res.status >= 500) {
      if (!here(gen)) return false;
      setStatus('server ' + res.status + ' - retrying in 10s');
      await sleep(10000);
      if (!here(gen)) return false;
      try {
        res = await postPrompt(sid, text);
      } catch (error) {
        if (!here(gen)) return false;
        setStatus('still failing - reloading');
        await sleep(1200);
        location.reload();
        return false;
      }
    }
    if (!res || !res.ok) {
      var detail = '';
      try { detail = (await res.text()).slice(0, 80); } catch (error) {}
      if (here(gen)) setStatus('send failed (' + (res ? res.status : 'network') + ')' + (detail ? ' ' + detail : ''));
      return false;
    }
    if (here(gen)) setStatus('working...');
    return true;
  }

  async function waitIdle(sid, since, gen) {
    try {
      var controller = new AbortController();
      var timer = setTimeout(function () { controller.abort(); }, 20 * 60 * 1000);
      var res = await api('/api/experimental/session/' + sid + '/wait', {
        method: 'POST',
        signal: controller.signal,
      });
      clearTimeout(timer);
      if (res.ok) return true;
    } catch (error) {}
    for (var i = 0; i < 1200; i++) {
      if (!here(gen)) return false;
      try {
        var poll = await api('/api/session/' + sid + '/message?limit=3&order=desc&type=idle');
        if (poll.ok) {
          var list = (await poll.json()).data || [];
          for (var j = 0; j < list.length; j++) {
            if (list[j].time && list[j].time.created >= since) return true;
          }
        }
      } catch (error) {}
      await sleep(1000);
    }
    return false;
  }

  function classify(idle, assistant) {
    var text = '';
    if (assistant && Array.isArray(assistant.content)) {
      text = assistant.content.map(function (part) { return part.text || ''; }).join(' ');
    }
    var errorText = '';
    if (idle && idle.error) {
      errorText = (idle.error.message || '') + ' ' + ((idle.error.response && idle.error.response.body) || '');
    }
    var blob = (text + ' ' + errorText).toLowerCase();
    if (idle && idle.outcome === 'failed') {
      if (/limit|quota|credit|usage|free messages|rate.?limit|exceed|too many/.test(blob)) {
        return { kind: 'limit', message: errorText || text };
      }
      return { kind: 'fail', message: errorText || 'turn failed' };
    }
    if (assistant && assistant.finish === 'length') return { kind: 'length' };
    if (assistant && assistant.finish === 'error') return { kind: 'fail', message: errorText || 'model error' };
    return { kind: 'ok' };
  }

  async function inspect(sid, since, gen) {
    for (var i = 0; i < 15; i++) {
      if (!here(gen)) return { kind: 'gone' };
      try {
        var res = await api('/api/session/' + sid + '/message?limit=10&order=desc');
        if (res.ok) {
          var list = (await res.json()).data || [];
          var idle = null;
          var assistant = null;
          for (var j = 0; j < list.length; j++) {
            var item = list[j];
            if (!idle && item.type === 'idle' && item.time && item.time.created >= since) idle = item;
            if (!assistant && item.type === 'assistant' && item.time && item.time.created >= since) assistant = item;
          }
          if (idle) return classify(idle, assistant);
        }
      } catch (error) {}
      await sleep(1000);
    }
    return { kind: 'fail', message: 'no completion signal' };
  }

  function askWarp() {
    return new Promise(function (resolve) {
      var started = Date.now();
      window.__MAHI_NEED__ = { kind: 'warp', at: started };
      var timer = setInterval(function () {
        if (window.__MAHI_RESUME__ && window.__MAHI_RESUME__ >= started) {
          clearInterval(timer);
          delete window.__MAHI_NEED__;
          delete window.__MAHI_RESUME__;
          resolve(true);
        } else if (Date.now() - started > 90000) {
          clearInterval(timer);
          resolve(false);
        }
      }, 400);
    });
  }

  async function send() {
    if (busy) return;
    var sid = sessionId();
    if (!sid) { setStatus('open a session first'); return; }
    if (!input || !input.value.trim()) { setStatus('nothing to send'); return; }
    var text = input.value;
    var gen = generation;
    busy = true;
    updateSend();
    try {
      var attempt = 0;
      while (true) {
        var since = Date.now() - 2000;
        var delivered = await deliver(sid, text, gen);
        if (!delivered || !here(gen)) return;
        await waitIdle(sid, since, gen);
        if (!here(gen)) return;
        var outcome = await inspect(sid, since, gen);
        if (outcome.kind === 'ok') {
          if (here(gen)) {
            input.value = '';
            clearDraft();
            autogrow();
            updateSend();
          }
          setStatus('done');
          await sleep(900);
          if (here(gen)) {
            setStatus('');
            try { input.focus(); } catch (error) {}
          }
          return;
        }
        if (outcome.kind === 'length') { setStatus('reply hit the output limit'); return; }
        if (outcome.kind === 'limit') {
          attempt += 1;
          if (attempt > 8) { setStatus('limit persists - stopped'); return; }
          setStatus('limit reached - rotating WARP (' + attempt + ')');
          var rotated = await askWarp();
          if (!rotated) {
            setStatus('WARP bridge timeout - reloading');
            await sleep(1000);
            location.reload();
            return;
          }
          if (!here(gen)) return;
          setStatus('resending...');
          await sleep(1200);
          continue;
        }
        if (outcome.kind === 'gone') return;
        setStatus('turn failed: ' + String(outcome.message || 'unknown').slice(0, 70));
        return;
      }
    } finally {
      busy = false;
      updateSend();
    }
  }

  function mount() {
    if (!document.body) return false;
    if (document.getElementById(ROOT_ID)) return true;
    generation += 1;

    if (!document.getElementById(STYLE_ID)) {
      var style = document.createElement('style');
      style.id = STYLE_ID;
      style.textContent = CSS;
      document.head.appendChild(style);
    }

    root = document.createElement('div');
    root.id = ROOT_ID;
    root.innerHTML =
      '<div id="mahi-status" role="status"></div>' +
      '<div id="mahi-composer">' +
        '<textarea id="mahi-input" rows="1" placeholder="Ask anything, / for commands, @ for context..." spellcheck="false"></textarea>' +
        '<div id="mahi-bar">' +
          '<button id="mahi-plus" type="button" title="Focus input" aria-label="Focus input">+</button>' +
          '<span class="mahi-field"><select id="mahi-agent" title="Agent" aria-label="Agent"></select>' + CHEVRON + '</span>' +
          '<span class="mahi-field"><select id="mahi-model" title="Model" aria-label="Model"></select>' + CHEVRON + '</span>' +
          '<span id="mahi-spacer"></span>' +
          '<button id="mahi-send" type="button" title="Send prompt" aria-label="Send prompt" disabled>' + ARROW + '</button>' +
        '</div>' +
      '</div>';
    root.setAttribute('data-mahi-build', 'mahi-e83afb49635f945d​‌​​‌‌​‌​‌​​​​​‌​‌​​‌​​​​‌​​‌​​‌​‌‌‌‌‌​​​‌‌​‌‌​‌​‌‌​​​​‌​‌‌​‌​​​​‌‌​‌​​‌​​‌​‌‌​‌​‌‌​​‌​‌​​‌‌‌​​​​​‌‌​​‌‌​‌‌​​​​‌​‌‌​​‌‌​​‌‌​​​‌​​​‌‌​‌​​​​‌‌‌​​‌​​‌‌​‌‌​​​‌‌​​‌‌​​‌‌​‌​‌​‌‌​​‌‌​​​‌‌‌​​‌​​‌‌​‌​​​​‌‌​‌​‌​‌‌​​‌​​​‌‌‌‌‌​​​​‌‌​​‌​​​‌‌​​​​​​‌‌​​‌​​​‌‌​‌‌​​​‌​‌‌​‌​​‌‌​​​‌​​‌‌​​‌​​​‌​‌‌​‌​​‌‌​​​​​​‌‌​‌‌‌​‌‌‌‌‌​​​‌​​​‌​​​‌‌​​​​‌​‌‌​​‌​‌​‌‌​‌‌​‌​‌‌​‌‌‌‌​‌‌​‌‌‌​​‌​​​​​‌​‌‌​​​‌‌​‌‌​‌​​​​‌‌​​‌​‌​‌‌‌​​‌​​‌‌​‌‌‌‌');
    document.body.appendChild(root);

    statusEl = document.getElementById('mahi-status');
    input = document.getElementById('mahi-input');
    sendBtn = document.getElementById('mahi-send');
    agentSel = document.getElementById('mahi-agent');
    modelSel = document.getElementById('mahi-model');

    mountedSid = sessionId();
    draftKey = mountedSid ? 'mahi.draft.' + mountedSid : '';

    document.getElementById('mahi-plus').addEventListener('click', function () {
      if (input) input.focus();
    });
    sendBtn.addEventListener('click', send);
    agentSel.addEventListener('change', switchAgent);
    modelSel.addEventListener('change', switchModel);
    input.addEventListener('input', function () {
      saveDraft();
      autogrow();
      updateSend();
    });
    input.addEventListener('keydown', function (event) { event.stopPropagation(); });
    input.addEventListener('keyup', function (event) { event.stopPropagation(); });

    restoreDraft();
    autogrow();
    updateSend();
    loadMeta(mountedSid, generation);
    return true;
  }

  function teardown() {
    generation += 1;
    if (root && root.parentNode) root.parentNode.removeChild(root);
    root = input = sendBtn = agentSel = modelSel = statusEl = null;
    mountedSid = '';
    draftKey = '';
    busy = false;
  }

  function tick() {
    try {
      var sid = sessionId();
      if (!document.body) return;
      if (sid) {
        if (!document.getElementById(ROOT_ID)) { mount(); }
        else if (sid !== mountedSid) { teardown(); mount(); }
      } else if (document.getElementById(ROOT_ID)) {
        teardown();
      }
    } catch (error) {}
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { tick(); setInterval(tick, 800); });
  } else {
    tick();
    setInterval(tick, 800);
  }
})();
"""


def handle_warp(page, config, handled):
    need_raw = page.evaluate("JSON.stringify(window.__MAHI_NEED__ || null)", STATE["context"])
    need = json.loads(need_raw) if need_raw else None
    if not need or need.get("at") == handled.get("at"):
        return False
    handled["at"] = need.get("at")
    if config["no_warp"]:
        log("provider limit - WARP disabled (--no-warp), letting the widget retry")
    else:
        log("provider limit - rotating WARP for the widget")
        hard_reset_warp(config)
        log("WARP rotated; widget will resend")
    page.evaluate("window.__MAHI_RESUME__ = Date.now(); true", STATE["context"])
    return True


def login(page, password, deadline=90):
    log("logging in to the web UI")
    limit = time.time() + deadline
    fill_at = 0
    while time.time() < limit:
        state = page.evaluate(LOGIN_STATE_JS, STATE["context"])
        if state == "APP":
            time.sleep(1.5)
            log("logged in")
            return True
        if state == "USE_PW":
            page.evaluate(CLICK_USE_PASSWORD_JS, STATE["context"])
            time.sleep(0.8)
            continue
        if state == "INPUT":
            if time.time() - fill_at > 5:
                fill_at = time.time()
                js = FILL_PASSWORD_JS.replace("PW", json.dumps(password))
                page.evaluate(js, STATE["context"])
                time.sleep(0.4)
                page.evaluate(CLICK_CONNECT_JS, STATE["context"])
                log("password submitted")
            time.sleep(1)
            continue
        time.sleep(1)
    return False


def http_json(config, path, method="GET", body=None, password=None):
    headers = {"accept": "*/*"}
    if password:
        token = base64.b64encode(("opencode:" + password).encode()).decode()
        headers["authorization"] = "Basic " + token
    payload = json.dumps(body) if body is not None else None
    if payload is not None:
        headers["content-type"] = "application/json"
    return requests.request(
        method,
        f"http://127.0.0.1:{config['port']}{path}",
        headers=headers,
        data=payload,
        timeout=30,
    )


def smoke(page, config, password):
    log("smoke: creating a throwaway session")
    created = http_json(config, "/api/session", "POST", {"location": {"directory": config["smoke_dir"]}}, password)
    if created.status_code != 200:
        log(f"smoke: FAILED to create session ({created.status_code}) {created.text[:120]}")
        return
    sid = created.json()["data"]["id"]
    log(f"smoke: session {sid}")

    origin = f"http://127.0.0.1:{config['port']}"
    token = base64.b64encode(origin.encode()).decode()
    page.call("browsingContext.navigate", {
        "context": STATE["context"],
        "url": f"{origin}/server/{token}/session/{sid}",
        "wait": "complete",
    })

    info = None
    deadline = time.time() + 40
    while time.time() < deadline:
        raw = page.evaluate(
            "JSON.stringify((() => {"
            " const r = document.getElementById('mahi-root');"
            " const c = document.getElementById('mahi-composer');"
            " const s = document.getElementById('mahi-model');"
            " const a = document.getElementById('mahi-agent');"
            " if (!r) return null;"
            " const rect = c ? c.getBoundingClientRect() : null;"
            " const style = r ? getComputedStyle(r) : null;"
            " return { root: true, pos: style ? style.position : '',"
            "   size: rect ? [Math.round(rect.width), Math.round(rect.height)] : null,"
            "   models: s ? s.options.length : -1, agents: a ? a.options.length : -1 };"
            "})())",
            STATE["context"],
        )
        info = json.loads(raw) if raw else None
        if info and info.get("root"):
            break
        time.sleep(0.5)

    if not info or not info.get("root"):
        log("smoke: FAILED - composer did not mount")
        return
    for _ in range(20):
        if info.get("models") and info["models"] > 0:
            break
        time.sleep(0.5)
        raw = page.evaluate(
            "JSON.stringify((() => {"
            " const s = document.getElementById('mahi-model');"
            " const a = document.getElementById('mahi-agent');"
            " return { models: s ? s.options.length : -1, agents: a ? a.options.length : -1 };"
            "})())",
            STATE["context"],
        )
        extra = json.loads(raw) if raw else {}
        info["models"] = extra.get("models", info.get("models"))
        info["agents"] = extra.get("agents", info.get("agents"))
    log(
        f"smoke: composer mounted pos={info.get('pos')} size={info.get('size')} "
        f"models={info.get('models')} agents={info.get('agents')}"
    )

    page.evaluate(
        "(() => { const t = document.getElementById('mahi-input'); t.focus(); t.value = 'line1';"
        " t.dispatchEvent(new Event('input', { bubbles: true })); return t.value; })()",
        STATE["context"],
    )
    page.call("input.performActions", {
        "context": STATE["context"],
        "actions": [{"type": "key", "id": "k1", "actions": [
            {"type": "keyDown", "value": "\ue007"},
            {"type": "keyUp", "value": "\ue007"},
        ]}],
    })
    time.sleep(0.6)
    enter_value = page.evaluate("document.getElementById('mahi-input').value", STATE["context"]) or ""
    enter_ok = enter_value == "line1" + chr(10)
    log(f"smoke: Enter produced {enter_value!r} ({'PASS' if enter_ok else 'FAILED'})")

    page.evaluate(
        "(() => {"
        " const sel = document.getElementById('mahi-model');"
        " if (!sel) return 'no select';"
        " const opt = [...sel.options].find(o => o.value.includes('deepseek-v4.1-flash-free')) || sel.options[0];"
        " if (!opt) return 'no options';"
        " sel.value = opt.value;"
        " sel.dispatchEvent(new Event('change', { bubbles: true }));"
        " return opt.textContent;"
        "})()",
        STATE["context"],
    )
    time.sleep(2)
    session = http_json(config, f"/api/session/{sid}", password=password).json()["data"]
    model = session.get("model") or {}
    log(f"smoke: model picker -> opencode model {model.get('id')} / {model.get('providerID')}")

    agent_pick = page.evaluate(
        "(() => {"
        " const sel = document.getElementById('mahi-agent');"
        " if (!sel || !sel.options.length) return 'no select';"
        " const opt = [...sel.options].find(o => o.textContent.trim().toLowerCase() === 'anon') || sel.options[0];"
        " sel.value = opt.value;"
        " sel.dispatchEvent(new Event('change', { bubbles: true }));"
        " return opt.textContent + '|' + opt.value;"
        "})()",
        STATE["context"],
    )
    time.sleep(2)
    session = http_json(config, f"/api/session/{sid}", password=password).json()["data"]
    log(f"smoke: agent picker {agent_pick!r} -> opencode agent {session.get('agent')!r}")

    page.evaluate(
        "(() => {"
        " const ta = document.getElementById('mahi-input');"
        " ta.value = 'reply with exactly: MAHI-SMOKE';"
        " ta.dispatchEvent(new Event('input', { bubbles: true }));"
        " return document.getElementById('mahi-send').disabled;"
        "})()",
        STATE["context"],
    )
    send_disabled = page.evaluate("document.getElementById('mahi-send').disabled", STATE["context"])
    log(f"smoke: send button disabled={send_disabled} after typing")
    page.evaluate("document.getElementById('mahi-send').click(); 'clicked'", STATE["context"])

    status = ""
    handled = {}
    deadline = time.time() + 300
    while time.time() < deadline:
        handle_warp(page, config, handled)
        status = page.evaluate(
            "document.getElementById('mahi-status') ? document.getElementById('mahi-status').textContent : ''",
            STATE["context"],
        ) or ""
        if status == "done" or status.startswith(("turn failed", "send failed", "reply hit", "limit persists")):
            break
        time.sleep(2)
    log(f"smoke: composer status '{status}'")

    reply = ""
    try:
        messages = http_json(config, f"/api/session/{sid}/message?limit=6&order=desc", password=password).json()
        for message in messages.get("data") or []:
            if message.get("type") == "assistant":
                reply = " ".join(part.get("text") or "" for part in (message.get("content") or []))
                break
    except Exception as error:
        log(f"smoke: could not read messages ({error})")

    cleared = page.evaluate(
        "document.getElementById('mahi-input') ? document.getElementById('mahi-input').value : '<gone>'",
        STATE["context"],
    )
    ok = status == "done" and "MAHI-SMOKE" in reply and enter_ok and cleared == ""
    log(f"smoke: {'PASS' if ok else 'FAILED'} - reply: {reply.strip()[:120]!r} input_after: {cleared!r}")

    try:
        deleted = http_json(config, f"/api/session/{sid}", "DELETE", password=password)
        log(f"smoke: cleanup delete -> {deleted.status_code}")
    except Exception as error:
        log(f"smoke: cleanup failed ({error})")


def main():
    parser = argparse.ArgumentParser(description="opencode web in Firefox with the MAHI prompt box")
    parser.add_argument("--port", type=int, default=DEFAULTS["port"])
    parser.add_argument("--browser-port", type=int, default=DEFAULTS["browser_port"])
    parser.add_argument("--profile", default=DEFAULTS["profile"])
    parser.add_argument("--proxy-port", type=int, default=DEFAULTS["proxy_port"])
    parser.add_argument("--warp-cli", default=DEFAULTS["warp_cli"])
    parser.add_argument("--firefox", default=DEFAULTS["firefox"])
    parser.add_argument("--no-warp", action="store_true", help="never touch WARP (use while testing)")
    parser.add_argument("--smoke", action="store_true", help="self-test the composer, then exit")
    parser.add_argument("--smoke-dir", default=r"D:\Downloads")
    args = parser.parse_args()
    config = vars(args)

    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))

    if config["no_warp"]:
        log("WARP disabled (--no-warp); not touching WARP")
    else:
        hard_reset_warp(config)
    password = start_server(config)

    ensure_browser(config)
    page = connect_bidi(config)
    STATE["bidi"] = page

    try:
        tree = page.call("browsingContext.getTree")
        contexts = tree.get("contexts") or []
        if not contexts:
            raise SystemExit("no browsing context")
        STATE["context"] = contexts[0]["context"]

        seed = SEED_JS.replace("__ORIGIN__", json.dumps(f"http://127.0.0.1:{config['port']}")).replace(
            "__PASSWORD__", json.dumps(password)
        )
        page.call("script.addPreloadScript", {"functionDeclaration": "() => { " + seed + WIDGET_JS + " }"})
        url = f"http://127.0.0.1:{config['port']}/"
        page.call("browsingContext.navigate", {"context": STATE["context"], "url": url, "wait": "complete"})

        if not login(page, password):
            raise SystemExit("login failed")

        left = page.evaluate(CLEAR_TABS_JS, STATE["context"])
        log(f"tabs cleared ({left} left)")

        page.evaluate(seed + WIDGET_JS, STATE["context"])

        if config["smoke"]:
            smoke(page, config, password)
            return

        log(f"ready: {url}  (open a session; the composer sits at the bottom)")
        handled = {}
        while True:
            handle_warp(page, config, handled)
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            page.end()
        except Exception:
            pass
        log("stopped")


if __name__ == "__main__":
    main()
