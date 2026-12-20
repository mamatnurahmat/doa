"""Mode aman build: kredensial tidak pernah dikirim sebagai build-arg.

Nilai build-arg ikut tersimpan di metadata image yang di-push ke registry:
- history image (`RUN |2 GITHUB_TOKEN=… /bin/sh -c …`) bila ARG dipakai di stage akhir;
- provenance attestation `mode=max` (semua build-arg, termasuk yang hanya dipakai stage builder).

Karena itu kredensial hanya dikirim sebagai BuildKit secret (`--secret id=github_token`), yang dibaca
Dockerfile lewat `RUN --mount=type=secret,id=github_token` dan tidak masuk layer, history, maupun
provenance. Modul ini berisi pemeriksaan murni (tanpa jaringan) yang dipakai validasi request,
pre-flight Dockerfile sebelum build, dan pemeriksaan image setelah push.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

# Nama variabel yang dianggap kredensial: token, password, secret, key, serta pasangan user git/registry.
CRED_NAME_RE = re.compile(
    r"(TOKEN|PASSW(OR)?D|SECRET|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIAL"
    r"|(^|_)PASS($|_)|(^|_)AUTH($|_)"
    r"|^(GITHUB|GIT|GITLAB|BITBUCKET|DOCKERHUB|DOCKER|NPM|REGISTRY)_?USER(NAME)?$)",
    re.IGNORECASE,
)
SECRET_MOUNT_RE = re.compile(r"--mount=\S*type=secret", re.IGNORECASE)
_ARG_RE = re.compile(r"^\s*ARG\s+(.+)$", re.IGNORECASE)

MIGRATION_HINT = """\
Mode aman: doa tidak mengirim kredensial sebagai build-arg (nilainya tersimpan di registry).
Kredensial tersedia sebagai BuildKit secret: github_user, github_token (juga netrc bila BUILD_NETRC diisi).
Ganti pola ARG di Dockerfile, contoh:

  # hapus:  ARG GITHUB_USER / ARG GITHUB_TOKEN
  # hapus:  RUN echo "machine github.com login ${GITHUB_USER} password ${GITHUB_TOKEN}" > ~/.netrc
  RUN --mount=type=secret,id=github_user,required=true \\
      --mount=type=secret,id=github_token,required=true \\
      printf 'machine github.com login %s password %s\\n' \\
        "$(cat /run/secrets/github_user)" "$(cat /run/secrets/github_token)" > ~/.netrc

Taruh di stage builder (multi-stage) agar ~/.netrc tidak ikut ke image akhir."""


def is_credential_name(name: str) -> bool:
    return bool(CRED_NAME_RE.search(name or ""))


def credential_build_args(build_args) -> list[str]:
    """Nama build-arg (KEY dari KEY=VALUE atau KEY saja) yang terlihat seperti kredensial."""
    out = []
    for a in build_args or []:
        key = str(a).split("=", 1)[0].strip()
        if is_credential_name(key):
            out.append(key)
    return out


# ───────────────────────── pre-flight Dockerfile ─────────────────────────
@dataclass
class DockerfileScan:
    cred_args: list[str] = field(default_factory=list)   # ARG kredensial yang dideklarasikan
    used: list[str] = field(default_factory=list)        # ARG kredensial yang dirujuk ($X / ${X})
    secret_mount: bool = False                            # ada RUN --mount=type=secret

    @property
    def blocked(self) -> bool:
        """Dockerfile bergantung pada build-arg kredensial dan belum memakai BuildKit secret."""
        return bool(self.used) and not self.secret_mount

    def summary(self) -> str:
        if not self.cred_args:
            return "Dockerfile tanpa ARG kredensial"
        names = ", ".join(self.used or self.cred_args)
        if self.blocked:
            return (f"Dockerfile memakai ARG {names} tanpa BuildKit secret; mode aman tidak mengirim "
                    "kredensial sebagai build-arg. Ganti dengan RUN --mount=type=secret,id=github_token "
                    "(lihat docs/SECURITY.md)")
        if self.used:
            return f"ARG {names} dirujuk tetapi akan kosong (tidak dikirim); kredensial lewat BuildKit secret"
        return f"ARG {names} dideklarasikan tetapi tidak dipakai; aman, sebaiknya dihapus"


def _logical_lines(text: str) -> list[str]:
    lines, buf = [], ""
    for raw in text.splitlines():
        s = raw.rstrip()
        if not buf and s.lstrip().startswith("#"):
            continue
        if s.endswith("\\"):
            buf += s[:-1] + " "
            continue
        lines.append(buf + s)
        buf = ""
    if buf:
        lines.append(buf)
    return lines


def scan_dockerfile(text: str) -> DockerfileScan:
    lines = _logical_lines(text or "")
    declared: list[str] = []
    body = []
    for line in lines:
        m = _ARG_RE.match(line)
        if not m:
            body.append(line)
            continue
        for tok in m.group(1).split():
            name = tok.split("=", 1)[0]
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and is_credential_name(name) and name not in declared:
                declared.append(name)
    rest = "\n".join(body)
    used = [n for n in declared if re.search(r"\$\{?" + re.escape(n) + r"(?![A-Za-z0-9_])", rest)]
    return DockerfileScan(cred_args=declared, used=used, secret_mount=bool(SECRET_MOUNT_RE.search(rest)))


# ───────────────────────── pemeriksaan image setelah push ─────────────────────────
def provenance_mode(prov_json: str) -> str:
    """'max', 'min', atau 'none' dari output `imagetools inspect --format '{{json .Provenance}}'`."""
    s = (prov_json or "").strip()
    if s in ("", "{}", "null"):
        return "none"
    return "max" if '"layers"' in s else "min"


def provenance_credential_args(prov_json: str) -> list[str]:
    """Nama build-arg kredensial yang tercatat di provenance (hanya nama, nilai tidak dibaca)."""
    try:
        data = json.loads(prov_json or "{}")
    except ValueError:
        return []
    names: set[str] = set()

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if isinstance(k, str) and k.startswith("build-arg:") and is_credential_name(k[10:]):
                    names.add(k[10:])
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return sorted(names)


def leaked_in(blobs: dict[str, str], secrets: list[str]) -> list[str]:
    """Label blob (mis. 'history', 'provenance') yang memuat salah satu nilai rahasia. Nilai tidak dikembalikan."""
    vals = [s for s in secrets if s and len(s) >= 8]
    return [label for label, blob in blobs.items() if any(v in (blob or "") for v in vals)]
