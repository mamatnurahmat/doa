"""Tipe data input/output workflow & activity (tanpa kredensial)."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class BuildRequest:
    repo: str                       # nama repo (org dari GITHUB_ORG) atau org/repo
    ref: str                        # branch atau tag
    rebuild: bool = False           # paksa build walau tag sudah ada di registry
    platform: str = "linux/amd64"
    build_args: list[str] = field(default_factory=list)
    requested_by: str = ""
    mode: str = "cloud"             # cloud (Docker Build Cloud, default) | local (build di mesin worker)
    scan: bool = False              # setelah build: jalankan DevSecOpsWorkflow (child, async)
    scan_queue: str = ""            # task queue worker scan (diisi service dari TEMPORAL_SCAN_QUEUE)
    deploy: bool = False            # setelah build: update tag di repo GitOps (GitopsWorkflow child, async)


@dataclass
class SourceInfo:
    full_repo: str
    repo: str
    ref: str
    sha: str
    ref_id: str                     # tag versi (v*) atau short sha — aturan bq
    branch_env: str                 # nilai build-arg BRANCH — aturan bq/Tekton
    cicd: dict[str, str]
    cicd_path: str
    image: str                      # <DOCKERHUB_ORG>/<IMAGE>:<ref_id>


@dataclass
class ImageInfo:
    image: str
    exists: bool
    digest: str = ""
    last_pushed: str = ""
    archs: list[str] = field(default_factory=list)


@dataclass
class BuildSpec:
    source: SourceInfo
    platform: str
    build_args: list[str]
    mode: str = "cloud"


@dataclass
class BuildOutput:
    image: str
    duration_s: float
    log_path: str
    log_lines: int
    argv: str                       # perintah buildx (nilai kredensial tidak ada di argv)
    security: dict = field(default_factory=dict)   # pre-flight Dockerfile + pemeriksaan image setelah push


@dataclass
class VerifyRequest:
    image: str
    pushed_after: str               # ISO-8601; image wajib di-push setelah waktu ini


@dataclass
class RefCheck:
    full_repo: str
    ref: str


@dataclass
class BuildResult:
    status: str                     # built | skipped-exists
    image: str
    sha: str
    before: ImageInfo | None = None
    after: ImageInfo | None = None
    build: BuildOutput | None = None
    ref_moved: bool = False         # ref bergeser selama build (konteks build memakai ref, sama dengan bq)
    scan_workflow_id: str = ""      # DevSecOpsWorkflow yang dipicu (--scan); kosong bila tidak diminta
    gitops_workflow_id: str = ""    # GitopsWorkflow yang dipicu (--deploy); kosong bila tidak diminta


# ───────────────────────── DevSecOps ─────────────────────────
SCANNERS = ("trivy-fs", "trivy-image", "semgrep")


@dataclass
class ScanRequest:
    repo: str
    ref: str
    scanners: list[str] = field(default_factory=lambda: list(SCANNERS))
    fail_on: str = ""               # "" (report-only, default) | CRITICAL | HIGH
    force: bool = False             # scan juga master/main (default dilewati, sama dengan pipeline)
    requested_by: str = ""


@dataclass
class ScanTarget:
    source: SourceInfo
    env: str                        # develop | staging | sandbox | production (aturan pipeline devsecops)
    tag: str
    image: str
    report_path: str                # <repo>/<env> di repo laporan
    skip: str = ""                  # alasan dilewati ("" = scan)
    scanners: list[str] = field(default_factory=lambda: list(SCANNERS))
    workdir: str = ""               # folder hasil JSON di worker scan


@dataclass
class ScanPart:
    name: str                       # trivy-fs | trivy-image | semgrep
    ok: bool
    counts: dict[str, int] = field(default_factory=dict)
    note: str = ""


@dataclass
class ScanReport:
    report_url: str = ""
    committed: bool = False
    notified: bool = False
    hook: str = ""                  # ok | gagal: … | "" (tidak ada hook)
    note: str = ""


@dataclass
class ScanResult:
    status: str                     # scanned | skipped
    image: str
    sha: str
    env: str = ""
    summary: dict = field(default_factory=dict)
    parts: list[ScanPart] = field(default_factory=list)
    report: ScanReport | None = None
    gate: dict = field(default_factory=dict)


@dataclass
class PublishRequest:
    target: ScanTarget
    parts: list[ScanPart]
    workflow_id: str


# ───────────────────────── GitOps ─────────────────────────
@dataclass
class GitopsRequest:
    repo: str
    ref: str
    tag: str = ""                   # kosong = aturan tag `doa build` (v* apa adanya, branch → sha7)
    allow_downgrade: bool = False
    requested_by: str = ""
    trigger: str = ""               # workflow id pemicu (mis. build --deploy)


@dataclass
class GitopsResult:
    status: str                     # pushed | pr-created | pr-exists | no-change | (masalah: lihat gitops.PROBLEM)
    repo: str
    ref: str
    image: str
    sha: str = ""
    message: str = ""
    target: dict | None = None
    current: list[str] = field(default_factory=list)
    file_url: str = ""
    diff: str = ""
    warnings: list[str] = field(default_factory=list)
    image_ready: bool | None = None
    commit: str = ""                # sha commit yang dibuat doa
    commit_url: str = ""
    branch: str = ""                # branch PR yang dibuat doa
    pr: dict | None = None          # {number, url, title} PR baru atau PR yang sudah ada


# ───────────────────────── Pipeline end-to-end ─────────────────────────
# Stage sama dengan pipeline CI/CD yang ada (nama & urutan): checkout → build → push → scan → gitops.
PIPELINE_STAGES = (("checkout", "ci"), ("build", "ci"), ("push", "ci"), ("scan", "ci"), ("gitops", "cd"))
PIPELINE_SOURCES = ("manual", "api", "hook", "retry", "relay")


@dataclass
class PipelineRequest:
    repo: str
    ref: str
    scan: bool = True               # DevSecOps scan (child, paralel dengan gitops; non-fatal tanpa fail_on)
    deploy: bool = True             # stage gitops: tulis (GITOPS_WRITE=true) atau hanya rencana
    fail_on: str = ""               # gerbang scan: "" | CRITICAL | HIGH (scan ditunggu sebelum gitops)
    force_scan: bool = False        # scan juga main/master (default dilewati, sama dengan pipeline)
    rebuild: bool = False
    mode: str = "cloud"
    platform: str = "linux/amd64"
    build_args: list[str] = field(default_factory=list)
    expect_sha: str = ""            # sha dari pemicu (webhook/CI); beda dengan hasil resolve → peringatan
    source: str = "manual"          # manual | api | hook | retry | relay
    requested_by: str = ""
    # info commit dari pemicu (relay/webhook), hanya untuk catatan status
    author: str = ""
    commit_msg: str = ""
    delivery_id: str = ""
    # asal pemicu sebelum saklar engine (relay): manual (user devops-app) | action (CI) | webhook (push);
    # hanya untuk label `source` di catatan status, tidak mengubah jalannya pipeline
    origin: str = ""
    # diisi service di sisi server, bukan oleh klien
    gitops_write: bool = False      # False → stage gitops hanya menyusun rencana (dry-run), tanpa menulis
    scan_queue: str = ""
    skip: list[str] = field(default_factory=list)   # stage yang dilewati (retry: scan yang sudah sukses)
    mirror: bool = False            # STATUS_PB_URL diisi → status pipeline dicatat ke PocketBase (best-effort)


@dataclass
class MirrorUpdate:
    """Potongan status PipelineWorkflow untuk dicatat ke PocketBase (activity `mirror_pipeline`)."""
    workflow_id: str
    repo: str                       # nama repo pendek
    ref: str
    sha: str
    status: str                     # running | succeeded | failed | cancelled
    source: str = "manual"
    requested_by: str = ""
    author: str = ""
    commit_msg: str = ""
    delivery_id: str = ""
    error: str = ""
    started: str = ""               # ISO waktu mulai workflow
    stages: list[dict] = field(default_factory=list)       # hanya stage yang berubah sejak catatan terakhir
    trigger_id: str = ""            # id record dari catatan sebelumnya (hemat pencarian)
    stage_ids: dict[str, str] = field(default_factory=dict)


@dataclass
class MirrorResult:
    ok: bool
    trigger_id: str = ""
    stage_ids: dict[str, str] = field(default_factory=dict)
    error: str = ""


@dataclass
class PipelineResult:
    status: str                     # succeeded
    repo: str
    ref: str
    sha: str
    image: str
    stages: list[dict] = field(default_factory=list)
    build_workflow_id: str = ""
    scan_child_id: str = ""         # bukan *_workflow_id: `doa follow` tidak merangkai ulang child yang sudah selesai
    gitops_child_id: str = ""
    deploy_mode: str = ""           # write | plan | off
    warnings: list[str] = field(default_factory=list)
