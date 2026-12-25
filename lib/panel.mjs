// Magpie 面板 API 客户端（同机）：导入 codex 账号、读 codex 账号状态。
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

function pluginSettings() {
  try {
    const home = process.env.MAGPIE_CODEX_POOL_HOME || path.join(os.homedir(), '.magpie-codex-pool');
    return JSON.parse(fs.readFileSync(path.join(home, 'plugin-settings.json'), 'utf8'));
  } catch { return {}; }
}

export function panelConfig() {
  const st = pluginSettings();
  const base = (process.env.MAGPIE_PANEL_URL || st.panelUrl || 'http://127.0.0.1:3430').replace(/\/$/, '');
  let key = process.env.MAGPIE_PANEL_KEY || process.env.MAGPIE_WEB_KEY || st.panelKey || '';
  if (!key) {
    for (const p of [path.join(os.homedir(), '.magpie_panel_key'), '/opt/magpie/.magpie_panel_key', '/root/.magpie_panel_key', '/home/magpie/.magpie_panel_key']) {
      try { key = fs.readFileSync(p, 'utf8').trim(); break; } catch {}
    }
  }
  return { base, key };
}

let activeBase = null;
async function detectBase() {
  if (activeBase) return activeBase;
  const cands = [];
  const add = (b) => { if (b && !cands.includes(b)) cands.push(b.replace(/\/$/, '')); };
  add(process.env.MAGPIE_PANEL_URL);
  add('http://127.0.0.1:3430');
  add('http://100.121.55.20:3430');
  add('http://localhost:3430');
  for (const base of cands) {
    try {
      const r = await fetch(`${base}/api/providers`, { redirect: 'manual', signal: AbortSignal.timeout(3000) });
      if (r.status === 200 || r.status === 401 || r.status === 403) { activeBase = base; return base; }
    } catch {}
  }
  return cands[0] || 'http://127.0.0.1:3430';
}

let cookieJar = '';
async function panelFetch(pathname, { method = 'GET', body, headers = {}, retry = true } = {}) {
  const { key } = panelConfig();
  const base = await detectBase();
  const doFetch = async () => fetch(base + pathname, {
    method,
    headers: { ...(body ? { 'Content-Type': 'application/json' } : {}), ...(cookieJar ? { Cookie: cookieJar } : {}), ...headers },
    body: body ? JSON.stringify(body) : undefined,
    redirect: 'manual',
  });
  let r = await doFetch();
  if (r.status === 401 || r.status === 403) {
    if (retry && key) {
      // 用 panel key 登录拿 cookie
      const lr = await fetch(`${base}/?k=${encodeURIComponent(key)}`, { redirect: 'manual' });
      const sc = (lr.headers.getSetCookie?.() || [lr.headers.get('set-cookie') || '']).filter(Boolean);
      cookieJar = sc.map((s) => s.split(';')[0]).join('; ');
      r = await doFetch();
    }
  }
  const text = await r.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { raw: text.slice(0, 300) }; }
  return { status: r.status, ok: r.ok, data };
}

export async function panelImport(files) {
  const r = await panelFetch('/api/signin/import', { method: 'POST', body: { agent: 'codex', files } });
  if (!r.ok) throw new Error(`panel import HTTP ${r.status}: ${JSON.stringify(r.data).slice(0, 200)}`);
  return r.data;
}

export async function panelCodexLogins() {
  const r = await panelFetch('/api/providers');
  if (!r.ok) throw new Error(`panel providers HTTP ${r.status}`);
  const p = (r.data?.providers || []).find((x) => x.id === 'codex');
  return (p?.account?.logins) || [];
}

export function loginKey(l) {
  return String(l.user || '').split(' · ')[0].trim().toLowerCase();
}
