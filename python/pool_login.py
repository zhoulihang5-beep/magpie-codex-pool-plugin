#!/usr/bin/env python3
"""magpie-codex-pool — 给 Magpie 内置 ChatGPT(Codex) 订阅批量导入账号、
加密保存登录凭证（邮箱/密码/TOTP）、并在账号失效时自动重登。

流程：用「邮箱 + 密码 + TOTP」走 Codex OAuth（与 Magpie「在浏览器里登录」同一个
client_id：app_EMoamEEZ73f0CkXaXp7hrann）拿到 Codex token，再调 Magpie 面板的
POST /api/signin/import 导入（Magpie 会用自己的 refresh 逻辑保存）。

用法：
  pool.py import accounts.txt         批量导入（每行 email----password----totp）
  pool.py refresh                     重登面板里失效(lapsed)的账号
  pool.py refresh --all               重登 vault 里全部账号
  pool.py list                        列出 vault 账号与面板状态
  pool.py daemon --interval 1800      定时检查并自动重登
  pool.py test email password [totp]  只测一次登录（不入库）
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import re
import secrets
import struct
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from curl_cffi import requests as cffi
except ImportError:
    cffi = None
try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:
    Fernet = None

AUTH = "https://auth.openai.com"
CLIENT = "app_EMoamEEZ73f0CkXaXp7hrann"
REDIRECT = "http://localhost:1455/auth/callback"
SCOPE = "openid profile email offline_access api.connectors.read api.connectors.invoke"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36")

HOME = Path(os.environ.get("MAGPIE_CODEX_POOL_HOME") or (Path.home() / ".magpie-codex-pool"))
VAULT = HOME / "vault.enc"
KEYFILE = HOME / "master.key"
ACCOUNTS_DIR = HOME / "accounts"
PANEL = os.environ.get("MAGPIE_PANEL_URL", "http://100.121.55.20:3430").rstrip("/")
PANEL_KEY_FILE = Path(os.environ.get("MAGPIE_PANEL_KEY_FILE") or (Path.home() / ".magpie_panel_key"))


def log(msg: str) -> None:
    print(msg, flush=True)


def mask(email: str) -> str:
    if "@" not in email:
        return email
    name, dom = email.split("@", 1)
    if len(name) <= 2:
        return name[:1] + "***@" + dom
    return name[:2] + "***" + name[-1:] + "@" + dom


def jwt_payload(tok: str) -> dict:
    try:
        p = tok.split(".")[1]
        p += "=" * ((4 - len(p) % 4) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception:
        return {}


def totp_now(secret: str) -> str:
    s = secret.replace(" ", "").upper()
    s += "=" * ((8 - len(s) % 8) % 8)
    key = base64.b32decode(s)
    counter = int(time.time() // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = digest[19] & 0x0F
    code = (struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF) % 1000000
    return f"{code:06d}"


# ------------------------------------------------------------------ vault
def _vault_key() -> bytes:
    HOME.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(HOME, 0o700)
    except OSError:
        pass
    if KEYFILE.exists():
        key = KEYFILE.read_bytes().strip()
    else:
        key = Fernet.generate_key()
        fd = os.open(str(KEYFILE), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
    return key


def load_vault() -> dict:
    if not VAULT.exists():
        return {}
    try:
        data = Fernet(_vault_key()).decrypt(VAULT.read_bytes())
        return json.loads(data)
    except (InvalidToken, Exception) as e:
        raise SystemExit(f"无法读取凭证库 {VAULT}: {e}")


def save_vault(v: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    os.chmod(HOME, 0o700)
    data = Fernet(_vault_key()).encrypt(json.dumps(v, ensure_ascii=False).encode())
    tmp = VAULT.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, VAULT)
    os.chmod(VAULT, 0o600)


# ------------------------------------------------------------------ login
def _headers(ref: str, device_id: str, json_body: bool = True) -> dict:
    h = {
        "accept": "application/json",
        "accept-language": "zh-CN,zh;q=0.9",
        "origin": AUTH,
        "user-agent": UA,
        "oai-device-id": device_id,
        "referer": AUTH + ref,
        "sec-ch-ua": '"Chromium";v="145", "Google Chrome";v="145", "Not/A)Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
    }
    if json_body:
        h["content-type"] = "application/json"
    return h


def _extract_workspaces(html: str) -> list[dict]:
    """从 consent 页面解析 workspace 选项（value + 可见名称）。"""
    out = []
    for m in re.finditer(r'<input[^>]*name="workspace_id"[^>]*value="([^"]+)"[^>]*>', html):
        val = m.group(1)
        seg = html[max(0, m.start() - 1200):m.end() + 1200]
        txt = re.sub(r"<[^>]+>", " ", seg)
        txt = re.sub(r"\s+", " ", txt).strip()
        name = ""
        mm = re.search(r"(Personal|Team|Plus|Pro|Business|Enterprise|Workspace|Organization|Org)[^<]{0,40}", txt)
        if mm:
            name = mm.group(0).strip()[:60]
        out.append({"id": val, "name": name})
    return out


def codex_login(email: str, password: str, totp_secret: str = "", proxy: str = "",
                workspace: str | None = None, verbose: bool = True) -> dict:
    """走 Codex OAuth 密码+TOTP 登录，返回 token dict 与账号信息。失败抛 RuntimeError。"""
    if cffi is None:
        raise RuntimeError("缺少 curl_cffi，请先 pip install -r requirements.txt")
    from utils.pkce import generate_pkce
    from utils.sentinel import build_sentinel_token

    kwargs = {"impersonate": "chrome110"}
    if proxy:
        kwargs["proxy"] = proxy
    s = cffi.Session(**kwargs)
    device_id = str(uuid.uuid4())
    verifier, challenge = generate_pkce()
    state = secrets.token_urlsafe(24)
    s.cookies.set("oai-did", device_id, domain=".auth.openai.com")
    s.cookies.set("oai-did", device_id, domain="auth.openai.com")

    params = {
        "client_id": CLIENT, "redirect_uri": REDIRECT, "scope": SCOPE,
        "response_type": "code", "response_mode": "query", "state": state,
        "nonce": secrets.token_urlsafe(16), "code_challenge": challenge,
        "code_challenge_method": "S256", "login_hint": email,
        "screen_hint": "login_or_signup", "max_age": "0",
        "id_token_add_organizations": "true", "codex_cli_simplified_flow": "true",
        "originator": "codex_cli_rs", "device_id": device_id,
    }
    r1 = s.get(f"{AUTH}/api/accounts/authorize?{urllib.parse.urlencode(params)}",
               headers={"user-agent": UA}, allow_redirects=True, timeout=30)
    if r1.status_code not in (200, 302):
        raise RuntimeError(f"authorize 失败 HTTP {r1.status_code}")

    h = _headers("/log-in", device_id)
    sv, sc = build_sentinel_token(s, device_id, "password_verify")
    h["openai-sentinel-token"] = sv
    if sc:
        s.cookies.set("oai-sc", sc, domain=".openai.com")
    r2 = s.post(f"{AUTH}/api/accounts/password/verify", headers=h,
                json={"password": password}, timeout=30)
    if r2.status_code != 200:
        raise RuntimeError(f"密码验证失败 HTTP {r2.status_code}: {r2.text[:160]}")
    d2 = r2.json() if r2.text else {}
    page = d2.get("page") or {}
    ptype = page.get("type")
    code = ""
    cu = str(d2.get("continue_url") or "")

    if ptype == "mfa_challenge":
        payload = page.get("payload") or {}
        factor = payload.get("factor_id") or (payload.get("factors") or [{}])[0].get("id", "")
        if not factor:
            raise RuntimeError("MFA 挑战缺少 factor_id")
        if not totp_secret:
            raise RuntimeError("账号启用了 MFA，但未提供 TOTP secret")
        hh = _headers(f"/mfa-challenge/{factor}", device_id)
        sv2, sc2 = build_sentinel_token(s, device_id, "verify_mfa")
        hh["openai-sentinel-token"] = sv2
        if sc2:
            s.cookies.set("oai-sc", sc2, domain=".openai.com")
        r3 = s.post(f"{AUTH}/api/accounts/mfa/verify", headers=hh,
                    json={"id": factor, "type": "totp", "code": totp_now(totp_secret)}, timeout=30)
        if r3.status_code != 200:
            raise RuntimeError(f"MFA 验证失败 HTTP {r3.status_code}: {r3.text[:160]}")
        d3 = r3.json() if r3.text else {}
        ptype = (d3.get("page") or {}).get("type")
        cu = str(d3.get("continue_url") or "")
    elif ptype == "sign_in_with_chatgpt_codex_consent":
        pass
    elif "code=" in cu:
        code = (urllib.parse.parse_qs(urllib.parse.urlparse(cu).query).get("code") or [""])[0]
    else:
        raise RuntimeError(f"未知的登录页面类型: {ptype} {str(d2)[:200]}")

    workspace_id = ""
    if not code:
        # consent 页面 → 选 workspace
        r4 = s.get(cu, headers={"user-agent": UA}, allow_redirects=True, timeout=30)
        if r4.status_code != 200:
            raise RuntimeError(f"consent 页面加载失败 HTTP {r4.status_code}")
        ws_list = _extract_workspaces(r4.text)
        if not ws_list:
            raise RuntimeError("consent 页面没有 workspace 选项")
        chosen = ws_list[0]
        if workspace:
            for w in ws_list:
                if workspace in (w["id"], w["name"]):
                    chosen = w
                    break
        workspace_id = chosen["id"]
        r5 = s.post(f"{AUTH}/api/accounts/workspace/select",
                    headers={"content-type": "application/json", "accept": "application/json",
                             "origin": AUTH, "user-agent": UA, "oai-device-id": device_id,
                             "referer": f"{AUTH}/sign-in-with-chatgpt/codex/consent"},
                    json={"workspace_id": workspace_id}, timeout=30)
        if r5.status_code != 200:
            raise RuntimeError(f"workspace/select 失败 HTTP {r5.status_code}: {r5.text[:160]}")
        cu2 = str((r5.json() or {}).get("continue_url") or "")
        if "code=" in cu2:
            code = (urllib.parse.parse_qs(urllib.parse.urlparse(cu2).query).get("code") or [""])[0]
        if not code:
            raise RuntimeError(f"workspace/select 没有返回 code: {cu2[:160]}")

    form = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": REDIRECT, "client_id": CLIENT, "code_verifier": verifier,
    })
    r6 = s.post(f"{AUTH}/oauth/token",
                headers={"content-type": "application/x-www-form-urlencoded",
                         "accept": "application/json", "user-agent": UA,
                         "origin": AUTH, "referer": AUTH + "/"},
                data=form, timeout=60)
    if r6.status_code != 200:
        raise RuntimeError(f"换 token 失败 HTTP {r6.status_code}: {r6.text[:160]}")
    tok = r6.json()
    at = tok.get("access_token", "")
    if not at:
        raise RuntimeError("token 响应没有 access_token")
    ca = jwt_payload(at)
    ci = jwt_payload(tok.get("id_token", ""))
    auth_claim = ca.get("https://api.openai.com/auth") or {}
    account_id = auth_claim.get("chatgpt_account_id") or ""
    plan = auth_claim.get("chatgpt_plan_type") or ""
    email_out = ci.get("email") or email
    exp = int(ca.get("exp") or (time.time() + int(tok.get("expires_in") or 3600)))
    return {
        "email": email_out, "plan": plan, "account_id": account_id,
        "workspace_id": workspace_id, "access_token": at,
        "refresh_token": tok.get("refresh_token", ""),
        "id_token": tok.get("id_token", ""), "expires_at": exp,
    }


def auth_json(rec: dict) -> str:
    return json.dumps({
        "type": "codex", "email": rec.get("email", ""),
        "tokens": {
            "id_token": rec.get("id_token", ""),
            "access_token": rec.get("access_token", ""),
            "refresh_token": rec.get("refresh_token", ""),
            "account_id": rec.get("account_id", ""),
        },
    }, ensure_ascii=False)


# ------------------------------------------------------------------ panel
def panel_opener():
    key = PANEL_KEY_FILE.read_text().strip()
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.open(f"{PANEL}/?k={key}", timeout=30).read()
    return op


def panel_import(op, files: list[str]) -> dict:
    body = json.dumps({"agent": "codex", "files": files}).encode()
    req = urllib.request.Request(f"{PANEL}/api/signin/import", data=body,
                                 headers={"Content-Type": "application/json"})
    with op.open(req, timeout=180) as r:
        return json.loads(r.read())


def panel_codex_logins(op) -> list[dict]:
    with op.open(f"{PANEL}/api/providers", timeout=60) as r:
        d = json.loads(r.read())
    for p in d.get("providers", []):
        if p.get("id") == "codex":
            return (p.get("account") or {}).get("logins") or []
    return []


def login_key(l: dict) -> str:
    return str(l.get("user", "")).split(" · ")[0].strip().lower()


def panel_lapsed(op) -> dict[str, str]:
    out = {}
    for l in panel_codex_logins(op):
        if l.get("lapsed"):
            out[login_key(l)] = str(l["lapsed"])
    return out


# ------------------------------------------------------------------ commands
def parse_txt(path: str) -> list[tuple[str, str, str]]:
    rows = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = re.split(r"\s*-{3,}\s*", line)
        if len(parts) < 2:
            parts = line.split("----")
        email = parts[0].strip()
        password = parts[1].strip() if len(parts) > 1 else ""
        totp = parts[2].strip() if len(parts) > 2 else ""
        if "@" in email and password:
            rows.append((email, password, totp))
    return rows


def cmd_import(args) -> int:
    rows = parse_txt(args.file)
    if not rows:
        log("没有可解析的账号行（格式：email----password----totp）")
        return 1
    vault = load_vault()
    files, results = [], []
    for email, password, totp in rows:
        try:
            rec = codex_login(email, password, totp, proxy=args.proxy,
                              workspace=args.workspace, verbose=False)
            rec.update({"password": password, "totp": totp, "last_login": int(time.time())})
            vault[rec["email"].lower()] = rec
            save_vault(vault)
            files.append(auth_json(rec))
            results.append({"email": email, "ok": True, "plan": rec.get("plan"), "acct": rec.get("account_id")})
            log(f"[登录] {mask(email)} plan={rec.get('plan')} account={rec.get('account_id','')[:8]}… OK")
        except Exception as e:
            results.append({"email": email, "ok": False, "error": str(e)})
            log(f"[登录] {mask(email)} 失败: {e}")
    if files and not args.no_import:
        try:
            op = panel_opener()
            res = panel_import(op, files)
            for r in res.get("results", []):
                log(f"[导入] {r.get('user') or r.get('file')} -> {r.get('status')} {r.get('error') or ''}")
        except Exception as e:
            log(f"[导入] 面板导入失败: {e}")
    return 0 if any(r.get("ok") for r in results) else 1


def cmd_refresh(args) -> int:
    vault = load_vault()
    if not vault:
        log("vault 为空，先 import")
        return 1
    try:
        op = panel_opener()
        lapsed = panel_lapsed(op)
    except Exception as e:
        log(f"读取面板状态失败: {e}")
        op, lapsed = None, {}
    targets = []
    for email, rec in vault.items():
        if args.all or email in lapsed or args.emails:
            if args.emails and email not in [e.lower() for e in args.emails]:
                continue
            targets.append((email, rec))
    if not targets:
        log("没有需要重登的账号")
        return 0
    files = []
    for email, rec in targets:
        try:
            new = codex_login(email, rec.get("password", ""), rec.get("totp", ""),
                              proxy=args.proxy or rec.get("proxy", ""), workspace=rec.get("workspace_id") or None,
                              verbose=False)
            new.update({"password": rec.get("password", ""), "totp": rec.get("totp", ""),
                        "last_login": int(time.time()), "last_refresh": int(time.time())})
            vault[email] = new
            save_vault(vault)
            files.append(auth_json(new))
            log(f"[重登] {mask(email)} plan={new.get('plan')} OK")
        except Exception as e:
            log(f"[重登] {mask(email)} 失败: {e}")
    if files and op is not None and not args.no_import:
        try:
            res = panel_import(op, files)
            for r in res.get("results", []):
                log(f"[导入] {r.get('user') or r.get('file')} -> {r.get('status')} {r.get('error') or ''}")
        except Exception as e:
            log(f"[导入] 失败: {e}")
    return 0


def cmd_list(args) -> int:
    vault = load_vault()
    if not vault:
        log("vault 为空")
        return 0
    lapsed = {}
    try:
        op = panel_opener()
        lapsed = panel_lapsed(op)
    except Exception:
        pass
    now = int(time.time())
    for email, rec in sorted(vault.items()):
        exp = int(rec.get("expires_at") or 0)
        left = exp - now
        state = "lapsed" if email in lapsed else ("expired" if left < 0 else "ok")
        log(f"{mask(email):28} plan={rec.get('plan',''):5} token={'+' if left>=0 else ''}{left//60}m state={state} "
            f"last_login={time.strftime('%m-%d %H:%M', time.localtime(rec.get('last_login',0)))}")
        if email in lapsed:
            log(f"    {lapsed[email][:120]}")
    return 0


def cmd_daemon(args) -> int:
    while True:
        try:
            cmd_refresh(args)
        except Exception as e:
            log(f"[daemon] {e}")
        if args.once:
            return 0
        time.sleep(args.interval)


def cmd_test(args) -> int:
    try:
        rec = codex_login(args.email, args.password, args.totp or "", proxy=args.proxy,
                          workspace=args.workspace)
        log(f"登录成功: email={rec['email']} plan={rec['plan']} account_id={rec['account_id']} "
            f"token_exp={time.strftime('%Y-%m-%d %H:%M', time.localtime(rec['expires_at']))} "
            f"refresh={'yes' if rec['refresh_token'] else 'no'}")
        return 0
    except Exception as e:
        log(f"登录失败: {e}")
        return 1


def _json_out(obj):
    print(json.dumps(obj, ensure_ascii=False))


def main() -> int:
    """stdin JSON 协议（插件调用）：
    {"action":"login","email":...,"password":...,"totp":...,"proxy":...}
    {"action":"refresh","emails":[...],"all":false,"proxy":...}
    {"action":"list"}
    """
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except Exception as e:
        _json_out({"ok": False, "error": f"bad_json: {e}"})
        return 1
    action = data.get("action")
    try:
        if action == "login":
            email = str(data.get("email") or "").strip()
            password = str(data.get("password") or "")
            totp = str(data.get("totp") or "").strip()
            proxy = str(data.get("proxy") or "").strip()
            if not email or not password:
                _json_out({"ok": False, "error": "missing_login"})
                return 0
            rec = codex_login(email, password, totp, proxy=proxy, workspace=data.get("workspace"), verbose=False)
            rec.update({"password": password, "totp": totp, "last_login": int(time.time())})
            vault = load_vault()
            vault[rec["email"].lower()] = rec
            save_vault(vault)
            _json_out({"ok": True, "email": rec["email"], "plan": rec.get("plan"),
                       "account_id": rec.get("account_id"), "expires_at": rec.get("expires_at"),
                       "auth_json": auth_json(rec)})
            return 0
        if action == "refresh":
            vault = load_vault()
            if not vault:
                _json_out({"ok": True, "results": []})
                return 0
            emails = [e.lower() for e in (data.get("emails") or [])]
            allf = bool(data.get("all"))
            proxy = str(data.get("proxy") or "").strip()
            results = []
            for email, rec in vault.items():
                if not allf and emails and email not in emails:
                    continue
                try:
                    new = codex_login(email, rec.get("password", ""), rec.get("totp", ""),
                                      proxy=proxy or rec.get("proxy", ""),
                                      workspace=rec.get("workspace_id") or None, verbose=False)
                    new.update({"password": rec.get("password", ""), "totp": rec.get("totp", ""),
                                "last_login": int(time.time()), "last_refresh": int(time.time())})
                    vault[email] = new
                    save_vault(vault)
                    results.append({"ok": True, "email": email, "plan": new.get("plan"),
                                    "auth_json": auth_json(new)})
                except Exception as e:
                    results.append({"ok": False, "email": email, "error": str(e)})
            _json_out({"ok": True, "results": results})
            return 0
        if action == "list":
            vault = load_vault()
            _json_out({"ok": True, "accounts": [
                {"email": k, "plan": v.get("plan"), "account_id": v.get("account_id"),
                 "last_login": v.get("last_login"), "expires_at": v.get("expires_at")}
                for k, v in vault.items()]})
            return 0
        _json_out({"ok": False, "error": f"unknown_action: {action}"})
        return 0
    except Exception as e:
        _json_out({"ok": False, "error": str(e)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
