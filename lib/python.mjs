// 运行插件自带的 python 登录脚本（pool_login.py），首次自动建 venv 并装依赖。
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PY_DIR = path.join(HERE, '..', 'python');
const SCRIPT = path.join(PY_DIR, 'pool_login.py');
const HOME = process.env.MAGPIE_CODEX_POOL_HOME || path.join(os.homedir(), '.magpie-codex-pool');
const VENV = path.join(HOME, 'python-venv');
const VENV_PY = path.join(VENV, 'bin', 'python');

function run(cmd, args, { input = '', timeout = 180000 } = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(cmd, args, { stdio: ['pipe', 'pipe', 'pipe'], env: { ...process.env, MAGPIE_CODEX_POOL_HOME: HOME } });
    let out = '', err = '';
    const t = setTimeout(() => child.kill(), timeout);
    child.stdout.on('data', (d) => { out += d; });
    child.stderr.on('data', (d) => { err += d; });
    child.on('error', (e) => { clearTimeout(t); reject(e); });
    child.on('close', (code) => { clearTimeout(t); resolve({ code, out, err }); });
    child.stdin.end(input);
  });
}

async function pythonOk(cmd) {
  const r = await run(cmd, ['-c', 'import curl_cffi, cryptography'], { timeout: 20000 }).catch(() => null);
  return r && r.code === 0;
}

let ensurePromise = null;
export async function ensurePython() {
  if (ensurePromise) return ensurePromise;
  ensurePromise = (async () => {
    if (fs.existsSync(VENV_PY) && await pythonOk(VENV_PY)) return VENV_PY;
    if (await pythonOk('python3')) return 'python3';
    const req = path.join(PY_DIR, 'requirements.txt');
    const mirrors = ['', '-i', 'https://pypi.tuna.tsinghua.edu.cn/simple'];
    const pipTry = async (pip, args) => {
      for (const m of mirrors) {
        const extra = m ? [m, 'https://pypi.tuna.tsinghua.edu.cn/simple'] : [];
        const r = await run(pip, ['install', '-q', ...extra, '-r', req], { timeout: 600000 }).catch(() => null);
        if (r && r.code === 0) return true;
      }
      return false;
    };
    // 1) venv
    try {
      fs.mkdirSync(HOME, { recursive: true });
      await run('python3', ['-m', 'venv', VENV], { timeout: 120000 });
      const pip = path.join(VENV, 'bin', 'pip');
      if (await pipTry(pip) && await pythonOk(VENV_PY)) return VENV_PY;
    } catch {}
    // 2) 系统 pip（--user 或 --break-system-packages）
    for (const args of [['-m', 'pip', 'install', '-q', '--user', '-r', req], ['-m', 'pip', 'install', '-q', '--break-system-packages', '-r', req]]) {
      await run('python3', args, { timeout: 600000 }).catch(() => null);
      if (await pythonOk('python3')) return 'python3';
    }
    throw new Error('python deps install failed (curl_cffi/cryptography missing)');
  })();
  try { return await ensurePromise; } finally { ensurePromise = null; }
}

export async function runPool(payload) {
  const py = await ensurePython();
  const r = await run(py, [SCRIPT], { input: JSON.stringify(payload), timeout: 300000 });
  if (!r.out.trim()) throw new Error('python no output: ' + r.err.slice(0, 300));
  try { return JSON.parse(r.out.trim().split('\n').pop()); }
  catch { throw new Error('python bad json: ' + r.out.slice(0, 300)); }
}
