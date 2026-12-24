"""`doa argocd` — perintah harian ArgoCD lewat REST API dan token. Hanya baca (plus refresh), hanya stdlib.

Nama perintah mengikuti CLI `argocd` asli. Berjalan langsung dari mesin pemakai: token tidak pernah dikirim ke
Temporal maupun `doa api`.
"""
from __future__ import annotations

import argparse
import base64
import difflib
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from . import __version__, config
from .client import ApiError
from .safety import is_credential_name

APPS = "/api/v1/applications"
# Server hanya mengenali daftar field tertentu; yang lain hilang tanpa error (status.health.status, sync.revisions).
LIST_FIELDS = ",".join("items." + f for f in (
    "metadata.name", "spec.project", "spec.destination", "status.sync.status", "status.sync.revision",
    "status.health"))
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9.\-]*[a-z0-9])?$")
IN_CLUSTER = "https://kubernetes.default.svc"
LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"
WARN_DAYS = 7
_SALT = os.urandom(16)          # penanda nilai rahasia berbeda tiap proses, tidak bisa dicocokkan antar-run


# ───────────────────────── klien ─────────────────────────
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirect ditolak: header Authorization tidak boleh terbawa ke host lain."""

    def redirect_request(self, *_a, **_kw):
        return None


class ArgoClient:
    def __init__(self, base_url: str, token: str, timeout: float = 30) -> None:
        if not base_url.startswith("https://"):
            raise ApiError(0, f"DOA_ARGOCD_URL harus diawali https:// (dapat: {base_url!r})")
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _open(self, path: str, query: dict | None, timeout: float | None, body: dict | None = None):
        url = self.base + path + (("?" + urllib.parse.urlencode(query)) if query else "")
        headers = {"User-Agent": f"doa/{__version__}", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, headers=headers, data=None if body is None else json.dumps(body).encode())
        try:
            return self._opener.open(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as e:
            raise ApiError(e.code, _explain(e.code, e.read()[:2000], path)) from None
        except (urllib.error.URLError, OSError) as e:
            raise ApiError(0, f"tidak bisa menghubungi {self.base}: {getattr(e, 'reason', e)} (VPN aktif?)") from None

    def post(self, path: str, body: dict) -> Any:
        """Hanya untuk login dan penerbitan token (argocd_login)."""
        return self.get(path, body=body)

    def get(self, path: str, query: dict | None = None, timeout: float | None = None,
            body: dict | None = None) -> Any:
        try:
            with self._open(path, query, timeout, body) as r:
                raw = r.read()
        except OSError as e:
            raise ApiError(0, f"koneksi terputus: {e}") from None
        try:
            return json.loads(raw or b"null")
        except ValueError:
            raise ApiError(0, f"balasan bukan JSON dari {self.base}{path} (URL salah atau diblok proxy)") from None

    def app(self, name: str, refresh: str = "") -> dict:
        return self.get(app_path(name), {"refresh": refresh} if refresh else None, timeout=120 if refresh else None)

    def contexts(self) -> dict[str, str]:
        """server → nama context (nama cluster di ArgoCD; in-cluster memakai DOA_ARGOCD_IN_CLUSTER)."""
        try:
            items = self.get("/api/v1/clusters", {"fields": "items.name,items.server"}).get("items") or []
        except ApiError as e:
            if e.status != 403:
                raise
            items = []                           # token tanpa hak lihat cluster: tampilkan alamat server
        out = {i.get("server", ""): i.get("name", "") for i in items}
        out[IN_CLUSTER] = config.values().get("DOA_ARGOCD_IN_CLUSTER") or "in-cluster"
        return out

    def logs(self, name: str, query: dict) -> Iterator[dict]:
        try:
            with self._open(app_path(name) + "/logs", query, 60) as r:
                for line in r:
                    if not line.strip():
                        continue
                    d = json.loads(line)
                    if d.get("error"):
                        raise ApiError(0, str(d["error"].get("message") or d["error"]))
                    yield d.get("result") or {}
        except (OSError, ValueError) as e:
            raise ApiError(0, f"stream log terputus: {e}") from None


def _explain(code: int, raw: bytes, path: str) -> str:
    try:
        msg = str(json.loads(raw).get("error") or "")
    except (ValueError, AttributeError):
        msg = "balasan bukan dari ArgoCD (diblok proxy/WAF atau di luar VPN?)"
    if code == 401:
        return f"token ArgoCD ditolak atau kedaluwarsa; jalankan `doa argocd login` ({msg or 'tanpa keterangan'})"
    if code == 403 and path.startswith(APPS + "/") and "permission denied" in msg:
        return "aplikasi tidak ada atau token tidak berhak melihatnya (ArgoCD membalas sama untuk keduanya)"
    if 300 <= code < 400:
        return "server mengalihkan ke alamat lain; ditolak agar token tidak bocor. Periksa DOA_ARGOCD_URL"
    return msg or "gagal"


def app_path(name: str) -> str:
    name = name.removeprefix("argocd/")          # CLI asli mencetak argocd/<app>
    if not NAME_RE.match(name):
        raise ApiError(0, f"nama aplikasi tidak valid: {name!r}")
    return f"{APPS}/{name}"


def base_url() -> str:
    url = config.values().get("DOA_ARGOCD_URL", "").strip()
    if not url:
        raise config.ConfigError("DOA_ARGOCD_URL kosong: `doa config set DOA_ARGOCD_URL=https://<host>/argocd`")
    return url


def client() -> ArgoClient:
    url, token = base_url(), config.values().get("DOA_ARGOCD_TOKEN", "").strip()
    if not token:
        raise ApiError(401, "token ArgoCD belum ada; jalankan `doa argocd login`")
    return ArgoClient(url, token)


def token_expiry(token: str) -> float | None:
    """exp (epoch) dari JWT tanpa verifikasi, atau None bila tidak ada / bukan JWT."""
    try:
        part = token.split(".")[1]
        exp = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("exp")
        return float(exp) if exp else None
    except (IndexError, ValueError, AttributeError, TypeError):
        return None


def expiry_text(token: str, now: float | None = None) -> tuple[str, bool]:
    """(keterangan umur token, perlu peringatan)."""
    exp = token_expiry(token)
    if exp is None:
        return "tanpa masa berlaku", False
    days = (exp - (now or time.time())) / 86400
    day = datetime.fromtimestamp(exp).strftime("%Y-%m-%d")
    return (f"kedaluwarsa sejak {day}", True) if days <= 0 else (f"berlaku sampai {day} ({int(days)} hari lagi)",
                                                                days <= WARN_DAYS)


# ───────────────────────── ringkasan ─────────────────────────
def short(rev: str) -> str:
    return ",".join(r[:8] if re.fullmatch(r"[0-9a-f]{40}", r) else r for r in (rev or "-").split(","))


def summary(app: dict, contexts: dict[str, str] | None = None) -> dict:
    spec, st = app.get("spec", {}), app.get("status", {})
    sync, op = st.get("sync", {}), st.get("operationState") or {}
    dest = spec.get("destination", {})
    src = spec.get("sources") or ([spec["source"]] if spec.get("source") else [])
    auto = (spec.get("syncPolicy") or {}).get("automated")
    return {
        "name": app.get("metadata", {}).get("name", ""),
        "project": spec.get("project", ""),
        "context": (contexts or {}).get(dest.get("server", "")) or dest.get("name") or dest.get("server", ""),
        "namespace": dest.get("namespace", ""),
        "sources": [{"repo": s.get("repoURL", ""), "path": s.get("path") or s.get("chart", ""),
                     "revision": s.get("targetRevision", "")} for s in src],
        "auto_sync": auto is not None and auto.get("enabled", True) is not False,
        "sync": sync.get("status", "Unknown"),
        "revision": sync.get("revision") or ",".join(sync.get("revisions") or []),
        "health": (st.get("health") or {}).get("status", "Unknown"),
        "operation": op.get("phase", ""),
        "operation_message": op.get("message", ""),
        "operation_finished": op.get("finishedAt", ""),
        "conditions": [{"type": c.get("type", ""), "message": c.get("message", "")}
                       for c in st.get("conditions") or []],
        "resources_total": len(st.get("resources") or []),
        "problems": [{"kind": r.get("kind", ""), "namespace": r.get("namespace", ""), "name": r.get("name", ""),
                      "sync": r.get("status", ""), "health": (r.get("health") or {}).get("status", ""),
                      "message": (r.get("health") or {}).get("message", "")}
                     for r in st.get("resources") or []
                     if r.get("status") == "OutOfSync" or r.get("requiresPruning")
                     or (r.get("health") or {}).get("status") in ("Degraded", "Missing", "Progressing", "Suspended")],
        "images": (st.get("summary") or {}).get("images") or [],
    }


def ready(app: dict) -> bool:
    s = summary(app)
    pending = bool(app.get("operation")) or s["operation"] in ("Running", "Terminating")
    return s["sync"] == "Synced" and s["health"] == "Healthy" and not pending


def history(app: dict) -> list[dict]:
    out = []
    for h in (app.get("status") or {}).get("history") or []:
        by = h.get("initiatedBy") or {}
        out.append({"id": h.get("id", 0), "deployed_at": h.get("deployedAt", ""),
                    "revision": h.get("revision") or ",".join(h.get("revisions") or []),
                    "by": by.get("username") or ("auto-sync" if by.get("automated") else "-")})
    return out


# ───────────────────────── diff ─────────────────────────
def _tag(value: Any) -> str:
    """Penanda nilai rahasia: sama bila nilainya sama, tanpa mengungkap isi maupun panjangnya."""
    raw = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return f"*** ({hmac.new(_SALT, raw.encode(), hashlib.sha256).hexdigest()[:6]})"


def redact(obj: Any, *, secret: bool | None = None) -> Any:
    """Samarkan data Secret dan env bernama mirip kredensial; buang anotasi last-applied (salinan utuh manifest)."""
    if isinstance(obj, list):
        return [redact(x, secret=False) for x in obj]
    if not isinstance(obj, dict):
        return obj
    if secret is None:
        secret = obj.get("kind") == "Secret"
    out = {}
    for k, v in obj.items():
        if k == LAST_APPLIED:
            continue
        if secret and k in ("data", "stringData") and isinstance(v, dict):
            out[k] = {n: _tag(x) for n, x in v.items()}
        elif k == "value" and v and is_credential_name(str(obj.get("name", ""))):
            out[k] = _tag(v)
        else:
            out[k] = redact(v, secret=False)
    return out


def _state(raw: str | None) -> dict | None:
    return json.loads(raw) if raw else None


def diff_items(items: list[dict]) -> list[dict]:
    """Beda live → git per resource menurut server, sejalan dengan status Synced/OutOfSync.

    CLI asli menghitung ulang di klien, sehingga bisa menampilkan anotasi tracking-id yang diabaikan server.
    """
    out = []
    for i in items or []:
        if i.get("hook"):
            continue
        live, target = _state(i.get("normalizedLiveState")), _state(i.get("predictedLiveState"))
        if not _state(i.get("targetState")):
            change, live, target = "prune", live or _state(i.get("liveState")), None
        elif not _state(i.get("liveState")):
            change, live, target = "create", None, target or _state(i.get("targetState"))
        else:
            change = "update"
        if live == target:
            continue
        a, b = ([] if x is None else json.dumps(redact(x), indent=2, sort_keys=True, ensure_ascii=False).splitlines()
                for x in (live, target))
        lines = list(difflib.unified_diff(a, b, "live", "git", lineterm="", n=3))
        if lines:
            out.append({"kind": i.get("kind", ""), "namespace": i.get("namespace", ""), "name": i.get("name", ""),
                        "change": change, "diff": "\n".join(lines)})
    return out


# ───────────────────────── tampilan ─────────────────────────
def table(rows: list[list[str]], head: list[str]) -> str:
    rows = [[str(c) for c in r] for r in rows]
    w = [max(len(r[i]) for r in [head, *rows]) for i in range(len(head))]
    return "\n".join("  ".join(c.ljust(w[i]) for i, c in enumerate(r)).rstrip() for r in [head, *rows])


def _out(a: argparse.Namespace, data: Any, text: str) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False) if a.json else text)


def _app_list(a: argparse.Namespace, c: ArgoClient) -> int:
    ctx = c.contexts()
    if a.context and a.context not in ctx.values():
        raise ApiError(0, f"context {a.context!r} tidak dikenal; pilihan: {', '.join(sorted(ctx.values()))}")
    apps = [summary(x, ctx) for x in c.get(APPS, {"fields": LIST_FIELDS}).get("items") or []]
    apps = [x for x in sorted(apps, key=lambda x: x["name"])
            if (not a.context or x["context"] == a.context)
            and (not a.project or x["project"] == a.project) and (not a.oos or x["sync"] != "Synced")]
    keys = ("name", "project", "sync", "health", "revision", "context", "namespace")
    data = [{k: x[k] for k in keys} for x in apps]
    text = table([[x["name"], x["project"], x["sync"], x["health"], short(x["revision"]) if x["revision"] else "(multi)", x["context"]] for x in apps],
                 ["NAME", "PROJECT", "SYNC", "HEALTH", "REVISION", "CONTEXT"])
    _out(a, data, f"{text}\n\n{len(apps)} aplikasi" if apps else "tidak ada aplikasi yang cocok")
    return 0


def render_get(s: dict) -> str:
    lines = [f"Nama        {s['name']}", f"Project     {s['project']}", f"Tujuan      {s['context']} / {s['namespace']}"]
    lines += [f"Sumber      {x['repo']} {x['path']} @ {x['revision'] or 'HEAD'}" for x in s["sources"]]
    lines += [f"Auto-sync   {'aktif' if s['auto_sync'] else 'nonaktif'}",
              f"Sync        {s['sync']} ({short(s['revision'])})", f"Health      {s['health']}"]
    if s["operation"]:
        lines.append(f"Operasi     {s['operation']} {s['operation_finished']} {s['operation_message']}".rstrip())
    lines += [f"⚠ {c['type']}: {c['message']}" for c in s["conditions"]]
    lines.append(f"Resource    {s['resources_total']} total, {len(s['problems'])} perlu perhatian")
    if s["problems"]:
        lines += ["", table([[p["kind"], p["name"], p["sync"] or "-", p["health"] or "-", p["message"][:80]]
                             for p in s["problems"]], ["KIND", "NAME", "SYNC", "HEALTH", "PESAN"])]
    if s["images"]:
        lines += ["", "Image:"] + [f"  {i}" for i in s["images"]]
    return "\n".join(lines)


def _app_get(a: argparse.Namespace, c: ArgoClient) -> int:
    s = summary(c.app(a.app, "hard" if a.hard_refresh else "normal" if a.refresh else ""), c.contexts())
    _out(a, s, render_get(s))
    return 0


def _app_diff(a: argparse.Namespace, c: ArgoClient) -> int:
    d = diff_items(c.get(app_path(a.app) + "/managed-resources", timeout=60).get("items") or [])
    text = "\n\n".join(f"===== {x['change']} {x['kind']} {x['namespace']}/{x['name']} =====\n{x['diff']}" for x in d)
    _out(a, d, text or "tidak ada perbedaan")
    return 1 if d else 0                         # sama dengan `argocd app diff`


def _app_history(a: argparse.Namespace, c: ArgoClient) -> int:
    h = history(c.app(a.app))
    _out(a, h, table([[x["id"], x["deployed_at"], short(x["revision"]), x["by"]] for x in h],
                     ["ID", "WAKTU (UTC)", "REVISION", "OLEH"]) if h else "belum ada riwayat")
    return 0


def _app_logs(a: argparse.Namespace, c: ArgoClient) -> int:
    q: dict[str, Any] = {"tailLines": a.tail, "follow": "false"}
    if a.name:
        q |= {"kind": a.kind, "resourceName": a.name}
        if a.kind in ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet"):
            q["group"] = "apps"
    if a.container:
        q["container"] = a.container
    n = 0
    for e in c.logs(a.app, q):
        if e.get("last"):
            break
        n += 1
        pod, content = e.get("podName", ""), e.get("content", "")
        print(json.dumps({"pod": pod, "time": e.get("timeStampStr", ""), "content": content}, ensure_ascii=False)
              if a.json else f"{pod}  {content}")
    if not n:
        print("tidak ada baris log (tidak ada pod berjalan?)", file=sys.stderr)
    return 0


def _app_wait(a: argparse.Namespace, c: ArgoClient) -> int:
    end, last, s, ctx = time.monotonic() + a.timeout, "", {}, c.contexts()
    while True:
        try:
            app = c.app(a.app)
            s = summary(app, ctx)
            now = f"sync={s['sync']} health={s['health']}" + (f" operasi={s['operation']}" if s["operation"] else "")
            if now != last:
                print(f"{datetime.now():%H:%M:%S} {now}", file=sys.stderr)
                last = now
            if ready(app):
                _out(a, s, f"✔ {s['name']} Synced dan Healthy ({short(s['revision'])})")
                return 0
        except ApiError as e:
            if 0 < e.status < 500:               # 401/403: menunggu tidak akan menolong
                raise
            print(f"{datetime.now():%H:%M:%S} {e} — dicoba lagi", file=sys.stderr)
        left = end - time.monotonic()
        if left <= 0:
            _out(a, s, f"✖ {a.app} belum Synced dan Healthy setelah {a.timeout} detik")
            return 1
        time.sleep(min(a.interval, left))


# ───────────────────────── argparse ─────────────────────────
def add_parser(sub) -> None:
    js = argparse.ArgumentParser(add_help=False)
    js.add_argument("--json", action="store_true", help="keluaran JSON")
    p = sub.add_parser("argocd", help="ArgoCD lewat API + token (hanya baca): app list/get/diff/history/logs/wait, login")
    s = p.add_subparsers(dest="acmd", required=True)
    from . import argocd_login

    argocd_login.add_parser(s)
    app = s.add_parser("app", help="aplikasi").add_subparsers(dest="appcmd", required=True)

    def cmd(name: str, fn, help_: str):
        x = app.add_parser(name, parents=[js], help=help_)
        x.set_defaults(afn=fn)
        if name != "list":
            x.add_argument("app", help="nama aplikasi")
        return x

    x = cmd("list", _app_list, "daftar aplikasi: sync, health, context")
    x.add_argument("--context", help="hanya cluster ini, mis. dev")
    x.add_argument("--project", "-p", help="hanya project ini")
    x.add_argument("--oos", action="store_true", help="hanya yang belum Synced")
    x = cmd("get", _app_get, "detail, kondisi error, resource bermasalah, image").add_mutually_exclusive_group()
    x.add_argument("--refresh", action="store_true", help="bandingkan ulang dengan git")
    x.add_argument("--hard-refresh", action="store_true", help="refresh + abaikan cache manifest")
    cmd("diff", _app_diff, "beda live → git (exit 1 bila ada beda); nilai rahasia disamarkan")
    cmd("history", _app_history, "riwayat deploy")
    x = cmd("logs", _app_logs, "log pod aplikasi")
    x.add_argument("--tail", type=int, default=100, help="baris terakhir per pod (default 100)")
    x.add_argument("--kind", default="Deployment", help="kind untuk --name (default Deployment)")
    x.add_argument("--name", help="batasi ke satu resource, mis. nama Deployment")
    x.add_argument("--container", "-c", help="nama container")
    x = cmd("wait", _app_wait, "tunggu Synced dan Healthy (exit 1 bila timeout)")
    x.add_argument("--timeout", type=int, default=300, help="detik (default 300)")
    x.add_argument("--interval", type=float, default=5.0, help="jeda cek dalam detik (default 5)")


def _run_app(a: argparse.Namespace) -> int:
    c = client()
    exp, warn = expiry_text(c.token)
    if exp.startswith("kedaluwarsa"):
        raise ApiError(401, f"token ArgoCD {exp}; jalankan `doa argocd login`")
    if warn:
        print(f"⚠ token ArgoCD {exp}; perbarui dengan `doa argocd login`", file=sys.stderr)
    return a.afn(a, c)


def run(a: argparse.Namespace) -> int:
    from . import argocd_login

    try:
        if a.acmd == "login":
            return a.login(a)
        try:
            return _run_app(a)
        except ApiError as e:
            if e.status != 401 or not argocd_login.offer(e.message):
                raise
        return _run_app(a)                       # token baru tersimpan: ulangi sekali
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:                      # keluaran dipotong, mis. `| head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


def doctor_line() -> str:
    """Baris opsional untuk `doa doctor`; tidak pernah menggagalkan doctor."""
    v = config.values()
    if not v.get("DOA_ARGOCD_URL") or not v.get("DOA_ARGOCD_TOKEN"):
        return "○ ArgoCD (opsional) — DOA_ARGOCD_URL / DOA_ARGOCD_TOKEN belum diisi"
    try:
        c = client()
        u = c.get("/api/v1/session/userinfo", timeout=10)
        ok, detail = bool(u.get("loggedIn")), f"akun {u.get('username') or '-'}, token {expiry_text(c.token)[0]}"
    except (ApiError, config.ConfigError) as e:
        ok, detail = False, str(e)[:140]
    return f"{'✔' if ok else '○'} ArgoCD (opsional) — {detail}"
