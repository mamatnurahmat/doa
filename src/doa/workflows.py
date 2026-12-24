"""doa workflows.

BuildWorkflow — pengganti `bq <repo> <ref> --remote --cloud [--rebuild]`.
Langkah: resolve_source → check_image → cloud_build (default) atau local_build → verify_image
→ cek ref bergeser → (opsional, --scan) picu DevSecOpsWorkflow sebagai child async.

PipelineWorkflow — pipeline end-to-end native Temporal: checkout → build → push → scan → gitops, memakai
BuildWorkflow, DevSecOpsWorkflow, dan GitopsWorkflow sebagai child. Status per stage lewat query `progress`.
Tidak bergantung pada pipeline lama; status bisa dicatat ke PocketBase (STATUS_PB_URL, best-effort, mirror.py).

GitopsWorkflow — update tag image di repo GitOps (mapping PocketBase): push langsung atau branch + PR, tidak
pernah merge. Dipicu `doa gitops deploy` atau `doa build --deploy` (child async setelah image tersedia).

DevSecOpsWorkflow — setara pipeline devsecops Tekton: resolve_scan → scan_source (Trivy fs + Semgrep)
→ scan_image (Trivy image) → publish_report (repo laporan, notif, hook) → gerbang fail_on (opsional).
Progres kedua workflow bisa diikuti lewat query `progress` dengan workflow id.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
    ChildWorkflowError,
    WorkflowAlreadyStartedError,
)

with workflow.unsafe.imports_passed_through():
    from .activities import (
        check_image,
        cloud_build,
        current_sha,
        local_build,
        resolve_source,
        verify_image,
    )
    from .gitops import PROBLEM as GITOPS_PROBLEM
    from .gitops import gitops_plan, gitops_update
    from .mirror import mirror_pipeline
    from .models import (
        BuildRequest,
        BuildResult,
        BuildSpec,
        GitopsRequest,
        GitopsResult,
        MirrorResult,
        MirrorUpdate,
        PipelineRequest,
        PipelineResult,
        PublishRequest,
        RefCheck,
        ScanPart,
        ScanRequest,
        ScanResult,
        VerifyRequest,
    )
    from .pipeline import initial_stages, summary
    from .scan import (
        cleanup_scan,
        evaluate_gate,
        publish_report,
        resolve_scan,
        scan_image,
        scan_source,
        summarize,
    )

FAST = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=5))
BUILD_RETRY = RetryPolicy(maximum_attempts=2, initial_interval=timedelta(seconds=30),
                          non_retryable_error_types=["BuildFailed", "QuotaExceeded"])
# Memo hasil build ditambahkan setelah versi awal. Run lama tidak punya perintah memo di history-nya,
# jadi penulisan memo dibungkus patch agar replay (mis. query `progress` ke run lama) tetap cocok.
MEMO_PATCH = "doa-memo-v1"
SCAN_CHILD_PATCH = "doa-scan-child-v1"
GITOPS_CHILD_PATCH = "doa-gitops-child-v1"
# Batal saat build: tunggu activity benar-benar berhenti (proses buildx di-kill) lalu workflow CANCELED.
# Run lama (tanpa marker) tetap memakai perilaku lama saat replay.
BUILD_CANCEL_PATCH = "doa-build-cancel-v1"
# Catatan status ke PocketBase (STATUS_PB_URL, 0.8.0). Run lama tanpa marker tidak memanggil activity saat replay.
MIRROR_PATCH = "doa-pipeline-mirror-v1"
MIRROR_RETRY = RetryPolicy(maximum_attempts=2, initial_interval=timedelta(seconds=2))
# 409 (file berubah di antara baca & tulis) / 5xx GitHub → ulang dari baca; izin/konfigurasi → gagal permanen
GITOPS_RETRY = RetryPolicy(maximum_attempts=4, initial_interval=timedelta(seconds=10),
                           non_retryable_error_types=["GitopsWriteDisabled", "GitopsRequestError", "ConfigError",
                                                      "GitopsGitHubRejected"])


def _memo(**values) -> None:
    if workflow.patched(MEMO_PATCH):
        workflow.upsert_memo(values)


class _Progress:
    """Status langkah untuk query `progress` (dipakai `doa follow` / API)."""

    def __init__(self) -> None:
        self._status = "starting"
        self._image = ""
        self._sha = ""
        self._error = ""
        self._steps: list[dict] = []

    def _begin(self, name: str) -> None:
        self._status = name
        self._steps.append({"step": name, "state": "running", "started": workflow.now().isoformat()})

    def _end(self, state: str = "done", note: str = "") -> None:
        st = self._steps[-1]
        st["state"] = state
        st["ended"] = workflow.now().isoformat()
        if note:
            st["note"] = note

    def _snapshot(self) -> dict:
        return {"status": self._status, "image": self._image, "sha": self._sha,
                "error": self._error, "steps": self._steps}


@workflow.defn
class BuildWorkflow(_Progress):
    @workflow.query
    def progress(self) -> dict:
        return self._snapshot()

    async def _start_scan(self, req: BuildRequest, repo: str, ref_id: str) -> str:
        """--scan: picu DevSecOpsWorkflow sebagai child yang berjalan sendiri (tidak ditunggu, sama dengan
        trigger-devsecops async di pipeline). Gagal memicu tidak menggagalkan build."""
        if not req.scan or not workflow.patched(SCAN_CHILD_PATCH):
            return ""
        wf_id = f"scan-{repo}-{ref_id}"
        self._begin("trigger_scan")
        try:
            await workflow.start_child_workflow(
                DevSecOpsWorkflow.run, ScanRequest(repo=req.repo, ref=req.ref, requested_by=req.requested_by),
                id=wf_id, task_queue=req.scan_queue or "devsecops",
                parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                memo={"repo": repo, "ref": req.ref, "kind": "scan", "requested_by": req.requested_by,
                      "trigger": workflow.info().workflow_id})
            self._end(note=f"{wf_id} (async) → doa follow {wf_id}")
            return wf_id
        except Exception as e:  # noqa: BLE001 — mis. scan dengan id sama sedang berjalan
            self._end("failed", note=f"scan tidak dipicu: {type(e).__name__}: {e}"[:300])
            return ""

    async def _start_gitops(self, req: BuildRequest, repo: str, ref_id: str) -> str:
        """--deploy: picu GitopsWorkflow (child, async) setelah image tersedia. Gagal memicu tidak
        menggagalkan build; hasilnya diikuti lewat `doa follow gitops-…`."""
        if not req.deploy or not workflow.patched(GITOPS_CHILD_PATCH):
            return ""
        wf_id = f"gitops-{repo}-{ref_id}"
        self._begin("trigger_gitops")
        try:
            await workflow.start_child_workflow(
                GitopsWorkflow.run, GitopsRequest(repo=req.repo, ref=req.ref, requested_by=req.requested_by,
                                                  trigger=workflow.info().workflow_id),
                id=wf_id, task_queue=workflow.info().task_queue,
                parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                memo={"repo": repo, "ref": req.ref, "kind": "gitops", "requested_by": req.requested_by,
                      "trigger": workflow.info().workflow_id})
            self._end(note=f"{wf_id} (async) → doa follow {wf_id}")
            return wf_id
        except Exception as e:  # noqa: BLE001 — mis. update GitOps dengan id sama sedang berjalan
            self._end("failed", note=f"update GitOps tidak dipicu: {type(e).__name__}: {e}"[:300])
            return ""

    @workflow.run
    async def run(self, req: BuildRequest) -> BuildResult:
        started = workflow.now()

        self._begin("resolve_source")
        src = await workflow.execute_activity(resolve_source, req, start_to_close_timeout=timedelta(minutes=2),
                                              retry_policy=FAST)
        self._image, self._sha = src.image, src.sha
        self._end(note=f"{src.full_repo}@{src.ref} = {src.sha[:7]} → {src.image} "
                       f"(BRANCH={src.branch_env}, {src.cicd_path or 'tanpa cicd.json'})")

        self._begin("check_image")
        before = await workflow.execute_activity(check_image, src.image, start_to_close_timeout=timedelta(minutes=1),
                                                 retry_policy=FAST)
        if before.exists and not req.rebuild:
            self._end(note=f"sudah ada {before.digest[:19]}…, build dilewati (pakai --rebuild untuk paksa)")
            self._status = "skipped-exists"
            _memo(outcome="skipped")
            scan_id = await self._start_scan(req, src.repo, src.ref_id)
            gitops_id = await self._start_gitops(req, src.repo, src.ref_id)
            return BuildResult(status="skipped-exists", image=src.image, sha=src.sha, before=before,
                               scan_workflow_id=scan_id, gitops_workflow_id=gitops_id)
        self._end(note=f"ada ({before.digest[:19]}…), rebuild dipaksa" if before.exists else "belum ada")

        local = req.mode == "local"
        step = "local_build" if local else "cloud_build"
        wait_cancel = workflow.patched(BUILD_CANCEL_PATCH)
        self._begin(step)
        try:
            out = await workflow.execute_activity(
                local_build if local else cloud_build,
                BuildSpec(source=src, platform=req.platform, build_args=req.build_args, mode=req.mode),
                start_to_close_timeout=timedelta(minutes=60), heartbeat_timeout=timedelta(minutes=2),
                retry_policy=BUILD_RETRY,
                cancellation_type=(workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED if wait_cancel
                                   else workflow.ActivityCancellationType.TRY_CANCEL))
        except ActivityError as e:
            cause = e.cause
            if wait_cancel and isinstance(cause, CancelledError):
                self._error = "dibatalkan"
                _memo(outcome="cancelled")
                self._end("cancelled", note="dibatalkan; proses build di worker sudah dihentikan")
                self._status = "cancelled"
                raise asyncio.CancelledError from None
            self._error = (cause.message if isinstance(cause, ApplicationError) else str(cause or e))[:400]
            quota = isinstance(e.cause, ApplicationError) and e.cause.type == "QuotaExceeded"
            _memo(outcome="quota" if quota else "failed", detail=self._error[:200])
            self._end("failed", note=self._error)
            self._status = "failed"
            raise ApplicationError(f"build gagal: {self._error}", type="QuotaExceeded" if quota else None,
                                   non_retryable=True) from e
        minutes = round(out.duration_s / 60, 2)
        if local:
            _memo(local_min=minutes)            # build di worker: tidak memakai kuota Build Cloud
        else:
            _memo(build_min=minutes)            # menit Build Cloud yang sudah terpakai
        self._end(note=f"{out.duration_s:.0f}s, {out.log_lines} baris log")

        self._begin("verify_image")
        after = await workflow.execute_activity(
            verify_image, VerifyRequest(image=src.image, pushed_after=(started - timedelta(minutes=2)).isoformat()),
            start_to_close_timeout=timedelta(minutes=1),
            retry_policy=RetryPolicy(maximum_attempts=6, initial_interval=timedelta(seconds=10)))
        self._end(note=f"{after.digest[:19]}… arch={','.join(after.archs)} pushed={after.last_pushed}")

        moved = False
        if src.ref_id != src.ref:      # branch: konteks build memakai nama ref (sama dengan bq)
            now_sha = await workflow.execute_activity(current_sha, RefCheck(src.full_repo, src.ref),
                                                      start_to_close_timeout=timedelta(minutes=1), retry_policy=FAST)
            moved = now_sha != src.sha
        scan_id = await self._start_scan(req, src.repo, src.ref_id)
        gitops_id = await self._start_gitops(req, src.repo, src.ref_id)
        self._status = "built" + (" (peringatan: ref bergeser selama build)" if moved else "")
        return BuildResult(status="built", image=src.image, sha=src.sha, before=before, after=after,
                           build=out, ref_moved=moved, scan_workflow_id=scan_id, gitops_workflow_id=gitops_id)


SCAN_FAST = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=10))
# trivy image: 6 percobaan berjarak 10 detik (sama dengan loop retry pipeline devsecops)
IMAGE_RETRY = RetryPolicy(maximum_attempts=6, initial_interval=timedelta(seconds=10), backoff_coefficient=1.0)


def _fmt(counts: dict | None, keys: tuple[str, ...]) -> str:
    if counts is None:
        return "tidak tersedia"
    return " / ".join(f"{counts.get(k, 0)} {k}" for k in keys)


@workflow.defn
class DevSecOpsWorkflow(_Progress):
    @workflow.query
    def progress(self) -> dict:
        return self._snapshot()

    @workflow.run
    async def run(self, req: ScanRequest) -> ScanResult:
        wf_id = workflow.info().workflow_id
        self._begin("resolve_source")
        t = await workflow.execute_activity(resolve_scan, req, start_to_close_timeout=timedelta(minutes=2),
                                            retry_policy=FAST)
        src = t.source
        self._image, self._sha = t.image, src.sha
        self._end(note=f"{src.full_repo}@{src.ref} = {src.sha[:7]} → {t.image} (env {t.env}, "
                       f"scanner {','.join(t.scanners)})")
        if t.skip:
            self._status = "skipped"
            _memo(outcome="skipped", detail=t.skip)
            return ScanResult(status="skipped", image=t.image, sha=src.sha, env=t.env, gate={"skip": t.skip})

        parts: list[ScanPart] = []
        try:
            if {"trivy-fs", "semgrep"} & set(t.scanners):
                self._begin("scan_source")
                try:
                    got = await workflow.execute_activity(
                        scan_source, t, start_to_close_timeout=timedelta(minutes=45),
                        heartbeat_timeout=timedelta(minutes=2), retry_policy=SCAN_FAST)
                    parts += got
                    by = {p.name: p for p in got}
                    fs, sg = by.get("trivy-fs"), by.get("semgrep")
                    self._end(note=" · ".join(x for x in (
                        f"trivy fs: {_fmt(fs.counts if fs and fs.ok else None, ('CRITICAL', 'HIGH'))}, "
                        f"secret {fs.counts.get('SECRET', 0) if fs and fs.ok else '?'}" if fs else "",
                        f"semgrep: {_fmt(sg.counts if sg and sg.ok else None, ('ERROR', 'WARNING'))}" if sg else "")
                        if x))
                except ActivityError as e:
                    msg = (e.cause.message if isinstance(e.cause, ApplicationError) else str(e.cause or e))[:300]
                    parts += [ScanPart(n, False, note=msg) for n in ("trivy-fs", "semgrep") if n in t.scanners]
                    self._end("failed", note=msg)

            if "trivy-image" in t.scanners:
                self._begin("scan_image")
                try:
                    part = await workflow.execute_activity(
                        scan_image, t, start_to_close_timeout=timedelta(minutes=20),
                        heartbeat_timeout=timedelta(minutes=2), retry_policy=IMAGE_RETRY)
                    parts.append(part)
                    self._end(note=f"trivy image: {_fmt(part.counts, ('CRITICAL', 'HIGH'))}")
                except ActivityError as e:     # sama dengan pipeline: lanjut tanpa image scan
                    msg = (e.cause.message if isinstance(e.cause, ApplicationError) else str(e.cause or e))[:300]
                    parts.append(ScanPart("trivy-image", False, note=msg))
                    self._end("failed", note=f"lanjut tanpa image scan: {msg}")

            summary = summarize(parts)
            self._begin("publish_report")
            try:
                report = await workflow.execute_activity(
                    publish_report, PublishRequest(target=t, parts=parts, workflow_id=wf_id),
                    start_to_close_timeout=timedelta(minutes=15), heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=SCAN_FAST)
                self._end(note=" · ".join(x for x in (
                    report.report_url or ("laporan tidak di-commit (REPORT_REPO kosong)" if not report.committed
                                          else "laporan di-commit"),
                    "notif terkirim" if report.notified else "", f"hook {report.hook}" if report.hook else "",
                    report.note) if x))
            except ActivityError as e:
                msg = (e.cause.message if isinstance(e.cause, ApplicationError) else str(e.cause or e))[:300]
                report = None
                self._end("failed", note=msg)
        finally:
            await workflow.execute_activity(cleanup_scan, t, start_to_close_timeout=timedelta(minutes=2),
                                            retry_policy=FAST)

        gate = evaluate_gate(req.fail_on, summary, t.scanners)
        img, fs = summary.get("image") or {}, summary.get("source") or {}
        _memo(outcome="gate-failed" if gate and not gate["passed"] else "scanned",
              critical=img.get("CRITICAL", 0) + fs.get("CRITICAL", 0), high=img.get("HIGH", 0) + fs.get("HIGH", 0),
              report_url=report.report_url if report else "")
        self._status = "scanned"
        result = ScanResult(status="scanned", image=t.image, sha=src.sha, env=t.env, summary=summary, parts=parts,
                            report=report, gate=gate)
        if gate and not gate["passed"]:
            self._status = "gate-failed"
            raise ApplicationError(f"gerbang fail_on={req.fail_on} gagal: "
                                   + ", ".join([*(f"{k}={v}" for k, v in gate["hits"].items()),
                                                *(f"{n} gagal (tanpa hasil)" for n in gate.get("missing", []))])
                                   + (f" · laporan {report.report_url}" if report and report.report_url else ""),
                                   type="ScanGateFailed", non_retryable=True)
        return result


@workflow.defn
class GitopsWorkflow(_Progress):
    @workflow.query
    def progress(self) -> dict:
        return self._snapshot()

    @workflow.run
    async def run(self, req: GitopsRequest) -> GitopsResult:
        self._begin("update_gitops")
        try:
            res = await workflow.execute_activity(gitops_update, req, start_to_close_timeout=timedelta(minutes=3),
                                                  retry_policy=GITOPS_RETRY)
        except ActivityError as e:
            cause = e.cause
            self._error = (cause.message if isinstance(cause, ApplicationError) else str(cause or e))[:400]
            self._end("failed", note=self._error)
            self._status = "failed"
            _memo(outcome="failed", detail=self._error[:200])
            raise ApplicationError(f"update GitOps gagal: {self._error}", non_retryable=True) from e
        self._image, self._sha = res.image, res.sha
        if res.status in GITOPS_PROBLEM:
            self._error = f"{res.status}: {res.message}"
            self._end("failed", note=self._error)
            self._status = "failed"
            _memo(outcome=res.status, detail=res.message[:200])
            raise ApplicationError(f"update GitOps ditolak — {self._error}", type="GitopsRejected",
                                   non_retryable=True)
        link = (res.pr or {}).get("url") or res.commit_url or res.file_url
        self._end(note=f"{res.status}: {res.message}" + (f" · {link}" if link else ""))
        self._status = res.status
        _memo(outcome=res.status, pr=(res.pr or {}).get("url", ""), commit=res.commit)
        return res


# ───────────────────────── Pipeline end-to-end ─────────────────────────
def _cause(e: BaseException) -> str:
    """Pesan inti dari ActivityError / ChildWorkflowError (ApplicationError di dalamnya)."""
    c = getattr(e, "cause", None)
    while isinstance(c, (ActivityError, ChildWorkflowError)) and getattr(c, "cause", None) is not None:
        c = c.cause
    return ((c.message if isinstance(c, ApplicationError) else str(c or e)) or type(e).__name__)[:400]


def _is_cancel(e: BaseException) -> bool:
    """Child/activity berakhir karena pembatalan (pipeline dibatalkan → child ikut dibatalkan)."""
    c = getattr(e, "cause", None)
    while c is not None and not isinstance(c, CancelledError):
        c = getattr(c, "cause", None)
    return isinstance(c, CancelledError)


class PipelineFailed(Exception):
    """Stage wajib gagal: sisa stage dilewati, workflow gagal dengan pesan stage tersebut."""


@workflow.defn
class PipelineWorkflow:
    """checkout → build → push → scan → gitops. Child memakai id yang sama dengan perintah per stage
    (build-…, scan-…, gitops-…), jadi pipeline dan `doa build/scan/gitops` tidak membuat kerja ganda."""

    def __init__(self) -> None:
        self._status = "starting"
        self._image = ""
        self._sha = ""
        self._error = ""
        self._steps: list[dict] = []
        self._stages = initial_stages()
        self._active = ""                   # child yang sedang ditunggu (untuk tail log di `doa follow`)
        self._warnings: list[str] = []
        self._mirror_sent: dict[str, tuple] = {}     # stage → (status, note) yang sudah tercatat di PocketBase
        self._mirror_status = ""
        self._mirror_ids: dict = {"trigger": "", "stages": {}}

    @workflow.query
    def progress(self) -> dict:
        return {"status": self._status, "image": self._image, "sha": self._sha, "error": self._error,
                "steps": self._steps, "stages": self._stages, "active_child": self._active,
                "warnings": self._warnings}

    # ── catatan stage ──
    def _st(self, name: str) -> dict:
        return next(s for s in self._stages if s["stage"] == name)

    def _start(self, name: str, workflow_id: str = "") -> None:
        st = self._st(name)
        st.update(status="running", started=workflow.now().isoformat(), workflow_id=workflow_id)
        self._status = name
        self._steps.append({"step": name, "state": "running", "started": st["started"]})

    def _finish(self, name: str, status: str, note: str = "", **meta) -> None:
        st = self._st(name)
        now = workflow.now().isoformat()
        st.update(status=status, ended=now, note=note[:400])
        st["started"] = st["started"] or now
        st["meta"].update({k: v for k, v in meta.items() if v not in (None, "")})
        if self._steps and self._steps[-1]["step"] == name and self._steps[-1]["state"] == "running":
            step = self._steps[-1]
        else:
            step = {"step": name, "started": now}
            self._steps.append(step)
        step.update(state={"succeeded": "done", "failed": "failed"}.get(status, status), ended=now)
        if note:
            step["note"] = note[:400]

    def _skip_rest(self, note: str) -> None:
        for st in self._stages:
            if st["status"] in ("pending", "running"):
                st.update(status="skipped" if st["status"] == "pending" else "cancelled",
                          ended=workflow.now().isoformat(), note=st["note"] or note)

    def _memo(self, outcome: str, **extra) -> None:
        workflow.upsert_memo({"outcome": outcome, "stages": summary(self._stages), **extra})

    async def _mirror(self, req: PipelineRequest, status: str = "running") -> None:
        """Catat stage yang berubah ke PocketBase (STATUS_PB_URL). Best-effort: gagal → dicoba di catatan
        berikutnya; tidak pernah menggagalkan pipeline. Pembatalan tetap diteruskan."""
        if not req.mirror or not workflow.patched(MIRROR_PATCH):
            return
        sha = self._sha or req.expect_sha
        changed = [st for st in self._stages if self._mirror_sent.get(st["stage"]) != (st["status"], st["note"])]
        if not sha or (not changed and status == self._mirror_status):
            return
        info = workflow.info()
        u = MirrorUpdate(workflow_id=info.workflow_id, repo=req.repo.split("/")[-1], ref=req.ref, sha=sha,
                         status=status, source=req.origin or req.source, requested_by=req.requested_by, author=req.author,
                         commit_msg=req.commit_msg, delivery_id=req.delivery_id, error=self._error,
                         started=info.start_time.isoformat(), stages=[dict(st) for st in changed],
                         trigger_id=self._mirror_ids["trigger"], stage_ids=dict(self._mirror_ids["stages"]))
        try:
            r: MirrorResult = await workflow.execute_activity(
                mirror_pipeline, u, start_to_close_timeout=timedelta(seconds=45), retry_policy=MIRROR_RETRY)
        except ActivityError as e:
            if _is_cancel(e):
                raise asyncio.CancelledError from None
            return
        self._mirror_ids["trigger"] = r.trigger_id or self._mirror_ids["trigger"]
        self._mirror_ids["stages"].update({k: v for k, v in r.stage_ids.items() if v})
        if r.ok:
            self._mirror_sent.update({st["stage"]: (st["status"], st["note"]) for st in changed})
            self._mirror_status = status

    @workflow.run
    async def run(self, req: PipelineRequest) -> PipelineResult:
        info = workflow.info()
        wf_id, queue = info.workflow_id, info.task_queue
        by = req.requested_by
        deploy_mode = "off" if not req.deploy else ("write" if req.gitops_write else "plan")
        res = PipelineResult(status="running", repo=req.repo, ref=req.ref, sha="", image="", deploy_mode=deploy_mode)
        scan_handle = None
        try:
            # ── checkout: resolve commit, cicd.json, dan nama image ──
            self._start("checkout")
            src = await workflow.execute_activity(resolve_source, BuildRequest(repo=req.repo, ref=req.ref),
                                                  start_to_close_timeout=timedelta(minutes=2), retry_policy=FAST)
            self._image, self._sha = src.image, src.sha
            res.repo, res.sha, res.image = src.full_repo, src.sha, src.image
            if req.expect_sha and not src.sha.startswith(req.expect_sha[:40]):
                self._warnings.append(f"{src.ref} sekarang di {src.sha[:7]}, pemicu menyebut {req.expect_sha[:7]}")
            self._finish("checkout", "succeeded", f"{src.full_repo}@{src.ref} = {src.sha[:7]} → {src.image} "
                         f"(BRANCH={src.branch_env})", sha=src.sha[:7], image_tag=src.ref_id)

            # ── build + push: child BuildWorkflow (image sudah ada → dilewati) ──
            build_id = f"build-{src.repo}-{src.ref_id}"
            self._start("build", build_id)
            await self._mirror(req)
            self._active = build_id
            try:
                b: BuildResult = await workflow.execute_child_workflow(
                    BuildWorkflow.run,
                    BuildRequest(repo=req.repo, ref=req.ref, rebuild=req.rebuild, platform=req.platform,
                                 build_args=req.build_args, requested_by=by, mode=req.mode),
                    id=build_id, task_queue=queue, parent_close_policy=workflow.ParentClosePolicy.REQUEST_CANCEL,
                    memo={"repo": src.full_repo, "ref": src.ref, "sha": src.sha, "image": src.image,
                          "mode": req.mode, "requested_by": by, "trigger": wf_id})
            except WorkflowAlreadyStartedError:
                self._finish("build", "failed", f"build {build_id} sedang berjalan di luar pipeline ini; "
                             f"ulangi setelah selesai (doa follow {build_id})")
                raise PipelineFailed(f"build {build_id} sedang berjalan") from None
            except ChildWorkflowError as e:
                if _is_cancel(e):
                    raise asyncio.CancelledError from None
                self._finish("build", "failed", _cause(e))
                raise PipelineFailed(f"build gagal: {_cause(e)}") from None
            finally:
                self._active = ""
            res.build_workflow_id = build_id
            if b.status == "skipped-exists":
                note = f"image sudah ada ({(b.before.digest if b.before else '')[:19]}…), build dilewati"
                self._finish("build", "skipped", note, result="cache")
                self._finish("push", "skipped", "tidak ada push (image sudah ada)", result="cache")
            else:
                self._finish("build", "succeeded", f"{b.build.duration_s:.0f}s" if b.build else "",
                             mode=req.mode, result="built")
                self._finish("push", "succeeded", f"{b.after.digest[:19]}… {','.join(b.after.archs)}"
                             if b.after else "", digest=b.after.digest if b.after else "")
            if b.ref_moved:
                self._warnings.append("ref bergeser selama build (konteks build memakai nama ref)")
            await self._mirror(req)

            # ── scan: child DevSecOpsWorkflow, paralel dengan gitops (gerbang fail_on → ditunggu dulu) ──
            scan_id = f"scan-{src.repo}-{src.ref_id}"
            if not req.scan or "scan" in req.skip:
                self._finish("scan", "skipped", "scan sudah sukses di run sebelumnya" if "scan" in req.skip
                             else "tidak diminta (--no-scan)")
            else:
                self._start("scan", scan_id)
                try:
                    scan_handle = await workflow.start_child_workflow(
                        DevSecOpsWorkflow.run,
                        ScanRequest(repo=req.repo, ref=req.ref, fail_on=req.fail_on, force=req.force_scan,
                                    requested_by=by),
                        id=scan_id, task_queue=req.scan_queue or "devsecops",
                        parent_close_policy=workflow.ParentClosePolicy.REQUEST_CANCEL,
                        memo={"repo": src.full_repo, "ref": src.ref, "sha": src.sha, "image": src.image,
                              "kind": "scan", "requested_by": by, "trigger": wf_id})
                    res.scan_child_id = scan_id
                except WorkflowAlreadyStartedError:
                    self._finish("scan", "failed", f"scan {scan_id} sedang berjalan di luar pipeline ini")
                    self._warnings.append(f"scan tidak dijalankan: {scan_id} sedang berjalan")
                if scan_handle is not None and req.fail_on:
                    await self._await_scan(scan_handle, gate=True)
                    scan_handle = None

            # ── gitops: rencana dulu (no-route → dilewati), tulis hanya bila GITOPS_WRITE=true ──
            await self._mirror(req)
            if deploy_mode == "off":
                self._finish("gitops", "skipped", "tidak diminta (--no-deploy)")
            else:
                await self._gitops(req, src, wf_id, res)
            await self._mirror(req)

            if scan_handle is not None:
                await self._await_scan(scan_handle, gate=False)
                scan_handle = None
        except PipelineFailed as e:
            self._error = str(e)
            self._skip_rest(f"dilewati: {e}"[:200])
            self._status = "failed"
            self._memo("failed", detail=self._error[:200])
            await self._mirror(req, "failed")
            raise ApplicationError(self._error, {"stages": self._stages}, type="PipelineFailed",
                                   non_retryable=True) from None
        except asyncio.CancelledError:
            self._cancelled()
            await self._mirror_cancelled(req)
            raise
        except ActivityError as e:
            if _is_cancel(e):
                self._cancelled()
                await self._mirror_cancelled(req)
                raise asyncio.CancelledError from None
            self._error = _cause(e)
            failed = next((s["stage"] for s in self._stages if s["status"] == "running"), "")
            if failed:
                self._finish(failed, "failed", self._error)
            self._skip_rest(f"dilewati: {failed} gagal")
            self._status = "failed"
            self._memo("failed", detail=self._error[:200])
            await self._mirror(req, "failed")
            raise ApplicationError(f"{failed or 'pipeline'} gagal: {self._error}", type="PipelineFailed",
                                   non_retryable=True) from None

        self._status = "succeeded"
        res.status, res.stages, res.warnings = "succeeded", self._stages, self._warnings
        self._memo("succeeded", gitops=self._st("gitops")["meta"].get("result", ""),
                   pr=self._st("gitops")["meta"].get("url", ""))
        await self._mirror(req, "succeeded")
        return res

    async def _mirror_cancelled(self, req: PipelineRequest) -> None:
        """Catatan terakhir setelah pembatalan; pembatalan kedua saat mencatat diabaikan."""
        try:
            await self._mirror(req, "cancelled")
        except asyncio.CancelledError:
            pass

    def _cancelled(self) -> None:
        self._error = "dibatalkan"
        self._skip_rest("pipeline dibatalkan")
        self._status = "cancelled"
        self._memo("cancelled")

    async def _await_scan(self, handle, *, gate: bool) -> None:
        self._active = handle.id
        try:
            r: ScanResult = await handle
        except ChildWorkflowError as e:
            if _is_cancel(e):
                raise asyncio.CancelledError from None
            msg = _cause(e)
            self._finish("scan", "failed", msg)
            if gate:
                raise PipelineFailed(f"scan gagal (gerbang): {msg}") from None
            self._warnings.append(f"scan gagal (non-fatal): {msg[:200]}")
            return
        finally:
            self._active = ""
        if r.status == "skipped":
            self._finish("scan", "skipped", str((r.gate or {}).get("skip") or "dilewati"))
            return
        img, fs = r.summary.get("image") or {}, r.summary.get("source") or {}
        crit, high = img.get("CRITICAL", 0) + fs.get("CRITICAL", 0), img.get("HIGH", 0) + fs.get("HIGH", 0)
        url = r.report.report_url if r.report else ""
        bad = [p.name for p in r.parts if not p.ok]
        if bad and len(bad) == len(r.parts):          # tidak ada hasil sama sekali: jangan tampil "CRITICAL 0"
            msg = f"semua scanner gagal ({', '.join(bad)}); tidak ada hasil"
            self._finish("scan", "failed", msg + (f" · {url}" if url else ""), url=url, env=r.env, failed_scanners=bad or None)
            self._warnings.append(f"scan gagal (non-fatal): {msg}")
            return
        note = f"CRITICAL {crit} · HIGH {high}" + (f" · ⚠ gagal: {', '.join(bad)}" if bad else "")
        if bad:
            self._warnings.append(f"scanner gagal (non-fatal): {', '.join(bad)}")
        self._finish("scan", "succeeded", note + (f" · {url}" if url else ""),
                     critical=crit, high=high, url=url, env=r.env, failed_scanners=bad or None)

    async def _gitops(self, req: PipelineRequest, src, wf_id: str, res: PipelineResult) -> None:
        gid = f"gitops-{src.repo}-{src.ref_id}"
        self._start("gitops")
        greq = GitopsRequest(repo=req.repo, ref=req.ref, requested_by=req.requested_by, trigger=wf_id)
        p: GitopsResult = await workflow.execute_activity(gitops_plan, greq, start_to_close_timeout=timedelta(minutes=2),
                                                          retry_policy=FAST)
        t = p.target or {}
        where = {"repo": t.get("gitops_repo", ""), "file": t.get("path", ""), "namespace": t.get("namespace", "")}
        if p.status == "no-route":
            self._finish("gitops", "skipped", f"ref tidak di-deploy: {p.message}", result="no-route")
            return
        if p.status in GITOPS_PROBLEM:
            self._finish("gitops", "failed", f"{p.status}: {p.message}", result=p.status, **where)
            raise PipelineFailed(f"gitops {p.status}: {p.message}")
        if not req.gitops_write or p.status in ("no-change", "pr-exists"):
            pr = p.pr or {}
            state = "succeeded"
            prefix = "" if p.status in ("no-change", "pr-exists") else "rencana (GITOPS_WRITE mati, tidak menulis): "
            self._finish("gitops", state, prefix + f"{p.status}: {p.message}",
                         result=p.status if req.gitops_write or p.status in ("no-change", "pr-exists")
                         else f"plan:{p.status}", url=pr.get("url") or p.file_url, pr_number=pr.get("number"),
                         **where)
            return
        self._st("gitops")["workflow_id"] = gid
        self._active = gid
        try:
            g: GitopsResult = await workflow.execute_child_workflow(
                GitopsWorkflow.run, greq, id=gid, task_queue=workflow.info().task_queue,
                parent_close_policy=workflow.ParentClosePolicy.REQUEST_CANCEL,
                memo={"repo": src.full_repo, "ref": src.ref, "sha": src.sha, "image": src.image, "kind": "gitops",
                      "requested_by": req.requested_by, "trigger": wf_id})
        except WorkflowAlreadyStartedError:
            self._finish("gitops", "failed", f"update {gid} sedang berjalan di luar pipeline ini", **where)
            raise PipelineFailed(f"gitops {gid} sedang berjalan") from None
        except ChildWorkflowError as e:
            if _is_cancel(e):
                raise asyncio.CancelledError from None
            self._finish("gitops", "failed", _cause(e), **where)
            raise PipelineFailed(f"gitops gagal: {_cause(e)}") from None
        finally:
            self._active = ""
        res.gitops_child_id = gid
        pr = g.pr or {}
        self._finish("gitops", "succeeded", f"{g.status}: {g.message}", result=g.status,
                     url=pr.get("url") or g.commit_url or g.file_url, pr_number=pr.get("number"),
                     commit=g.commit[:7] if g.commit else "", **where)
