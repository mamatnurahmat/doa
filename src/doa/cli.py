"""doa — devops anything. Build image lewat Temporal workflow (pengganti bq build).

Konfigurasi: ~/.doa/.env (inline, satu file) · override sekali jalan: doa -c KEY=VALUE <perintah>

  doa config init|migrate|show|set|path    kelola ~/.doa/.env (migrate --from-bq dari build-q)
  doa doctor                               cek konfigurasi, kredensial, buildx, Temporal
  doa tunnel                               port-forward frontend Temporal (kubectl)
  doa worker                               jalankan worker
  doa build <repo> <ref> [--rebuild] [--local] [--follow]   mulai build async → workflow id
                                           (default Docker Build Cloud; --local = build di worker)
  doa follow|status <workflow-id>          ikuti / lihat progres build
  doa list                                 build terakhir
  doa quota [--days N]                     perkiraan pemakaian & kuota Docker Build Cloud
  doa api [--listen HOST:PORT]             server HTTP untuk CLI mode klien (dijalankan di cluster)
  doa pipeline run <repo> <ref> [--follow] pipeline end-to-end native Temporal:
                                           checkout → build → push → scan → gitops
  doa pipeline list|status|retry|cancel    daftar / status per stage / ulangi / batalkan (id pipe-…)
  doa argocd app list|get|diff|history|logs|wait   ArgoCD lewat API + token (hanya baca)
  doa argocd login                         login ulang lewat SSO browser, token diperbarui otomatis

Mode klien: isi DOA_API_URL + DOA_API_TOKEN → build/follow/status/list/quota lewat HTTP saja
(tanpa Temporal, tunnel, worker, buildx, atau token GitHub/Docker Hub di mesin ini).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import getpass
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import __version__, argocd, config
from .client import ApiError
from .config import ConfigError, settings
from .models import BuildRequest
from .service import RequestError


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


async def connect():
    from .service import connect_temporal

    s = settings()
    try:
        return await connect_temporal()
    except Exception as e:  # noqa: BLE001
        sys.exit(f"❌ Tidak bisa konek Temporal {s.temporal_address} ({e}). Jalankan `doa tunnel` dulu.")


# ───────────────────────── config ─────────────────────────
def cmd_config(a: argparse.Namespace) -> None:
    path = config.env_file()
    if a.action == "path":
        print(path)
    elif a.action == "init":
        if path.exists() and not a.force:
            sys.exit(f"{path} sudah ada (pakai --force untuk menimpa; versi lama disimpan .bak)")
        config.write_env({})
        print(f"✔ template ditulis: {path} (600). Isi kredensial: doa config set GITHUB_TOKEN, …")
    elif a.action == "show":
        src = config.resolved()
        print(f"# {path}{'' if path.exists() else ' (belum ada)'}")
        for k in config.KEYS:
            v, origin = src[k.name]
            req = " *" if k.required and not v else ""
            print(f"{k.name:<24} {origin:<8} {config.mask(k.name, v)}{req}")
        miss = config.missing_required(config.values())
        if miss:
            print(f"\n* wajib diisi: {', '.join(miss)}")
    elif a.action == "set":
        vals = config.read_file()
        for item in a.pairs:
            if "=" in item:
                vals.update(config.parse_pairs([item]))
            else:
                key = item.strip().upper()
                config.parse_pairs([f"{key}="])          # validasi nama key
                vals[key] = getpass.getpass(f"{key}: ")   # nilai rahasia tanpa masuk shell history
        config.write_env(vals)
        print(f"✔ {path} diperbarui: {', '.join(p.split('=')[0].upper() for p in a.pairs)}")
    elif a.action == "migrate":
        sources, notes = [], []
        if a.from_bq:
            vals, n = config.from_bq(Path(a.bq_env).expanduser(), use_gh=not a.no_gh)
            sources.append(vals)
            notes += n
        for f in a.from_file or []:
            p = Path(f).expanduser()
            vals = config.read_file(p)
            if not vals:
                sys.exit(f"tidak ada key doa di {p}")
            sources.append(vals)
            notes.append(f"{p}: {len(vals)} key")
        if not sources:
            sys.exit("pilih sumber: --from-bq dan/atau --from FILE")
        out = config.migrate(sources, config.parse_pairs(a.set or []))
        for n in notes:
            print(f"  · {n}")
        print(f"✔ migrasi selesai → {out} (600)")
        miss = config.missing_required(config.read_file(out))
        print("  wajib yang masih kosong: " + (", ".join(miss) if miss else "tidak ada"))
        print("  lanjut: doa doctor")


# ───────────────────────── mode klien (HTTP) ─────────────────────────
def _api():
    """ApiClient bila mode klien (DOA_API_URL diisi), selain itu None (Temporal langsung)."""
    s = settings()
    if not s.api_url:
        return None
    from .client import ApiClient

    return ApiClient(s.api_url, config.values().get("DOA_API_TOKEN", ""))


# ───────────────────────── doctor ─────────────────────────
async def cmd_doctor(_a: argparse.Namespace) -> None:
    from . import remote

    s = settings()
    ok = True

    def line(passed: bool, label: str, detail: str = "") -> None:
        nonlocal ok
        ok &= passed
        print(f"{'✔' if passed else '✖'} {label}{(' — ' + detail) if detail else ''}")

    api = _api()
    p = config.env_file()
    miss = config.missing_required(client=bool(api))
    if not p.exists() and not miss:            # container/CI: semua nilai dari environment
        print(f"○ file konfigurasi {p} — tidak ada (konfigurasi dari environment)")
    elif os.name == "nt":                      # Windows: izin file mengikuti folder profil pengguna
        line(p.exists(), f"file konfigurasi {p}", "ada" if p.exists() else "belum ada (doa config init)")
    else:
        mode = oct(p.stat().st_mode & 0o777) if p.exists() else "-"
        line(p.exists() and mode == "0o600", f"file konfigurasi {p}", f"mode {mode}")
    line(not miss, "key wajib", ", ".join(miss) if miss else "lengkap")

    if api:
        from .client import ApiError

        try:
            h = await asyncio.to_thread(api.health)
            line(True, f"API {s.api_url}", f"doa api {h.get('version', '?')}")
        except ApiError as e:
            line(False, f"API {s.api_url}", str(e)[:140])
        try:
            await asyncio.to_thread(api.list, 1)
            line(True, "token API (DOA_API_TOKEN)", "diterima")
        except ApiError as e:
            line(False, "token API (DOA_API_TOKEN)", str(e)[:140])
        print(await asyncio.to_thread(argocd.doctor_line))
        print("ℹ mode klien: worker, tunnel, buildx, Docker, dan token GitHub/Docker Hub tidak diperlukan di mesin ini")
        sys.exit(0 if ok else 1)

    try:
        out = subprocess.run([s.buildx_bin, "create", "--help"], capture_output=True, text=True, timeout=20)
        line('"cloud"' in out.stdout + out.stderr, f"buildx driver cloud ({s.buildx_bin})")
    except (OSError, subprocess.TimeoutExpired) as e:
        line(False, "buildx driver cloud", str(e))
    try:
        line(subprocess.run(["docker", "--version"], capture_output=True).returncode == 0, "docker CLI")
    except OSError:
        line(False, "docker CLI", "tidak ditemukan")
    try:
        r = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True,
                           timeout=20)
        daemon_ok = r.returncode == 0
        detail = f"engine {r.stdout.strip()}" if daemon_ok else (r.stderr.strip().splitlines() or ["tidak aktif"])[-1][:100]
    except (OSError, subprocess.TimeoutExpired) as e:
        daemon_ok, detail = False, str(e)[:100]
    if s.build_mode == "local":
        line(daemon_ok, "Docker daemon (BUILD_MODE=local)", detail)
    else:
        print(f"{'✔' if daemon_ok else '○'} Docker daemon untuk --local (opsional) — {detail}")
    import shutil

    for label, binary in (("trivy", s.trivy_bin), ("semgrep", s.semgrep_bin)):
        found = shutil.which(binary) or (Path(binary).is_file() and binary)
        print(f"{'✔' if found else '○'} {label} untuk worker scan (opsional) — "
              f"{found if found else 'tidak ada; hanya perlu untuk doa worker --role scan'}")
    print(await asyncio.to_thread(argocd.doctor_line))
    try:
        line(True, "GitHub token", f"login {await asyncio.to_thread(remote.gh_login)}")
    except Exception as e:  # noqa: BLE001
        line(False, "GitHub token", str(e)[:120])
    try:
        await asyncio.to_thread(remote.hub_jwt)
        line(True, "Docker Hub login", s.registry)
    except Exception as e:  # noqa: BLE001
        line(False, "Docker Hub login", str(e)[:120])
    try:
        from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
        from temporalio.client import Client

        c = await Client.connect(s.temporal_address, namespace=s.temporal_namespace)
        d = await c.workflow_service.describe_namespace(DescribeNamespaceRequest(namespace=s.temporal_namespace))
        ttl = d.config.workflow_execution_retention_ttl.ToTimedelta()
        line(True, f"Temporal {s.temporal_address}", f"namespace {s.temporal_namespace}, retention {ttl}")
    except Exception as e:  # noqa: BLE001
        line(False, f"Temporal {s.temporal_address}", f"{str(e)[:100]} (jalankan `doa tunnel`?)")
    sys.exit(0 if ok else 1)


# ───────────────────────── build ─────────────────────────
async def cmd_build(a: argparse.Namespace) -> None:
    s = settings()
    mode = "local" if a.local else "cloud" if a.cloud else s.build_mode
    if mode not in ("cloud", "local"):
        sys.exit(f"❌ BUILD_MODE tidak dikenal: {mode!r} (pakai cloud atau local)")
    req = BuildRequest(repo=a.repo, ref=a.ref, rebuild=a.rebuild, platform=a.platform or s.platform,
                       build_args=a.build_arg or [], requested_by=getpass.getuser(), mode=mode,
                       scan=bool(a.scan), deploy=bool(a.deploy))
    from .service import validate

    validate(req)                  # juga di mode klien: build-arg kredensial ditolak sebelum dikirim ke API
    api = _api()
    if api:
        info = await asyncio.to_thread(api.start_build, dataclasses.asdict(req))
    else:
        from .service import start_build

        info = await start_build(await connect(), req)
    where = "Docker Build Cloud" if info["mode"] == "cloud" else "worker (lokal)"
    if info["started"]:
        print(f"🚀 Build dimulai (async, {where}): {info['image']}  ({info['repo']}@{info['ref']} {info['sha'][:7]})")
    else:
        print(f"⏳ Build {info['image']} sedang berjalan — tidak membuat build ganda.")
    print(f"   workflow_id = {info['workflow_id']}\n   run_id      = {info['run_id']}\n"
          f"   ikuti       : doa follow {info['workflow_id']}")
    if a.follow:
        await follow(info["workflow_id"])


# ───────────────────────── follow / status / list ─────────────────────────
def new_lines(prev: list[str], cur: list[str]) -> list[str]:
    """Baris tail heartbeat yang belum dicetak: cari tumpang-tindih akhir `prev` dengan awal `cur`."""
    for k in range(min(len(prev), len(cur)), 0, -1):
        if prev[-k:] == cur[:k]:
            return cur[k:]
    return list(cur)


async def _status_fetcher(wf_id: str):
    api = _api()
    if api:
        return api, lambda: asyncio.to_thread(api.status, wf_id)
    from .service import build_status

    client = await connect()
    return None, lambda: build_status(client, wf_id)


async def follow(wf_id: str, interval: float = 3.0, chain: bool = True) -> None:
    api, fetch = await _status_fetcher(wf_id)
    s = settings()
    printed: set = set()
    log_pos: dict[str, int] = {}
    prev_tail: list[str] = []
    last_step = ""
    pipe = wf_id.startswith("pipe-")
    icons = {"running": "▶", "done": "✔", "failed": "✖", "skipped": "⏭", "cancelled": "⊘"}
    while True:
        st = await fetch()
        for i, step in enumerate((st.get("progress") or {}).get("steps", [])):
            if (i, step["state"]) not in printed:
                printed.add((i, step["state"]))
                icon = icons.get(step["state"], "•")
                print(f"[{_ts()}] {icon} {step['step']:<15} {step['state']:<8} {step.get('note', '')}", flush=True)
        child = st.get("child") or {}
        for i, step in enumerate((child.get("progress") or {}).get("steps", [])):   # pipeline: langkah child aktif
            if (child["workflow_id"], i, step["state"]) not in printed:
                printed.add((child["workflow_id"], i, step["state"]))
                icon = icons.get(step["state"], "•")
                print(f"[{_ts()}]   {icon} {step['step']:<13} {step['state']:<8} {step.get('note', '')}", flush=True)
        if child.get("heartbeat") and not st.get("heartbeat"):
            st = {**st, "heartbeat": child["heartbeat"]}
        log = s.log_dir / wf_id / f"{st['run_id']}.log"
        if not api and log.exists():               # worker di mesin yang sama → log lengkap
            with log.open(encoding="utf-8", errors="replace") as f:
                f.seek(log_pos.get(str(log), 0))
                for ln in f.read().splitlines():
                    print(f"    │ {ln}", flush=True)
                log_pos[str(log)] = f.tell()
        elif st.get("heartbeat"):                  # worker di tempat lain → tail dari heartbeat
            hb = st["heartbeat"]
            if hb.get("step") != last_step:
                print(f"    │ ⋯ {hb.get('activity')} #{hb.get('attempt')} {hb.get('elapsed_s')}s · {hb.get('step')}",
                      flush=True)
                last_step = hb.get("step")
            cur = list(hb.get("tail") or [])
            for ln in new_lines(prev_tail, cur):
                print(f"    │ {ln}", flush=True)
            prev_tail = cur
        if st["status"] != "RUNNING":
            break
        await asyncio.sleep(interval)

    print(f"\n[{_ts()}] status workflow: {st['status']}")
    if pipe:
        _print_pipeline(st)
        if st.get("result"):
            return
        sys.exit(1)
    if st.get("result"):
        print(json.dumps(st["result"], indent=2, ensure_ascii=False))
        res = st["result"] if isinstance(st["result"], dict) else {}
        if res.get("pr", None) is not None or res.get("commit_url"):
            link = (res.get("pr") or {}).get("url") or res.get("commit_url")
            print(f"\n🔀 {res.get('status')}: {link}")
        if chain:
            for key, label in (("gitops_workflow_id", "🔀 lanjut mengikuti update GitOps"),
                               ("scan_workflow_id", "🔒 lanjut mengikuti DevSecOps scan")):
                if res.get(key):
                    print(f"\n{label}: {res[key]}")
                    await follow(res[key], interval, chain=False)
        return
    err = st.get("error") or {"message": f"workflow {st['status']}", "type": None}
    print(f"❌ {err['message']}")
    if err.get("type") == "QuotaExceeded":
        print("   Kuota Docker Build Cloud habis. Cek sisa menit di dashboard dan ringkasan pemakaian: doa quota")
        print("   Alternatif tanpa kuota: build di worker → doa build <repo> <ref> --local")
    elif "BuildKit secret" in err["message"]:
        from .safety import MIGRATION_HINT

        print("\n" + "\n".join("   " + line for line in MIGRATION_HINT.splitlines()))
    elif "kredensial tercatat" in err["message"]:
        print("   Segera rotasi token yang terekspos dan hapus tag image tersebut dari registry.")
    elif "gerbang fail_on" in err["message"]:
        print("   Scan selesai dan laporan sudah diterbitkan; gerbang menolak karena temuan di atas ambang.")
    sys.exit(1)


def _print_pipeline(st: dict) -> None:
    """Ringkasan per stage + tautan penting (laporan scan, PR/commit GitOps)."""
    from .pipeline import STAGE_ICON

    prog = st.get("progress") or {}
    print(f"   image : {prog.get('image') or '-'}  ({(prog.get('sha') or '')[:7] or '-'})")
    for s in prog.get("stages") or []:
        meta = s.get("meta") or {}
        link = meta.get("url") or ""
        child = f"  [{s['workflow_id']}]" if s.get("workflow_id") else ""
        print(f"   {STAGE_ICON.get(s['status'], '•')} {s['stage']:<9} {s['status']:<10} {s.get('note', '')}"
              f"{child}" + (f"\n{'':>26}{link}" if link and link not in s.get("note", "") else ""))
    for w in prog.get("warnings") or []:
        print(f"⚠ {w}")
    if st.get("error"):
        print(f"❌ {st['error']['message']}")
        print(f"   ulangi (commit yang sama): doa pipeline retry {st['workflow_id']}")


async def cmd_follow(a: argparse.Namespace) -> None:
    await follow(a.workflow_id, a.interval)


async def cmd_status(a: argparse.Namespace) -> None:
    api, fetch = await _status_fetcher(a.workflow_id)
    print(json.dumps(await fetch(), indent=2, ensure_ascii=False, default=str))


def _local_time(iso: str | None) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M") if iso else "-"


async def cmd_list(a: argparse.Namespace) -> None:
    api = _api()
    if api:
        rows = await asyncio.to_thread(api.list, a.limit)
    else:
        from .service import list_builds

        rows = await list_builds(await connect(), a.limit)
    for r in rows:
        dur = f"{r['duration_s']}s" if r.get("duration_s") is not None else "…"
        print(f"{_local_time(r['start'])} {r['status']:<11} {dur:>6}  {r.get('mode') or '-':<5}  "
              f"{r['workflow_id']}  {r.get('requested_by') or ''}")


# ───────────────────────── DevSecOps ─────────────────────────
async def cmd_scan(a: argparse.Namespace) -> None:
    from .models import SCANNERS, ScanRequest
    from .service import validate_scan

    scanners = [x.strip() for x in (a.only or ",".join(SCANNERS)).split(",") if x.strip()]
    req = ScanRequest(repo=a.repo, ref=a.ref, scanners=scanners, fail_on=(a.fail_on or "").upper(),
                      force=a.force, requested_by=getpass.getuser())
    validate_scan(req)
    api = _api()
    if api:
        info = await asyncio.to_thread(api.start_scan, dataclasses.asdict(req))
    else:
        from .service import start_scan

        info = await start_scan(await connect(), req)
    if info.get("skip"):
        print(f"⏭  {info['repo']}@{info['ref']}: {info['skip']}")
    if info["started"]:
        print(f"🔒 Scan dimulai (async): {info['image']} [{info['env']}]  ({info['repo']}@{info['ref']} "
              f"{info['sha'][:7]}) · {', '.join(info['scanners'])}"
              + (f" · gerbang {info['fail_on']}" if info.get("fail_on") else ""))
    else:
        print(f"⏳ Scan {info['image']} sedang berjalan — tidak membuat scan ganda.")
    print(f"   workflow_id = {info['workflow_id']}\n   run_id      = {info['run_id']}\n"
          f"   ikuti       : doa follow {info['workflow_id']}")
    if a.follow:
        await follow(info["workflow_id"])


async def cmd_scans(a: argparse.Namespace) -> None:
    api = _api()
    if api:
        rows = await asyncio.to_thread(api.list_scans, a.limit)
    else:
        from .service import list_scans

        rows = await list_scans(await connect(), a.limit)
    for r in rows:
        dur = f"{r['duration_s']}s" if r.get("duration_s") is not None else "…"
        found = "" if r.get("critical") is None else f"C{r['critical']}/H{r['high']}"
        print(f"{_local_time(r['start'])} {r['status']:<11} {dur:>6}  {r.get('env') or '-':<10} {found:<9} "
              f"{r['workflow_id']}  {r.get('requested_by') or ''}")


# ───────────────────────── gitops (F1: read-only) ─────────────────────────
GITOPS_PROBLEM = {"no-route", "dead-repo", "not-found", "no-match", "image-missing", "downgrade"}


def _print_target(t: dict) -> None:
    mode = f"PR ke {t['branch']}" if t["mode"] == "pr" else f"push langsung ke {t['branch']}"
    print(f"   repo GitOps : {t['gitops_repo']} @ {t['branch']}\n"
          f"   file        : {t['path']}\n"
          f"   namespace   : {t['namespace'] or '-'} ({t['infra']}, {t['env']})\n"
          f"   mode        : {mode}\n"
          f"   sumber      : {t['source']}" + (f" · {t['candidates']} kandidat, dipilih deterministik"
                                                if t.get("candidates", 1) > 1 else ""))


async def cmd_gitops(a: argparse.Namespace) -> None:
    from . import gitops

    api = _api()
    if a.gcmd == "resolve":
        r = (await asyncio.to_thread(api.gitops_route, a.repo, a.ref) if api
             else await asyncio.to_thread(gitops.route, settings(), a.repo, a.ref))
        if a.json:
            print(json.dumps(r, indent=2, ensure_ascii=False))
            return
        if not r["target"]:
            sys.exit(f"🚫 {r['repo']} @ {r['ref']}: tidak ada mapping"
                     + (f" untuk kunci {r['key']}" if r["key"] else " (ref bukan develop/staging/sandbox/tag v*)")
                     + f" di {r['map']['collection']} ({r['map']['rows']} baris)")
        print(f"🧭 {r['repo']} @ {r['ref']} → kunci {r['key']}")
        _print_target(r["target"])
        return
    if not a.dry_run:
        from .models import GitopsRequest

        req = GitopsRequest(repo=a.repo, ref=a.ref, tag=a.tag or "", allow_downgrade=a.allow_downgrade,
                            requested_by=getpass.getuser())
        if api:
            info = await asyncio.to_thread(api.gitops_start, req.repo, req.ref, req.tag, req.allow_downgrade,
                                           req.requested_by)
        else:
            from .service import start_gitops

            info = await start_gitops(await connect(), req)
        verb = "dimulai" if info["started"] else "sedang berjalan (tidak membuat update ganda)"
        print(f"🔀 Update GitOps {verb}: {info['image']}  ({info['repo']}@{info['ref']} {info['sha'][:7]})")
        print(f"   workflow_id = {info['workflow_id']}\n   ikuti       : doa follow {info['workflow_id']}")
        if a.follow:
            await follow(info["workflow_id"])
        return
    p = (await asyncio.to_thread(api.gitops_plan, a.repo, a.ref, a.tag or "", a.allow_downgrade) if api
         else await asyncio.to_thread(gitops.dry_run, settings(), a.repo, a.ref, a.tag or "", a.allow_downgrade))
    if a.json:
        print(json.dumps(p, indent=2, ensure_ascii=False))
    else:
        icon = "⚠" if p["status"] in GITOPS_PROBLEM else ("✔" if p["status"] in ("no-change", "pr-exists") else "🧪")
        print(f"🧪 dry-run {p['image']}  ({p['repo']}@{p['ref']} {p.get('sha', '')[:7]})")
        if p["target"]:
            _print_target(p["target"])
            print(f"   tag saat ini: {', '.join(p['current']) or '-'}")
        ready = p.get("image_ready")
        print(f"   image       : {'tidak dicek' if ready is None else 'ada di registry' if ready else 'BELUM ada di registry'}")
        if p.get("open_pr"):
            print(f"   PR open     : #{p['open_pr']['number']} {p['open_pr']['url']}")
        for w in p.get("warnings") or []:
            print(f"⚠ {w}")
        print(f"{icon} {p['status']}: {p['message']}")
        if p.get("diff"):
            print("\n" + p["diff"].rstrip())
    if p["status"] in GITOPS_PROBLEM:
        sys.exit(1)


# ───────────────────────── pipeline end-to-end ─────────────────────────
def _pipeline_started(info: dict) -> None:
    deploy = {"write": "tulis ke repo GitOps (push/PR, tanpa merge)", "plan": "rencana saja (GITOPS_WRITE mati)",
              "off": "tidak (--no-deploy)"}.get(info.get("deploy_mode", ""), info.get("deploy_mode", ""))
    if info["started"]:
        print(f"🚀 Pipeline dimulai (async): {info['image']}  ({info['repo']}@{info['ref']} {info['sha'][:7]})"
              + (f" · ulang dari run {info['retry_of']}" if info.get("retry_of") else ""))
    else:
        print(f"⏳ Pipeline {info['repo']}@{info['ref']} {info['sha'][:7]} sedang berjalan — tidak membuat run ganda.")
    print(f"   stage       : checkout → build → push → {'scan' if info.get('scan') else '(scan dilewati)'} → gitops")
    print(f"   gitops      : {deploy}")
    for w in info.get("warnings") or []:
        print(f"⚠ {w}")
    print(f"   workflow_id = {info['workflow_id']}\n   run_id      = {info['run_id']}\n"
          f"   ikuti       : doa follow {info['workflow_id']}")


async def cmd_pipeline(a: argparse.Namespace) -> None:
    from .models import PipelineRequest

    api = _api()
    pc = getattr(a, "pcmd", None) or "list"
    if pc == "run":
        s = settings()
        mode = "local" if a.local else "cloud" if a.cloud else s.build_mode
        req = PipelineRequest(repo=a.repo, ref=a.ref, scan=not a.no_scan, deploy=not a.no_deploy,
                              fail_on=(a.fail_on or "").upper(), force_scan=a.force_scan, rebuild=a.rebuild,
                              mode=mode, platform=a.platform or s.platform, build_args=a.build_arg or [],
                              expect_sha=(a.sha or "").lower(), source="manual", requested_by=getpass.getuser())
        from .service import validate_pipeline

        validate_pipeline(req)
        if api:
            payload = {k: v for k, v in dataclasses.asdict(req).items()
                       if k not in ("gitops_write", "scan_queue", "skip", "source", "expect_sha")}
            info = await asyncio.to_thread(api.start_pipeline, {**payload, "sha": req.expect_sha})
        else:
            from .service import start_pipeline

            info = await start_pipeline(await connect(), req)
        _pipeline_started(info)
        if a.follow:
            await follow(info["workflow_id"])
    elif pc == "retry":
        if api:
            info = await asyncio.to_thread(api.retry_pipeline, a.workflow_id, getpass.getuser())
        else:
            from .service import retry_pipeline

            info = await retry_pipeline(await connect(), a.workflow_id, getpass.getuser())
        _pipeline_started(info)
        if info.get("skip"):
            print(f"   dilewati    : {', '.join(info['skip'])} (sudah sukses di run sebelumnya)")
        if a.follow:
            await follow(info["workflow_id"])
    elif pc == "cancel":
        if api:
            info = await asyncio.to_thread(api.cancel_pipeline, a.workflow_id)
        else:
            from .service import cancel_pipeline

            info = await cancel_pipeline(await connect(), a.workflow_id)
        print(f"⊘ pembatalan diminta: {info['workflow_id']} (child build/scan/gitops ikut dibatalkan)")
    elif pc == "status":
        fetch = (await _status_fetcher(a.workflow_id))[1]
        st = await fetch()
        if a.json:
            print(json.dumps(st, indent=2, ensure_ascii=False, default=str))
        else:
            print(f"{st['workflow_id']} · {st['status']}")
            _print_pipeline(st)
    else:
        limit, repo = getattr(a, "limit", 10), getattr(a, "repo", "") or ""
        if api:
            rows = await asyncio.to_thread(api.list_pipelines, limit, repo)
        else:
            from .service import list_pipelines

            rows = await list_pipelines(await connect(), limit, repo)
        for r in rows:
            dur = f"{r['duration_s']}s" if r.get("duration_s") is not None else "…"
            print(f"{_local_time(r['start'])} {r['status']:<10} {dur:>6}  {r['workflow_id']}  "
                  f"{r.get('stages') or ''}  {r.get('requested_by') or ''}")
        if not rows:
            print("(belum ada pipeline)")


# ───────────────────────── quota ─────────────────────────
async def cmd_quota(a: argparse.Namespace) -> None:
    api = _api()
    if api:
        rep = await asyncio.to_thread(api.quota, a.days)
    else:
        from .service import quota_report

        rep = await quota_report(await connect(), a.days)
    print("\n".join(rep["text"]))


# ───────────────────────── worker / tunnel ─────────────────────────
# Pembatalan sampai ke activity lewat respons heartbeat. Default SDK men-throttle heartbeat sampai 60 dtk
# (0,8 × heartbeat_timeout), sehingga build yang dibatalkan bisa terus berjalan dan mem-push image.
HEARTBEAT_THROTTLE = timedelta(seconds=5)


async def cmd_worker(a: argparse.Namespace) -> None:
    from temporalio.worker import Worker

    from . import scan
    from .activities import ALL
    from .gitops import gitops_plan, gitops_update
    from .mirror import mirror_pipeline
    from .workflows import BuildWorkflow, DevSecOpsWorkflow, GitopsWorkflow, PipelineWorkflow

    s = settings()
    miss = config.missing_required(role=a.role)
    if miss:
        sys.exit(f"❌ key wajib kosong: {', '.join(miss)} (doa config show)")
    client = await connect()
    if a.role == "scan":       # worker scan: Trivy + Semgrep, queue terpisah agar scan berat tidak menahan build
        queue, wfs, acts = s.scan_queue, [DevSecOpsWorkflow], scan.ALL
    else:
        queue, wfs, acts = (s.task_queue, [BuildWorkflow, GitopsWorkflow, PipelineWorkflow],
                            [*ALL, gitops_update, gitops_plan, mirror_pipeline])
    w = Worker(client, task_queue=queue, workflows=wfs, activities=acts,
               max_concurrent_activities=a.concurrency, graceful_shutdown_timeout=timedelta(seconds=a.grace),
               max_heartbeat_throttle_interval=HEARTBEAT_THROTTLE)
    # SIGTERM (rollout/restart pod): berhenti mengambil tugas baru, tunggu build berjalan maks --grace detik.
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):   # Windows: tidak ada signal handler
            loop.add_signal_handler(sig, lambda: asyncio.ensure_future(w.shutdown()))
    print(f"👷 worker {a.role} aktif · {s.temporal_address} ns={s.temporal_namespace} queue={queue} "
          f"log={s.log_dir} grace={a.grace}s", flush=True)
    await w.run()
    print("👷 worker berhenti", flush=True)


def cmd_tunnel(_a: argparse.Namespace) -> None:
    s = settings()
    if not s.kube_context:
        sys.exit("KUBE_CONTEXT kosong: doa config set KUBE_CONTEXT=<context>")
    port = s.temporal_address.rsplit(":", 1)[1]
    cmd = ["kubectl", "--context", s.kube_context, "-n", s.temporal_k8s_namespace, "port-forward",
           f"svc/{s.temporal_k8s_service}", f"{port}:7233"]
    print("🔌 " + " ".join(cmd), flush=True)
    while True:
        rc = subprocess.call(cmd)
        print(f"[{_ts()}] port-forward berhenti (rc={rc}), sambung ulang 3 detik lagi…", flush=True)
        time.sleep(3)


# ───────────────────────── main ─────────────────────────
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="doa", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"doa {__version__}")
    ap.add_argument("-c", dest="inline", action="append", default=[], metavar="KEY=VALUE",
                    help="override konfigurasi untuk perintah ini (boleh berulang)")
    ap.add_argument("--env-file", help="file env lain (default ~/.doa/.env)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("config", help="kelola ~/.doa/.env")
    csub = c.add_subparsers(dest="action", required=True)
    ci = csub.add_parser("init", help="tulis template")
    ci.add_argument("--force", action="store_true")
    csub.add_parser("show", help="nilai efektif + sumber (rahasia disamarkan)")
    csub.add_parser("path", help="lokasi file")
    cs = csub.add_parser("set", help="KEY=VALUE, atau KEY saja untuk input tersembunyi")
    cs.add_argument("pairs", nargs="+")
    cm = csub.add_parser("migrate", help="migrasi dari bq dan/atau file env lain")
    cm.add_argument("--from-bq", action="store_true", help="petakan ~/.build-q/.env")
    cm.add_argument("--bq-env", default=str(config.BQ_ENV))
    cm.add_argument("--no-gh", action="store_true", help="jangan ambil token dari `gh auth token`")
    cm.add_argument("--from", dest="from_file", action="append", metavar="FILE", help="file env berisi key doa")
    cm.add_argument("--set", action="append", metavar="KEY=VALUE", help="nilai tambahan saat migrasi")

    sub.add_parser("doctor", help="cek kesiapan")

    b = sub.add_parser("build", help="mulai build async")
    b.add_argument("repo", help="nama repo (org dari GITHUB_ORG) atau org/repo")
    b.add_argument("ref", help="branch atau tag")
    b.add_argument("--rebuild", action="store_true", help="paksa build walau tag sudah ada")
    b.add_argument("--platform", help="default BUILD_PLATFORM")
    b.add_argument("--build-arg", action="append", metavar="KEY=VALUE",
                   help="build-arg tambahan; nama mirip kredensial (TOKEN, PASSWORD, SECRET, …) ditolak")
    b.add_argument("--follow", action="store_true", help="langsung ikuti progres")
    bm = b.add_mutually_exclusive_group()
    bm.add_argument("--local", action="store_true",
                    help="build di mesin worker (buildx docker-container) lalu push; tidak memakai kuota Build Cloud")
    bm.add_argument("--cloud", action="store_true", help="paksa Docker Build Cloud (default, kecuali BUILD_MODE=local)")
    b.add_argument("--scan", action="store_true", help="setelah build/push: picu DevSecOps scan (async, child workflow)")
    b.add_argument("--deploy", action="store_true",
                   help="setelah image tersedia: update tag di repo GitOps (push/PR, tidak pernah merge; GITOPS_WRITE)")

    sc = sub.add_parser("scan", help="DevSecOps scan async (Trivy fs + image, Semgrep) → laporan + notif")
    sc.add_argument("repo", help="nama repo (org dari GITHUB_ORG) atau org/repo")
    sc.add_argument("ref", help="branch atau tag (image <org>/<repo>:<tag|sha7> harus sudah ada untuk trivy-image)")
    sc.add_argument("--only", metavar="S1,S2", help="subset scanner: trivy-fs,trivy-image,semgrep")
    sc.add_argument("--fail-on", choices=["CRITICAL", "HIGH", "critical", "high"],
                    help="gerbang: workflow gagal (exit 1) bila ada temuan di atas ambang; default report-only")
    sc.add_argument("--force", action="store_true", help="scan juga master/main (default dilewati)")
    sc.add_argument("--follow", action="store_true", help="langsung ikuti progres")

    scs = sub.add_parser("scans", help="DevSecOps scan terakhir")
    scs.add_argument("--limit", type=int, default=10)

    f = sub.add_parser("follow", help="ikuti progres build / scan / gitops / pipeline")
    f.add_argument("workflow_id")
    f.add_argument("--interval", type=float, default=3.0)

    st = sub.add_parser("status", help="status build / scan (JSON)")
    st.add_argument("workflow_id")

    ls = sub.add_parser("list", help="build terakhir")
    ls.add_argument("--limit", type=int, default=10)

    w = sub.add_parser("worker", help="jalankan worker")
    w.add_argument("--concurrency", type=int, default=4)
    w.add_argument("--role", choices=["build", "scan"], default="build",
                   help="build = Build/Gitops/PipelineWorkflow (TEMPORAL_TASK_QUEUE); "
                        "scan = DevSecOpsWorkflow (TEMPORAL_SCAN_QUEUE)")
    w.add_argument("--grace", type=int, default=0,
                   help="detik menunggu build berjalan saat SIGTERM sebelum dibatalkan (pod: 600)")

    sub.add_parser("tunnel", help="port-forward frontend Temporal")

    g = sub.add_parser("gitops", help="lokasi manifest GitOps & rencana update tag image (read-only)")
    gsub = g.add_subparsers(dest="gcmd", required=True)
    gr = gsub.add_parser("resolve", help="repo GitOps, branch, file, dan mode (PR/push) untuk REPO REF")
    gd = gsub.add_parser("deploy", help="update tag image di manifest GitOps: push/PR (GITOPS_WRITE) atau --dry-run")
    for x in (gr, gd):
        x.add_argument("repo", help="nama repo (org dari GITHUB_ORG) atau org/repo")
        x.add_argument("ref", help="branch (develop, staging, sandbox) atau tag v* / v*-sls")
        x.add_argument("--json", action="store_true", help="keluaran JSON")
    gd.add_argument("--tag", help="tag image (default: aturan doa build: tag v* apa adanya, branch → sha7)")
    gd.add_argument("--dry-run", action="store_true", help="hanya rencana + diff, tanpa menulis ke repo GitOps")
    gd.add_argument("--follow", action="store_true", help="ikuti workflow update sampai selesai (tanpa --dry-run)")
    gd.add_argument("--allow-downgrade", action="store_true",
                    help="izinkan tag semver lebih lama dari yang sedang dipakai (default ditolak)")

    pl = sub.add_parser("pipeline", help="pipeline end-to-end native Temporal (checkout → build → push → scan → gitops)")
    psub = pl.add_subparsers(dest="pcmd", required=True)
    pr = psub.add_parser("run", help="mulai pipeline untuk REPO REF (async)")
    pr.add_argument("repo", help="nama repo (org dari GITHUB_ORG) atau org/repo")
    pr.add_argument("ref", help="branch atau tag")
    pr.add_argument("--no-scan", action="store_true", help="lewati DevSecOps scan")
    pr.add_argument("--no-deploy", action="store_true", help="lewati stage gitops")
    pr.add_argument("--fail-on", choices=["CRITICAL", "HIGH", "critical", "high"],
                    help="gerbang scan: tunggu scan, gagal sebelum gitops bila ada temuan di atas ambang")
    pr.add_argument("--force-scan", action="store_true", help="scan juga main/master (default dilewati)")
    pr.add_argument("--rebuild", action="store_true", help="paksa build walau image sudah ada")
    pr.add_argument("--platform", help="default BUILD_PLATFORM")
    pr.add_argument("--build-arg", action="append", metavar="KEY=VALUE", help="sama dengan doa build")
    pr.add_argument("--sha", help="sha commit yang diharapkan (peringatan bila ref sudah bergeser)")
    pr.add_argument("--follow", action="store_true", help="langsung ikuti progres per stage")
    pm = pr.add_mutually_exclusive_group()
    pm.add_argument("--local", action="store_true", help="build di mesin worker (tanpa kuota Build Cloud)")
    pm.add_argument("--cloud", action="store_true", help="paksa Docker Build Cloud")
    pls = psub.add_parser("list", help="pipeline terakhir")
    for x in (pls,):
        x.add_argument("--limit", type=int, default=10)
        x.add_argument("--repo", help="filter repo")
    pst = psub.add_parser("status", help="status per stage")
    pst.add_argument("workflow_id")
    pst.add_argument("--json", action="store_true")
    prt = psub.add_parser("retry", help="ulangi pipeline commit yang sama (scan yang sukses tidak diulang)")
    prt.add_argument("workflow_id")
    prt.add_argument("--follow", action="store_true")
    pcn = psub.add_parser("cancel", help="batalkan pipeline yang berjalan")
    pcn.add_argument("workflow_id")

    pls2 = sub.add_parser("pipelines", help="pipeline terakhir (= doa pipeline list)")
    pls2.add_argument("--limit", type=int, default=10)
    pls2.add_argument("--repo", help="filter repo")

    qt = sub.add_parser("quota", help="perkiraan pemakaian & kuota Docker Build Cloud")
    qt.add_argument("--days", type=int, default=7, help="jendela waktu (default 7 = retensi Temporal)")

    argocd.add_parser(sub)

    ap_ = sub.add_parser("api", help="server HTTP untuk CLI mode klien")
    ap_.add_argument("--listen", help="HOST:PORT (default API_LISTEN)")
    return ap


def main(argv: list[str] | None = None) -> None:
    a = build_parser().parse_args(argv)
    try:
        if a.env_file:
            os.environ["DOA_ENV_FILE"] = a.env_file
        config.set_overrides(a.inline)
        if a.cmd == "config":
            cmd_config(a)
            return
        if a.cmd == "argocd":
            sys.exit(argocd.run(a))
        if a.cmd == "tunnel":
            cmd_tunnel(a)
            return
        if a.cmd == "api":
            from .api import serve

            serve(a.listen or settings().api_listen)
            return
        fn = {"doctor": cmd_doctor, "build": cmd_build, "follow": cmd_follow, "status": cmd_status,
              "list": cmd_list, "worker": cmd_worker, "quota": cmd_quota, "scan": cmd_scan,
              "scans": cmd_scans, "gitops": cmd_gitops, "pipeline": cmd_pipeline, "pipelines": cmd_pipeline}[a.cmd]
        asyncio.run(fn(a))
    except (ConfigError, RequestError, ApiError) as e:
        sys.exit(f"❌ {e}")
    except KeyboardInterrupt:
        print("\n(dihentikan — workflow tetap berjalan di Temporal)")


if __name__ == "__main__":
    main()
