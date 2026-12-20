"""doa — devops anything. Build image lewat Temporal workflow (pengganti bq build).

Konfigurasi: ~/.doa/.env (inline, satu file) · override sekali jalan: doa -c KEY=VALUE <perintah>

  doa config init|migrate|show|set|path    kelola ~/.doa/.env (migrate --from-bq dari build-q)
  doa doctor                               cek konfigurasi, kredensial, buildx, Temporal
  doa tunnel                               port-forward frontend Temporal (kubectl)
  doa worker                               jalankan worker
  doa build <repo> <ref> [--rebuild] [--follow]   mulai build async → workflow id
  doa follow|status <workflow-id>          ikuti / lihat progres build
  doa list                                 build terakhir
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import getpass
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__, config
from .config import ConfigError, settings
from .models import BuildRequest


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


async def connect():
    from temporalio.client import Client

    s = settings()
    try:
        return await Client.connect(s.temporal_address, namespace=s.temporal_namespace)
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


# ───────────────────────── doctor ─────────────────────────
async def cmd_doctor(_a: argparse.Namespace) -> None:
    from . import remote

    s = settings()
    ok = True

    def line(passed: bool, label: str, detail: str = "") -> None:
        nonlocal ok
        ok &= passed
        print(f"{'✔' if passed else '✖'} {label}{(' — ' + detail) if detail else ''}")

    p = config.env_file()
    if os.name == "nt":                        # Windows: izin file mengikuti folder profil pengguna
        line(p.exists(), f"file konfigurasi {p}", "ada" if p.exists() else "belum ada (doa config init)")
    else:
        mode = oct(p.stat().st_mode & 0o777) if p.exists() else "-"
        line(p.exists() and mode == "0o600", f"file konfigurasi {p}", f"mode {mode}")
    miss = config.missing_required()
    line(not miss, "key wajib", ", ".join(miss) if miss else "lengkap")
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
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from .activities import resolve_source_sync
    from .workflows import BuildWorkflow

    s = settings()
    req = BuildRequest(repo=a.repo, ref=a.ref, rebuild=a.rebuild, platform=a.platform or s.platform,
                       build_args=a.build_arg or [], requested_by=getpass.getuser())
    src = resolve_source_sync(req)                 # aturan tag sama dengan activity → id = image
    wf_id = f"build-{src.repo}-{src.ref_id}"
    client = await connect()
    try:
        h = await client.start_workflow(
            BuildWorkflow.run, req, id=wf_id, task_queue=s.task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            memo={"repo": src.full_repo, "ref": src.ref, "sha": src.sha, "image": src.image})
        print(f"🚀 Build dimulai (async): {src.image}  ({src.full_repo}@{src.ref} {src.sha[:7]})")
    except WorkflowAlreadyStartedError:
        h = client.get_workflow_handle(wf_id)
        print(f"⏳ Build {src.image} sedang berjalan — tidak membuat build ganda.")
    desc = await h.describe()
    print(f"   workflow_id = {wf_id}\n   run_id      = {desc.run_id}\n   ikuti       : doa follow {wf_id}")
    if a.follow:
        await follow(client, wf_id)


# ───────────────────────── follow / status / list ─────────────────────────
async def _progress(h) -> dict | None:
    from .workflows import BuildWorkflow
    try:
        return await h.query(BuildWorkflow.progress)
    except Exception:  # noqa: BLE001 — worker mati / belum ada task
        return None


async def _heartbeat(client, desc) -> dict | None:
    for pa in desc.raw_description.pending_activities:
        if pa.heartbeat_details.payloads:
            vals = await client.data_converter.decode(pa.heartbeat_details.payloads)
            if vals and isinstance(vals[0], dict):
                return {"activity": pa.activity_type.name, "attempt": pa.attempt, **vals[0]}
    return None


async def follow(client, wf_id: str, interval: float = 3.0) -> None:
    from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError

    from .workflows import BuildWorkflow

    s = settings()
    printed: set = set()
    log_pos: dict[str, int] = {}
    last_hb = ""
    while True:
        h = client.get_workflow_handle(wf_id)
        desc = await h.describe()
        prog = await _progress(h)
        for i, st in enumerate((prog or {}).get("steps", [])):
            if (i, st["state"]) not in printed:
                printed.add((i, st["state"]))
                icon = {"running": "▶", "done": "✔", "failed": "✖"}.get(st["state"], "•")
                print(f"[{_ts()}] {icon} {st['step']:<15} {st['state']:<8} {st.get('note', '')}", flush=True)
        log = s.log_dir / wf_id / f"{desc.run_id}.log"
        if log.exists():                           # worker di mesin yang sama → log lengkap
            with log.open(encoding="utf-8", errors="replace") as f:
                f.seek(log_pos.get(str(log), 0))
                for ln in f.read().splitlines():
                    print(f"    │ {ln}", flush=True)
                log_pos[str(log)] = f.tell()
        else:                                      # worker di tempat lain → ringkasan heartbeat
            hb = await _heartbeat(client, desc)
            if hb:
                ln = f"{hb['activity']} #{hb['attempt']} {hb['elapsed_s']}s · {hb['step']}"
                if ln != last_hb:
                    print(f"    │ {ln}", flush=True)
                    last_hb = ln
        if desc.status != WorkflowExecutionStatus.RUNNING:
            break
        await asyncio.sleep(interval)

    print(f"\n[{_ts()}] status workflow: {desc.status.name}")
    th = client.get_workflow_handle_for(BuildWorkflow.run, wf_id, run_id=desc.run_id)
    try:
        res = await th.result()
        print(json.dumps(dataclasses.asdict(res), indent=2, ensure_ascii=False))
    except WorkflowFailureError as e:
        print(f"❌ {e.cause}")
        sys.exit(1)


async def cmd_follow(a: argparse.Namespace) -> None:
    await follow(await connect(), a.workflow_id, a.interval)


async def cmd_status(a: argparse.Namespace) -> None:
    client = await connect()
    h = client.get_workflow_handle(a.workflow_id)
    desc = await h.describe()
    out = {"workflow_id": desc.id, "run_id": desc.run_id, "status": desc.status.name,
           "start": desc.start_time, "close": desc.close_time, "memo": await desc.memo(),
           "progress": await _progress(h), "heartbeat": await _heartbeat(client, desc)}
    print(json.dumps(out, indent=2, ensure_ascii=False, default=str))


async def cmd_list(a: argparse.Namespace) -> None:
    client = await connect()
    n = 0
    async for wf in client.list_workflows("WorkflowType = 'BuildWorkflow'"):
        dur = f"{(wf.close_time - wf.start_time).total_seconds():.0f}s" if wf.close_time else "…"
        print(f"{wf.start_time:%Y-%m-%d %H:%M} {wf.status.name:<11} {dur:>6}  {wf.id}  {wf.run_id}")
        n += 1
        if n >= a.limit:
            break


# ───────────────────────── worker / tunnel ─────────────────────────
async def cmd_worker(a: argparse.Namespace) -> None:
    from temporalio.worker import Worker

    from .activities import ALL
    from .workflows import BuildWorkflow

    s = settings()
    miss = config.missing_required()
    if miss:
        sys.exit(f"❌ key wajib kosong: {', '.join(miss)} (doa config show)")
    client = await connect()
    w = Worker(client, task_queue=s.task_queue, workflows=[BuildWorkflow], activities=ALL,
               max_concurrent_activities=a.concurrency)
    print(f"👷 worker aktif · {s.temporal_address} ns={s.temporal_namespace} queue={s.task_queue} "
          f"log={s.log_dir}", flush=True)
    await w.run()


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
    b.add_argument("--build-arg", action="append", metavar="KEY=VALUE")
    b.add_argument("--follow", action="store_true", help="langsung ikuti progres")

    f = sub.add_parser("follow", help="ikuti progres build")
    f.add_argument("workflow_id")
    f.add_argument("--interval", type=float, default=3.0)

    st = sub.add_parser("status", help="status build (JSON)")
    st.add_argument("workflow_id")

    ls = sub.add_parser("list", help="build terakhir")
    ls.add_argument("--limit", type=int, default=10)

    w = sub.add_parser("worker", help="jalankan worker")
    w.add_argument("--concurrency", type=int, default=4)

    sub.add_parser("tunnel", help="port-forward frontend Temporal")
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
        if a.cmd == "tunnel":
            cmd_tunnel(a)
            return
        fn = {"doctor": cmd_doctor, "build": cmd_build, "follow": cmd_follow, "status": cmd_status,
              "list": cmd_list, "worker": cmd_worker}[a.cmd]
        asyncio.run(fn(a))
    except ConfigError as e:
        sys.exit(f"❌ {e}")
    except KeyboardInterrupt:
        print("\n(dihentikan — workflow tetap berjalan di Temporal)")


if __name__ == "__main__":
    main()
