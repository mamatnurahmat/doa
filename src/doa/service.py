"""Operasi build yang dipakai bersama oleh CLI (koneksi Temporal langsung) dan `doa api` (HTTP).

Semua fungsi mengembalikan dict biasa (siap JSON) agar bentuk data CLI dan API sama.
"""
from __future__ import annotations

import asyncio
import dataclasses
import re
from datetime import datetime, timedelta, timezone

from .config import settings, values
from .models import (
    PIPELINE_SOURCES,
    SCANNERS,
    BuildRequest,
    GitopsRequest,
    PipelineRequest,
    ScanRequest,
)
from .safety import credential_build_args

REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9][A-Za-z0-9._-]{0,99})?$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
BUILD_ARG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}=[^\r\n]{0,500}$")
PLATFORM_RE = re.compile(r"^[a-z0-9]+/[a-z0-9]+(/[a-z0-9]+)?(,[a-z0-9]+/[a-z0-9]+(/[a-z0-9]+)?){0,3}$")
WORKFLOW_ID_RE = re.compile(r"^build-[A-Za-z0-9._-]{1,200}$")
SCAN_ID_RE = re.compile(r"^scan-[A-Za-z0-9._-]{1,200}$")
GITOPS_ID_RE = re.compile(r"^gitops-[A-Za-z0-9._-]{1,200}$")
PIPE_ID_RE = re.compile(r"^pipe-[A-Za-z0-9._-]{1,200}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
FAIL_ON = ("", "CRITICAL", "HIGH")
MODES = ("cloud", "local")


class RequestError(ValueError):
    """Input build tidak valid (HTTP 400)."""


class ConflictError(RequestError):
    """Permintaan bentrok dengan keadaan workflow (HTTP 409), mis. retry saat pipeline masih berjalan."""


def validate(req: BuildRequest, *, allowed_modes: tuple[str, ...] = MODES, org: str = "") -> None:
    if not REPO_RE.match(req.repo or ""):
        raise RequestError(f"repo tidak valid: {req.repo!r}")
    if "/" in req.repo and org and req.repo.split("/", 1)[0].lower() != org.lower():
        raise RequestError(f"repo harus milik org {org}")
    if ".." in (req.ref or "") or not REF_RE.match(req.ref or ""):
        raise RequestError(f"ref tidak valid: {req.ref!r}")
    if req.platform and not PLATFORM_RE.match(req.platform):
        raise RequestError(f"platform tidak valid: {req.platform!r}")
    for a in req.build_args:
        if not isinstance(a, str) or not BUILD_ARG_RE.match(a):
            raise RequestError(f"build-arg harus KEY=VALUE satu baris: {str(a)[:60]!r}")
    bad = credential_build_args(req.build_args)
    if bad:
        raise RequestError(
            f"build-arg {', '.join(bad)} terlihat seperti kredensial: ditolak (mode aman). Nilai build-arg "
            "tersimpan di registry (history/provenance). Kredensial GitHub sudah tersedia sebagai BuildKit "
            "secret github_user/github_token: pakai RUN --mount=type=secret,id=github_token di Dockerfile")
    if req.mode not in allowed_modes:
        raise RequestError(f"mode {req.mode!r} tidak diizinkan (boleh: {', '.join(allowed_modes)})")


def validate_scan(req: ScanRequest, *, org: str = "") -> None:
    if not REPO_RE.match(req.repo or ""):
        raise RequestError(f"repo tidak valid: {req.repo!r}")
    if "/" in req.repo and org and req.repo.split("/", 1)[0].lower() != org.lower():
        raise RequestError(f"repo harus milik org {org}")
    if ".." in (req.ref or "") or not REF_RE.match(req.ref or ""):
        raise RequestError(f"ref tidak valid: {req.ref!r}")
    if not req.scanners or not isinstance(req.scanners, list) or any(x not in SCANNERS for x in req.scanners):
        raise RequestError(f"scanners harus subset dari {', '.join(SCANNERS)}")
    if req.fail_on not in FAIL_ON:
        raise RequestError("fail_on harus kosong, CRITICAL, atau HIGH")


def validate_pipeline(req: PipelineRequest, *, allowed_modes: tuple[str, ...] = MODES, org: str = "") -> None:
    validate(BuildRequest(repo=req.repo, ref=req.ref, platform=req.platform, build_args=req.build_args,
                          mode=req.mode), allowed_modes=allowed_modes, org=org)
    if req.fail_on not in FAIL_ON:
        raise RequestError("fail_on harus kosong, CRITICAL, atau HIGH")
    if req.fail_on and not req.scan:
        raise RequestError("fail_on butuh scan (jangan pakai bersama --no-scan)")
    if req.source not in PIPELINE_SOURCES:
        raise RequestError(f"source harus salah satu dari {', '.join(PIPELINE_SOURCES)}")
    if req.expect_sha and not SHA_RE.match(req.expect_sha):
        raise RequestError("sha harus 7–40 karakter hex huruf kecil")


async def connect_temporal():
    from temporalio.client import Client

    s = settings()
    return await Client.connect(s.temporal_address, namespace=s.temporal_namespace)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


# ───────────────────────── build ─────────────────────────
async def start_build(client, req: BuildRequest) -> dict:
    """Mulai BuildWorkflow (async). Bila build yang sama sedang berjalan, kembalikan run itu."""
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from .activities import resolve_source_sync
    from .workflows import BuildWorkflow

    s = settings()
    src = await asyncio.to_thread(resolve_source_sync, req)   # aturan tag sama dengan activity → id = image
    wf_id = f"build-{src.repo}-{src.ref_id}"
    if req.scan:
        req = dataclasses.replace(req, scan_queue=s.scan_queue)
    try:
        h = await client.start_workflow(
            BuildWorkflow.run, req, id=wf_id, task_queue=s.task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            memo={"repo": src.full_repo, "ref": src.ref, "sha": src.sha, "image": src.image, "mode": req.mode,
                  "requested_by": req.requested_by})
        started = True
    except WorkflowAlreadyStartedError:
        h = client.get_workflow_handle(wf_id)
        started = False
    desc = await h.describe()
    return {"workflow_id": wf_id, "run_id": desc.run_id, "started": started, "image": src.image,
            "repo": src.full_repo, "ref": src.ref, "sha": src.sha, "mode": req.mode,
            "requested_by": req.requested_by, "scan": req.scan}


async def start_scan(client, req: ScanRequest) -> dict:
    """Mulai DevSecOpsWorkflow (async) di TEMPORAL_SCAN_QUEUE. Scan yang sama sedang berjalan → run itu."""
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from .activities import resolve_source_sync
    from .scan import scan_target
    from .workflows import DevSecOpsWorkflow

    s = settings()
    src = await asyncio.to_thread(resolve_source_sync, BuildRequest(repo=req.repo, ref=req.ref))
    t = scan_target(src, scanners=req.scanners, force=req.force)
    wf_id = f"scan-{src.repo}-{src.ref_id}"
    try:
        h = await client.start_workflow(
            DevSecOpsWorkflow.run, req, id=wf_id, task_queue=s.scan_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            memo={"repo": src.full_repo, "ref": src.ref, "sha": src.sha, "image": t.image, "env": t.env,
                  "kind": "scan", "requested_by": req.requested_by})
        started = True
    except WorkflowAlreadyStartedError:
        h = client.get_workflow_handle(wf_id)
        started = False
    desc = await h.describe()
    return {"workflow_id": wf_id, "run_id": desc.run_id, "started": started, "image": t.image, "env": t.env,
            "repo": src.full_repo, "ref": src.ref, "sha": src.sha, "scanners": req.scanners,
            "fail_on": req.fail_on, "skip": t.skip, "requested_by": req.requested_by}


async def start_gitops(client, req: GitopsRequest) -> dict:
    """Mulai GitopsWorkflow (async) di queue build (worker memegang kredensial GitHub & registry).
    Update yang sama (repo + tag) sedang berjalan → kembalikan run itu."""
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from . import gitops
    from .activities import resolve_source_sync
    from .workflows import GitopsWorkflow

    s = settings()
    gitops.validate(req.repo, req.ref, req.tag)
    src = await asyncio.to_thread(resolve_source_sync, BuildRequest(repo=req.repo, ref=req.ref))
    tag = req.tag or src.ref_id
    image = f"{src.image.rsplit(':', 1)[0]}:{tag}"
    wf_id = f"gitops-{src.repo}-{tag}"
    try:
        h = await client.start_workflow(
            GitopsWorkflow.run, req, id=wf_id, task_queue=s.task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            memo={"repo": src.full_repo, "ref": src.ref, "sha": src.sha, "image": image, "kind": "gitops",
                  "requested_by": req.requested_by})
        started = True
    except WorkflowAlreadyStartedError:
        h = client.get_workflow_handle(wf_id)
        started = False
    desc = await h.describe()
    return {"workflow_id": wf_id, "run_id": desc.run_id, "started": started, "image": image,
            "repo": src.full_repo, "ref": src.ref, "sha": src.sha, "requested_by": req.requested_by}


# ───────────────────────── pipeline end-to-end ─────────────────────────
async def start_pipeline(client, req: PipelineRequest, *, retry_of: str = "", once: bool = False) -> dict:
    """Mulai PipelineWorkflow (async). Pipeline commit yang sama sedang berjalan → kembalikan run itu.
    Mode stage gitops ditentukan server (GITOPS_WRITE), bukan klien."""
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from .activities import resolve_source_sync
    from .pipeline import pipeline_id
    from .workflows import PipelineWorkflow

    s = settings()
    src = await asyncio.to_thread(resolve_source_sync, BuildRequest(repo=req.repo, ref=req.ref))
    req = dataclasses.replace(req, gitops_write=s.gitops_write, scan_queue=s.scan_queue, mirror=bool(s.status_pb_url))
    wf_id = pipeline_id(src.repo, src.ref, src.ref_id)
    deploy_mode = "off" if not req.deploy else ("write" if req.gitops_write else "plan")
    if once and await _succeeded(client, wf_id):
        # Pemicu ulang untuk commit yang sudah sukses (webhook redelivery, relay ganda) → tidak diulang.
        return {"workflow_id": wf_id, "run_id": "", "started": False, "duplicate": True, "image": src.image,
                "repo": src.full_repo, "ref": src.ref, "sha": src.sha, "deploy_mode": deploy_mode,
                "source": req.source, "requested_by": req.requested_by, "retry_of": retry_of, "warnings": []}
    memo = {"repo": src.full_repo, "ref": src.ref, "sha": src.sha, "image": src.image, "kind": "pipeline",
            "source": req.source, "requested_by": req.requested_by, "deploy_mode": deploy_mode,
            "request": dataclasses.asdict(req), "retry_of": retry_of}
    try:
        h = await client.start_workflow(
            PipelineWorkflow.run, req, id=wf_id, task_queue=s.task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE, memo=memo)
        started = True
    except WorkflowAlreadyStartedError:
        h = client.get_workflow_handle(wf_id)
        started = False
    desc = await h.describe()
    warn = ([f"{src.ref} sekarang di {src.sha[:7]}, pemicu menyebut {req.expect_sha[:7]}"]
            if req.expect_sha and not src.sha.startswith(req.expect_sha) else [])
    return {"workflow_id": wf_id, "run_id": desc.run_id, "started": started, "image": src.image,
            "repo": src.full_repo, "ref": src.ref, "sha": src.sha, "deploy_mode": deploy_mode,
            "scan": req.scan and "scan" not in req.skip, "skip": req.skip, "source": req.source,
            "requested_by": req.requested_by, "retry_of": retry_of, "warnings": warn}


async def _succeeded(client, wf_id: str) -> bool:
    """True bila run terakhir workflow id ini sudah COMPLETED (bukan gagal/dibatalkan/berjalan)."""
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.service import RPCError, RPCStatusCode

    try:
        desc = await client.get_workflow_handle(wf_id).describe()
    except RPCError as e:
        if e.status == RPCStatusCode.NOT_FOUND:
            return False
        raise
    return desc.status == WorkflowExecutionStatus.COMPLETED


async def retry_pipeline(client, workflow_id: str, requested_by: str = "") -> dict:
    """Ulangi pipeline yang sudah selesai untuk commit yang sama. Build/push/gitops idempoten (image ada →
    dilewati, PR ada → pr-exists); scan yang sudah sukses tidak diulang."""
    from temporalio.client import WorkflowExecutionStatus

    from .activities import resolve_source_sync
    from .pipeline import retry_skip

    h = client.get_workflow_handle(workflow_id)
    desc = await h.describe()
    if desc.status == WorkflowExecutionStatus.RUNNING:
        raise ConflictError(f"{workflow_id} masih berjalan; tunggu selesai atau batalkan dulu")
    if desc.status == WorkflowExecutionStatus.COMPLETED:
        raise ConflictError(f"{workflow_id} sudah sukses; retry hanya untuk run gagal/dibatalkan "
                            "(jalankan ulang penuh: doa pipeline run REPO REF)")
    memo = await desc.memo()
    raw = memo.get("request") or {}
    names = {f.name for f in dataclasses.fields(PipelineRequest)}
    req = PipelineRequest(**{k: v for k, v in raw.items() if k in names})
    src = await asyncio.to_thread(resolve_source_sync, BuildRequest(repo=req.repo, ref=req.ref))
    if memo.get("sha") and src.sha != memo["sha"]:
        raise ConflictError(f"{req.ref} sudah bergeser ke {src.sha[:7]} (run lama {memo['sha'][:7]}); "
                            f"jalankan pipeline baru: doa pipeline run {req.repo} {req.ref}")
    prev = await _progress(h)
    req = dataclasses.replace(req, skip=retry_skip((prev or {}).get("stages")), source="retry",
                              requested_by=requested_by or req.requested_by, expect_sha=src.sha)
    return await start_pipeline(client, req, retry_of=desc.run_id)


async def cancel_pipeline(client, workflow_id: str) -> dict:
    from temporalio.client import WorkflowExecutionStatus

    h = client.get_workflow_handle(workflow_id)
    desc = await h.describe()
    if desc.status != WorkflowExecutionStatus.RUNNING:
        raise ConflictError(f"{workflow_id} tidak sedang berjalan ({desc.status.name})")
    await h.cancel()
    return {"workflow_id": workflow_id, "run_id": desc.run_id, "cancel_requested": True}


async def list_pipelines(client, limit: int = 10, repo: str = "") -> list[dict]:
    out: list[dict] = []
    scanned = 0
    async for wf in client.list_workflows("WorkflowType = 'PipelineWorkflow'"):
        scanned += 1
        memo = await wf.memo()
        if repo and repo not in (memo.get("repo", ""), memo.get("repo", "").split("/")[-1]):
            if scanned >= limit * 10:
                break
            continue
        out.append({"workflow_id": wf.id, "run_id": wf.run_id, "status": wf.status.name,
                    "start": _iso(wf.start_time), "close": _iso(wf.close_time),
                    "duration_s": round((wf.close_time - wf.start_time).total_seconds()) if wf.close_time else None,
                    "repo": memo.get("repo", ""), "ref": memo.get("ref", ""), "sha": memo.get("sha", ""),
                    "image": memo.get("image", ""), "outcome": memo.get("outcome", ""),
                    "stages": memo.get("stages", ""), "deploy_mode": memo.get("deploy_mode", ""),
                    "gitops": memo.get("gitops", ""), "pr": memo.get("pr", ""), "source": memo.get("source", ""),
                    "requested_by": memo.get("requested_by", ""), "retry_of": memo.get("retry_of", "")})
        if len(out) >= limit:
            break
    return out


async def _progress(h) -> dict | None:
    try:
        return await h.query("progress")              # semua workflow doa
    except Exception:  # noqa: BLE001 — worker mati / belum ada task
        return None


async def _heartbeat(client, desc) -> dict | None:
    for pa in desc.raw_description.pending_activities:
        if pa.heartbeat_details.payloads:
            vals = await client.data_converter.decode(pa.heartbeat_details.payloads)
            if vals and isinstance(vals[0], dict):
                return {"activity": pa.activity_type.name, "attempt": pa.attempt, **vals[0]}
    return None


async def build_status(client, workflow_id: str) -> dict:
    """Status run terakhir: progress, heartbeat (tail log), lalu hasil atau error bila sudah selesai."""
    from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError

    from .workflows import (
        BuildWorkflow,
        DevSecOpsWorkflow,
        GitopsWorkflow,
        PipelineWorkflow,
    )

    wf_cls = (DevSecOpsWorkflow if workflow_id.startswith("scan-") else
              GitopsWorkflow if workflow_id.startswith("gitops-") else
              PipelineWorkflow if workflow_id.startswith("pipe-") else BuildWorkflow)
    h = client.get_workflow_handle(workflow_id)
    desc = await h.describe()
    out = {"workflow_id": desc.id, "run_id": desc.run_id, "status": desc.status.name,
           "start": _iso(desc.start_time), "close": _iso(desc.close_time), "memo": await desc.memo(),
           "progress": await _progress(h), "heartbeat": await _heartbeat(client, desc)}
    child = (out["progress"] or {}).get("active_child") if desc.status == WorkflowExecutionStatus.RUNNING else ""
    if child:                                   # pipeline: progres & tail log child yang sedang ditunggu
        try:
            ch = client.get_workflow_handle(child)
            cdesc = await ch.describe()
            out["child"] = {"workflow_id": child, "status": cdesc.status.name, "progress": await _progress(ch),
                            "heartbeat": await _heartbeat(client, cdesc)}
        except Exception:  # noqa: BLE001 — child belum terdaftar / baru selesai
            out["child"] = None
    if desc.status != WorkflowExecutionStatus.RUNNING:
        th = client.get_workflow_handle_for(wf_cls.run, workflow_id, run_id=desc.run_id)
        try:
            out["result"] = dataclasses.asdict(await th.result())
        except WorkflowFailureError as e:
            cause = e.cause
            out["error"] = {"message": getattr(cause, "message", None) or str(cause or e),
                            "type": getattr(cause, "type", None) or type(cause).__name__}
        except Exception as e:  # noqa: BLE001
            out["error"] = {"message": str(e)[:400], "type": None}
    return out


async def list_builds(client, limit: int = 10) -> list[dict]:
    out: list[dict] = []
    async for wf in client.list_workflows("WorkflowType = 'BuildWorkflow'"):
        memo = await wf.memo()
        out.append({"workflow_id": wf.id, "run_id": wf.run_id, "status": wf.status.name,
                    "start": _iso(wf.start_time), "close": _iso(wf.close_time),
                    "duration_s": round((wf.close_time - wf.start_time).total_seconds()) if wf.close_time else None,
                    "image": memo.get("image", ""), "mode": memo.get("mode", ""),
                    "outcome": memo.get("outcome", ""), "requested_by": memo.get("requested_by", "")})
        if len(out) >= limit:
            break
    return out


async def list_scans(client, limit: int = 10) -> list[dict]:
    out: list[dict] = []
    async for wf in client.list_workflows("WorkflowType = 'DevSecOpsWorkflow'"):
        memo = await wf.memo()
        out.append({"workflow_id": wf.id, "run_id": wf.run_id, "status": wf.status.name,
                    "start": _iso(wf.start_time), "close": _iso(wf.close_time),
                    "duration_s": round((wf.close_time - wf.start_time).total_seconds()) if wf.close_time else None,
                    "image": memo.get("image", ""), "env": memo.get("env", ""), "outcome": memo.get("outcome", ""),
                    "critical": memo.get("critical"), "high": memo.get("high"),
                    "report_url": memo.get("report_url", ""), "requested_by": memo.get("requested_by", ""),
                    "trigger": memo.get("trigger", "")})
        if len(out) >= limit:
            break
    return out


async def quota_report(client, days: int = 7) -> dict:
    from . import quota

    s = settings()
    plan = values().get("CLOUD_MINUTES_PLAN", "").strip()
    plan_min = int(plan) if plan.isdigit() and int(plan) > 0 else None
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    usage = quota.summarize(await quota.collect(client, since), since=since, until=now)
    text = quota.render(usage, org=s.cloud_builder or "(belum diisi)", plan_minutes=plan_min)
    return {"days": days, "plan_minutes": plan_min, "usage": dataclasses.asdict(usage), "text": text}
