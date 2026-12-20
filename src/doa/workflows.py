"""doa BuildWorkflow — pengganti `bq <repo> <ref> --remote --cloud [--rebuild]`.

Langkah: resolve_source → check_image → cloud_build (default) atau local_build → verify_image
→ cek ref bergeser. Progres bisa diikuti kapan saja lewat query `progress` dengan workflow id.
"""
from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from .activities import check_image, cloud_build, current_sha, local_build, resolve_source, verify_image
    from .models import BuildRequest, BuildResult, BuildSpec, RefCheck, VerifyRequest

FAST = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=5))
BUILD_RETRY = RetryPolicy(maximum_attempts=2, initial_interval=timedelta(seconds=30),
                          non_retryable_error_types=["BuildFailed", "QuotaExceeded"])
# Memo hasil build ditambahkan setelah versi awal. Run lama tidak punya perintah memo di history-nya,
# jadi penulisan memo dibungkus patch agar replay (mis. query `progress` ke run lama) tetap cocok.
MEMO_PATCH = "doa-memo-v1"


def _memo(**values) -> None:
    if workflow.patched(MEMO_PATCH):
        workflow.upsert_memo(values)


@workflow.defn
class BuildWorkflow:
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

    @workflow.query
    def progress(self) -> dict:
        return {"status": self._status, "image": self._image, "sha": self._sha,
                "error": self._error, "steps": self._steps}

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
            return BuildResult(status="skipped-exists", image=src.image, sha=src.sha, before=before)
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
        self._status = "built" + (" (peringatan: ref bergeser selama build)" if moved else "")
        return BuildResult(status="built", image=src.image, sha=src.sha, before=before, after=after,
                           build=out, ref_moved=moved)
