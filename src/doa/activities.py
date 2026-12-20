"""Activity build: resolve source → cek image → build Docker Build Cloud → verifikasi.

Perintah buildx disusun sama dengan `bq <repo> <ref> --remote --cloud`: builder cloud,
--no-cache, resource limit, secret netrc/github_user/github_token, build-arg
BRANCH/PORT/PORT2/PROJECT/GITHUB_USER/GITHUB_TOKEN, tag, --push. Kredensial hanya lewat
environment proses: tidak masuk argv, log, input/hasil workflow, maupun heartbeat.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import tempfile
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from . import remote
from .config import Settings, secret, settings
from .models import BuildOutput, BuildRequest, BuildSpec, ImageInfo, RefCheck, SourceInfo, VerifyRequest

TRANSIENT = (
    "TLS handshake timeout", "i/o timeout", "connection reset by peer", "context deadline exceeded",
    "502 Bad Gateway", "503 Service Unavailable", "504 Gateway", "unexpected EOF",
    "failed to fetch oauth token", "Client.Timeout", "context canceled",
)
STEP_RE = re.compile(r"^#\d+ ([^\d\s].*)")
STEP_SKIP = ("DONE", "CACHED", "ERROR", "sha256:", "resolve ", "...")


# ───────────────────────── resolve & image ─────────────────────────
def resolve_source_sync(req: BuildRequest) -> SourceInfo:
    """Dipakai activity dan CLI (untuk menyusun workflow id dari tag image)."""
    s = settings()
    if not s.registry:
        raise ApplicationError("DOCKERHUB_ORG kosong", non_retryable=True)
    full = remote.full_repo(req.repo, s.github_org)
    repo = full.split("/")[-1]
    sha = remote.commit_sha(full, req.ref)
    cicd, path = remote.read_cicd(full, sha)
    rid = remote.ref_id(req.ref, sha)
    image_name = str(cicd.get("IMAGE") or repo)
    return SourceInfo(
        full_repo=full, repo=repo, ref=req.ref, sha=sha, ref_id=rid,
        branch_env=remote.env_from_ref(req.ref, repo, s.fe_repo_match),
        cicd={k: str(v) for k, v in cicd.items()}, cicd_path=path,
        image=f"{s.registry}/{image_name}:{rid}",
    )


def image_info(image: str) -> ImageInfo:
    d = remote.hub_tag(image)
    if not d:
        return ImageInfo(image=image, exists=False)
    archs = sorted({i.get("architecture", "") for i in d.get("images") or [] if i.get("architecture")})
    return ImageInfo(image=image, exists=True, digest=d.get("digest") or "",
                     last_pushed=d.get("tag_last_pushed") or d.get("last_updated") or "", archs=archs)


@activity.defn
async def resolve_source(req: BuildRequest) -> SourceInfo:
    return await asyncio.to_thread(resolve_source_sync, req)


@activity.defn
async def current_sha(chk: RefCheck) -> str:
    return await asyncio.to_thread(remote.commit_sha, chk.full_repo, chk.ref)


@activity.defn
async def check_image(image: str) -> ImageInfo:
    return await asyncio.to_thread(image_info, image)


@activity.defn
async def verify_image(req: VerifyRequest) -> ImageInfo:
    info = await asyncio.to_thread(image_info, req.image)
    if not info.exists:
        raise ApplicationError(f"{req.image} belum ada di Docker Hub")
    if info.last_pushed:
        pushed = datetime.fromisoformat(info.last_pushed.replace("Z", "+00:00"))
        if pushed < datetime.fromisoformat(req.pushed_after):
            raise ApplicationError(f"{req.image} last_pushed {info.last_pushed} lebih lama dari awal build")
    return info


# ───────────────────────── cloud build ─────────────────────────
def builder_name(s: Settings) -> str:
    return "cloud-" + s.cloud_builder.replace("/", "-")


def build_argv(spec: BuildSpec, s: Settings) -> list[str]:
    src = spec.source
    if s.git_context == "ssh":
        context = f"git@github.com:{src.full_repo}.git#{src.ref}"
    else:
        context = f"https://github.com/{src.full_repo}.git#{src.ref}"
    argv = [s.buildx_bin, "build", "--builder", builder_name(s), "--progress=plain", "--no-cache",
            "--memory", s.build_memory, "--cpu-period", s.build_cpu_period, "--cpu-quota", s.build_cpu_quota]
    if spec.platform:
        argv += ["--platform", spec.platform]
    if s.git_context != "ssh":
        argv += ["--secret", "id=GIT_AUTH_TOKEN,env=GIT_AUTH_TOKEN"]
    if s.netrc and Path(s.netrc).is_file():
        argv += ["--secret", f"id=netrc,src={s.netrc}"]
    argv += ["--secret", "id=github_user,env=GITHUB_USER", "--secret", "id=github_token,env=GITHUB_TOKEN"]
    extra = list(spec.build_args)
    if not any(a.startswith("BRANCH=") for a in extra):
        argv += ["--build-arg", f"BRANCH={src.branch_env}"]
    for key in ("PORT", "PORT2", "PROJECT"):
        if src.cicd.get(key):
            argv += ["--build-arg", f"{key}={src.cicd[key]}"]
    for key in ("GITHUB_USER", "GITHUB_TOKEN"):      # nilai diambil buildx dari env (seperti bq)
        if not any(a.startswith(f"{key}=") for a in extra):
            argv += ["--build-arg", key]
    for a in extra:
        argv += ["--build-arg", a]
    argv += ["-t", src.image, "--push", "-f", "Dockerfile", context]
    return argv


async def _exec(argv: list[str], env: dict, emit, stdin: str | None = None) -> int:
    proc = await asyncio.create_subprocess_exec(
        *argv, env=env, stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate(stdin.encode() if stdin is not None else None)
    for line in out.decode(errors="replace").splitlines():
        emit(line)
    return proc.returncode


@activity.defn
async def cloud_build(spec: BuildSpec) -> BuildOutput:
    s = settings()
    info = activity.info()
    gh_user, gh_token = secret("GITHUB_USER"), secret("GITHUB_TOKEN")
    hub_user, hub_token = secret("DOCKERHUB_USER"), secret("DOCKERHUB_TOKEN")
    secret("CLOUD_BUILDER")
    argv, builder = build_argv(spec, s), builder_name(s)

    log_path = s.log_dir / info.workflow_id / f"{info.workflow_run_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    masks = [t for t in (gh_token, hub_token) if t]
    tail: deque[str] = deque(maxlen=20)
    state = {"lines": 0, "step": "prepare"}
    t0 = time.monotonic()

    tmp = tempfile.mkdtemp(prefix="doa-")
    env = {**os.environ, "DOCKER_CONFIG": tmp, "GITHUB_USER": gh_user,
           "GITHUB_TOKEN": gh_token, "GIT_AUTH_TOKEN": gh_token}

    with log_path.open("a", encoding="utf-8") as log:
        def emit(line: str) -> None:
            for t in masks:
                line = line.replace(t, "***")
            line = line.rstrip("\n")
            log.write(line + "\n")
            log.flush()
            tail.append(line)
            state["lines"] += 1
            m = STEP_RE.match(line)
            if m and not m.group(1).startswith(STEP_SKIP):
                state["step"] = m.group(1)[:120]

        async def heartbeat() -> None:
            while True:
                activity.heartbeat({"step": state["step"], "lines": state["lines"],
                                    "elapsed_s": round(time.monotonic() - t0), "tail": list(tail)[-5:],
                                    "log": str(log_path)})
                await asyncio.sleep(5)

        emit(f"=== doa cloud_build attempt={info.attempt} {datetime.now(timezone.utc).isoformat()} "
             f"image={spec.source.image} sha={spec.source.sha[:7]}")
        hb = asyncio.create_task(heartbeat())
        rc = 1
        try:
            state["step"] = "docker login"
            if await _exec(["docker", "login", "-u", hub_user, "--password-stdin"], env, emit, stdin=hub_token) != 0:
                raise ApplicationError("docker login Docker Hub gagal", type="TransientBuildError")
            state["step"] = "ensure builder"
            if await _exec([s.buildx_bin, "inspect", builder], env, lambda _l: None) != 0:
                emit(f"🔧 buildx create --driver cloud --name {builder} {s.cloud_builder}")
                if await _exec([s.buildx_bin, "create", "--driver", "cloud", "--name", builder, s.cloud_builder],
                               env, emit) != 0:
                    raise ApplicationError(f"gagal membuat builder cloud {s.cloud_builder}", type="BuildFailed",
                                           non_retryable=True)
            state["step"] = "buildx build"
            emit("$ " + " ".join(["<buildx>", *argv[1:]]))
            proc = await asyncio.create_subprocess_exec(
                *argv, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                limit=1024 * 1024)
            try:
                assert proc.stdout is not None
                async for raw in proc.stdout:
                    emit(raw.decode(errors="replace"))
                rc = await proc.wait()
            except asyncio.CancelledError:
                proc.kill()
                await proc.wait()
                emit("⛔ dibatalkan (activity cancelled)")
                raise
        finally:
            hb.cancel()
            await _exec(["docker", "logout"], env, lambda _l: None)
            shutil.rmtree(tmp, ignore_errors=True)
            emit(f"=== selesai rc={rc} durasi={time.monotonic() - t0:.0f}s")

    if rc != 0:
        text = "\n".join(tail)
        transient = any(p in text for p in TRANSIENT)
        raise ApplicationError(
            f"buildx exit {rc}: {tail[-2] if len(tail) > 1 else ''}",
            {"tail": list(tail), "log": str(log_path)},
            type="TransientBuildError" if transient else "BuildFailed",
            non_retryable=not transient,
        )
    return BuildOutput(image=spec.source.image, duration_s=round(time.monotonic() - t0, 1),
                       log_path=str(log_path), log_lines=state["lines"], argv=" ".join(["<buildx>", *argv[1:]]))


ALL = [resolve_source, current_sha, check_image, cloud_build, verify_image]
