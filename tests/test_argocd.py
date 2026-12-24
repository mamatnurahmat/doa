import base64
import http.server
import json
import threading
import time

import pytest

from doa import argocd, cli, config
from doa.client import ApiError


def jwt(exp=None):
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp} if exp else {"sub": "x"}).encode()).decode().rstrip("=")
    return f"h.{body}.s"


def app(name="web", sync="Synced", health="Healthy", server="https://10.0.0.1:5443", phase="Succeeded", **status):
    return {"metadata": {"name": name},
            "spec": {"project": "p1", "destination": {"server": server, "namespace": "ns"},
                     "source": {"repoURL": "git@x:y.git", "path": "cce/ns", "targetRevision": "main"},
                     "syncPolicy": {"automated": {}}},
            "status": {"sync": {"status": sync, "revision": "a" * 40}, "health": {"status": health},
                       "operationState": {"phase": phase}, **status}}


CLUSTERS = {"items": [{"name": "dev", "server": "https://10.0.0.1:5443"},
                      {"name": "in-cluster", "server": argocd.IN_CLUSTER}]}


@pytest.fixture
def api(monkeypatch):
    """ArgoClient tanpa jaringan: path → balasan (nilai, daftar berurutan, atau exception)."""
    routes, calls = {"/api/v1/clusters": CLUSTERS}, []

    def get(self, path, query=None, timeout=None):
        calls.append((path, query))
        r = routes[path]
        r = (r.pop(0) if len(r) > 1 else r[0]) if isinstance(r, list) else r
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(argocd.ArgoClient, "get", get)
    monkeypatch.setenv("DOA_ARGOCD_URL", "https://argo.test/argocd")
    monkeypatch.setenv("DOA_ARGOCD_TOKEN", jwt())
    monkeypatch.setenv("DOA_ARGOCD_IN_CLUSTER", "prod-a")
    return routes, calls


def run(*argv):
    with pytest.raises(SystemExit) as e:
        cli.main(["argocd", "app", *argv])
    return e.value.code


def test_list_filters_and_names_contexts(api, capsys):
    routes, calls = api
    routes[argocd.APPS] = {"items": [app("b"), app("a", sync="OutOfSync", server=argocd.IN_CLUSTER)]}
    assert run("list", "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert [(x["name"], x["context"]) for x in out] == [("a", "prod-a"), ("b", "dev")]
    fields = calls[-1][1]["fields"].split(",")
    assert "items.status.health" in fields and "items.status.health.status" not in fields   # server mengabaikannya
    assert run("list", "--context", "dev", "--json") == 0
    assert [x["name"] for x in json.loads(capsys.readouterr().out)] == ["b"]
    assert run("list", "--oos") == 0
    assert "1 aplikasi" in capsys.readouterr().out
    assert "tidak dikenal" in run("list", "--context", "lain")


def test_get_shows_problems_and_refresh(api, capsys):
    routes, calls = api
    routes[argocd.APPS + "/web"] = app(
        health="Degraded", conditions=[{"type": "ComparisonError", "message": "boom"}],
        resources=[{"kind": "Deployment", "name": "x", "status": "Synced",
                    "health": {"status": "Degraded", "message": "crash"}}, {"kind": "Service", "name": "ok",
                                                                            "status": "Synced"}])
    assert run("get", "argocd/web", "--hard-refresh") == 0
    out = capsys.readouterr().out
    assert "ComparisonError: boom" in out and "crash" in out and "2 total, 1 perlu perhatian" in out
    assert (argocd.APPS + "/web", {"refresh": "hard"}) in calls


def item(kind, live, target, **kw):
    dump = lambda x: json.dumps(x) if x else "null"  # noqa: E731
    return {"kind": kind, "namespace": "ns", "name": "x", "liveState": dump(live), "targetState": dump(target),
            "normalizedLiveState": dump(live), "predictedLiveState": dump(target), **kw}


def test_diff_never_prints_secret_values(api, capsys):
    b64 = lambda s: base64.b64encode(s.encode()).decode()  # noqa: E731
    live = {"kind": "Secret", "metadata": {"annotations": {argocd.LAST_APPLIED: "rahasia-anotasi"}},
            "data": {"PW": b64("rahasia-lama"), "SAMA": b64("tetap")}}
    target = {"kind": "Secret", "metadata": {"annotations": {}},
              "data": {"PW": b64("rahasia-baru"), "SAMA": b64("tetap")}}
    env = lambda v: {"kind": "Deployment", "spec": {"c": [{"env": [{"name": "DB_PASSWORD", "value": v}]}]}}  # noqa: E731
    api[0][argocd.APPS + "/web/managed-resources"] = {"items": [
        item("Secret", live, target), item("Deployment", env("rahasia-env1"), env("rahasia-env2"))]}
    for extra in ([], ["--json"]):
        assert run("diff", "web", *extra) == 1
        out = capsys.readouterr().out
        assert "rahasia" not in out and b64("rahasia-lama") not in out and b64("tetap") not in out
        assert '"PW' in out.replace("\\", "") and "DB_PASSWORD" in out


def test_diff_change_kinds_and_clean():
    a, b = {"kind": "Service", "x": 1}, {"kind": "Service", "x": 2}
    d = argocd.diff_items([item("Service", a, b), item("Service", None, b), item("Service", a, None),
                           item("Service", a, a), item("Job", a, b, hook=True)])
    assert [x["change"] for x in d] == ["update", "create", "prune"]
    assert '-  "x": 1' in d[0]["diff"] and '+  "x": 2' in d[0]["diff"]


def test_wait_until_ready_then_timeout_and_auth_error(api, capsys, monkeypatch):
    monkeypatch.setattr(argocd.time, "sleep", lambda _s: None)
    path = argocd.APPS + "/web"
    api[0][path] = [app(sync="OutOfSync"), ApiError(0, "putus"), app(phase="Running"), app()]
    assert run("wait", "web") == 0
    assert "operasi=Running" in capsys.readouterr().err
    api[0][path] = app(health="Degraded")
    assert run("wait", "web", "--timeout", "0") == 1
    api[0][path] = ApiError(403, "tidak berhak")
    assert "tidak berhak" in run("wait", "web")


def test_history(api, capsys):
    api[0][argocd.APPS + "/web"] = app(history=[
        {"id": 1, "revision": "b" * 40, "deployedAt": "t", "initiatedBy": {"automated": True}},
        {"id": 2, "revision": "c" * 40, "deployedAt": "t", "initiatedBy": {"username": "budi"}}])
    assert run("history", "web") == 0
    out = capsys.readouterr().out
    assert "auto-sync" in out and "budi" in out and "bbbbbbbb " in out


def test_short_revision_handles_multi_source():
    assert argocd.short("1.2.3," + "a" * 40) == "1.2.3,aaaaaaaa"
    assert argocd.short("") == "-"


def test_token_expiry_warning():
    now = time.time()
    assert argocd.expiry_text(jwt()) == ("tanpa masa berlaku", False)
    assert argocd.expiry_text("bukan-jwt")[1] is False
    assert argocd.expiry_text(jwt(now + 30 * 86400), now)[1] is False
    assert argocd.expiry_text(jwt(now + 3 * 86400), now)[1] is True
    assert "sejak" in argocd.expiry_text(jwt(now - 60), now)[0]


def test_config_and_name_validation(monkeypatch):
    assert "DOA_ARGOCD_URL kosong" in run("list")
    monkeypatch.setenv("DOA_ARGOCD_URL", "http://argo.test")
    monkeypatch.setenv("DOA_ARGOCD_TOKEN", "x")
    assert "https://" in run("list")
    for bad in ("../clusters", "a/b", "A", ""):
        with pytest.raises(ApiError):
            argocd.app_path(bad)


@pytest.mark.parametrize("cmd", ["sync", "delete", "create", "rollback", "set"])
def test_write_commands_do_not_exist(cmd, capsys):
    assert run(cmd, "web") == 2


def test_doctor_line_is_optional(api):
    api[0]["/api/v1/session/userinfo"] = {"loggedIn": True, "username": "cli-readonly"}
    assert argocd.doctor_line().startswith("✔") and "cli-readonly" in argocd.doctor_line()
    api[0]["/api/v1/session/userinfo"] = ApiError(401, "ditolak")
    assert argocd.doctor_line().startswith("○")


@pytest.fixture
def server():
    """Server HTTP lokal: memeriksa redirect, pesan error, dan stream log yang sebenarnya."""
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            code, body = 200, b"{}"
            if self.path == "/redir":
                code = 302
            elif self.path == argocd.APPS + "/hilang":
                code, body = 403, b'{"error":"permission denied","code":7}'
            elif self.path == "/waf":
                code, body = 403, b"<html>blocked</html>"
            elif self.path == "/exp":
                code, body = 401, b'{"error":"token is expired"}'
            elif self.path == "/html":
                body = b"<html></html>"
            elif "/logs" in self.path:
                body = b'{"result":{"content":"halo","podName":"p"}}\n{"result":{"last":true}}\n'
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/tujuan")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    c = argocd.ArgoClient("https://x", "tok")
    c.base = f"http://127.0.0.1:{s.server_port}"
    yield c, seen
    s.shutdown()
    s.server_close()


def test_http_errors_and_redirect(server):
    c, seen = server
    for path, text in (("/redir", "ditolak agar token"), (argocd.APPS + "/hilang", "tidak ada atau token"),
                       ("/waf", "proxy/WAF"), ("/exp", "perbarui DOA_ARGOCD_TOKEN"), ("/html", "bukan JSON")):
        with pytest.raises(ApiError, match=text):
            c.get(path)
    assert "/tujuan" not in [p for p, _ in seen]
    assert seen[0][1] == "Bearer tok"
    assert [e.get("content") for e in c.logs("web", {"tailLines": 1})] == ["halo", None]


def test_token_is_masked_in_config():
    assert "rahasia" not in config.mask("DOA_ARGOCD_TOKEN", "rahasia")
