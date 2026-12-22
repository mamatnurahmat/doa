"""`doa api` (server HTTP) dan CLI mode klien — tanpa Temporal: operasi diganti fake."""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

from doa import cli, config
from doa.api import App, Ops, identify, make_handler, parse_tokens
from doa.client import ApiClient, ApiError
from doa.models import BuildRequest
from doa.service import RequestError, validate

TOKEN = "alice-token-0123456789"


class FakeOps:
    def __init__(self) -> None:
        self.started: list[BuildRequest] = []
        self.polls = 0

    async def start(self, req: BuildRequest) -> dict:
        self.started.append(req)
        return {"workflow_id": f"build-{req.repo}-9b838f4", "run_id": "run-1", "started": True,
                "image": f"acme/{req.repo}:9b838f4", "repo": f"acme-org/{req.repo}", "ref": req.ref,
                "sha": "9b838f4aaaa", "mode": req.mode, "requested_by": req.requested_by}

    async def status(self, wf_id: str) -> dict:
        if wf_id == "build-missing-1":
            from temporalio.service import RPCError, RPCStatusCode
            raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
        self.polls += 1
        steps = [{"step": "resolve_source", "state": "done", "note": "ok"},
                 {"step": "cloud_build", "state": "running" if self.polls < 2 else "done"}]
        st = {"workflow_id": wf_id, "run_id": "run-1", "status": "RUNNING" if self.polls < 2 else "COMPLETED",
              "progress": {"status": "cloud_build", "steps": steps},
              "heartbeat": {"activity": "cloud_build", "attempt": 1, "elapsed_s": 5, "step": "build",
                            "tail": ["#1 load", "#2 build"]}}
        if self.polls >= 2:
            st["heartbeat"] = None
            st["result"] = {"status": "built", "image": "acme/svc:9b838f4"}
        return st

    async def list(self, limit: int) -> list[dict]:
        return [{"workflow_id": "build-svc-9b838f4", "run_id": "r", "status": "COMPLETED",
                 "start": "2026-12-20T07:00:00+00:00", "close": None, "duration_s": 25, "mode": "cloud",
                 "requested_by": "alice", "limit": limit}]

    async def quota(self, days: int) -> dict:
        return {"days": days, "text": [f"ringkasan {days} hari"]}


def make_app(ops: FakeOps, modes=("cloud",)) -> App:
    return App(Ops(ops.start, ops.status, ops.list, ops.quota), asyncio.run, parse_tokens(f"alice:{TOKEN}"),
               modes, "acme-org", "linux/amd64")


# ───────────────────────── token & validasi ─────────────────────────
def test_parse_tokens_and_identify():
    toks = parse_tokens(f"alice:{TOKEN}, bob:bob-token-0123456789\nlonely-token-0123456789")
    assert set(toks.values()) == {"alice", "bob", "api"}
    assert identify(f"Bearer {TOKEN}", toks) == "alice"
    assert identify("Bearer salah-token-0123456789", toks) is None
    assert identify(TOKEN, toks) is None                       # tanpa skema Bearer
    with pytest.raises(config.ConfigError):
        parse_tokens("pendek:abc")


@pytest.mark.parametrize("repo,ref,kw", [
    ("svc;rm -rf /", "develop", {}),
    ("svc", "../etc", {}),
    ("other-org/svc", "develop", {"org": "acme-org"}),
    ("svc", "develop", {"mode": "local"}),
])
def test_validate_rejects_bad_input(repo, ref, kw):
    req = BuildRequest(repo=repo, ref=ref, mode=kw.pop("mode", "cloud"))
    with pytest.raises(RequestError):
        validate(req, allowed_modes=("cloud",), **kw)


def test_validate_rejects_multiline_build_arg():
    with pytest.raises(RequestError):
        validate(BuildRequest(repo="svc", ref="develop", build_args=["A=1\nB=2"]))
    validate(BuildRequest(repo="acme-org/svc", ref="feature/x-1", build_args=["A=1"]), org="acme-org")


def test_validate_rejects_credential_build_arg():
    for arg in ("GITHUB_TOKEN=ghp_dummy", "NPM_TOKEN=x", "DB_PASSWORD=x"):
        with pytest.raises(RequestError, match="kredensial"):
            validate(BuildRequest(repo="svc", ref="develop", build_args=[arg]))


# ───────────────────────── App.handle ─────────────────────────
def test_handle_auth_and_routes():
    ops = FakeOps()
    app = make_app(ops)
    assert app.handle("GET", "/healthz", {}, b"", "")[0] == 200
    assert app.handle("GET", "/v1/builds", {}, b"", "")[0] == 401
    assert app.handle("GET", "/v1/builds", {}, b"", "Bearer salah-token-0123456789")[0] == 401

    code, body = app.handle("POST", "/v1/builds", {}, json.dumps(
        {"repo": "svc", "ref": "develop", "requested_by": "laptop-user"}).encode(), f"Bearer {TOKEN}")
    assert code == 202 and body["requested_by"] == "alice/laptop-user"
    assert ops.started[0].mode == "cloud" and ops.started[0].platform == "linux/amd64"

    code, body = app.handle("POST", "/v1/builds", {}, b'{"repo":"svc","ref":"develop","mode":"local"}',
                            f"Bearer {TOKEN}")
    assert code == 400 and "local" in body["error"]
    assert app.handle("POST", "/v1/builds", {}, b"bukan json", f"Bearer {TOKEN}")[0] == 400

    code, body = app.handle("GET", "/v1/builds", {"limit": ["999"]}, b"", f"Bearer {TOKEN}")
    assert code == 200 and body[0]["limit"] == 50                       # dibatasi maks 50
    assert app.handle("GET", "/v1/builds/build-missing-1", {}, b"", f"Bearer {TOKEN}")[0] == 404
    assert app.handle("GET", "/v1/builds/bukan-id", {}, b"", f"Bearer {TOKEN}")[0] == 400
    assert app.handle("GET", "/v1/quota", {"days": ["90"]}, b"", f"Bearer {TOKEN}")[1]["days"] == 30
    assert app.handle("DELETE", "/v1/builds", {}, b"", f"Bearer {TOKEN}")[0] == 404


# ───────────────────────── HTTP + CLI mode klien ─────────────────────────
@pytest.fixture
def server():
    ops = FakeOps()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(make_app(ops)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield ops, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_client_roundtrip_and_errors(server):
    ops, url = server
    assert ApiClient(url, "").health()["ok"] is True
    with pytest.raises(ApiError) as e:
        ApiClient(url, "salah-token-0123456789").list()
    assert e.value.status == 401 and "token" in e.value.message
    info = ApiClient(url, TOKEN).start_build({"repo": "svc", "ref": "develop"})
    assert info["workflow_id"] == "build-svc-9b838f4"


def test_cli_client_mode_build_follow(server, monkeypatch, capsys):
    ops, url = server
    monkeypatch.setenv("DOA_API_URL", url)
    monkeypatch.setenv("DOA_API_TOKEN", TOKEN)
    cli.main(["build", "svc", "develop", "--follow"])                   # tanpa Temporal / GitHub token
    out = capsys.readouterr().out
    assert "🚀 Build dimulai" in out and "build-svc-9b838f4" in out
    assert "#1 load" in out and "#2 build" in out                       # tail heartbeat dicetak
    assert "status workflow: COMPLETED" in out and '"status": "built"' in out
    assert ops.started[0].requested_by.startswith("alice/")

    cli.main(["list"])
    assert "build-svc-9b838f4" in capsys.readouterr().out
    cli.main(["quota", "--days", "3"])
    assert "ringkasan 3 hari" in capsys.readouterr().out


def test_cli_client_mode_reports_api_error(server, monkeypatch):
    _ops, url = server
    monkeypatch.setenv("DOA_API_URL", url)
    monkeypatch.setenv("DOA_API_TOKEN", "salah-token-0123456789")
    with pytest.raises(SystemExit) as e:
        cli.main(["list"])
    assert "HTTP 401" in str(e.value)


def test_new_lines_overlap():
    assert cli.new_lines(["a", "b", "c"], ["b", "c", "d", "e"]) == ["d", "e"]
    assert cli.new_lines(["a", "b"], ["a", "b"]) == []
    assert cli.new_lines([], ["x"]) == ["x"]
    assert cli.new_lines(["a"], ["x", "y"]) == ["x", "y"]


def test_client_mode_requires_only_api_keys(monkeypatch):
    monkeypatch.setenv("DOA_API_URL", "https://gw.example/doa")
    assert config.missing_required(client=True) == ["DOA_API_TOKEN"]
    monkeypatch.setenv("DOA_API_TOKEN", TOKEN)
    assert config.missing_required(client=True) == []
