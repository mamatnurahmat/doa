"""Operasi build yang dipakai bersama oleh CLI (koneksi Temporal langsung) dan `doa api` (HTTP).

Semua fungsi mengembalikan dict biasa (siap JSON) agar bentuk data CLI dan API sama.
"""
from __future__ import annotations

import asyncio
import dataclasses
import re
from datetime import datetime, timedelta, timezone

from .config import settings, values
from .models import SCANNERS, BuildRequest, GitopsRequest, ScanRequest
from .safety import credential_build_args

REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9][A-Za-z0-9._-]{0,99})?$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
BUILD_ARG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}=[^\r\n]{0,500}$")
PLATFORM_RE = re.compile(r"^[a-z0-9]+/[a-z0-9]+(/[a-z0-9]+)?(,[a-z0-9]+/[a-z0-9]+(/[a-z0-9]+)?){0,3}$")
WORKFLOW_ID_RE = re.compile(r"^build-[A-Za-z0-9._-]{1,200}$")
SCAN_ID_RE = re.compile(r"^scan-[A-Za-z0-9._-]{1,200}$")
GITOPS_ID_RE = re.compile(r"^gitops-[A-Za-z0-9._-]{1,200}$")
FAIL_ON = ("", "CRITICAL", "HIGH")
MODES = ("cloud", "local")


class RequestError(ValueError):
    """Input build tidak valid (HTTP 400)."""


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


async def _progress(h) -> dict | None:
    try:
        return await h.query("progress")              # BuildWorkflow dan DevSecOpsWorkflow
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

    from .workflows import BuildWorkflow, DevSecOpsWorkflow, GitopsWorkflow

    wf_cls = (DevSecOpsWorkflow if workflow_id.startswith("scan-") else
              GitopsWorkflow if workflow_id.startswith("gitops-") else BuildWorkflow)
    h = client.get_workflow_handle(workflow_id)
    desc = await h.describe()
    out = {"workflow_id": desc.id, "run_id": desc.run_id, "status": desc.status.name,
           "start": _iso(desc.start_time), "close": _iso(desc.close_time), "memo": await desc.memo(),
           "progress": await _progress(h), "heartbeat": await _heartbeat(client, desc)}
    if desc.status != WorkflowExecutionStatus.RUNNING:
        th = client.get_workflow_handle_for(wf_cls.run, workflow_id, run_id=desc.run_id)
        try:
            out["result"] = dataclasses.asdict(await th.result())
        except WorkflowFailureError as e:
            cause = e.cause
            out["error"] = {"message": getattr(cause, "message", None) or str(cause or e),
                            "type": getattr(cause, "type", None)}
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
