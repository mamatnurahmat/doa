"""`doa api` — HTTP API kecil di depan Temporal, untuk CLI mode klien (DOA_API_URL).

Endpoint (JSON):
  GET  /healthz                 tanpa token
  POST /v1/builds               {repo, ref, rebuild?, platform?, build_args?, mode?, scan?, deploy?, requested_by?} → 202
  GET  /v1/builds?limit=N       build terakhir (maks 50)
  GET  /v1/builds/<workflow_id> status, progress, tail log (heartbeat), hasil/error
  GET  /v1/quota?days=N         ringkasan pemakaian Docker Build Cloud (maks 30 hari)
  POST /v1/scans                {repo, ref, scanners?, fail_on?, force?, requested_by?} → 202 (DevSecOps)
  GET  /v1/scans?limit=N        scan terakhir (maks 50)
  GET  /v1/scans/<workflow_id>  status, progress, tail log, ringkasan temuan / error
  GET  /v1/gitops/routes?repo=&ref=   lokasi manifest GitOps (mapping)
  POST /v1/gitops               {repo, ref, tag?, allow_downgrade?, dry_run?} → 200 rencana (dry_run: true) atau
                                202 GitopsWorkflow (push/PR; hanya bila GITOPS_WRITE=true, selain itu 403)
  GET  /v1/gitops/<workflow_id> status update GitOps
  POST /v1/pipelines            {repo, ref, scan?, deploy?, fail_on?, force_scan?, rebuild?, mode?, sha?} → 202
                                pipeline end-to-end (checkout → build → push → scan → gitops); stage gitops menulis
                                hanya bila GITOPS_WRITE=true, selain itu rencana (dry-run)
  GET  /v1/pipelines?limit=N&repo=R   pipeline terakhir (maks 50)
  GET  /v1/pipelines/<workflow_id>    status per stage, child aktif + tail log, hasil/error
  POST /v1/pipelines/relay      {repo, ref, sha?, author?, delivery_id?, force?} → 202 started/running, 200 duplicate/
                                skipped (payload sama dengan relay incoming-webhook → webhook-trigger /trigger;
                                main/master dilewati, commit yang sudah sukses tidak diulang kecuali force)
  POST /v1/pipelines/<workflow_id>/retry   ulangi commit yang sama (409 bila masih berjalan / ref bergeser)
  POST /v1/pipelines/<workflow_id>/cancel  batalkan pipeline yang berjalan
  POST /v1/hooks/github         webhook push GitHub (HMAC X-Hub-Signature-256, tanpa Bearer); nonaktif (404)
                                selama PIPELINE_HOOK_SECRET kosong; hanya repo PIPELINE_HOOK_REPOS & ref PIPELINE_HOOK_REFS

Auth: header `Authorization: Bearer <token>`; token diterima dari API_TOKENS (`nama:token,…`),
nama dicatat sebagai `requested_by`. Token bernama `relay` (pengirim relay pipeline lama: incoming-webhook /
webhook-trigger lewat saklar KrakenD) hanya diterima di POST /v1/pipelines/relay (lainnya 403). Hanya stdlib: ThreadingHTTPServer + satu event loop
asyncio di thread terpisah yang memegang client Temporal.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import re
import sys
import threading
import traceback
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .config import ConfigError
from .gitops import GitopsRequestError
from .models import SCANNERS, BuildRequest, GitopsRequest, PipelineRequest, ScanRequest
from .pipeline import HookIgnored, parse_push, verify_signature
from .service import (GITOPS_ID_RE, PIPE_ID_RE, SCAN_ID_RE, WORKFLOW_ID_RE, ConflictError, RequestError, validate,
                      validate_pipeline, validate_scan)

WRITE_OFF = "penulisan GitOps dinonaktifkan di server ini (GITOPS_WRITE bukan true); pakai \"dry_run\": true"

MAX_BODY = 16 * 1024
HOOK_PATH = "/v1/hooks/github"
RELAY_PATH = "/v1/pipelines/relay"
RELAY_SKIP_REFS = ("main", "master")    # sama dengan pipeline lama: rilis produksi lewat tag v*
# Asal pemicu yang boleh dikirim relay (webhook-trigger: user devops-app / CI / push GitHub).
RELAY_ORIGINS = ("manual", "action", "webhook")
RELAY_TOKEN_NAME = "relay"              # token API bernama ini HANYA boleh memanggil POST /v1/pipelines/relay
HOOK_MAX_BODY = 1024 * 1024          # payload push GitHub bisa besar (daftar commit)
MIN_TOKEN_LEN = 16
NAME_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")


def parse_tokens(raw: str) -> dict[str, str]:
    """`nama:token,nama2:token2` (koma atau baris baru) → {token: nama}. Token tanpa nama → 'api'."""
    out: dict[str, str] = {}
    for item in raw.replace("\n", ",").split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, tok = item.partition(":")
        if not sep:
            name, tok = "api", item
        name, tok = name.strip() or "api", tok.strip()
        if len(tok) < MIN_TOKEN_LEN:
            raise ConfigError(f"token API untuk {name!r} minimal {MIN_TOKEN_LEN} karakter")
        if not NAME_RE.match(name):
            raise ConfigError(f"nama token API tidak valid: {name!r}")
        out[tok] = name
    return out


def identify(header: str, tokens: dict[str, str]) -> str | None:
    """Nama pemilik token Bearer, None bila tidak cocok. Bandingkan semua token (constant-time)."""
    if not header.startswith("Bearer "):
        return None
    got = header[7:].strip().encode()
    who = None
    for tok, name in tokens.items():
        if hmac.compare_digest(got, tok.encode()):
            who = name
    return who


@dataclass
class Ops:
    """Operasi async yang dipanggil API (diganti fake di test)."""
    start: Callable[[BuildRequest], Any]
    status: Callable[[str], Any]
    list: Callable[[int], Any]
    quota: Callable[[int], Any]
    start_scan: Callable[[Any], Any] | None = None
    list_scans: Callable[[int], Any] | None = None
    gitops_route: Callable[[str, str], Any] | None = None        # (repo, ref) → coroutine
    gitops_plan: Callable[[str, str, str, bool], Any] | None = None  # (repo, ref, tag, allow_downgrade) → coroutine
    start_gitops: Callable[[GitopsRequest], Any] | None = None
    start_pipeline: Callable[[PipelineRequest], Any] | None = None
    list_pipelines: Callable[[int, str], Any] | None = None
    retry_pipeline: Callable[[str, str], Any] | None = None         # (workflow_id, requested_by)
    cancel_pipeline: Callable[[str], Any] | None = None
    relay_pipeline: Callable[[PipelineRequest, bool], Any] | None = None  # (req, once) → coroutine


@dataclass
class Hook:
    """Webhook GitHub → pipeline. secret kosong = nonaktif."""
    secret: str = ""
    repos: tuple[str, ...] = ()
    refs: tuple[str, ...] = ("develop", "staging", "sandbox", "v*")


def _rpc_not_found(e: Exception) -> bool:
    try:
        from temporalio.service import RPCError, RPCStatusCode
    except ImportError:  # pragma: no cover
        return False
    return isinstance(e, RPCError) and e.status == RPCStatusCode.NOT_FOUND


class App:
    def __init__(self, ops: Ops, runner: Callable[[Any], Any], tokens: dict[str, str],
                 allowed_modes: tuple[str, ...], org: str, default_platform: str, gitops_write: bool = False,
                 hook: Hook | None = None) -> None:
        self.ops, self.run, self.tokens = ops, runner, tokens
        self.allowed_modes, self.org, self.default_platform = allowed_modes, org, default_platform
        self.gitops_write = gitops_write
        self.hook = hook or Hook()

    def handle(self, method: str, path: str, query: dict, body: bytes, auth: str,
               headers: dict[str, str] | None = None) -> tuple[int, Any]:
        if path == "/healthz" and method == "GET":
            return 200, {"ok": True, "version": __version__}
        if path == HOOK_PATH and method == "POST":
            return self._hook(body, headers or {})
        who = identify(auth, self.tokens)
        if not who:
            return 401, {"error": "token tidak valid atau tidak ada (Authorization: Bearer <token>)"}
        if who == RELAY_TOKEN_NAME and not (path == RELAY_PATH and method == "POST"):
            return 403, {"error": f"token {RELAY_TOKEN_NAME!r} hanya untuk POST {RELAY_PATH}"}
        try:
            if path == "/v1/builds" and method == "POST":
                req = self._request(body, who)
                if req.deploy and not self.gitops_write:
                    return 403, {"error": WRITE_OFF.split(";")[0] + ": build tanpa --deploy, atau aktifkan dulu"}
                return 202, self.run(self.ops.start(req))
            if path == "/v1/builds" and method == "GET":
                return 200, self.run(self.ops.list(_int(query, "limit", 10, 1, 50)))
            m = re.fullmatch(r"/v1/builds/([^/]+)", path)
            if m and method == "GET":
                if not WORKFLOW_ID_RE.match(m.group(1)):
                    return 400, {"error": "workflow id tidak valid"}
                return 200, self.run(self.ops.status(m.group(1)))
            if path == "/v1/quota" and method == "GET":
                return 200, self.run(self.ops.quota(_int(query, "days", 7, 1, 30)))
            if path == "/v1/scans" and method == "POST" and self.ops.start_scan:
                return 202, self.run(self.ops.start_scan(self._scan_request(body, who)))
            if path == "/v1/scans" and method == "GET" and self.ops.list_scans:
                return 200, self.run(self.ops.list_scans(_int(query, "limit", 10, 1, 50)))
            m = re.fullmatch(r"/v1/scans/([^/]+)", path)
            if m and method == "GET":
                if not SCAN_ID_RE.match(m.group(1)):
                    return 400, {"error": "workflow id scan tidak valid (scan-…)"}
                return 200, self.run(self.ops.status(m.group(1)))
            if path == "/v1/gitops/routes" and method == "GET" and self.ops.gitops_route:
                return 200, self.run(self.ops.gitops_route(_str(query, "repo"), _str(query, "ref")))
            if path == "/v1/gitops" and method == "POST" and self.ops.gitops_plan:
                d = self._body(body)
                repo, ref, tag = str(d.get("repo") or ""), str(d.get("ref") or ""), str(d.get("tag") or "")
                downgrade = d.get("allow_downgrade") is True
                if d.get("dry_run") is True:
                    return 200, self.run(self.ops.gitops_plan(repo, ref, tag, downgrade))
                if not self.gitops_write or not self.ops.start_gitops:
                    return 403, {"error": WRITE_OFF}
                return 202, self.run(self.ops.start_gitops(GitopsRequest(
                    repo=repo, ref=ref, tag=tag, allow_downgrade=downgrade, requested_by=self._who(d, who))))
            m = re.fullmatch(r"/v1/gitops/([^/]+)", path)
            if m and method == "GET":
                if not GITOPS_ID_RE.match(m.group(1)):
                    return 400, {"error": "workflow id gitops tidak valid (gitops-…)"}
                return 200, self.run(self.ops.status(m.group(1)))
            if path == "/v1/pipelines" and method == "POST" and self.ops.start_pipeline:
                return 202, self.run(self.ops.start_pipeline(self._pipeline_request(body, who)))
            if path == "/v1/pipelines" and method == "GET" and self.ops.list_pipelines:
                return 200, self.run(self.ops.list_pipelines(_int(query, "limit", 10, 1, 50), _str(query, "repo")))
            if path == RELAY_PATH and method == "POST" and self.ops.relay_pipeline:
                return self._relay(body, who)
            m = re.fullmatch(r"/v1/pipelines/([^/]+)(?:/(retry|cancel))?", path)
            if m and self.ops.start_pipeline:
                wf_id, action = m.group(1), m.group(2)
                if not PIPE_ID_RE.match(wf_id):
                    return 400, {"error": "workflow id pipeline tidak valid (pipe-…)"}
                if method == "GET" and not action:
                    return 200, self.run(self.ops.status(wf_id))
                if method == "POST" and action == "retry" and self.ops.retry_pipeline:
                    return 202, self.run(self.ops.retry_pipeline(wf_id, self._who(self._body(body), who)))
                if method == "POST" and action == "cancel" and self.ops.cancel_pipeline:
                    return 202, self.run(self.ops.cancel_pipeline(wf_id))
            return 404, {"error": f"tidak ada endpoint {method} {path}"}
        except ConflictError as e:
            return 409, {"error": str(e)}
        except GitopsRequestError as e:
            return 400, {"error": str(e)}
        except RequestError as e:
            return 400, {"error": str(e)}
        except Exception as e:  # noqa: BLE001
            if _rpc_not_found(e):
                return 404, {"error": "workflow tidak ditemukan"}
            status = getattr(e, "status", None)
            if isinstance(status, int) and status in (404, 422):    # GitHub: repo/ref tidak ada
                return 404, {"error": f"repo atau ref tidak ditemukan: {str(e)[:200]}"}
            print(f"doa api: {method} {path} gagal: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)
            return 500, {"error": f"{type(e).__name__}: {str(e)[:200]}"}

    @staticmethod
    def _body(body: bytes) -> dict:
        try:
            d = json.loads(body or b"{}")
        except json.JSONDecodeError as e:
            raise RequestError(f"body bukan JSON: {e}") from None
        if not isinstance(d, dict):
            raise RequestError("body harus objek JSON")
        return d

    @staticmethod
    def _who(d: dict, who: str) -> str:
        client_user = str(d.get("requested_by") or "")[:64]
        return who if not client_user or not NAME_RE.match(client_user) else f"{who}/{client_user}"

    def _scan_request(self, body: bytes, who: str) -> ScanRequest:
        d = self._body(body)
        scanners = d.get("scanners") or list(SCANNERS)
        if not isinstance(scanners, list):
            raise RequestError("scanners harus list")
        req = ScanRequest(repo=str(d.get("repo") or ""), ref=str(d.get("ref") or ""),
                          scanners=[str(x) for x in scanners], fail_on=str(d.get("fail_on") or "").upper(),
                          force=bool(d.get("force")), requested_by=self._who(d, who))
        validate_scan(req, org=self.org)
        return req

    def _pipeline_request(self, body: bytes, who: str, source: str = "api") -> PipelineRequest:
        d = self._body(body)
        args = d.get("build_args") or []
        if not isinstance(args, list):
            raise RequestError("build_args harus list KEY=VALUE")
        req = PipelineRequest(
            repo=str(d.get("repo") or ""), ref=str(d.get("ref") or ""),
            scan=d.get("scan", True) is not False, deploy=d.get("deploy", True) is not False,
            fail_on=str(d.get("fail_on") or "").upper(), force_scan=d.get("force_scan") is True,
            rebuild=d.get("rebuild") is True, mode=str(d.get("mode") or self.allowed_modes[0]).lower(),
            platform=str(d.get("platform") or self.default_platform), build_args=[str(a) for a in args],
            expect_sha=str(d.get("sha") or "").lower(), source=source, requested_by=self._who(d, who))
        validate_pipeline(req, allowed_modes=self.allowed_modes, org=self.org)
        return req

    def _hook(self, body: bytes, headers: dict[str, str]) -> tuple[int, Any]:
        """Webhook GitHub: verifikasi HMAC dulu, baru parse. Event yang tidak memicu → 200 {ignored}."""
        if not self.hook.secret or not self.ops.start_pipeline:
            return 404, {"error": "webhook pipeline tidak aktif (PIPELINE_HOOK_SECRET kosong)"}
        if not verify_signature(self.hook.secret, body, headers.get("X-Hub-Signature-256", "")):
            return 401, {"error": "signature webhook tidak valid"}
        try:
            payload = json.loads(body or b"{}")
            ev = parse_push(headers.get("X-GitHub-Event", ""), payload if isinstance(payload, dict) else {},
                            org=self.org, repos=self.hook.repos, refs=self.hook.refs)
        except HookIgnored as e:
            return 200, {"ignored": str(e)}
        except json.JSONDecodeError:
            return 400, {"error": "body bukan JSON"}
        req = PipelineRequest(repo=ev["repo"], ref=ev["ref"], expect_sha=ev["sha"], source="hook",
                              mode=self.allowed_modes[0], platform=self.default_platform,
                              requested_by=f"github/{ev['pusher']}" if ev["pusher"] else "github")
        try:
            validate_pipeline(req, allowed_modes=self.allowed_modes, org=self.org)
            out = self.run(self.ops.start_pipeline(req))
        except RequestError as e:
            return 400, {"error": str(e)}
        except Exception as e:  # noqa: BLE001
            print(f"doa api: webhook {ev['repo']}@{ev['ref']} gagal: {type(e).__name__}: {e}", file=sys.stderr,
                  flush=True)
            return 500, {"error": f"{type(e).__name__}: {str(e)[:200]}"}
        return 202, {**out, "delivery": headers.get("X-GitHub-Delivery", "")[:64]}

    def _relay(self, body: bytes, who: str) -> tuple[int, Any]:
        """Relay dari incoming-webhook (lewat saklar KrakenD) — payload format webhook-trigger `/trigger`."""
        d = self._body(body)
        repo, ref = str(d.get("repo") or "").strip(), str(d.get("ref") or "").strip()
        if not repo or not ref:
            raise RequestError("repo & ref wajib")
        base = {"engine": "doa", "repo": repo, "ref": ref, "delivery_id": str(d.get("delivery_id") or "")[:64]}
        if ref in RELAY_SKIP_REFS:
            return 200, {**base, "status": "skipped", "reason": f"{ref} tidak di-build (rilis produksi via tag v*)"}
        origin = str(d.get("origin") or "").strip().lower()
        req = PipelineRequest(repo=repo, ref=ref, expect_sha=str(d.get("sha") or "").lower(), source="relay",
                              mode=self.allowed_modes[0], platform=self.default_platform,
                              requested_by=self._who({"requested_by": d.get("requested_by") or d.get("author")}, who),
                              author=str(d.get("author") or "")[:200], commit_msg=str(d.get("commit_msg") or "")[:500],
                              delivery_id=base["delivery_id"], origin=origin if origin in RELAY_ORIGINS else "")
        validate_pipeline(req, allowed_modes=self.allowed_modes, org=self.org)
        out = self.run(self.ops.relay_pipeline(req, d.get("force") is not True))
        if out.get("duplicate"):
            return 200, {**base, **out, "status": "duplicate"}
        return 202, {**base, **out, "status": "started" if out.get("started") else "running"}

    def _request(self, body: bytes, who: str) -> BuildRequest:
        d = self._body(body)
        args = d.get("build_args") or []
        if not isinstance(args, list):
            raise RequestError("build_args harus list KEY=VALUE")
        by = self._who(d, who)
        req = BuildRequest(repo=str(d.get("repo") or ""), ref=str(d.get("ref") or ""), rebuild=bool(d.get("rebuild")),
                           platform=str(d.get("platform") or self.default_platform), build_args=args,
                           requested_by=by, mode=str(d.get("mode") or self.allowed_modes[0]).lower(),
                           scan=bool(d.get("scan")), deploy=bool(d.get("deploy")))
        validate(req, allowed_modes=self.allowed_modes, org=self.org)
        return req


def _str(query: dict, key: str) -> str:
    return str((query.get(key) or [""])[0]).strip()


def _int(query: dict, key: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int((query.get(key) or [default])[0])
    except ValueError:
        raise RequestError(f"{key} harus angka") from None
    return max(lo, min(hi, v))


def make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"doa-api/{__version__}"
        sys_version = ""

        def _dispatch(self, method: str) -> None:
            u = urlsplit(self.path)
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            limit = HOOK_MAX_BODY if u.path == HOOK_PATH else MAX_BODY
            if length < 0 or length > limit:
                self._send(413, {"error": f"body maksimal {limit} byte"})
                return
            body = self.rfile.read(length) if length else b""
            hdrs = {k: self.headers.get(k, "") for k in ("X-Hub-Signature-256", "X-GitHub-Event", "X-GitHub-Delivery")}
            code, obj = app.handle(method, u.path, parse_qs(u.query), body, self.headers.get("Authorization", ""),
                                   hdrs)
            self._send(code, obj)

        def _send(self, code: int, obj: Any) -> None:
            data = json.dumps(obj, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def log_message(self, fmt: str, *args: Any) -> None:  # akses log ke stdout, tanpa header Authorization
            print(f"doa api {self.address_string()} {fmt % args}", flush=True)

    return Handler


def serve(listen: str) -> None:
    from . import gitops, service
    from .config import settings, values

    s = settings()
    tokens = parse_tokens(values().get("API_TOKENS", ""))
    if not tokens:
        raise ConfigError("API_TOKENS kosong: isi nama:token (minimal satu) sebelum menjalankan `doa api`")
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, name="temporal-loop", daemon=True).start()

    def run(coro, timeout: float = 90):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)

    client = run(service.connect_temporal(), 30)
    ops = Ops(start=lambda r: service.start_build(client, r), status=lambda w: service.build_status(client, w),
              list=lambda n: service.list_builds(client, n), quota=lambda d: service.quota_report(client, d),
              start_scan=lambda r: service.start_scan(client, r), list_scans=lambda n: service.list_scans(client, n),
              gitops_route=lambda r, f: asyncio.to_thread(gitops.route, s, r, f),
              gitops_plan=lambda r, f, t, dg: asyncio.to_thread(gitops.dry_run, s, r, f, t, dg),
              start_gitops=lambda r: service.start_gitops(client, r),
              start_pipeline=lambda r: service.start_pipeline(client, r),
              list_pipelines=lambda n, repo: service.list_pipelines(client, n, repo),
              retry_pipeline=lambda w, by: service.retry_pipeline(client, w, by),
              cancel_pipeline=lambda w: service.cancel_pipeline(client, w),
              relay_pipeline=lambda r, once: service.start_pipeline(client, r, once=once))
    hook = Hook(secret=s.hook_secret, repos=s.hook_repos, refs=s.hook_refs)
    app = App(ops, run, tokens, s.api_allowed_modes, s.github_org, s.platform, gitops_write=s.gitops_write,
              hook=hook)
    host, port = listen.rsplit(":", 1)
    httpd = ThreadingHTTPServer((host, int(port)), make_handler(app))
    httpd.daemon_threads = True
    print(f"🌐 doa api · listen {listen} · temporal {s.temporal_address} ns={s.temporal_namespace} "
          f"queue={s.task_queue} scan={s.scan_queue} · token {len(tokens)} · mode {','.join(s.api_allowed_modes)}"
          f" · gitops write={'on' if s.gitops_write else 'off'}"
          f" · webhook pipeline={'on (' + str(len(s.hook_repos)) + ' pola repo)' if s.hook_secret else 'off'}",
          flush=True)
    httpd.serve_forever()
