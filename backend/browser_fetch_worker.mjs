#!/usr/bin/env node
// Headful Chrome fetch worker for portal pages that reject the plain HTTP
// client.  It is a normal browser session: no stealth plugins, CAPTCHA
// solving, proxy rotation or credential reuse.
//
// Protocol: newline-delimited JSON on stdin/stdout.
//   {"id":"1","url":"https://...","timeout":30}
//   <- {"id":"1","status_code":200,"text":"...","url":"...","title":"...","elapsed_ms":123}
//   {"cmd":"close"}

import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const chromePath = process.env.CHROME_PATH ||
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const profileDir = process.env.RY_BROWSER_PROFILE ||
  '/tmp/rentalyield_chrome_bridge_profile';
const headless = process.env.RY_BROWSER_HEADLESS === '1';
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}
function log(...args) {
  process.stderr.write(args.map(String).join(' ') + '\n');
}

fs.mkdirSync(profileDir, { recursive: true });
const activePortFile = path.join(profileDir, 'DevToolsActivePort');
try { fs.rmSync(activePortFile, { force: true }); } catch {}

const args = [
  '--remote-debugging-port=0',
  `--user-data-dir=${profileDir}`,
  '--no-sandbox', '--disable-gpu', '--no-first-run',
  '--no-default-browser-check', '--disable-crash-reporter',
  '--disable-breakpad', '--window-size=1280,900',
  '--disable-background-timer-throttling',
  '--disable-renderer-backgrounding',
  '--disable-backgrounding-occluded-windows',
  '--new-window', 'about:blank',
];
if (headless) args.unshift('--headless=new');

const chrome = spawn(chromePath, args, { stdio: 'ignore' });
chrome.on('exit', (code, signal) => {
  log('chrome exit', code, signal);
});

async function waitForPort() {
  for (let i = 0; i < 400; i++) {
    try {
      const raw = fs.readFileSync(activePortFile, 'utf8').trim();
      const port = Number(raw.split('\n')[0]);
      if (port > 0) return port;
    } catch {}
    if (chrome.exitCode !== null) throw new Error('chrome exited before debug port');
    await sleep(150);
  }
  throw new Error('timed out waiting for Chrome debug port');
}

let ws = null;
let seq = 0;
const pending = new Map();
let lastDocumentStatus = null;
let lastDocumentUrl = '';

function send(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++seq;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params }));
  });
}

async function evaluate(expression) {
  const r = await send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: true,
  });
  if (r.result && r.result.exceptionDetails) {
    throw new Error('evaluate: ' + JSON.stringify(r.result.exceptionDetails));
  }
  return r.result ? r.result.value : undefined;
}

function isChallengeTitle(title) {
  const t = String(title || '').toLowerCase();
  return t.includes('just a moment') || t.includes('attention required') ||
    t.includes('access denied') || t.includes('checking your browser');
}

async function fetchPage(request) {
  const started = Date.now();
  const timeoutMs = Math.max(10, Number(request.timeout || 30)) * 1000;
  lastDocumentStatus = null;
  lastDocumentUrl = '';
  let nav = null;
  try {
    nav = await send('Page.navigate', { url: request.url });
  } catch (e) {
    return { status_code: 0, text: '', url: request.url, title: '', error: String(e), elapsed_ms: Date.now() - started };
  }
  if (nav && nav.errorText) {
    return { status_code: 0, text: '', url: request.url, title: '', error: nav.errorText, elapsed_ms: Date.now() - started };
  }

  let info = {};
  let challengeMs = 0;
  for (;;) {
    await sleep(250);
    try {
      info = JSON.parse(await evaluate(
        'JSON.stringify({title:document.title,ready:document.readyState,url:location.href,' +
        'hasNext:!!document.getElementById("__NEXT_DATA__"),body:(document.body?document.body.innerText.slice(0,300):"")})'
      ) || '{}');
    } catch (e) {
      info = {};
    }
    const elapsed = Date.now() - started;
    if (info.hasNext && info.ready === 'complete') break;
    if (isChallengeTitle(info.title)) {
      challengeMs += 250;
      if (challengeMs >= 15000) {
        return {
          status_code: 403, text: String(await evaluate(
            'document.documentElement.outerHTML'
          ).catch(() => '') || ''), url: info.url || request.url,
          title: info.title || '', challenge: true, elapsed_ms: elapsed,
        };
      }
    }
    if (elapsed > timeoutMs) {
      let partial = '';
      try { partial = await evaluate('document.documentElement.outerHTML'); } catch {}
      return {
        status_code: 0, text: partial || '', url: info.url || request.url,
        title: info.title || '', timeout: true, elapsed_ms: elapsed,
      };
    }
  }

  let html = '';
  try { html = await evaluate('document.documentElement.outerHTML'); } catch {}
  let status = lastDocumentStatus || 200;
  if (isChallengeTitle(info.title)) status = 403;
  return {
    status_code: status, text: html || '', url: info.url || request.url,
    title: info.title || '', elapsed_ms: Date.now() - started,
  };
}

async function main() {
  const port = await waitForPort();
  let tabs = null;
  for (let i = 0; i < 100; i++) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/list`);
      if (res.ok) { tabs = await res.json(); break; }
    } catch {}
    await sleep(200);
  }
  if (!tabs) throw new Error('no Chrome debug targets');
  const tab = tabs.find((t) => t.type === 'page');
  if (!tab) throw new Error('no page target');
  ws = new WebSocket(tab.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = () => reject(new Error('CDP websocket failed'));
  });
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const p = pending.get(m.id); pending.delete(m.id);
      if (m.error) p.reject(new Error(JSON.stringify(m.error)));
      else p.resolve(m.result || {});
    } else if (m.method === 'Network.responseReceived' &&
               m.params && m.params.type === 'Document') {
      lastDocumentStatus = m.params.response.status;
      lastDocumentUrl = m.params.response.url;
    }
  };
  await send('Page.enable');
  await send('Runtime.enable');
  await send('Network.enable');
  emit({ ready: true, port, chrome_pid: chrome.pid, headless });

  let buffer = '';
  process.stdin.setEncoding('utf8');
  process.stdin.on('data', async (chunk) => {
    buffer += chunk;
    let idx;
    while ((idx = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, idx).trim();
      buffer = buffer.slice(idx + 1);
      if (!line) continue;
      let req;
      try { req = JSON.parse(line); } catch { continue; }
      if (req.cmd === 'close') {
        try { await send('Browser.close'); } catch {}
        try { await send('Browser.close'); } catch {}
        process.exit(0);
      }
      if (req.cmd === 'ping') { emit({ id: req.id, pong: true }); continue; }
      try {
        const result = await fetchPage(req);
        emit({ id: req.id, ...result });
      } catch (e) {
        emit({ id: req.id, status_code: 0, text: '', url: req.url || '',
               title: '', error: String(e && e.stack || e), elapsed_ms: 0 });
      }
    }
  });
  process.stdin.resume();
}

main().catch((e) => {
  log('fatal', e && e.stack || e);
  try { chrome.kill('SIGKILL'); } catch {}
  process.exit(1);
});
