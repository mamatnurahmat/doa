"""Konfigurasi doa: satu file env inline (~/.doa/.env) plus override inline `-c KEY=VALUE`.

Prioritas (kanan menang): default < file env < environment proses < `-c KEY=VALUE`.

Hanya CLI dan activity (worker) yang membaca konfigurasi. Kode workflow tidak membaca
environment (harus deterministik), dan kredensial tidak pernah menjadi input/hasil
workflow karena Temporal menyimpan payload apa adanya di history.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Key:
    name: str
    default: str
    section: str
    help: str
    secret: bool = False
    required: bool = False


SECTIONS = {
    "temporal": "Temporal",
    "github": "GitHub",
    "registry": "Docker Hub",
    "build": "Build (Docker Build Cloud)",
    "runtime": "Runtime",
    "api": "API HTTP (mode klien & server `doa api`)",
    "devsecops": "DevSecOps scan (Trivy + Semgrep)",
    "gitops": "GitOps (mapping manifest & update tag image)",
    "pipeline": "Pipeline end-to-end (webhook GitHub, opsional)",
    "argocd": "ArgoCD (`doa argocd`, opsional)",
}

KEYS: list[Key] = [
    Key("TEMPORAL_ADDRESS", "localhost:7233", "temporal", "host:port frontend Temporal (port lokal `doa tunnel`)"),
    Key("TEMPORAL_NAMESPACE", "devops-tools", "temporal", "namespace Temporal"),
    Key("TEMPORAL_TASK_QUEUE", "build-release", "temporal", "task queue worker"),
    Key("KUBE_CONTEXT", "", "temporal", "context kubectl untuk `doa tunnel`"),
    Key("TEMPORAL_K8S_NAMESPACE", "temporal", "temporal", "namespace Kubernetes tempat Temporal"),
    Key("TEMPORAL_K8S_SERVICE", "temporal-frontend", "temporal", "service frontend Temporal"),
    Key("GITHUB_ORG", "", "github", "org default bila repo ditulis tanpa org", required=True),
    Key("GITHUB_USER", "", "github", "user GitHub (secret build github_user)"),
    Key("GITHUB_TOKEN", "", "github", "token GitHub: API, git context, secret build", secret=True, required=True),
    Key("DOCKERHUB_ORG", "", "registry", "namespace image di Docker Hub", required=True),
    Key("DOCKERHUB_USER", "", "registry", "user Docker Hub", required=True),
    Key("DOCKERHUB_TOKEN", "", "registry", "access token Docker Hub", secret=True, required=True),
    Key("CLOUD_BUILDER", "", "build", "endpoint Docker Build Cloud <org>/<builder>", required=True),
    Key("BUILD_MODE", "cloud", "build", "cloud = Docker Build Cloud (default) | local = build di mesin worker lalu push"),
    Key("LOCAL_BUILDER", "doa-local", "build", "nama builder buildx lokal (driver docker-container) untuk mode local"),
    Key("CLOUD_MINUTES_PLAN", "", "build", "kuota menit build per bulan dari paket Docker (untuk `doa quota`; kosong = belum diisi)"),
    Key("BUILDX_BIN", "", "build", "buildx resmi dengan driver cloud (kosong = cari otomatis)"),
    Key("GIT_CONTEXT", "https", "build", "https (secret GIT_AUTH_TOKEN) | ssh (butuh SSH_AUTH_SOCK)"),
    Key("BUILD_PLATFORM", "linux/amd64", "build", "platform default build"),
    Key("BUILD_MEMORY", "4g", "build", "buildx --memory"),
    Key("BUILD_CPU_PERIOD", "100000", "build", "buildx --cpu-period"),
    Key("BUILD_CPU_QUOTA", "200000", "build", "buildx --cpu-quota"),
    Key("BUILD_NETRC", "~/.netrc", "build", "file netrc untuk secret build; bila tidak ada, dibuat sementara dari GITHUB_USER/GITHUB_TOKEN"),
    Key("FE_REPO_MATCH", "*-fe-*,*-web-*", "build", "pola nama repo frontend (branch development → BRANCH=develop)"),
    Key("DOA_LOG_DIR", "", "runtime", "folder log build (kosong = ~/.doa/logs)"),
    Key("DOA_LOG_STDOUT", "false", "runtime", "true = log build juga ditulis ke stdout (worker di container)"),
    Key("DOA_API_URL", "", "api", "mode klien: URL `doa api` (mis. https://<gateway>/doa); bila diisi, "
        "build/follow/status/list/quota lewat HTTP tanpa Temporal, worker, atau token lain"),
    Key("DOA_API_TOKEN", "", "api", "mode klien: token Bearer untuk DOA_API_URL", secret=True),
    Key("API_LISTEN", "0.0.0.0:8080", "api", "server: alamat listen `doa api`"),
    Key("API_TOKENS", "", "api", "server: token yang diterima, format nama:token[,nama2:token2] (min 16 karakter)",
        secret=True),
    Key("API_ALLOWED_MODES", "cloud", "api", "server: mode build yang boleh diminta lewat API (cloud,local)"),
    Key("TEMPORAL_SCAN_QUEUE", "devsecops", "devsecops", "task queue worker scan (`doa worker --role scan`)"),
    Key("TRIVY_BIN", "trivy", "devsecops", "binary Trivy"),
    Key("TRIVY_FS_SCANNERS", "vuln,secret,misconfig", "devsecops", "trivy fs --scanners"),
    Key("SEMGREP_BIN", "semgrep", "devsecops", "binary Semgrep"),
    Key("SEMGREP_CONFIG", "p/default", "devsecops", "semgrep scan --config"),
    Key("SCAN_WORK_DIR", "", "devsecops", "folder kerja scan (kosong = ~/.doa/scans)"),
    Key("GIT_SSH_KEY_FILE", "", "devsecops", "GIT_CONTEXT=ssh: file private key (disalin ke file 600 sementara)"),
    Key("GIT_SSH_KNOWN_HOSTS", "", "devsecops", "GIT_CONTEXT=ssh: file known_hosts (StrictHostKeyChecking=yes)"),
    Key("REPORT_REPO", "", "devsecops", "repo laporan org/nama (kosong = laporan tidak di-commit)"),
    Key("REPORT_BRANCH", "main", "devsecops", "branch repo laporan"),
    Key("REPORT_GIT_NAME", "doa-devsecops", "devsecops", "nama author commit laporan"),
    Key("REPORT_GIT_EMAIL", "doa-devsecops@users.noreply.github.com", "devsecops", "email author commit laporan"),
    Key("NOTIF_URL", "", "devsecops", "URL POST notifikasi JSON {title,message,repo,priority} (kosong = tanpa notif)"),
    Key("SCAN_HOOK", "", "devsecops", "perintah setelah laporan (env DOA_SCAN_*; non-fatal), mis. sinkron CVE"),
    Key("GITOPS_MAP_URL", "", "gitops", "URL dasar API PocketBase yang memuat collection mapping GitOps "
        "(…/api/collections/<collection>/records); kosong = fitur gitops nonaktif"),
    Key("GITOPS_MAP_COLLECTION", "gitops_map", "gitops", "nama collection mapping (src_repo, src_ref → "
        "dest_gitops_repo, dest_gitops_branch, dest_yaml_path, update_mode)"),
    Key("GITOPS_MAP_TTL", "60", "gitops", "detik cache mapping di memori"),
    Key("GITOPS_ORG", "", "gitops", "org repo GitOps (kosong = GITHUB_ORG)"),
    Key("GITOPS_DEAD_REPOS", "", "gitops", "repo GitOps yang tidak boleh dipakai lagi, pisahkan koma"),
    Key("GITOPS_WRITE", "false", "gitops", "true = izinkan push/PR ke repo GitOps (worker & API); default mati"),
    Key("GITOPS_TOKEN", "", "gitops", "token tulis repo GitOps (kosong = GITHUB_TOKEN); sebaiknya akun bot",
        secret=True),
    Key("GITOPS_GIT_NAME", "doa-gitops", "gitops", "nama committer commit GitOps"),
    Key("GITOPS_GIT_EMAIL", "doa-gitops@users.noreply.github.com", "gitops", "email committer commit GitOps"),
    Key("PIPELINE_HOOK_SECRET", "", "pipeline", "server: secret webhook GitHub untuk POST /v1/hooks/github "
        "(kosong = webhook pipeline nonaktif)", secret=True),
    Key("PIPELINE_HOOK_REPOS", "", "pipeline", "server: repo yang boleh dipicu webhook, pola glob dipisah koma "
        "(kosong = tidak ada)"),
    Key("PIPELINE_HOOK_REFS", "develop,staging,sandbox,v*", "pipeline", "server: ref yang memicu pipeline dari "
        "webhook, pola glob dipisah koma"),
    Key("STATUS_PB_URL", "", "pipeline", "URL dasar PocketBase untuk mencatat status pipeline (record trigger + "
        "stage, best-effort); kosong = tidak dicatat"),
    Key("STATUS_PB_TRIGGERS", "pipeline_trigger", "pipeline", "collection satu record per pipeline "
        "(dedup_key `doa:<workflow id>`)"),
    Key("STATUS_PB_STAGES", "pipeline_stage", "pipeline", "collection satu record per (pipelinerun_name, stage)"),
    Key("STATUS_PB_IDENTITY", "", "pipeline", "akun PocketBase bila rule collection butuh login (kosong = tanpa login)"),
    Key("STATUS_PB_PASSWORD", "", "pipeline", "password akun STATUS_PB_IDENTITY", secret=True),
    Key("STATUS_PB_AUTH_COLLECTION", "_superusers", "pipeline", "collection auth akun STATUS_PB_IDENTITY"),
    Key("DOA_ARGOCD_URL", "", "argocd", "URL ArgoCD termasuk sub-path, mis. https://<host>/argocd"),
    Key("DOA_ARGOCD_IN_CLUSTER", "in-cluster", "argocd", "nama context cluster tempat ArgoCD berjalan (in-cluster)"),
    Key("DOA_ARGOCD_ACCOUNT", "", "argocd", "akun ArgoCD read-only yang tokennya diterbitkan `doa argocd login` "
        "(kosong = simpan sesi login sendiri)"),
    Key("DOA_ARGOCD_TOKEN", "", "argocd", "token API ArgoCD, diisi `doa argocd login` (hanya dipakai di mesin ini, tidak "
        "dikirim ke Temporal / doa api)", secret=True),
]
CLIENT_REQUIRED = ("DOA_API_URL", "DOA_API_TOKEN")
KEY_NAMES = [k.name for k in KEYS]
_BY_NAME = {k.name: k for k in KEYS}
_overrides: dict[str, str] = {}


# ───────────────────────── lokasi ─────────────────────────
def home() -> Path:
    return Path(os.getenv("DOA_HOME") or "~/.doa").expanduser()


def env_file() -> Path:
    return Path(os.getenv("DOA_ENV_FILE") or home() / ".env").expanduser()


# ───────────────────────── baca ─────────────────────────
def parse_pairs(pairs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in pairs:
        if "=" not in p:
            raise ConfigError(f"format harus KEY=VALUE: {p!r}")
        k, v = p.split("=", 1)
        k = k.strip().upper()
        if k not in _BY_NAME:
            raise ConfigError(f"key tidak dikenal: {k} (lihat `doa config show`)")
        out[k] = v
    return out


def set_overrides(pairs: list[str]) -> None:
    _overrides.clear()
    _overrides.update(parse_pairs(pairs))


def read_file(path: Path | None = None) -> dict[str, str]:
    p = path or env_file()
    try:
        if not p.is_file():
            return {}
    except OSError:                    # folder tidak bisa dibaca (mis. container read-only) = tidak ada file
        return {}
    return {k: (v or "") for k, v in dotenv_values(p).items() if k in _BY_NAME}


def resolved() -> dict[str, tuple[str, str]]:
    """KEY -> (nilai, sumber) dengan sumber default|file|env|inline."""
    out = {k.name: (k.default, "default") for k in KEYS}
    for k, v in read_file().items():
        out[k] = (v, "file")
    for k in KEY_NAMES:
        if k in os.environ:
            out[k] = (os.environ[k], "env")
    for k, v in _overrides.items():
        out[k] = (v, "inline")
    return out


def values() -> dict[str, str]:
    return {k: v for k, (v, _src) in resolved().items()}


def secret(name: str) -> str:
    """Nilai wajib (kredensial/konfigurasi). Tidak pernah dicetak."""
    val = values().get(name, "")
    if not val:
        raise ConfigError(f"{name} kosong: isi di {env_file()} atau `doa config set {name}`")
    return val


def mask(name: str, value: str) -> str:
    if not value:
        return ""
    return f"****** ({len(value)} karakter)" if _BY_NAME[name].secret else value


@dataclass(frozen=True)
class Settings:
    temporal_address: str
    temporal_namespace: str
    task_queue: str
    kube_context: str
    temporal_k8s_namespace: str
    temporal_k8s_service: str
    github_org: str
    registry: str
    cloud_builder: str
    build_mode: str
    local_builder: str
    buildx_bin: str
    git_context: str
    platform: str
    build_memory: str
    build_cpu_period: str
    build_cpu_quota: str
    netrc: str
    fe_repo_match: tuple[str, ...]
    log_dir: Path
    log_stdout: bool = False
    api_url: str = ""
    api_listen: str = "0.0.0.0:8080"
    api_allowed_modes: tuple[str, ...] = ("cloud",)
    scan_queue: str = "devsecops"
    trivy_bin: str = "trivy"
    trivy_fs_scanners: str = "vuln,secret,misconfig"
    semgrep_bin: str = "semgrep"
    semgrep_config: str = "p/default"
    scan_dir: Path = Path("/tmp/doa-scans")
    git_ssh_key_file: str = ""
    git_ssh_known_hosts: str = ""
    report_repo: str = ""
    report_branch: str = "main"
    report_git_name: str = "doa-devsecops"
    report_git_email: str = "doa-devsecops@users.noreply.github.com"
    notif_url: str = ""
    scan_hook: str = ""
    gitops_map_url: str = ""
    gitops_map_collection: str = "gitops_map"
    gitops_map_ttl: float = 60.0
    gitops_org: str = ""
    gitops_dead_repos: tuple[str, ...] = ()
    gitops_write: bool = False
    gitops_git_name: str = "doa-gitops"
    gitops_git_email: str = "doa-gitops@users.noreply.github.com"
    hook_secret: str = ""
    hook_repos: tuple[str, ...] = ()
    hook_refs: tuple[str, ...] = ("develop", "staging", "sandbox", "v*")
    status_pb_url: str = ""
    status_pb_triggers: str = "pipeline_trigger"
    status_pb_stages: str = "pipeline_stage"
    status_pb_identity: str = ""
    status_pb_password: str = ""
    status_pb_auth_collection: str = "_superusers"


# Lokasi plugin buildx bawaan Docker Desktop / Docker Engine per OS (dicari setelah PATH).
BUILDX_PLUGIN_DIRS = (
    "~/.docker/cli-plugins",
    "/Applications/Docker.app/Contents/Resources/cli-plugins",     # macOS Docker Desktop
    "/usr/local/lib/docker/cli-plugins", "/usr/libexec/docker/cli-plugins",
    "/usr/lib/docker/cli-plugins",                                 # Linux (paket Docker Engine)
    r"C:\Program Files\Docker\cli-plugins",                        # Windows Docker Desktop
)


def find_buildx(explicit: str = "") -> str:
    """BUILDX_BIN bila diisi (apa adanya); bila kosong cari ~/.doa/bin, buildx bq, PATH,
    lalu folder plugin Docker (macOS, Linux, Windows)."""
    if explicit:
        return str(Path(explicit).expanduser())
    exe = "docker-buildx.exe" if os.name == "nt" else "docker-buildx"
    cands = [str(home() / "bin" / exe), "~/.build-q/bin/docker-buildx", shutil.which("docker-buildx") or ""]
    cands += [str(Path(d) / exe) for d in BUILDX_PLUGIN_DIRS]
    for c in cands:
        if c and Path(c).expanduser().is_file():
            return str(Path(c).expanduser())
    return "docker-buildx"


def settings() -> Settings:
    v = values()
    return Settings(
        temporal_address=v["TEMPORAL_ADDRESS"],
        temporal_namespace=v["TEMPORAL_NAMESPACE"],
        task_queue=v["TEMPORAL_TASK_QUEUE"],
        kube_context=v["KUBE_CONTEXT"],
        temporal_k8s_namespace=v["TEMPORAL_K8S_NAMESPACE"],
        temporal_k8s_service=v["TEMPORAL_K8S_SERVICE"],
        github_org=v["GITHUB_ORG"],
        registry=v["DOCKERHUB_ORG"],
        cloud_builder=v["CLOUD_BUILDER"],
        build_mode=(v["BUILD_MODE"] or "cloud").strip().lower(),
        local_builder=v["LOCAL_BUILDER"] or "doa-local",
        buildx_bin=find_buildx(v["BUILDX_BIN"]),
        git_context=v["GIT_CONTEXT"],
        platform=v["BUILD_PLATFORM"],
        build_memory=v["BUILD_MEMORY"],
        build_cpu_period=v["BUILD_CPU_PERIOD"],
        build_cpu_quota=v["BUILD_CPU_QUOTA"],
        netrc=str(Path(v["BUILD_NETRC"]).expanduser()) if v["BUILD_NETRC"] else "",
        fe_repo_match=tuple(p.strip() for p in v["FE_REPO_MATCH"].split(",") if p.strip()),
        log_dir=Path(v["DOA_LOG_DIR"]).expanduser() if v["DOA_LOG_DIR"] else home() / "logs",
        log_stdout=_truthy(v["DOA_LOG_STDOUT"]),
        api_url=v["DOA_API_URL"].strip(),
        api_listen=v["API_LISTEN"] or "0.0.0.0:8080",
        api_allowed_modes=tuple(m.strip().lower() for m in v["API_ALLOWED_MODES"].split(",") if m.strip())
        or ("cloud",),
        scan_queue=v["TEMPORAL_SCAN_QUEUE"] or "devsecops",
        trivy_bin=v["TRIVY_BIN"] or "trivy",
        trivy_fs_scanners=v["TRIVY_FS_SCANNERS"] or "vuln,secret,misconfig",
        semgrep_bin=v["SEMGREP_BIN"] or "semgrep",
        semgrep_config=v["SEMGREP_CONFIG"] or "p/default",
        scan_dir=Path(v["SCAN_WORK_DIR"]).expanduser() if v["SCAN_WORK_DIR"] else home() / "scans",
        git_ssh_key_file=v["GIT_SSH_KEY_FILE"],
        git_ssh_known_hosts=v["GIT_SSH_KNOWN_HOSTS"],
        report_repo=v["REPORT_REPO"].strip(),
        report_branch=v["REPORT_BRANCH"] or "main",
        report_git_name=v["REPORT_GIT_NAME"] or "doa-devsecops",
        report_git_email=v["REPORT_GIT_EMAIL"] or "doa-devsecops@users.noreply.github.com",
        notif_url=v["NOTIF_URL"].strip(),
        scan_hook=v["SCAN_HOOK"].strip(),
        gitops_map_url=v["GITOPS_MAP_URL"].strip().rstrip("/"),
        gitops_map_collection=v["GITOPS_MAP_COLLECTION"].strip() or "gitops_map",
        gitops_map_ttl=float(v["GITOPS_MAP_TTL"] or 60),
        gitops_org=v["GITOPS_ORG"].strip() or v["GITHUB_ORG"].strip(),
        gitops_dead_repos=tuple(r.strip() for r in v["GITOPS_DEAD_REPOS"].split(",") if r.strip()),
        gitops_write=v["GITOPS_WRITE"].strip().lower() in ("1", "true", "yes", "on"),
        gitops_git_name=v["GITOPS_GIT_NAME"].strip() or "doa-gitops",
        gitops_git_email=v["GITOPS_GIT_EMAIL"].strip() or "doa-gitops@users.noreply.github.com",
        hook_secret="" if "dummy" in v["PIPELINE_HOOK_SECRET"] else v["PIPELINE_HOOK_SECRET"].strip(),
        hook_repos=_csv(v["PIPELINE_HOOK_REPOS"]),
        hook_refs=_csv(v["PIPELINE_HOOK_REFS"]) or ("develop", "staging", "sandbox", "v*"),
        status_pb_url=v["STATUS_PB_URL"].strip().rstrip("/"),
        status_pb_triggers=v["STATUS_PB_TRIGGERS"].strip() or "pipeline_trigger",
        status_pb_stages=v["STATUS_PB_STAGES"].strip() or "pipeline_stage",
        status_pb_identity=v["STATUS_PB_IDENTITY"].strip(),
        status_pb_password=v["STATUS_PB_PASSWORD"],
        status_pb_auth_collection=v["STATUS_PB_AUTH_COLLECTION"].strip() or "_superusers",
    )


def _csv(v: str) -> tuple[str, ...]:
    return tuple(x.strip() for x in v.split(",") if x.strip())


def _truthy(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


# ───────────────────────── tulis ─────────────────────────
def render_env(vals: dict[str, str], *, header: str = "") -> str:
    lines = [header or "# doa — konfigurasi inline. Simpan di ~/.doa/.env (chmod 600). Jangan di-commit.", ""]
    for sec, title in SECTIONS.items():
        lines.append(f"# ── {title} ──")
        for k in (k for k in KEYS if k.section == sec):
            flag = " [wajib]" if k.required else ""
            lines.append(f"# {k.help}{flag}")
            lines.append(f"{k.name}={vals.get(k.name, k.default)}")
        lines.append("")
    return "\n".join(lines)


def write_env(vals: dict[str, str], path: Path | None = None) -> Path:
    p = path or env_file()
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if p.exists():
        bak = p.with_name(f"{p.name}.bak-{time.strftime('%Y%m%d%H%M%S')}")
        shutil.copy2(p, bak)
        bak.chmod(0o600)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(render_env(vals))
    p.chmod(0o600)
    return p


# ───────────────────────── migrasi ─────────────────────────
BQ_ENV = Path("~/.build-q/.env").expanduser()
BQ_MAP = {  # key bq (build-q) → key doa
    "GITHUB_ORG": "GITHUB_ORG",
    "GITHUB_USER": "GITHUB_USER",
    "GITHUB_TOKEN": "GITHUB_TOKEN",
    "DOCKERHUB_ORG": "DOCKERHUB_ORG",
    "DOCKERHUB_USER": "DOCKERHUB_USER",
    "DOCKERHUB_TOKEN": "DOCKERHUB_TOKEN",
    "CLOUD_BUILDER": "CLOUD_BUILDER",
    "BQ_BUILDX_BIN": "BUILDX_BIN",
    "DEFAULT_MEMORY": "BUILD_MEMORY",
    "DEFAULT_CPU_PERIOD": "BUILD_CPU_PERIOD",
    "DEFAULT_CPU_QUOTA": "BUILD_CPU_QUOTA",
}


def _gh(*args: str) -> str:
    try:
        return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def from_bq(path: Path = BQ_ENV, *, use_gh: bool = True) -> tuple[dict[str, str], list[str]]:
    """Petakan ~/.build-q/.env ke key doa. Return (nilai, catatan)."""
    if not path.is_file():
        raise ConfigError(f"file bq tidak ditemukan: {path}")
    src = {k: (v or "") for k, v in dotenv_values(path).items()}
    out = {dk: src[bk] for bk, dk in BQ_MAP.items() if src.get(bk)}
    notes = [f"bq: {len(out)} key dipetakan dari {path}"]
    if not out.get("DOCKERHUB_ORG") and src.get("REGISTRY_URL"):
        out["DOCKERHUB_ORG"] = src["REGISTRY_URL"].rstrip("/").split("/")[-1]
        notes.append("DOCKERHUB_ORG diambil dari REGISTRY_URL")
    bq_buildx = Path("~/.build-q/bin/docker-buildx").expanduser()
    if not out.get("BUILDX_BIN") and bq_buildx.is_file():
        out["BUILDX_BIN"] = str(bq_buildx)
        notes.append("BUILDX_BIN = buildx milik bq")
    gh_cli = src.get("GH_CLI", "").lower() in ("1", "true", "yes", "on")
    if use_gh and (gh_cli or not out.get("GITHUB_TOKEN")):
        tok = _gh("auth", "token")
        if tok:
            out["GITHUB_TOKEN"] = tok
            notes.append("GITHUB_TOKEN dari `gh auth token`" + (" (bq memakai GH_CLI)" if gh_cli else ""))
        if not out.get("GITHUB_USER"):
            user = _gh("api", "user", "-q", ".login")
            if user:
                out["GITHUB_USER"] = user
    return out, notes


def migrate(sources: list[dict[str, str]], extra: dict[str, str] | None = None) -> Path:
    """Gabung: file doa yang ada < sumber (urut) < extra, lalu tulis ke env_file()."""
    merged = read_file()
    for s in sources:
        merged.update({k: v for k, v in s.items() if k in _BY_NAME and v})
    merged.update(extra or {})
    return write_env(merged)


def missing_required(vals: dict[str, str] | None = None, *, client: bool = False, role: str = "build") -> list[str]:
    """Key wajib yang kosong. client=True: mode klien hanya butuh DOA_API_URL + DOA_API_TOKEN.
    role="scan": worker scan tidak memakai Docker Build Cloud, jadi CLOUD_BUILDER tidak wajib."""
    v = vals if vals is not None else values()
    if client:
        return [k for k in CLIENT_REQUIRED if not v.get(k)]
    skip = {"CLOUD_BUILDER"} if role == "scan" else set()
    return [k.name for k in KEYS if k.required and k.name not in skip and not v.get(k.name)]
