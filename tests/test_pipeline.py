"""Pipeline end-to-end: helper, API/CLI (fake ops), dan PipelineWorkflow di server uji Temporal (child fake)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import threading
import uuid
from http.server import ThreadingHTTPServer

import pytest

from doa import cli, pipeline
from doa.api import App, Hook, Ops, make_handler, parse_tokens
from doa.client import ApiClient
from doa.models import (
    BuildRequest,
    BuildResult,
    GitopsRequest,
    GitopsResult,
    ImageInfo,
    PipelineRequest,
    ScanPart,
    ScanRequest,
    ScanResult,
    SourceInfo,
)
from doa.service import ConflictError, RequestError, validate_pipeline

TOKEN = "alice-token-0123456789"
SECRET = "hook-secret-0123456789"


# ───────────────────────── helper murni ─────────────────────────
def test_pipeline_id_tag_and_branch():
    assert pipeline.pipeline_id("svc", "v1.2.3", "v1.2.3") == "pipe-svc-v1.2.3"
    assert pipeline.pipeline_id("svc", "develop", "abc1234") == "pipe-svc-develop-abc1234"
    assert pipeline.pipeline_id("svc", "feature/x y", "abc1234") == "pipe-svc-feature-x-y-abc1234"


def test_summary_and_retry_skip():
    st = pipeline.initial_stages()
    assert [s["stage"] for s in st] == ["checkout", "build", "push", "scan", "gitops"]
    assert [s["phase"] for s in st] == ["ci", "ci", "ci", "ci", "cd"]
    st[0]["status"], st[3]["status"] = "succeeded", "succeeded"
    assert pipeline.summary(st).startswith("checkout:ok build:- push:- scan:ok")
    assert pipeline.retry_skip(st) == ["scan"]
    st[3]["status"] = "failed"
    assert pipeline.retry_skip(st) == [] and pipeline.retry_skip(None) == []


def _sig(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_verify_signature():
    body = b'{"a":1}'
    assert pipeline.verify_signature(SECRET, body, _sig(body))
    assert not pipeline.verify_signature(SECRET, body, _sig(body, "lain-secret-0123456"))
    assert not pipeline.verify_signature("", body, _sig(body, ""))
    assert not pipeline.verify_signature(SECRET, body, "sha1=abc")


def _push(repo="acme-org/svc", ref="refs/heads/develop", sha="a" * 40, **kw) -> dict:
    return {"ref": ref, "after": sha, "repository": {"full_name": repo}, "pusher": {"name": "dev one"}, **kw}


@pytest.mark.parametrize("event,payload,reason", [
    ("ping", {}, "ping"),
    ("pull_request", _push(), "hanya push"),
    ("push", _push(deleted=True), "menghapus"),
    ("push", _push(repo="other-org/svc"), "bukan milik org"),
    ("push", _push(repo="acme-org/lain"), "PIPELINE_HOOK_REPOS"),
    ("push", _push(ref="refs/heads/feature/x"), "PIPELINE_HOOK_REFS"),
    ("push", _push(sha="zz"), "sha"),
])
def test_parse_push_ignored(event, payload, reason):
    with pytest.raises(pipeline.HookIgnored, match=reason):
        pipeline.parse_push(event, payload, org="acme-org", repos=("svc", "hub-*"), refs=("develop", "v*"))


def test_parse_push_ok_branch_and_tag():
    ev = pipeline.parse_push("push", _push(), org="acme-org", repos=("svc",), refs=("develop", "v*"))
    assert ev == {"repo": "svc", "ref": "develop", "sha": "a" * 40, "pusher": "devone"}
    ev = pipeline.parse_push("push", _push(repo="acme-org/hub-api", ref="refs/tags/v1.0.8"), org="acme-org",
                             repos=("hub-*",), refs=("v*",))
    assert ev["ref"] == "v1.0.8" and ev["repo"] == "hub-api"
    with pytest.raises(pipeline.HookIgnored):        # allow-list kosong = tidak ada repo yang dipicu
        pipeline.parse_push("push", _push(), org="acme-org", repos=(), refs=("develop",))


def test_validate_pipeline():
    validate_pipeline(PipelineRequest(repo="svc", ref="v1.0.0", fail_on="CRITICAL"))
    for bad in (PipelineRequest(repo="svc;x", ref="develop"), PipelineRequest(repo="svc", ref="develop", fail_on="LOW"),
                PipelineRequest(repo="svc", ref="develop", scan=False, fail_on="HIGH"),
                PipelineRequest(repo="svc", ref="develop", source="cron"),
                PipelineRequest(repo="svc", ref="develop", expect_sha="XYZ"),
                PipelineRequest(repo="svc", ref="develop", build_args=["GITHUB_TOKEN=x"])):
        with pytest.raises(RequestError):
            validate_pipeline(bad)


# ───────────────────────── API (fake ops) ─────────────────────────
class FakePipelineOps:
    def __init__(self) -> None:
        self.started: list[PipelineRequest] = []
        self.retried: list[tuple[str, str]] = []
        self.cancelled: list[str] = []
        self.relayed: list[tuple[PipelineRequest, bool]] = []
        self.polls = 0

    async def start(self, req):  # build — tidak dipakai di sini
        raise AssertionError("tidak dipanggil")

    async def start_pipeline(self, req: PipelineRequest) -> dict:
        self.started.append(req)
        return {"workflow_id": f"pipe-{req.repo}-{req.ref}", "run_id": "run-1", "started": True,
                "image": f"acme/{req.repo}:{req.ref}", "repo": f"acme-org/{req.repo}", "ref": req.ref,
                "sha": "9b838f4aaaa", "deploy_mode": "plan", "scan": req.scan, "skip": [], "source": req.source,
                "requested_by": req.requested_by, "retry_of": "", "warnings": []}

    async def status(self, wf_id: str) -> dict:
        self.polls += 1
        stages = pipeline.initial_stages()
        stages[0].update(status="succeeded", note="acme-org/svc@v1.0.0 = 9b838f4")
        done = self.polls >= 2
        steps = [{"step": "checkout", "state": "done", "note": "ok"},
                 {"step": "build", "state": "done" if done else "running"}]
        st = {"workflow_id": wf_id, "run_id": "run-1", "status": "COMPLETED" if done else "RUNNING",
              "progress": {"status": "build", "image": "acme/svc:v1.0.0", "sha": "9b838f4aaaa", "steps": steps,
                           "stages": stages, "warnings": []}, "heartbeat": None,
              "child": None if done else {"workflow_id": "build-svc-v1.0.0", "status": "RUNNING",
                                          "progress": {"steps": [{"step": "cloud_build", "state": "running"}]},
                                          "heartbeat": {"activity": "cloud_build", "attempt": 1, "elapsed_s": 3,
                                                        "step": "build", "tail": ["#7 DONE"]}}}
        if done:
            for s in stages[1:]:
                s["status"] = "skipped"
            stages[4].update(status="succeeded", note="rencana: would-pr", meta={"url": "https://gh/pr"})
            st["result"] = {"status": "succeeded"}
        return st

    async def list_pipelines(self, limit: int, repo: str) -> list[dict]:
        return [{"workflow_id": "pipe-svc-v1.0.0", "run_id": "r", "status": "COMPLETED", "duration_s": 40,
                 "start": "2026-12-22T01:00:00+00:00", "stages": "checkout:ok", "requested_by": "alice",
                 "limit": limit, "repo": repo}]

    async def retry_pipeline(self, wf_id: str, by: str) -> dict:
        if wf_id == "pipe-svc-running":
            raise ConflictError("masih berjalan")
        self.retried.append((wf_id, by))
        return await self.start_pipeline(PipelineRequest(repo="svc", ref="v1.0.0", source="retry", requested_by=by))

    async def relay_pipeline(self, req: PipelineRequest, once: bool) -> dict:
        self.relayed.append((req, once))
        out = await self.start_pipeline(req)
        if req.ref == "develop" and once:              # commit develop ini sudah sukses sebelumnya
            return {**out, "started": False, "duplicate": True, "run_id": ""}
        if req.ref == "staging":                        # run untuk commit ini masih berjalan
            return {**out, "started": False}
        return out

    async def cancel_pipeline(self, wf_id: str) -> dict:
        self.cancelled.append(wf_id)
        return {"workflow_id": wf_id, "run_id": "r", "cancel_requested": True}

    async def _none(self, *_a):
        return None


def make_app(ops: FakePipelineOps, hook: Hook | None = None) -> App:
    o = Ops(ops.start, ops.status, ops._none, ops._none, start_pipeline=ops.start_pipeline,
            list_pipelines=ops.list_pipelines, retry_pipeline=ops.retry_pipeline, cancel_pipeline=ops.cancel_pipeline,
            relay_pipeline=ops.relay_pipeline)
    return App(o, asyncio.run, parse_tokens(f"alice:{TOKEN},relay:{RELAY_TOKEN}"), ("cloud",), "acme-org",
               "linux/amd64", hook=hook)


AUTH = f"Bearer {TOKEN}"
RELAY_TOKEN = "relay-token-0123456789"


def test_api_relay_from_incoming_webhook():
    """Payload persis seperti incoming-webhook → webhook-trigger /trigger, dikirim lewat saklar KrakenD."""
    ops = FakePipelineOps()
    app = make_app(ops)
    hook = {"repo": "svc", "ref": "v1.0.1", "sha": "BD8439D", "source": "webhook", "delivery_id": "d-1",
            "author": "dev-1", "commit_msg": "chore: bump"}
    assert app.handle("POST", "/v1/pipelines/relay", {}, json.dumps(hook).encode(), "")[0] == 401
    code, body = app.handle("POST", "/v1/pipelines/relay", {}, json.dumps(hook).encode(), f"Bearer {RELAY_TOKEN}")
    assert code == 202 and body["status"] == "started" and body["engine"] == "doa" and body["delivery_id"] == "d-1"
    req, once = ops.relayed[0]
    assert (req.source, req.expect_sha, req.requested_by, req.scan, req.deploy) == \
        ("relay", "bd8439d", "relay/dev-1", True, True)
    assert once is True and req.fail_on == "" and not req.gitops_write
    assert (req.author, req.commit_msg, req.delivery_id) == ("dev-1", "chore: bump", "d-1")   # untuk catatan status

    code, body = app.handle("POST", "/v1/pipelines/relay", {}, b'{"repo":"svc","ref":"develop"}', AUTH)
    assert code == 200 and body["status"] == "duplicate"         # commit sudah sukses → tidak diulang
    code, body = app.handle("POST", "/v1/pipelines/relay", {}, b'{"repo":"svc","ref":"develop","force":true}',
                            AUTH)
    assert code == 202 and body["status"] == "started" and ops.relayed[-1][1] is False   # force → paksa ulang
    code, body = app.handle("POST", "/v1/pipelines/relay", {}, b'{"repo":"svc","ref":"staging"}', AUTH)
    assert code == 202 and body["status"] == "running"

    n = len(ops.relayed)
    for ref in ("main", "master"):                                 # sama dengan pipeline lama: tidak di-build
        code, body = app.handle("POST", "/v1/pipelines/relay", {}, json.dumps({"repo": "svc", "ref": ref}).encode(),
                                AUTH)
        assert code == 200 and body["status"] == "skipped"
    assert len(ops.relayed) == n
    assert app.handle("POST", "/v1/pipelines/relay", {}, b'{"repo":"svc"}', AUTH)[0] == 400
    assert app.handle("POST", "/v1/pipelines/relay", {}, b'{"repo":"../x","ref":"develop"}', AUTH)[0] == 400
    code, body = app.handle("POST", "/v1/pipelines/relay", {}, b'{"repo":"svc","ref":"v1","author":"a b;"}', AUTH)
    assert code == 202 and ops.relayed[-1][0].requested_by == "alice"   # author tidak valid → diabaikan
    assert ops.relayed[-1][0].origin == ""                             # tanpa origin = push GitHub (webhook)
    # Pemicu manual devops-app lewat saklar webhook-trigger: origin + identitas user dicatat.
    manual = {"repo": "svc", "ref": "develop", "sha": "abc1234", "author": "dev-1", "origin": "Manual",
              "requested_by": "user@example.test", "source": "relay"}
    code, body = app.handle("POST", "/v1/pipelines/relay", {}, json.dumps(manual).encode(), f"Bearer {RELAY_TOKEN}")
    req = ops.relayed[-1][0]
    assert code in (200, 202) and (req.origin, req.requested_by, req.author, req.source) == \
        ("manual", "relay/user@example.test", "dev-1", "relay")
    for bad in ("evil", "relay", "x" * 80):
        app.handle("POST", "/v1/pipelines/relay", {}, json.dumps({**manual, "origin": bad}).encode(), AUTH)
        assert ops.relayed[-1][0].origin == "", bad                    # nilai lain diabaikan
    assert app.handle("GET", "/v1/pipelines/relay", {}, b"", AUTH)[0] == 400   # bukan id workflow
    relay = f"Bearer {RELAY_TOKEN}"                                # token relay tidak bisa memanggil API lain
    assert app.handle("POST", "/v1/pipelines", {}, b'{"repo":"svc","ref":"v1"}', relay)[0] == 403
    assert app.handle("GET", "/v1/pipelines", {}, b"", relay)[0] == 403
    assert app.handle("POST", "/v1/pipelines/pipe-svc-v1.0.0/cancel", {}, b"", relay)[0] == 403
    assert app.handle("GET", "/healthz", {}, b"", relay)[0] == 200


def test_api_pipeline_routes():
    ops = FakePipelineOps()
    app = make_app(ops)
    assert app.handle("POST", "/v1/pipelines", {}, b'{"repo":"svc","ref":"v1.0.0"}', "")[0] == 401
    code, body = app.handle("POST", "/v1/pipelines", {}, json.dumps(
        {"repo": "svc", "ref": "v1.0.0", "fail_on": "critical", "sha": "ABCDEF1", "requested_by": "lap"}).encode(), AUTH)
    assert code == 202 and body["workflow_id"] == "pipe-svc-v1.0.0"
    r = ops.started[0]
    assert (r.scan, r.deploy, r.fail_on, r.source, r.expect_sha, r.requested_by) == \
        (True, True, "CRITICAL", "api", "abcdef1", "alice/lap")
    assert not r.gitops_write                                   # klien tidak bisa menyalakan penulisan GitOps
    code, _ = app.handle("POST", "/v1/pipelines", {}, b'{"repo":"svc","ref":"v1","gitops_write":true}', AUTH)
    assert code == 202 and ops.started[-1].gitops_write is False
    assert app.handle("POST", "/v1/pipelines", {}, b'{"repo":"svc","ref":"d","scan":false,"fail_on":"HIGH"}',
                      AUTH)[0] == 400
    assert app.handle("POST", "/v1/pipelines", {}, b'{"repo":"svc","ref":"d","mode":"local"}', AUTH)[0] == 400

    code, body = app.handle("GET", "/v1/pipelines", {"limit": ["500"], "repo": ["svc"]}, b"", AUTH)
    assert code == 200 and body[0]["limit"] == 50 and body[0]["repo"] == "svc"
    assert app.handle("GET", "/v1/pipelines/pipe-svc-v1.0.0", {}, b"", AUTH)[0] == 200
    assert app.handle("GET", "/v1/pipelines/build-svc-1", {}, b"", AUTH)[0] == 400
    code, body = app.handle("POST", "/v1/pipelines/pipe-svc-v1.0.0/retry", {}, b"", AUTH)
    assert code == 202 and ops.retried == [("pipe-svc-v1.0.0", "alice")]
    code, body = app.handle("POST", "/v1/pipelines/pipe-svc-running/retry", {}, b"", AUTH)
    assert code == 409 and "berjalan" in body["error"]
    assert app.handle("POST", "/v1/pipelines/pipe-svc-v1.0.0/cancel", {}, b"", AUTH)[0] == 202
    assert ops.cancelled == ["pipe-svc-v1.0.0"]
    assert app.handle("GET", "/v1/pipelines/pipe-svc-v1.0.0/retry", {}, b"", AUTH)[0] == 404


def test_api_hook():
    ops = FakePipelineOps()
    off = make_app(ops)
    body = json.dumps(_push()).encode()
    hdr = {"X-Hub-Signature-256": _sig(body), "X-GitHub-Event": "push", "X-GitHub-Delivery": "d-1"}
    assert off.handle("POST", "/v1/hooks/github", {}, body, "", hdr)[0] == 404      # default nonaktif

    app = make_app(ops, Hook(secret=SECRET, repos=("svc",), refs=("develop", "v*")))
    assert app.handle("POST", "/v1/hooks/github", {}, body, "", {**hdr, "X-Hub-Signature-256": "sha256=00"})[0] == 401
    code, out = app.handle("POST", "/v1/hooks/github", {}, b"{}", "", {"X-Hub-Signature-256": _sig(b"{}"),
                                                                        "X-GitHub-Event": "ping"})
    assert code == 200 and out["ignored"] == "ping"
    code, out = app.handle("POST", "/v1/hooks/github", {}, body, "", hdr)
    assert code == 202 and out["delivery"] == "d-1"
    r = ops.started[-1]
    assert (r.repo, r.ref, r.source, r.expect_sha, r.requested_by) == ("svc", "develop", "hook", "a" * 40,
                                                                       "github/devone")
    other = json.dumps(_push(repo="acme-org/lain")).encode()
    code, out = app.handle("POST", "/v1/hooks/github", {}, other, "", {**hdr, "X-Hub-Signature-256": _sig(other)})
    assert code == 200 and "PIPELINE_HOOK_REPOS" in out["ignored"] and len(ops.started) == 1


def test_hook_secret_dummy_is_disabled(monkeypatch):
    from doa.config import settings

    monkeypatch.setenv("PIPELINE_HOOK_SECRET", "dummy_webhook_secret_or_leave_empty")
    assert settings().hook_secret == ""
    monkeypatch.setenv("PIPELINE_HOOK_SECRET", SECRET)
    monkeypatch.setenv("PIPELINE_HOOK_REPOS", "svc, hub-*")
    s = settings()
    assert s.hook_secret == SECRET and s.hook_repos == ("svc", "hub-*") and "v*" in s.hook_refs


@pytest.fixture
def server():
    ops = FakePipelineOps()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(make_app(ops, Hook(secret=SECRET, repos=("svc",)))))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield ops, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_http_hook_headers_and_client_status_path(server):
    ops, url = server
    import urllib.request

    body = json.dumps(_push()).encode()
    req = urllib.request.Request(url + "/v1/hooks/github", data=body, method="POST", headers={
        "Content-Type": "application/json", "X-Hub-Signature-256": _sig(body), "X-GitHub-Event": "push"})
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 202
    assert ops.started[-1].source == "hook"
    assert ApiClient(url, TOKEN).status("pipe-svc-v1.0.0")["workflow_id"] == "pipe-svc-v1.0.0"


def test_cli_pipeline_run_follow_list_retry_cancel(server, monkeypatch, capsys):
    ops, url = server
    monkeypatch.setenv("DOA_API_URL", url)
    monkeypatch.setenv("DOA_API_TOKEN", TOKEN)
    cli.main(["pipeline", "run", "svc", "v1.0.0", "--no-deploy", "--fail-on", "high", "--follow"])
    out = capsys.readouterr().out
    assert "🚀 Pipeline dimulai" in out and "doa follow pipe-svc-v1.0.0" in out
    assert "cloud_build" in out and "#7 DONE" in out                    # langkah & tail log child aktif
    assert "✔ checkout" in out and "⏭ build" in out and "https://gh/pr" in out
    r = ops.started[0]
    assert (r.deploy, r.fail_on, r.source) == (False, "HIGH", "api") and r.requested_by.startswith("alice/")

    cli.main(["pipelines", "--repo", "svc"])
    assert "pipe-svc-v1.0.0" in capsys.readouterr().out
    cli.main(["pipeline", "retry", "pipe-svc-v1.0.0"])
    assert "🚀 Pipeline dimulai" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        cli.main(["pipeline", "retry", "pipe-svc-running"])
    assert "HTTP 409" in str(e.value)
    cli.main(["pipeline", "cancel", "pipe-svc-v1.0.0"])
    assert "pembatalan diminta" in capsys.readouterr().out


# ───────────────────────── PipelineWorkflow (server uji Temporal) ─────────────────────────
temporalio = pytest.importorskip("temporalio")
from temporalio import activity, workflow
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from doa.workflows import PipelineWorkflow

SCENARIO: dict = {}
CALLS: list[str] = []


@activity.defn(name="resolve_source")
async def fake_resolve(req: BuildRequest) -> SourceInfo:
    tag = req.ref if req.ref.startswith("v") else "abc1234"
    return SourceInfo(full_repo=f"acme-org/{req.repo}", repo=req.repo, ref=req.ref, sha="abc1234" + "0" * 33,
                      ref_id=tag, branch_env="production", cicd={}, cicd_path="", image=f"acme/{req.repo}:{tag}")


@activity.defn(name="gitops_plan")
async def fake_plan(req: GitopsRequest) -> GitopsResult:
    CALLS.append("plan")
    st = SCENARIO.get("plan", "would-pr")
    return GitopsResult(status=st, repo=req.repo, ref=req.ref, image=f"acme/{req.repo}:{req.ref}",
                        message=f"rencana {st}", target={"gitops_repo": "gitops-x", "path": "cce/ns/svc.yaml",
                                                          "namespace": "ns"},
                        file_url="https://gh/file", pr={"number": 7, "url": "https://gh/pr/7"}
                        if st == "pr-exists" else None)


from doa.models import MirrorResult, MirrorUpdate

MIRRORS: list = []


@activity.defn(name="mirror_pipeline")
async def fake_mirror(u: MirrorUpdate) -> MirrorResult:
    MIRRORS.append(u)
    if SCENARIO.get("mirror") == "raise":             # PocketBase mati / activity gagal → pipeline tetap jalan
        raise ApplicationError("pb mati", non_retryable=True)
    if SCENARIO.get("mirror") == "flaky" and len(MIRRORS) == 1:
        return MirrorResult(ok=False, error="timeout")
    ids = dict(u.stage_ids)
    ids.update({st["stage"]: f"s-{st['stage']}" for st in u.stages})
    return MirrorResult(ok=True, trigger_id="t-1", stage_ids=ids)


@workflow.defn(name="BuildWorkflow")
class FakeBuild:
    @workflow.run
    async def run(self, req: BuildRequest) -> BuildResult:
        CALLS.append(f"build:{workflow.info().workflow_id}")
        if SCENARIO.get("build") == "fail":
            raise ApplicationError("build gagal: Dockerfile rusak", non_retryable=True)
        if SCENARIO.get("build") == "built":
            return BuildResult(status="built", image="acme/svc:v1", sha="abc",
                               after=ImageInfo(image="acme/svc:v1", exists=True, digest="sha256:" + "f" * 64,
                                               archs=["amd64"]))
        return BuildResult(status="skipped-exists", image="acme/svc:v1", sha="abc",
                           before=ImageInfo(image="acme/svc:v1", exists=True, digest="sha256:" + "e" * 64))


@workflow.defn(name="DevSecOpsWorkflow")
class FakeScan:
    @workflow.run
    async def run(self, req: ScanRequest) -> ScanResult:
        CALLS.append(f"scan:{req.fail_on}")
        if SCENARIO.get("scan") == "hang":           # menunggu selamanya → uji pembatalan pipeline
            try:
                await workflow.wait_condition(lambda: False)
            except asyncio.CancelledError:
                CALLS.append("scan-cancelled")
                raise
        if SCENARIO.get("scan") == "gate":
            raise ApplicationError("gerbang fail_on=CRITICAL gagal: CRITICAL=2", type="ScanGateFailed",
                                   non_retryable=True)
        if SCENARIO.get("scan") == "allfail":          # kedua trivy + semgrep gagal → tidak ada hasil
            return ScanResult(status="scanned", image="acme/svc:v1", sha="abc", env="develop",
                              summary={"image": None, "source": None, "sast": None},
                              parts=[ScanPart(n, False, note="Permission denied")
                                     for n in ("trivy-fs", "semgrep", "trivy-image")])
        if SCENARIO.get("scan") == "partfail":
            return ScanResult(status="scanned", image="acme/svc:v1", sha="abc", env="develop",
                              summary={"image": None, "source": {"CRITICAL": 0, "HIGH": 3}, "sast": {"ERROR": 0}},
                              parts=[ScanPart("trivy-fs", True, {"HIGH": 3}), ScanPart("semgrep", True, {}),
                                     ScanPart("trivy-image", False, note="timeout")])
        return ScanResult(status="scanned", image="acme/svc:v1", sha="abc", env="production",
                          summary={"image": {"CRITICAL": 1, "HIGH": 2}, "source": {"CRITICAL": 0, "HIGH": 1}})


@workflow.defn(name="GitopsWorkflow")
class FakeGitops:
    @workflow.run
    async def run(self, req: GitopsRequest) -> GitopsResult:
        CALLS.append(f"gitops-write:{req.trigger}")
        return GitopsResult(status="pr-created", repo=req.repo, ref=req.ref, image="acme/svc:v1",
                            message="PR dibuat", pr={"number": 9, "url": "https://gh/pr/9"}, commit="c0ffee12345")


@pytest.fixture(scope="module")
def env():
    from temporalio.testing import WorkflowEnvironment

    loop = asyncio.new_event_loop()
    try:
        e = loop.run_until_complete(WorkflowEnvironment.start_time_skipping())
    except Exception as ex:  # noqa: BLE001 — server uji tidak bisa diunduh (offline)
        loop.close()
        pytest.skip(f"server uji Temporal tidak tersedia: {ex}")
    yield loop, e
    loop.run_until_complete(e.shutdown())
    loop.close()


LAST: dict[str, str] = {}


def run_pipeline(env, req: PipelineRequest, cancel_after: float = 0, **scenario):
    loop, e = env
    SCENARIO.clear()
    SCENARIO.update(scenario)
    CALLS.clear()
    MIRRORS.clear()
    q = f"pipe-{uuid.uuid4().hex[:8]}"
    req.scan_queue = f"{q}-scan"

    async def go():
        kw = {"workflow_runner": UnsandboxedWorkflowRunner()}
        async with Worker(e.client, task_queue=q, workflows=[PipelineWorkflow, FakeBuild, FakeGitops],
                          activities=[fake_resolve, fake_plan, fake_mirror], **kw), \
                Worker(e.client, task_queue=req.scan_queue, workflows=[FakeScan], **kw):
            LAST["id"] = f"pipe-test-{q}"
            h = await e.client.start_workflow(PipelineWorkflow.run, req, id=LAST["id"], task_queue=q)
            if cancel_after:
                for _ in range(200):                 # tunggu sampai pipeline menunggu scan, lalu batalkan
                    if (await h.query("progress")).get("active_child", "").startswith("scan-"):
                        break
                    await asyncio.sleep(0.05)
                await h.cancel()
            try:
                res, err = await h.result(), None
            except WorkflowFailureError as ex:
                res, err = None, ex
            return res, err, await h.query("progress")

    return loop.run_until_complete(go())


def _stages(progress: dict) -> dict:
    return {s["stage"]: s for s in progress["stages"]}


def test_workflow_tag_cached_image_scan_and_gitops_plan(env):
    res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v1.0.8"))
    assert err is None and res.status == "succeeded" and res.deploy_mode == "plan"
    st = _stages(prog)
    assert [st[k]["status"] for k in ("checkout", "build", "push", "scan", "gitops")] == \
        ["succeeded", "skipped", "skipped", "succeeded", "succeeded"]
    assert st["build"]["workflow_id"] == "build-svc-v1.0.8" and st["scan"]["workflow_id"] == "scan-svc-v1.0.8"
    assert st["scan"]["meta"]["critical"] == 1 and st["scan"]["meta"]["high"] == 3
    assert st["gitops"]["meta"]["result"] == "plan:would-pr" and "tidak menulis" in st["gitops"]["note"]
    assert st["gitops"]["meta"]["repo"] == "gitops-x"
    assert not any(c.startswith("gitops-write") for c in CALLS)         # GITOPS_WRITE mati → tidak ada child tulis
    assert "build:build-svc-v1.0.8" in CALLS


def test_workflow_build_failure_skips_rest(env):
    res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v1.0.9"), build="fail")
    assert res is None and "Dockerfile rusak" in str(err.cause)
    assert err.cause.type == "PipelineFailed"
    st = _stages(prog)
    assert st["build"]["status"] == "failed"
    assert [st[k]["status"] for k in ("push", "scan", "gitops")] == ["skipped", "skipped", "skipped"]
    assert not any(c.startswith("scan") for c in CALLS) and "plan" not in CALLS


def test_workflow_branch_without_route_skips_gitops(env):
    res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="feature/x", scan=False), plan="no-route",
                                  build="built")
    st = _stages(prog)
    assert err is None and st["build"]["status"] == "succeeded" and st["push"]["status"] == "succeeded"
    assert st["scan"]["status"] == "skipped" and st["gitops"]["status"] == "skipped"
    assert st["gitops"]["meta"]["result"] == "no-route"
    assert res.build_workflow_id == "build-svc-abc1234"


def test_workflow_scan_gate_blocks_gitops(env):
    res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v2.0.0", fail_on="CRITICAL"), scan="gate")
    st = _stages(prog)
    assert res is None and "gerbang" in str(err.cause)
    assert st["scan"]["status"] == "failed" and st["gitops"]["status"] == "skipped"
    assert "scan:CRITICAL" in CALLS and "plan" not in CALLS


def test_workflow_scan_failure_without_gate_is_non_fatal(env):
    res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v2.0.1"), scan="gate")
    st = _stages(prog)
    assert err is None and res.status == "succeeded"
    assert st["scan"]["status"] == "failed" and st["gitops"]["status"] == "succeeded"
    assert any("non-fatal" in w for w in res.warnings)


def test_workflow_write_mode_starts_gitops_child(env):
    res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v3.0.0", gitops_write=True, skip=["scan"]))
    st = _stages(prog)
    assert err is None and res.deploy_mode == "write" and res.gitops_child_id == "gitops-svc-v3.0.0"
    assert st["scan"]["status"] == "skipped" and "run sebelumnya" in st["scan"]["note"]
    assert st["gitops"]["meta"]["result"] == "pr-created" and st["gitops"]["meta"]["pr_number"] == 9
    assert any(c.startswith("gitops-write:pipe-test-") for c in CALLS)


def test_workflow_write_mode_pr_exists_needs_no_child(env):
    _res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v3.0.1", gitops_write=True, scan=False),
                                  plan="pr-exists")
    st = _stages(prog)
    assert err is None and st["gitops"]["meta"]["result"] == "pr-exists"
    assert st["gitops"]["meta"]["url"] == "https://gh/pr/7"
    assert not any(c.startswith("gitops-write") for c in CALLS)


def test_workflow_gitops_problem_fails(env):
    res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v3.0.2", scan=False), plan="downgrade")
    assert res is None and "downgrade" in str(err.cause)
    assert _stages(prog)["gitops"]["status"] == "failed"


def test_workflow_cancel_propagates_to_children(env):
    res, _err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v4.0.0"), cancel_after=1, scan="hang")
    st = _stages(prog)
    assert res is None and prog["status"] == "cancelled"
    assert st["gitops"]["status"] == "succeeded"                  # gitops jalan paralel sebelum scan ditunggu
    assert st["scan"]["status"] == "cancelled"
    for _ in range(50):                                           # child scan menerima REQUEST_CANCEL
        if "scan-cancelled" in CALLS:
            break
        env[0].run_until_complete(asyncio.sleep(0.05))
    assert "scan-cancelled" in CALLS


# ── BuildWorkflow asli: pembatalan harus menghentikan proses build (bukan hanya workflow) ──
@activity.defn(name="check_image")
async def fake_check_image(image: str) -> ImageInfo:
    return ImageInfo(image=image, exists=False)


@activity.defn(name="cloud_build")
async def fake_cloud_build(spec) -> None:
    CALLS.append("build-activity-start")
    try:
        while True:                                   # seperti buildx: heartbeat tiap detik sampai dibatalkan
            activity.heartbeat({"step": "buildx build"})
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        CALLS.append("build-activity-cancelled")      # di sini activity asli me-kill proses buildx
        raise


def test_cancel_during_real_build_stops_activity_first(env):
    from datetime import timedelta

    from doa.cli import HEARTBEAT_THROTTLE
    from doa.workflows import BuildWorkflow

    loop, e = env
    CALLS.clear()
    q = f"pipe-{uuid.uuid4().hex[:8]}"

    async def go():
        async with Worker(e.client, task_queue=q, workflows=[PipelineWorkflow, BuildWorkflow],
                          activities=[fake_resolve, fake_plan, fake_check_image, fake_cloud_build],
                          workflow_runner=UnsandboxedWorkflowRunner(), max_heartbeat_throttle_interval=HEARTBEAT_THROTTLE):
            h = await e.client.start_workflow(PipelineWorkflow.run, PipelineRequest(repo="svc", ref="v5.0.0"),
                                              id=f"pipe-test-{q}", task_queue=q)
            for _ in range(400):
                if "build-activity-start" in CALLS:
                    break
                await asyncio.sleep(0.05)
            await h.cancel()
            with pytest.raises(WorkflowFailureError):
                await h.result()
            child = e.client.get_workflow_handle("build-svc-v5.0.0")
            cdesc = await child.describe()
            return await h.query("progress"), cdesc.status.name, await child.query("progress"), await cdesc.memo()

    prog, child_status, child_prog, memo = loop.run_until_complete(go())
    assert HEARTBEAT_THROTTLE <= timedelta(seconds=5)
    assert "build-activity-cancelled" in CALLS                    # proses build benar-benar dihentikan
    assert child_status == "CANCELED" and child_prog["status"] == "cancelled" and memo["outcome"] == "cancelled"
    st = _stages(prog)
    assert prog["status"] == "cancelled" and st["build"]["status"] == "cancelled"
    assert [st[k]["status"] for k in ("push", "scan", "gitops")] == ["skipped", "skipped", "skipped"]


def test_workflow_scan_without_results_is_not_reported_as_zero(env):
    res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v1.0.8"), scan="allfail")
    st = _stages(prog)
    assert err is None and res.status == "succeeded"          # tanpa gerbang: non-fatal
    assert st["scan"]["status"] == "failed" and "semua scanner gagal" in st["scan"]["note"]
    assert "CRITICAL 0" not in st["scan"]["note"]
    assert any("scan gagal" in w for w in res.warnings)
    res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v1.0.8"), scan="partfail")
    st = _stages(prog)
    assert st["scan"]["status"] == "succeeded" and "⚠ gagal: trivy-image" in st["scan"]["note"]
    assert st["scan"]["meta"]["failed_scanners"] == ["trivy-image"]


def test_relay_dedup_only_skips_succeeded_runs(env):
    """`once` (relay) hanya melewati commit yang pipeline-nya sudah sukses; gagal/tidak ada → jalan lagi."""
    from doa.service import _succeeded

    loop, e = env
    assert loop.run_until_complete(_succeeded(e.client, "pipe-belum-ada-1")) is False
    _, err, _ = run_pipeline(env, PipelineRequest(repo="svc", ref="v3.0.0"))
    assert err is None and loop.run_until_complete(_succeeded(e.client, LAST["id"])) is True
    _, err, _ = run_pipeline(env, PipelineRequest(repo="svc", ref="v3.0.1"), build="fail")
    assert err is not None and loop.run_until_complete(_succeeded(e.client, LAST["id"])) is False


# ── catatan status ke PocketBase (STATUS_PB_URL → req.mirror) ──
def _final(updates) -> dict:
    out: dict = {}
    for u in updates:
        out.update({st["stage"]: st["status"] for st in u.stages})
    return out


def test_workflow_mirror_off_by_default(env):
    _res, err, _prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v1.0.8"))
    assert err is None and MIRRORS == []


def test_workflow_mirror_records_stage_changes(env):
    req = PipelineRequest(repo="acme-org/svc", ref="develop", mirror=True, source="relay", author="dev-1",
                          commit_msg="chore: uji", delivery_id="d-1", requested_by="relay/dev-1")
    res, err, prog = run_pipeline(env, req, build="built")
    assert err is None and res.status == "succeeded"
    first, last = MIRRORS[0], MIRRORS[-1]
    assert first.status == "running" and first.repo == "svc" and first.sha.startswith("abc1234")
    assert {st["stage"] for st in first.stages} == {"checkout", "build", "push", "scan", "gitops"}
    assert {st["stage"]: st["status"] for st in first.stages}["build"] == "running"
    assert (first.author, first.commit_msg, first.delivery_id, first.source) == ("dev-1", "chore: uji", "d-1", "relay")
    assert last.status == "succeeded" and last.trigger_id == "t-1"
    assert _final(MIRRORS) == {s["stage"]: s["status"] for s in prog["stages"]}
    assert all(u.trigger_id == "t-1" for u in MIRRORS[1:])            # id record dipakai ulang
    assert all(u.stages or u.status != MIRRORS[i].status for i, u in enumerate(MIRRORS[1:]))  # tanpa catatan kosong
    assert len(MIRRORS) <= 6


def test_workflow_mirror_uses_trigger_origin(env):
    """Pemicu manual devops-app yang diteruskan saklar (relay + origin=manual) tercatat sebagai manual."""
    req = PipelineRequest(repo="svc", ref="develop", mirror=True, source="relay", origin="manual",
                          requested_by="relay/user@example.test")
    _res, err, _prog = run_pipeline(env, req, build="built")
    assert err is None and {u.source for u in MIRRORS} == {"manual"}
    assert MIRRORS[0].requested_by == "relay/user@example.test"


def test_workflow_mirror_failure_is_non_fatal_and_retried(env):
    res, err, _ = run_pipeline(env, PipelineRequest(repo="svc", ref="v1.0.8", mirror=True), mirror="raise")
    assert err is None and res.status == "succeeded" and len(MIRRORS) >= 2
    res, err, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v1.0.8", mirror=True), mirror="flaky")
    assert err is None
    assert {st["stage"] for st in MIRRORS[1].stages} >= {"checkout"}   # catatan gagal → dikirim ulang
    assert _final(MIRRORS) == {s["stage"]: s["status"] for s in prog["stages"]}


def test_workflow_mirror_final_status_on_failure_and_cancel(env):
    _, err, _ = run_pipeline(env, PipelineRequest(repo="svc", ref="v1.0.9", mirror=True), build="fail")
    assert err is not None and MIRRORS[-1].status == "failed" and "Dockerfile rusak" in MIRRORS[-1].error
    assert _final(MIRRORS)["build"] == "failed" and _final(MIRRORS)["gitops"] == "skipped"
    _, _, prog = run_pipeline(env, PipelineRequest(repo="svc", ref="v4.0.1", mirror=True), cancel_after=1,
                              scan="hang")
    assert prog["status"] == "cancelled" and MIRRORS[-1].status == "cancelled"
    assert _final(MIRRORS)["scan"] == "cancelled"
