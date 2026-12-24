import base64
import hashlib
import http.server
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from doa import argocd, argocd_login, cli, config
from doa.client import ApiError


def jwt(**claims):
    return "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".s"


OLD = jwt(sub="lama", exp=time.time() - 60)


class Fake:
    """ArgoCD + penyedia OIDC tiruan di localhost: memeriksa PKCE, state, nonce, dan sesi."""

    def __init__(self):
        self.valid, self.may_issue, self.nonce_ok, self.issued = set(), True, True, []
        self.auth = {}
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def reply(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def bearer(self):
                return (self.headers.get("Authorization") or "").removeprefix("Bearer ")

            def do_GET(self):
                p = self.path.split("?")[0]
                if p == "/api/v1/settings":
                    return self.reply(200, {"oidcConfig": {"issuer": fake.url + "/dex", "cliClientID": "cli"}})
                if p == "/dex/.well-known/openid-configuration":
                    return self.reply(200, {"issuer": fake.url + "/dex", "authorization_endpoint": fake.url + "/auth",
                                            "token_endpoint": fake.url + "/token"})
                if self.bearer() not in fake.valid:
                    return self.reply(200, {}) if p.endswith("userinfo") else self.reply(
                        401, {"error": "token is expired"})
                if p.endswith("userinfo"):
                    return self.reply(200, {"loggedIn": True, "username": "budi@example.com"})
                return self.reply(200, {"items": []})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
                if self.path == "/token":
                    f = dict(urllib.parse.parse_qsl(raw))
                    want = base64.urlsafe_b64encode(hashlib.sha256(f["code_verifier"].encode()).digest())
                    if f["code"] != "kode" or want.decode().rstrip("=") != fake.auth["code_challenge"]:
                        return self.reply(400, {"error": "invalid_grant"})
                    t = jwt(sub="sso", nonce=fake.auth["nonce"] if fake.nonce_ok else "lain", exp=time.time() + 86400)
                elif self.path == "/api/v1/session":
                    if json.loads(raw)["password"] != "benar":
                        return self.reply(401, {"error": "Invalid username or password"})
                    t = jwt(sub="lokal", exp=time.time() + 86400)
                    fake.valid.add(t)
                    return self.reply(200, {"token": t})
                else:
                    if self.bearer() not in fake.valid or not fake.may_issue:
                        return self.reply(403, {"error": "permission denied"})
                    b = json.loads(raw)
                    t = jwt(sub="akun", exp=time.time() + b["expiresIn"])
                    fake.issued.append((self.path, b))
                    fake.valid.add(t)
                    return self.reply(200, {"token": t})
                fake.valid.add(t)
                return self.reply(200, {"id_token": t})

            def log_message(self, *_a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def browser(self, url, **override):
        """Gantikan browser: langsung kembali ke callback di thread lain."""
        self.auth = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        q = {"code": "kode", "state": self.auth["state"]} | override

        def go():
            try:
                urllib.request.urlopen(self.auth["redirect_uri"] + "?" + urllib.parse.urlencode(q), timeout=5).read()
            except (urllib.error.URLError, OSError):
                pass

        threading.Thread(target=go, daemon=True).start()
        return True


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    real = argocd.ArgoClient.__init__

    def init(self, base, token, timeout=30):     # server tiruan memakai http
        real(self, "https://x", token, timeout)
        self.base = base

    monkeypatch.setattr(argocd.ArgoClient, "__init__", init)
    monkeypatch.setattr(argocd_login, "_https", lambda url, label: url)
    monkeypatch.setattr(argocd_login.webbrowser, "open", f.browser)
    # port acak agar test tidak bentrok dengan proses lain
    s = http.server.HTTPServer(("127.0.0.1", 0), None)
    port = s.server_port
    s.server_close()
    monkeypatch.setattr(argocd_login, "CALLBACK_PORT", port)
    monkeypatch.setattr(argocd_login, "REDIRECT", f"http://127.0.0.1:{port}/auth/callback")
    config.write_env({"DOA_ARGOCD_URL": f.url, "DOA_ARGOCD_TOKEN": OLD, "DOA_ARGOCD_ACCOUNT": "ro",
                      "GITHUB_ORG": "acme"})
    yield f
    f.srv.shutdown()
    f.srv.server_close()


def run(*argv):
    with pytest.raises(SystemExit) as e:
        cli.main(["argocd", *argv])
    return e.value.code


def saved():
    return config.read_file()["DOA_ARGOCD_TOKEN"]


def test_sso_login_issues_account_token(fake, capsys):
    assert run("login", "--days", "30") == 0
    path, body = fake.issued[0]
    assert path == "/api/v1/account/ro/token" and body["expiresIn"] == 30 * 86400
    assert argocd_login._claims(saved())["sub"] == "akun"
    assert config.read_file()["GITHUB_ORG"] == "acme"             # key lain utuh
    out = capsys.readouterr()
    assert saved() not in out.out + out.err and "token ro disimpan" in out.err


def test_falls_back_to_own_session(fake, capsys):
    fake.may_issue = False
    assert run("login") == 0
    assert argocd_login._claims(saved())["sub"] == "sso"
    assert "tidak berhak menerbitkan" in capsys.readouterr().err


def test_failed_logins_keep_old_token(fake, monkeypatch):
    fake.nonce_ok = False
    assert "nonce" in run("login")
    monkeypatch.setattr(argocd_login.webbrowser, "open", lambda u: fake.browser(u, code="", error="access_denied"))
    assert "access_denied" in run("login")
    assert saved() == OLD


def test_callback_with_wrong_state_is_ignored(fake, monkeypatch):
    monkeypatch.setattr(argocd_login.webbrowser, "open", lambda u: fake.browser(u, state="palsu"))
    with pytest.raises(ApiError, match="tidak selesai"):
        argocd_login.sso_session(argocd.ArgoClient(fake.url, ""), timeout=1.5)


def test_password_login(fake, monkeypatch):
    monkeypatch.setattr(argocd_login.getpass, "getpass", lambda _p: "salah")
    assert "password salah" in run("login", "--username", "budi")
    assert saved() == OLD
    monkeypatch.setattr(argocd_login.getpass, "getpass", lambda _p: "benar")
    assert run("login", "--username", "budi") == 0
    assert argocd_login._claims(saved())["sub"] == "akun"


def tty(monkeypatch, answer):
    class In:
        isatty = staticmethod(lambda: True)
        readline = staticmethod(lambda: answer)

    monkeypatch.setattr(argocd_login.sys, "stdin", In)
    monkeypatch.setattr(argocd_login.sys.stderr, "isatty", lambda: True, raising=False)


@pytest.mark.parametrize("token", [OLD, jwt(sub="dicabut", exp=time.time() + 9e6), ""])
def test_expired_revoked_or_missing_token_relogins_and_retries(fake, monkeypatch, capsys, token):
    config.write_env(config.read_file() | {"DOA_ARGOCD_TOKEN": token})
    tty(monkeypatch, "\n")
    assert run("app", "list", "--json") == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == []                              # stdout tetap bersih untuk skrip
    assert "Login ulang" in out.err and len(fake.issued) == 1


def test_no_prompt_when_declined_or_not_interactive(fake, monkeypatch):
    assert "doa argocd login" in run("app", "list")               # bukan TTY
    tty(monkeypatch, "n\n")
    assert "doa argocd login" in run("app", "list")
    assert saved() == OLD and not fake.issued


def test_env_token_is_not_silently_ignored(fake, monkeypatch):
    monkeypatch.setenv("DOA_ARGOCD_TOKEN", OLD)
    assert "environment" in run("login")
    tty(monkeypatch, "\n")
    assert "doa argocd login" in run("app", "list")
    assert not fake.issued


def test_endpoints_must_be_https():
    with pytest.raises(ApiError, match="bukan https"):
        argocd_login._https("http://idp.test/token", "token_endpoint")
