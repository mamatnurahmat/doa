"""Activity build: resolve source → cek image → build Docker Build Cloud → verifikasi.

Perintah buildx disusun seperti `bq <repo> <ref> --remote --cloud` (builder cloud, --no-cache,
resource limit, build-arg BRANCH/PORT/PORT2/PROJECT, IMAGE_TAG untuk tag v*, tag, --push) dengan MODE AMAN:
kredensial hanya lewat BuildKit secret (GIT_AUTH_TOKEN, netrc, github_user, github_token), tidak
pernah sebagai build-arg, dan provenance `mode=min`. Sebelum build, Dockerfile diperiksa (pre-flight);
setelah push, history dan provenance image diperiksa agar tidak memuat nilai token.
Kredensial tidak masuk argv, log, input/hasil workflow, maupun heartbeat.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from . import remote, safety
from .config import Settings, secret, settings
from .models import BuildOutput, BuildRequest, BuildSpec, ImageInfo, RefCheck, SourceInfo, VerifyRequest

TRANSIENT = (
    "TLS handshake timeout", "i/o timeout", "connection reset by peer", "context deadline exceeded",
    "502 Bad Gateway", "503 Service Unavailable", "504 Gateway", "unexpected EOF",
    "failed to fetch oauth token", "Client.Timeout", "context canceled",
)
# Pesan kuota Docker Build Cloud belum tercatat dari contoh asli (teks dikirim server Docker,
# bukan binary buildx). Daftar ini tebakan awal: tambahkan frasa baru setelah pesan asli terlihat di log.
QUOTA_HINTS = ("build minutes", "minutes exhausted", "out of minutes", "quota exceeded",
               "usage limit", "payment required", "402 payment")
STEP_RE = re.compile(r"^#\d+ ([^\d\s].*)")
STEP_SKIP = ("DONE", "CACHED", "ERROR", "sha256:", "resolve ", "...")


def quota_line(lines) -> str:
    """Baris pesan kuota dari 5 baris terakhir output buildx; "" bila bukan kuota.
    Hanya baris akhir yang diperiksa agar kata di log build biasa tidak salah dianggap kuota."""
    for line in list(lines)[-5:]:
        if any(h in line.lower() for h in QUOTA_HINTS):
            return line.strip()[:200]
    return ""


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
    # Nama image = nama repo, sama dengan pipeline Tekton (`.image-name = $REPO`) dan manifest GitOps.
    # `IMAGE` di cicd.json sering nama lama atau milik service lain, jadi tidak dipakai:
    # memakainya bisa menimpa image service lain di registry dan membuat stage gitops no-match.
    image_name = repo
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


# ───────────────────────── build: cloud (default) / lokal ─────────────────────────
def builder_name(s: Settings, mode: str = "cloud") -> str:
    if mode == "local":
        return s.local_builder
    return "cloud-" + s.cloud_builder.replace("/", "-")


def builder_create_argv(s: Settings, mode: str = "cloud") -> list[str]:
    """Perintah membuat builder bila belum ada di DOCKER_CONFIG sementara."""
    if mode == "local":
        # batas resource builder lokal dipasang lewat --driver-opt (opsi resmi driver docker-container)
        return [s.buildx_bin, "create", "--name", s.local_builder, "--driver", "docker-container",
                "--driver-opt", f"memory={s.build_memory}",
                "--driver-opt", f"cpu-period={s.build_cpu_period}",
                "--driver-opt", f"cpu-quota={s.build_cpu_quota}"]
    return [s.buildx_bin, "create", "--driver", "cloud", "--name", builder_name(s), s.cloud_builder]


def netrc_source(s: Settings) -> str:
    """File netrc pengguna (BUILD_NETRC) bila ada; kosong = doa membuat netrc sementara saat build."""
    return s.netrc if s.netrc and Path(s.netrc).is_file() else ""


def write_temp_netrc(path: str, user: str, token: str) -> None:
    """netrc sementara (0600) dari GITHUB_USER/GITHUB_TOKEN, padanan langkah pipeline Tekton.

    Hanya dikirim sebagai BuildKit secret `netrc` dan ikut terhapus bersama folder sementara build.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"machine github.com login {user} password {token}\n")


def build_argv(spec: BuildSpec, s: Settings, netrc: str = "") -> list[str]:
    src = spec.source
    if s.git_context == "ssh":
        context = f"git@github.com:{src.full_repo}.git#{src.ref}"
    else:
        context = f"https://github.com/{src.full_repo}.git#{src.ref}"
    bad = safety.credential_build_args(spec.build_args)
    if bad:
        raise ApplicationError(f"build-arg kredensial ditolak (mode aman): {', '.join(bad)}",
                               type="UnsafeBuildArg", non_retryable=True)
    # provenance mode=min: nilai build-arg tidak dicatat di attestation (mode=max mencatatnya)
    argv = [s.buildx_bin, "build", "--builder", builder_name(s, spec.mode), "--progress=plain", "--no-cache",
            "--provenance=mode=min"]
    if spec.mode != "local":            # sama dengan bq; di mode lokal batas resource ada di builder
        argv += ["--memory", s.build_memory, "--cpu-period", s.build_cpu_period, "--cpu-quota", s.build_cpu_quota]
    if spec.platform:
        argv += ["--platform", spec.platform]
    if s.git_context != "ssh":
        argv += ["--secret", "id=GIT_AUTH_TOKEN,env=GIT_AUTH_TOKEN"]
    # Secret `netrc` selalu tersedia: file BUILD_NETRC bila ada, selain itu netrc sementara dari
    # GITHUB_USER/GITHUB_TOKEN (worker di cluster tidak punya ~/.netrc). Dockerfile Go standar bq
    # memakai `RUN --mount=type=secret,id=netrc,target=/root/.netrc` untuk private module.
    netrc = netrc_source(s) or netrc
    if netrc:
        argv += ["--secret", f"id=netrc,src={netrc}"]
    # Kredensial GitHub HANYA sebagai BuildKit secret (tidak masuk layer, history, maupun provenance).
    # Sengaja tidak ada --build-arg GITHUB_USER/GITHUB_TOKEN: nilainya akan tersimpan di registry.
    argv += ["--secret", "id=github_user,env=GITHUB_USER", "--secret", "id=github_token,env=GITHUB_TOKEN"]
    extra = list(spec.build_args)
    if not any(a.startswith("BRANCH=") for a in extra):
        argv += ["--build-arg", f"BRANCH={src.branch_env}"]
    # Tag rilis (v*): kirim juga IMAGE_TAG=<tag>, padanan file `.ref` yang ditulis step clone Tekton.
    # Dockerfile yang memilih konfigurasi per tag (mis. URL API frontend) membacanya; tanpa ARG
    # IMAGE_TAG build-arg ini diabaikan. Build branch/commit tidak mengirimnya; nilai dari user menang.
    if remote.TAG_LIKE.match(src.ref) and not any(a.startswith("IMAGE_TAG=") for a in extra):
        argv += ["--build-arg", f"IMAGE_TAG={src.ref_id}"]
    for key in ("PORT", "PORT2", "PROJECT"):
        if src.cicd.get(key):
            argv += ["--build-arg", f"{key}={src.cicd[key]}"]
    for a in extra:
        argv += ["--build-arg", a]
    argv += ["-t", src.image, "--push", "-f", "Dockerfile", context]
    return argv


def dockerfile_preflight(src: SourceInfo) -> safety.DockerfileScan | None:
    """Baca Dockerfile pada commit yang akan di-build; None bila tidak ada (buildx yang akan melapor)."""
    text = remote.read_text(src.full_repo, src.sha, "Dockerfile")
    return None if text is None else safety.scan_dockerfile(text)


def image_security(buildx: str, builder: str, image: str, env: dict, secrets: list[str]) -> dict:
    """Periksa image yang baru di-push: provenance & history tidak memuat kredensial. Nilai tidak dicetak."""
    blobs = {}
    for label, fmt in (("history", "{{json .Image}}"), ("provenance", "{{json .Provenance}}")):
        out = subprocess.run([buildx, "imagetools", "inspect", "--builder", builder, image, "--format", fmt],
                             capture_output=True, text=True, timeout=120, env=env)
        if out.returncode != 0:
            return {"scan": "gagal", "detail": (out.stderr or out.stdout).strip()[-200:]}
        blobs[label] = out.stdout
    return {
        "scan": "ok",
        "provenance": safety.provenance_mode(blobs["provenance"]),
        "credential_build_args": safety.provenance_credential_args(blobs["provenance"]),
        "secret_values_found": safety.leaked_in(blobs, secrets),
    }


def docker_host(env: dict) -> str:
    """Endpoint Docker daemon dari context aktif pengguna.

    Build memakai DOCKER_CONFIG sementara (login terpisah dari config pengguna), sehingga context
    Docker pengguna (mis. Docker Desktop, OrbStack) tidak terbaca. Alamatnya dibawa lewat DOCKER_HOST.
    """
    if env.get("DOCKER_HOST"):
        return env["DOCKER_HOST"]
    try:
        out = subprocess.run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                             capture_output=True, text=True, timeout=20, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


async def _exec(argv: list[str], env: dict, emit, stdin: str | None = None) -> int:
    proc = await asyncio.create_subprocess_exec(
        *argv, env=env, stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate(stdin.encode() if stdin is not None else None)
    for line in out.decode(errors="replace").splitlines():
        emit(line)
    return proc.returncode


async def _build(spec: BuildSpec) -> BuildOutput:
    s = settings()
    info = activity.info()
    local = spec.mode == "local"
    gh_user, gh_token = secret("GITHUB_USER"), secret("GITHUB_TOKEN")
    hub_user, hub_token = secret("DOCKERHUB_USER"), secret("DOCKERHUB_TOKEN")
    if not local:
        secret("CLOUD_BUILDER")
    tmp = tempfile.mkdtemp(prefix="doa-")
    # path saja dulu; file baru ditulis di dalam try yang finally-nya menghapus folder sementara
    netrc = "" if netrc_source(s) else str(Path(tmp) / "netrc")
    try:
        argv, builder = build_argv(spec, s, netrc), builder_name(s, spec.mode)
        host = await asyncio.to_thread(docker_host, dict(os.environ)) if local else ""
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise

    log_path = s.log_dir / info.workflow_id / f"{info.workflow_run_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    masks = [t for t in (gh_token, hub_token) if t]
    tail: deque[str] = deque(maxlen=20)
    state = {"lines": 0, "step": "prepare"}
    t0 = time.monotonic()

    env = {**os.environ, "DOCKER_CONFIG": tmp, "GITHUB_USER": gh_user,
           "GITHUB_TOKEN": gh_token, "GIT_AUTH_TOKEN": gh_token}
    if host:
        env["DOCKER_HOST"] = host

    with log_path.open("a", encoding="utf-8") as log:
        def emit(line: str) -> None:
            for t in masks:
                line = line.replace(t, "***")
            line = line.rstrip("\n")
            log.write(line + "\n")
            log.flush()
            if s.log_stdout:                     # worker di container: log ikut ke stdout (kubectl logs / Loki)
                print(f"[{info.workflow_id}] {line}", flush=True)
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

        emit(f"=== doa {spec.mode}_build attempt={info.attempt} {datetime.now(timezone.utc).isoformat()} "
             f"image={spec.source.image} sha={spec.source.sha[:7]}")
        if local:
            emit(f"🖥  build lokal di worker · builder {builder} · docker host {host or '(default)'}")
        hb = asyncio.create_task(heartbeat())
        rc = 1
        security: dict = {}
        try:
            if netrc:
                write_temp_netrc(netrc, gh_user, gh_token)
            state["step"] = "cek Dockerfile"
            scan = await asyncio.to_thread(dockerfile_preflight, spec.source)
            if scan is None:
                emit("⚠ Dockerfile tidak ditemukan lewat GitHub API; pre-flight dilewati")
            else:
                emit(("🛑 " if scan.blocked else "🔒 ") + scan.summary())
                security["dockerfile"] = {"credential_args": scan.cred_args, "used": scan.used,
                                          "secret_mount": scan.secret_mount}
                if scan.blocked:
                    for hint in safety.MIGRATION_HINT.splitlines():
                        emit("   " + hint)
                    raise ApplicationError(scan.summary(), {"log": str(log_path)},
                                           type="UnsafeDockerfile", non_retryable=True)
            state["step"] = "docker login"
            if await _exec(["docker", "login", "-u", hub_user, "--password-stdin"], env, emit, stdin=hub_token) != 0:
                raise ApplicationError("docker login Docker Hub gagal", type="TransientBuildError")
            state["step"] = "ensure builder"
            if await _exec([s.buildx_bin, "inspect", builder], env, lambda _l: None) != 0:
                create = builder_create_argv(s, spec.mode)
                emit("🔧 " + " ".join(["buildx", *create[1:]]))
                if await _exec(create, env, emit) != 0:
                    q = "" if local else quota_line(tail)
                    if q:
                        raise ApplicationError(f"kuota Docker Build Cloud habis: {q}", type="QuotaExceeded",
                                               non_retryable=True)
                    what = f"lokal {builder} (Docker daemon berjalan?)" if local else f"cloud {s.cloud_builder}"
                    raise ApplicationError(f"gagal membuat builder {what}", type="BuildFailed", non_retryable=True)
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
            if rc == 0:
                state["step"] = "cek kebocoran kredensial"
                sec = await asyncio.to_thread(image_security, s.buildx_bin, builder, spec.source.image, env,
                                              [gh_token, hub_token])
                security.update(sec)
                if sec.get("scan") != "ok":
                    emit(f"⚠ pemeriksaan image gagal: {sec.get('detail', '')}")
                elif sec["secret_values_found"] or sec["credential_build_args"]:
                    emit(f"🛑 kredensial tercatat di image: {sec['secret_values_found'] or sec['credential_build_args']}")
                    raise ApplicationError(
                        f"kredensial tercatat di {spec.source.image} "
                        f"({', '.join(sec['secret_values_found'] or sec['credential_build_args'])}): "
                        "rotasi token dan hapus tag ini", type="SecretLeak", non_retryable=True)
                else:
                    emit(f"🔒 image bersih: provenance={sec['provenance']}, tanpa build-arg kredensial, "
                         "tanpa nilai token di history/provenance")
        finally:
            hb.cancel()
            await _exec(["docker", "logout"], env, lambda _l: None)
            shutil.rmtree(tmp, ignore_errors=True)
            emit(f"=== selesai rc={rc} durasi={time.monotonic() - t0:.0f}s")

    if rc != 0:
        q = "" if local else quota_line(tail)
        if q:
            raise ApplicationError(f"kuota Docker Build Cloud kemungkinan habis: {q}",
                                   {"tail": list(tail), "log": str(log_path)},
                                   type="QuotaExceeded", non_retryable=True)
        text = "\n".join(tail)
        transient = any(p in text for p in TRANSIENT)
        raise ApplicationError(
            f"buildx exit {rc}: {tail[-2] if len(tail) > 1 else ''}",
            {"tail": list(tail), "log": str(log_path)},
            type="TransientBuildError" if transient else "BuildFailed",
            non_retryable=not transient,
        )
    return BuildOutput(image=spec.source.image, duration_s=round(time.monotonic() - t0, 1),
                       log_path=str(log_path), log_lines=state["lines"], argv=" ".join(["<buildx>", *argv[1:]]),
                       security=security)


@activity.defn
async def cloud_build(spec: BuildSpec) -> BuildOutput:
    """Build di Docker Build Cloud lalu push (default)."""
    return await _build(replace(spec, mode="cloud"))


@activity.defn
async def local_build(spec: BuildSpec) -> BuildOutput:
    """Build di mesin worker (buildx driver docker-container) lalu push ke Docker Hub."""
    return await _build(replace(spec, mode="local"))


ALL = [resolve_source, current_sha, check_image, cloud_build, local_build, verify_image]
