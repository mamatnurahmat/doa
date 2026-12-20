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
