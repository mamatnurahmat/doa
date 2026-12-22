import asyncio
import json
import os
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from doa import config, scan
from doa.api import App, Ops, parse_tokens
from doa.client import ApiClient
from doa.models import PublishRequest, ScanPart, ScanRequest, SourceInfo
from doa.service import RequestError, validate_scan

TOKEN = "alice-token-0123456789"
SHA = "9b838f4fa2038097f58d298cd3d80783cf25da5b"

TRIVY_FS = {"Results": [
    {"Target": "go.mod", "Vulnerabilities": [
        {"VulnerabilityID": "CVE-2025-0001", "PkgName": "golang.org/x/net", "InstalledVersion": "0.1.0",
         "FixedVersion": "0.2.0", "Severity": "CRITICAL", "Title": "bad | thing"},
        {"VulnerabilityID": "CVE-2025-0002", "PkgName": "x", "Severity": "HIGH", "Title": "t"},
        {"VulnerabilityID": "CVE-2025-0003", "PkgName": "y", "Severity": "LOW"}]},
    {"Target": ".env", "Secrets": [{"RuleID": "github-pat", "Title": "GitHub PAT", "StartLine": 3,
                                    "Severity": "CRITICAL"}]},
    {"Target": "Dockerfile", "Misconfigurations": [{"ID": "DS002", "Severity": "HIGH", "Title": "root user"}]}]}
TRIVY_IMAGE = {"Results": [{"Target": "alpine", "Vulnerabilities": [
    {"VulnerabilityID": "CVE-2025-1000", "PkgName": "openssl", "Severity": "HIGH", "Title": "ssl"}]}]}
SEMGREP = {"results": [
    {"check_id": "go.lang.security.sqli", "path": "main.go", "start": {"line": 12},
     "extra": {"severity": "ERROR", "message": "SQL\ninjection"}},
    {"check_id": "generic.secrets", "path": "a.go", "start": {"line": 1}, "extra": {"severity": "WARNING"}}]}


def _src(ref="develop", **kw) -> SourceInfo:
    base = dict(full_repo="acme-org/svc", repo="svc", ref=ref, sha=SHA, ref_id=ref if ref.startswith("v") else SHA[:7],
                branch_env="develop", cicd={}, cicd_path="", image=f"acme/svc:{ref if ref.startswith('v') else SHA[:7]}")
    base.update(kw)
    return SourceInfo(**base)


# ───────────────────────── aturan target ─────────────────────────
def test_scan_target_rules_match_devsecops_pipeline():
    cases = {"develop": ("develop", SHA[:7], ""), "development": ("develop", SHA[:7], ""),
             "staging": ("staging", SHA[:7], ""), "sandbox": ("sandbox", SHA[:7], ""),
             "v1.2.3": ("production", "v1.2.3", ""), "feature/x": ("staging", SHA[:7], ""),
             "main": ("production", SHA[:7], "skip"), "master": ("production", SHA[:7], "skip")}
    for ref, (env, tag, skip) in cases.items():
        t = scan.scan_target(_src(ref))
        assert (t.env, t.tag, bool(t.skip)) == (env, tag, bool(skip)), ref
        assert t.image == f"acme/svc:{tag}" and t.report_path == f"svc/{env}"
    assert not scan.scan_target(_src("main"), force=True).skip


def test_counts_summary_and_gate():
    assert scan.trivy_counts(TRIVY_FS) == {"CRITICAL": 1, "HIGH": 1, "MEDIUM": 0, "LOW": 1, "SECRET": 1,
                                           "MISCONFIG": 1}
    assert scan.semgrep_counts(SEMGREP) == {"ERROR": 1, "WARNING": 1, "INFO": 0}
    parts = [ScanPart("trivy-fs", True, scan.trivy_counts(TRIVY_FS)), ScanPart("trivy-image", False, note="x"),
             ScanPart("semgrep", True, scan.semgrep_counts(SEMGREP))]
    summ = scan.summarize(parts)
    assert summ["image"] is None and summ["source"]["CRITICAL"] == 1
    assert scan.evaluate_gate("", summ) == {}
    assert scan.evaluate_gate("CRITICAL", summ) == {"fail_on": "CRITICAL", "passed": False,
                                                    "hits": {"source.CRITICAL": 1}}
    assert scan.evaluate_gate("HIGH", {"image": {"HIGH": 2}, "source": None})["hits"] == {"image.HIGH": 2}
    # gagal-tertutup: trivy-image diminta tetapi tidak menghasilkan data → gerbang gagal walau 0 temuan
    g = scan.evaluate_gate("CRITICAL", {"image": None, "source": {"CRITICAL": 0}}, ["trivy-fs", "trivy-image"])
    assert g["passed"] is False and g["missing"] == ["trivy-image"] and g["hits"] == {}
    g = scan.evaluate_gate("CRITICAL", {"image": None, "source": None}, ["trivy-fs", "trivy-image", "semgrep"])
    assert g["missing"] == ["trivy-image", "trivy-fs"]
    assert scan.evaluate_gate("CRITICAL", {"image": None, "source": {"CRITICAL": 0}}, ["trivy-fs"])["passed"] is True


def test_report_and_notif_follow_pipeline_format():
    t = scan.scan_target(_src())
    md = scan.render_report(t, None, TRIVY_FS, SEMGREP, "20261220-120000", "scan-svc-9b838f4")
    assert md.startswith("# 🔒 Trivy Scan — svc [develop]")
    assert "| 🐳 Image | ? | ? | ? | ? |" in md and "| 📁 Source (fs) | 1 | 1 | 0 | 1 |" in md
    assert "| _scan tidak tersedia_ | | | | |" in md
    assert "[CVE-2025-0001](https://nvd.nist.gov/vuln/detail/CVE-2025-0001)" in md and "bad / thing" in md
    assert "## 🔑 Secrets (1)" in md and "**github-pat**" in md and "## ⚙️ Misconfiguration (1)" in md
    assert "**[ERROR] go.lang.security.sqli** — SQL injection — `main.go:12`" in md
    assert md.rstrip().endswith("Riwayat: `history/`")
    summ = scan.summarize([ScanPart("trivy-fs", True, scan.trivy_counts(TRIVY_FS)),
                           ScanPart("semgrep", True, scan.semgrep_counts(SEMGREP))])
    n = scan.notif_payload(t, summ, "https://example/r.md")
    assert n["title"] == "🔒 DevSecOps Scan - svc [develop]" and n["priority"] == 7
    assert "🐳 Image: 🔴? CRITICAL" in n["message"] and "🔑 Secrets: 1" in n["message"]
    assert n["message"].endswith("📄 https://example/r.md")


def test_validate_scan():
    validate_scan(ScanRequest(repo="svc", ref="develop"))
    for bad in (ScanRequest(repo="svc", ref="develop", scanners=["nmap"]),
                ScanRequest(repo="svc", ref="develop", scanners=[]),
                ScanRequest(repo="svc", ref="develop", fail_on="LOW"),
                ScanRequest(repo="svc", ref="../x")):
        with pytest.raises(RequestError):
            validate_scan(bad)


# ───────────────────────── activity dengan tool palsu ─────────────────────────
def _exe(path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _fake_tools(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "fs.json").write_text(json.dumps(TRIVY_FS))
    (data / "image.json").write_text(json.dumps(TRIVY_IMAGE))
    (data / "sg.json").write_text(json.dumps(SEMGREP))
    out_arg = 'out=""; prev=""; for a in "$@"; do [ "$prev" = "--output" ] && out="$a"; prev="$a"; done\n'
    trivy = _exe(tmp_path / "trivy", out_arg + f'echo "$*" >> {tmp_path}/trivy.calls\n'
                 f'env | grep -c TRIVY_PASSWORD >> {tmp_path}/trivy.env\n'
                 f'case "$1" in fs) cp {data}/fs.json "$out" ;; image) cp {data}/image.json "$out" ;; esac\n')
    semgrep = _exe(tmp_path / "semgrep", out_arg + f'[ "$EIO_BACKEND" = posix ] || exit 9\n'
                   f'for last; do :; done; echo "$PWD $last" > {tmp_path}/semgrep.where\n'
                   f'[ -f main.go ] || exit 8\ncp {data}/sg.json "$out"\nexit 1\n')
    return trivy, semgrep


def _git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


def _repos(tmp_path):
    work = tmp_path / "srcwork"
    work.mkdir()
    _git("init", "-q", "-b", "develop", str(work))
    (work / "main.go").write_text("package main\n")
    _git("add", "-A", cwd=work)
    _git("commit", "-q", "-m", "init", cwd=work)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True).stdout.strip()
    report = tmp_path / "report.git"
    _git("init", "-q", "--bare", "-b", "main", str(report))
    seed = tmp_path / "seed"
    _git("clone", "-q", str(report), str(seed))
    (seed / "README.md").write_text("laporan\n")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "seed", cwd=seed)
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)
    return f"file://{work}", sha, report


class _Notif(BaseHTTPRequestHandler):
    got: list = []

    def do_POST(self):  # noqa: N802
        _Notif.got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


def test_scan_activities_end_to_end(tmp_path):
    trivy, semgrep = _fake_tools(tmp_path)
    src_url, sha, report = _repos(tmp_path)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Notif)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    hook_out = tmp_path / "hook.out"
    config.set_overrides([
        "GITHUB_ORG=acme-org", "GITHUB_TOKEN=ghp_test_token_value_000000", "DOCKERHUB_ORG=acme",
        "DOCKERHUB_USER=ci", "DOCKERHUB_TOKEN=dckr_test_token_value_0000", f"TRIVY_BIN={trivy}",
        f"SEMGREP_BIN={semgrep}", f"SCAN_WORK_DIR={tmp_path / 'scans'}", f"DOA_LOG_DIR={tmp_path / 'logs'}",
        f"REPORT_REPO=file://{report}", f"NOTIF_URL=http://127.0.0.1:{httpd.server_address[1]}/notif",
        f"SCAN_HOOK=sh -c 'echo \"$DOA_SCAN_REPO $DOA_SCAN_ENV $DOA_SCAN_FS_JSON\" > {hook_out}'",
        "GIT_CONTEXT=https"])
    t = scan.scan_target(_src(full_repo=src_url, sha=sha))
    t.workdir = str(tmp_path / "scans" / "scan-svc" / "run1")
    env = ActivityEnvironment()

    parts = asyncio.run(env.run(scan.scan_source, t))
    assert [(p.name, p.ok) for p in parts] == [("trivy-fs", True), ("semgrep", True)]
    assert parts[0].counts["CRITICAL"] == 1 and parts[1].counts["ERROR"] == 1
    assert not (tmp_path / "scans" / "scan-svc" / "run1" / "src").exists()       # clone dihapus
    cwd, target = (tmp_path / "semgrep.where").read_text().split()
    assert cwd.endswith("/run1/src") and target == "."                          # path temuan relatif root repo

    img = asyncio.run(env.run(scan.scan_image, t))
    assert img.ok and img.counts["HIGH"] == 1
    calls = (tmp_path / "trivy.calls").read_text()
    assert "image --scanners vuln" in calls and "dckr_test" not in calls      # token tidak di argv
    assert "1" in (tmp_path / "trivy.env").read_text().split()                 # token lewat env

    rep = asyncio.run(env.run(scan.publish_report, PublishRequest(t, [*parts, img], "scan-svc-9b838f4")))
    httpd.shutdown()
    assert rep.committed and rep.notified and rep.hook == "ok" and rep.report_url == ""
    show = subprocess.run(["git", "--git-dir", str(report), "show", "main:svc/develop/latest.md"],
                          capture_output=True, text=True).stdout
    assert "# 🔒 Trivy Scan — svc [develop]" in show and "| 🐳 Image | 0 | 1 | 0 | 0 |" in show
    tree = subprocess.run(["git", "--git-dir", str(report), "ls-tree", "-r", "--name-only", "main"],
                          capture_output=True, text=True).stdout
    assert {"svc/develop/trivy-fs.json", "svc/develop/trivy-image.json", "svc/develop/semgrep.json"} <= set(
        tree.split()) and "svc/develop/history/" in tree
    assert _Notif.got[-1]["title"] == "🔒 DevSecOps Scan - svc [develop]" and _Notif.got[-1]["priority"] == 7      # SAST ERROR > 0
    assert hook_out.read_text().startswith("svc develop ") and "trivy-fs.json" in hook_out.read_text()
    logs = "".join(p.read_text() for p in (tmp_path / "logs").rglob("*.log"))
    assert "ghp_test_token_value" not in logs and "dckr_test_token_value" not in logs

    asyncio.run(env.run(scan.cleanup_scan, t))
    assert not (tmp_path / "scans" / "scan-svc" / "run1").exists()


def test_scan_image_failure_is_retryable(tmp_path):
    bad = _exe(tmp_path / "trivy", "echo 'FATAL db download failed' >&2\nexit 1\n")
    config.set_overrides(["DOCKERHUB_USER=ci", "DOCKERHUB_TOKEN=dckr_x_000000", f"TRIVY_BIN={bad}",
                          f"SCAN_WORK_DIR={tmp_path}", f"DOA_LOG_DIR={tmp_path / 'logs'}"])
    t = scan.scan_target(_src())
    t.workdir = str(tmp_path / "w")
    with pytest.raises(ApplicationError) as e:
        asyncio.run(ActivityEnvironment().run(scan.scan_image, t))
    assert e.value.type == "ScanImageFailed" and not e.value.non_retryable


# ───────────────────────── API & klien ─────────────────────────
class ScanOps:
    def __init__(self):
        self.started = []

    async def start_scan(self, req):
        self.started.append(req)
        return {"workflow_id": f"scan-{req.repo}-9b838f4", "run_id": "r1", "started": True}

    async def list_scans(self, limit):
        return [{"workflow_id": "scan-svc-9b838f4", "limit": limit}]

    async def status(self, wf_id):
        return {"workflow_id": wf_id, "status": "COMPLETED"}

    async def nop(self, *_a):
        return {}


def _app(ops):
    return App(Ops(ops.nop, ops.status, ops.nop, ops.nop, start_scan=ops.start_scan, list_scans=ops.list_scans),
               asyncio.run, parse_tokens(f"alice:{TOKEN}"), ("cloud",), "acme-org", "linux/amd64")


def test_api_scan_routes():
    ops = ScanOps()
    app = _app(ops)
    auth = f"Bearer {TOKEN}"
    assert app.handle("POST", "/v1/scans", {}, b'{"repo":"svc","ref":"develop"}', "")[0] == 401
    code, body = app.handle("POST", "/v1/scans", {}, json.dumps(
        {"repo": "svc", "ref": "develop", "fail_on": "critical", "requested_by": "laptop"}).encode(), auth)
    assert code == 202 and body["workflow_id"] == "scan-svc-9b838f4"
    req = ops.started[0]
    assert req.fail_on == "CRITICAL" and req.scanners == ["trivy-fs", "trivy-image", "semgrep"]
    assert req.requested_by == "alice/laptop"
    assert app.handle("POST", "/v1/scans", {}, b'{"repo":"svc","ref":"develop","scanners":["nmap"]}', auth)[0] == 400
    assert app.handle("GET", "/v1/scans", {"limit": ["99"]}, b"", auth)[1][0]["limit"] == 50
    assert app.handle("GET", "/v1/scans/scan-svc-9b838f4", {}, b"", auth)[0] == 200
    assert app.handle("GET", "/v1/scans/build-svc-9b838f4", {}, b"", auth)[0] == 400
    assert app.handle("GET", "/v1/builds/scan-svc-9b838f4", {}, b"", auth)[0] == 400


def test_client_routes_status_by_workflow_kind(monkeypatch):
    seen = []
    c = ApiClient("https://gw.example/doa", "t")
    monkeypatch.setattr(c, "call", lambda m, p, d=None, query=None: seen.append((m, p, d, query)) or {})
    c.status("scan-svc-1")
    c.status("build-svc-1")
    c.start_scan({"repo": "svc"})
    c.list_scans(5)
    assert [s[1] for s in seen] == ["/v1/scans/scan-svc-1", "/v1/builds/build-svc-1", "/v1/scans", "/v1/scans"]
