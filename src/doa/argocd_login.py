"""Login ulang ArgoCD: SSO lewat browser (OIDC code + PKCE) atau akun lokal, lalu simpan token ke ~/.doa/.env.

Sesi hasil login hanya dipegang di memori. Bila DOA_ARGOCD_ACCOUNT diisi dan pemakai berhak, sesi itu dipakai
sekali untuk menerbitkan token akun tersebut (mis. akun read-only); bila tidak, sesi itu sendiri yang disimpan.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import http.server
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from . import __version__, config
from .argocd import NAME_RE, ArgoClient, _NoRedirect, base_url, expiry_text
from .client import ApiError

# Redirect yang didaftarkan ArgoCD untuk client CLI-nya; port tidak bisa diganti.
CALLBACK_PORT = 8085
REDIRECT = f"http://localhost:{CALLBACK_PORT}/auth/callback"


def _say(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _https(url: str, label: str) -> str:
    if not url.startswith("https://"):
        raise ApiError(0, f"{label} bukan https: {url!r}")
    return url


def _oidc_json(url: str, form: dict | None = None) -> dict:
    data = urllib.parse.urlencode(form).encode() if form else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": f"doa/{__version__}",
                                                          "Accept": "application/json"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, "SSO menolak permintaan (kode login kedaluwarsa atau diblok proxy)") from None
    except (OSError, ValueError) as e:
        raise ApiError(0, f"SSO tidak bisa dihubungi: {e}") from None


def _wait_code(server: http.server.HTTPServer, state: str, timeout: float) -> str:
    """Tunggu callback browser; hanya menerima state yang cocok."""
    got: dict[str, str] = {}

    class H(http.server.BaseHTTPRequestHandler):
        timeout = 5

        def do_GET(self):  # noqa: N802
            u = urllib.parse.urlsplit(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            ok = u.path == "/auth/callback" and hmac.compare_digest(q.get("state", "").encode(), state.encode())
            if ok:
                got.update(q)
            text = ("Login diterima. Silakan kembali ke terminal." if ok and q.get("code") else "Permintaan ditolak.")
            body = f"<!doctype html><meta charset=utf-8><title>doa</title><p>{text}</p>".encode()
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):          # URL callback memuat kode login: jangan dicetak
            pass

    server.RequestHandlerClass = H
    end = time.monotonic() + timeout
    while not got:
        left = end - time.monotonic()
        if left <= 0:
            raise ApiError(0, f"login SSO tidak selesai dalam {int(timeout)} detik")
        server.timeout = min(left, 1)
        server.handle_request()
    if not got.get("code"):
        raise ApiError(0, f"login SSO gagal: {got.get('error_description') or got.get('error') or 'tanpa kode'}")
    return got["code"]


def _claims(token: str) -> dict:
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        raise ApiError(0, "balasan SSO tidak berisi id_token yang valid") from None


def sso_session(c: ArgoClient, *, browser: bool = True, timeout: float = 180) -> str:
    cfg = c.get("/api/v1/settings").get("oidcConfig") or {}
    issuer, cid = cfg.get("issuer", ""), cfg.get("cliClientID") or cfg.get("clientID", "")
    if not issuer or not cid:
        raise ApiError(0, "SSO tidak aktif di ArgoCD ini; pakai `doa argocd login --username <akun lokal>`")
    meta = _oidc_json(_https(issuer, "issuer").rstrip("/") + "/.well-known/openid-configuration")
    if meta.get("issuer") != issuer:
        raise ApiError(0, "issuer SSO tidak cocok dengan konfigurasi ArgoCD")
    auth, tok = (_https(meta.get(k, ""), k) for k in ("authorization_endpoint", "token_endpoint"))

    verifier, state, nonce = (secrets.token_urlsafe(48) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    url = auth + "?" + urllib.parse.urlencode({
        "client_id": cid, "response_type": "code", "redirect_uri": REDIRECT, "state": state, "nonce": nonce,
        "scope": " ".join(cfg.get("scopes") or ["openid", "profile", "email", "groups"]),
        "code_challenge": challenge, "code_challenge_method": "S256"})
    try:
        server = http.server.HTTPServer(("127.0.0.1", CALLBACK_PORT), http.server.BaseHTTPRequestHandler)
    except OSError as e:
        raise ApiError(0, f"port {CALLBACK_PORT} sedang dipakai ({e.strerror}); tutup proses itu lalu ulangi") from None
    with server:
        _say(f"Buka halaman ini untuk login (batas {int(timeout)} detik):\n  {url}")
        if browser:
            webbrowser.open(url)
        code = _wait_code(server, state, timeout)
    idt = str(_oidc_json(tok, {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                               "client_id": cid, "code_verifier": verifier}).get("id_token") or "")
    if _claims(idt).get("nonce") != nonce:
        raise ApiError(0, "nonce SSO tidak cocok; login dibatalkan")
    return idt


def password_session(c: ArgoClient, username: str) -> str:
    pw = getpass.getpass(f"Password lokal ArgoCD untuk {username}: ")
    try:
        return str(c.post("/api/v1/session", {"username": username, "password": pw})["token"])
    except ApiError as e:
        if e.status == 401:
            raise ApiError(401, "username atau password salah") from None
        raise


def issue(c: ArgoClient, account: str, days: int) -> str:
    """Terbitkan token `account` memakai sesi di `c`. '' bila pemakai tidak berhak."""
    if not NAME_RE.match(account):
        raise ApiError(0, f"DOA_ARGOCD_ACCOUNT tidak valid: {account!r}")
    try:
        r = c.post(f"/api/v1/account/{account}/token",
                   {"name": account, "id": f"doa-{time.strftime('%Y%m%d%H%M%S')}", "expiresIn": days * 86400})
    except ApiError as e:
        if e.status == 403:
            return ""
        raise
    return str(r["token"])


def login(username: str = "", *, browser: bool = True, days: int = 90) -> None:
    """Login lalu simpan token. Melempar ApiError/ConfigError bila gagal; token lama tidak berubah."""
    if days < 1:
        raise ApiError(0, "--days minimal 1")
    origin = config.resolved()["DOA_ARGOCD_TOKEN"][1]
    if origin in ("env", "inline"):
        raise config.ConfigError(f"DOA_ARGOCD_TOKEN berasal dari {'environment' if origin == 'env' else '-c'}, jadi "
                                 "token baru di file tidak akan terpakai. Hapus nilai itu dulu")
    url = base_url()
    anon = ArgoClient(url, "")
    session = password_session(anon, username) if username else sso_session(anon, browser=browser)
    c = ArgoClient(url, session)
    who = c.get("/api/v1/session/userinfo")
    if not who.get("loggedIn"):
        raise ApiError(0, "ArgoCD tidak menerima sesi login ini")
    account = config.values().get("DOA_ARGOCD_ACCOUNT", "").strip()
    token = issue(c, account, days) if account else ""
    if token:
        if not ArgoClient(url, token).get("/api/v1/session/userinfo").get("loggedIn"):
            raise ApiError(0, "token baru ditolak ArgoCD; token lama tidak diubah")
        label = f"token {account}"
    else:
        token, label = session, f"sesi {who.get('username') or 'login'}"
        if account:
            _say(f"⚠ tidak berhak menerbitkan token {account}; memakai sesi login Anda sendiri, dengan hak akses Anda")
    vals = config.read_file()
    vals["DOA_ARGOCD_TOKEN"] = token
    path = config.write_env(vals)
    _say(f"✔ login sebagai {who.get('username')}; {label} disimpan di {path}, {expiry_text(token)[0]}")


def offer(reason: str) -> bool:
    """Tawarkan login ulang di terminal interaktif. True bila token baru sudah tersimpan."""
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    if config.resolved()["DOA_ARGOCD_TOKEN"][1] in ("env", "inline"):
        return False
    _say(f"⚠ {reason}")
    print("Login ulang lewat browser sekarang? [Y/n] ", end="", file=sys.stderr, flush=True)
    if sys.stdin.readline().strip().lower() not in ("", "y", "ya", "yes"):
        return False
    login()
    return True


def cmd(a: argparse.Namespace) -> int:
    login(a.username or "", browser=not a.no_browser, days=a.days)
    return 0


def add_parser(s) -> None:
    p = s.add_parser("login", help="login ulang (SSO browser) dan perbarui token di ~/.doa/.env")
    p.add_argument("--username", help="pakai akun lokal ArgoCD + password, mis. saat SSO mati")
    p.add_argument("--no-browser", action="store_true", help="hanya cetak URL login")
    p.add_argument("--days", type=int, default=90, help="masa berlaku token DOA_ARGOCD_ACCOUNT (default 90)")
    p.set_defaults(login=cmd)
