"""doa workflows.

BuildWorkflow — pengganti `bq <repo> <ref> --remote --cloud [--rebuild]`.
Langkah: resolve_source → check_image → cloud_build (default) atau local_build → verify_image
→ cek ref bergeser → (opsional, --scan) picu DevSecOpsWorkflow sebagai child async.

GitopsWorkflow — update tag image di repo GitOps (mapping PocketBase): push langsung atau branch + PR, tidak
pernah merge. Dipicu `doa gitops deploy` atau `doa build --deploy` (child async setelah image tersedia).

DevSecOpsWorkflow — setara pipeline devsecops Tekton: resolve_scan → scan_source (Trivy fs + Semgrep)
→ scan_image (Trivy image) → publish_report (repo laporan, notif, hook) → gerbang fail_on (opsional).
Progres kedua workflow bisa diikuti lewat query `progress` dengan workflow id.
"""
from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from .activities import check_image, cloud_build, current_sha, local_build, resolve_source, verify_image
    from .gitops import PROBLEM as GITOPS_PROBLEM
    from .gitops import gitops_update
    from .models import (BuildRequest, BuildResult, BuildSpec, GitopsRequest, GitopsResult, PublishRequest, RefCheck,
                         ScanPart, ScanRequest, ScanResult, VerifyRequest)
    from .scan import (cleanup_scan, evaluate_gate, publish_report, resolve_scan, scan_image, scan_source,
                       summarize)

FAST = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=5))
BUILD_RETRY = RetryPolicy(maximum_attempts=2, initial_interval=timedelta(seconds=30),
                          non_retryable_error_types=["BuildFailed", "QuotaExceeded"])
# Memo hasil build ditambahkan setelah versi awal. Run lama tidak punya perintah memo di history-nya,
# jadi penulisan memo dibungkus patch agar replay (mis. query `progress` ke run lama) tetap cocok.
MEMO_PATCH = "doa-memo-v1"
SCAN_CHILD_PATCH = "doa-scan-child-v1"
GITOPS_CHILD_PATCH = "doa-gitops-child-v1"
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
        self._begin(step)
        try:
            out = await workflow.execute_activity(
                local_build if local else cloud_build,
                BuildSpec(source=src, platform=req.platform, build_args=req.build_args, mode=req.mode),
                start_to_close_timeout=timedelta(minutes=60), heartbeat_timeout=timedelta(minutes=2),
                retry_policy=BUILD_RETRY)
        except ActivityError as e:
            cause = e.cause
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

        gate = evaluate_gate(req.fail_on, summary)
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
                                   + ", ".join(f"{k}={v}" for k, v in gate["hits"].items())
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
