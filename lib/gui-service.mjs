// ChatGPT 订阅号池：插件本地 HTTP 服务（页面 + API + 自动重登调度）。
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { runPool, ensurePython } from './python.mjs';
import { panelImport, panelCodexLogins, loginKey, panelConfig } from './panel.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const HOME = process.env.MAGPIE_CODEX_POOL_HOME || path.join(os.homedir(), '.magpie-codex-pool');
const SETTINGS = path.join(HOME, 'plugin-settings.json');
export const GUI_PORT = 37987;
const LOGS = [];
let timer = null;
let running = null;

function log(msg) {
  const line = `[${new Date().toLocaleString()}] ${msg}`;
  LOGS.push(line);
  if (LOGS.length > 300) LOGS.shift();
  console.log('[codex-pool]', msg);
}

export function readSettings() {
  try {
    const s = JSON.parse(fs.readFileSync(SETTINGS, 'utf8'));
    return { autoRefresh: s.autoRefresh !== false, intervalMin: Number(s.intervalMin) || 30,
      panelUrl: s.panelUrl || '', panelKey: s.panelKey || '' };
  } catch {
    return { autoRefresh: true, intervalMin: 30, panelUrl: '', panelKey: '' };
  }
}
function writeSettings(s) {
  fs.mkdirSync(HOME, { recursive: true });
  fs.writeFileSync(SETTINGS, JSON.stringify(s, null, 1), { mode: 0o600 });
}

function mask(email) {
  if (!email || !email.includes('@')) return email || '';
  const [n, d] = email.split('@');
  if (n.length <= 2) return n[0] + '***@' + d;
  return n.slice(0, 2) + '***' + n.slice(-1) + '@' + d;
}

function parseTxt(text) {
  const rows = [];
  for (const raw of String(text || '').split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const parts = line.split(/\s*-{3,}\s*|----/);
    const email = (parts[0] || '').trim();
    const password = (parts[1] || '').trim();
    const totp = (parts[2] || '').trim();
    if (email.includes('@') && password) rows.push({ email, password, totp });
  }
  return rows;
}

async function accountsView() {
  let vault = { accounts: [] };
  let vaultErr = '';
  try { vault = await runPool({ action: 'list' }); } catch (e) { vaultErr = String(e.message || e); }
  let logins = [];
  let panelErr = '';
  try { logins = await panelCodexLogins(); } catch (e) { panelErr = String(e.message || e); }
  const byKey = new Map();
  for (const l of logins) byKey.set(loginKey(l), l);
  const accounts = (vault.accounts || []).map((a) => {
    const l = byKey.get(String(a.email).toLowerCase());
    return {
      ...a, masked: mask(a.email),
      state: l ? (l.lapsed ? 'lapsed' : 'ok') : 'not-in-magpie',
      lapsed: l?.lapsed || '',
      inMagpie: !!l,
      plan: a.plan || l?.plan || '',
    };
  });
  const st = readSettings();
  const pc = panelConfig();
  return { accounts, panelErr, vaultErr,
    settings: { autoRefresh: st.autoRefresh, intervalMin: st.intervalMin,
      panelUrl: st.panelUrl || pc.base, hasPanelKey: !!pc.key },
    panel: pc.base, logs: LOGS.slice(-100) };
}

async function doImport(text, proxy) {
  const rows = parseTxt(text);
  const results = [];
  const files = [];
  for (const row of rows) {
    try {
      const r = await runPool({ action: 'login', email: row.email, password: row.password, totp: row.totp, proxy: proxy || '' });
      if (r.ok) {
        files.push(r.auth_json);
        results.push({ email: row.email, ok: true, plan: r.plan });
        log(`登录 ${mask(row.email)} plan=${r.plan || ''} OK`);
      } else {
        results.push({ email: row.email, ok: false, error: r.error });
        log(`登录 ${mask(row.email)} 失败: ${r.error}`);
      }
    } catch (e) {
      results.push({ email: row.email, ok: false, error: String(e.message || e) });
      log(`登录 ${mask(row.email)} 异常: ${e.message || e}`);
    }
  }
  if (files.length) {
    try {
      const res = await panelImport(files);
      for (const r of res.results || []) {
        log(`导入 ${r.user || r.file} -> ${r.status} ${r.error || ''}`);
        const hit = results.find((x) => x.ok && String(x.email).toLowerCase() === String(r.user || '').toLowerCase().split(' · ')[0]);
        if (hit) { hit.import = r.status; hit.importError = r.error || ''; }
      }
    } catch (e) {
      log(`面板导入失败: ${e.message || e}`);
      results.push({ email: '(panel)', ok: false, error: String(e.message || e) });
    }
  }
  return results;
}

async function doRefresh(emails, all) {
  const r = await runPool({ action: 'refresh', emails: emails || [], all: !!all });
  const files = [];
  const results = [];
  for (const x of r.results || []) {
    if (x.ok) { files.push(x.auth_json); results.push({ email: x.email, ok: true, plan: x.plan }); log(`重登 ${mask(x.email)} OK`); }
    else { results.push({ email: x.email, ok: false, error: x.error }); log(`重登 ${mask(x.email)} 失败: ${x.error}`); }
  }
  if (files.length) {
    try {
      const res = await panelImport(files);
      for (const x of res.results || []) log(`导入 ${x.user || x.file} -> ${x.status} ${x.error || ''}`);
    } catch (e) {
      log(`面板导入失败: ${e.message || e}`);
      results.push({ email: '(panel)', ok: false, error: String(e.message || e) });
    }
  }
  return results;
}

async function autoCheck() {
  if (running) return;
  running = (async () => {
    try {
      const settings = readSettings();
      if (!settings.autoRefresh) return;
      const logins = await panelCodexLogins();
      const lapsed = logins.filter((l) => l.lapsed).map((l) => loginKey(l));
      if (!lapsed.length) return;
      const vault = await runPool({ action: 'list' });
      const have = new Set((vault.accounts || []).map((a) => String(a.email).toLowerCase()));
      const todo = lapsed.filter((e) => have.has(e));
      if (!todo.length) return;
      log(`自动重登: 发现失效账号 ${todo.map(mask).join(', ')}`);
      await doRefresh(todo, false);
    } catch (e) {
      log(`自动重登检查失败: ${e.message || e}`);
    } finally { running = null; }
  })();
  await running;
}

function schedule() {
  if (timer) clearInterval(timer);
  const s = readSettings();
  if (!s.autoRefresh) return;
  timer = setInterval(() => { autoCheck().catch(() => {}); }, Math.max(1, s.intervalMin) * 60000);
  timer.unref?.();
  setTimeout(() => { autoCheck().catch(() => {}); }, 5000).unref?.();
}

function json(res, code, obj) {
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(obj));
}

export async function startGuiServer({ port = GUI_PORT } = {}) {
  const server = http.createServer(async (req, res) => {
    try {
      const u = new URL(req.url, 'http://127.0.0.1');
      if (u.pathname === '/ui' || u.pathname === '/ui/') {
        const html = fs.readFileSync(path.join(HERE, '..', 'gui', 'app.html'), 'utf8');
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
        res.end(html);
        return;
      }
      if (u.pathname === '/api/accounts' && req.method === 'GET') return json(res, 200, await accountsView());
      if (u.pathname === '/api/settings' && req.method === 'GET') return json(res, 200, readSettings());
      if (u.pathname === '/api/settings' && req.method === 'POST') {
        const body = await readBody(req);
        const cur = readSettings();
        const s = { autoRefresh: body.autoRefresh !== false, intervalMin: Math.max(1, Number(body.intervalMin) || 30),
          panelUrl: (body.panelUrl !== undefined ? String(body.panelUrl) : cur.panelUrl).trim(),
          panelKey: (body.panelKey !== undefined && String(body.panelKey).trim() !== '' ? String(body.panelKey).trim() : cur.panelKey) };
        writeSettings(s); schedule();
        return json(res, 200, { ok: true, settings: { autoRefresh: s.autoRefresh, intervalMin: s.intervalMin, panelUrl: s.panelUrl, hasPanelKey: !!s.panelKey } });
      }
      if (u.pathname === '/api/import' && req.method === 'POST') {
        const body = await readBody(req);
        return json(res, 200, { ok: true, results: await doImport(body.text || '', body.proxy || '') });
      }
      if (u.pathname === '/api/refresh' && req.method === 'POST') {
        const body = await readBody(req);
        return json(res, 200, { ok: true, results: await doRefresh(body.emails || [], !!body.all) });
      }
      if (u.pathname === '/api/sync' && req.method === 'POST') {
        await autoCheck();
        return json(res, 200, { ok: true });
      }
      if (u.pathname === '/api/logs' && req.method === 'GET') return json(res, 200, { logs: LOGS.slice(-200) });
      return json(res, 404, { ok: false, error: 'not_found' });
    } catch (e) {
      log(`API 错误: ${e.message || e}`);
      return json(res, 500, { ok: false, error: String(e.message || e) });
    }
  });
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(port, '127.0.0.1', resolve); });
  log(`GUI 服务已启动: http://127.0.0.1:${port}/ui`);
  ensurePython().then((py) => log(`python 就绪: ${py}`)).catch((e) => log(`python 准备失败: ${e.message || e}`));
  schedule();
  return { server, port };
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let s = '';
    req.on('data', (d) => { s += d; if (s.length > 1 << 20) req.destroy(); });
    req.on('end', () => { try { resolve(s ? JSON.parse(s) : {}); } catch { reject(new Error('bad_json')); } });
    req.on('error', reject);
  });
}
