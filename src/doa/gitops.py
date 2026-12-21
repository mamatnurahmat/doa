"""GitOps: resolve lokasi manifest deploy + rencana update tag image (F1: read-only).

Sumber kebenaran lokasi = collection PocketBase (GITOPS_MAP_URL + GITOPS_MAP_COLLECTION) berisi baris
`src_repo, src_ref → dest_gitops_repo, dest_gitops_branch, dest_yaml_path, update_mode`. Aturannya setara
layanan GitOps lama yang membaca collection yang sama:

- kunci `src_ref`: develop/development → develop; staging; sandbox; tag `v*` → `vX.Y.Z`, `v*-sls` → `vX.Y.Z-sls`;
- lebih dari satu baris untuk satu kunci: utamakan `repo_matched=true`, lalu `dest_yaml_path` terurut;
- `update_mode=pr` atau branch tujuan main/master → Pull Request; selain itu push langsung ke branch;
- tag di manifest: `image: <org>/<nama>:<tag>` (deployment) atau `newTag` di blok `images:` (kustomize).

Modul ini tidak pernah menulis ke repo GitOps. Penulisan (push/PR) adalah fase berikutnya dan tidak pernah
me-merge PR.
"""
from __future__ import annotations

import difflib
import json
import re
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from . import remote
from .config import ConfigError, Settings

TAG_RE = r"[A-Za-z0-9_.\-]+"
DIRECT_BRANCHES_PR = ("main", "master")


# ───────────────────────── kunci ref ─────────────────────────
def normalize_ref(ref: str) -> str | None:
    """Branch/tag aktual → kunci `src_ref` di collection mapping (None = tidak dipetakan)."""
    r = (ref or "").strip()
    if not r:
        return None
    low = r.lower()
    if low in ("develop", "development"):
        return "develop"
    if low in ("staging", "sandbox"):
        return low
    if re.match(r"^v\d", r):
        return "vX.Y.Z-sls" if low.endswith("-sls") else "vX.Y.Z"
    return None


@dataclass
class Target:
    src_repo: str
    src_ref: str                     # kunci ter-normalisasi
    gitops_repo: str
    branch: str
    path: str
    namespace: str
    infra: str                       # cce | k8s | …
    env: str
    mode: str                        # pr | direct
    source: str                      # pb:<collection>
    candidates: int = 1              # jumlah baris untuk kunci ini (>1 = dipilih deterministik)


def choose(rows: list[dict], repo: str, key: str, collection: str) -> Target | None:
    """Pilih satu target dari baris mapping (pure; sama dengan urutan layanan GitOps lama)."""
    usable = [r for r in rows if r.get("enabled", True)
              and (r.get("src_repo") or "").strip() == repo and (r.get("src_ref") or "").strip() == key
              and (r.get("dest_yaml_path") or "").strip()]
    if not usable:
        return None
    c = sorted(usable, key=lambda r: (not bool(r.get("repo_matched")), r.get("dest_yaml_path") or ""))[0]
    branch = (c.get("dest_gitops_branch") or "main").strip()
    pr = (c.get("update_mode") or "").strip() == "pr" or branch in DIRECT_BRANCHES_PR
    return Target(
        src_repo=repo, src_ref=key, gitops_repo=(c.get("dest_gitops_repo") or "").strip(), branch=branch,
        path=(c.get("dest_yaml_path") or "").strip().lstrip("/"),
        namespace=(c.get("dest_namespace") or "").strip(), infra=(c.get("dest_infra") or "cce").strip(),
        env=(c.get("env") or ("production" if branch == "main" else branch)).strip(),
        mode="pr" if pr else "direct", source=f"pb:{collection}", candidates=len(usable))


# ───────────────────────── collection mapping (cache) ─────────────────────────
class MapStore:
    """Cache baris mapping di memori (TTL), stale-while-error seperti layanan lama."""

    def __init__(self, url: str, collection: str, ttl: float = 60.0,
                 fetch: Callable[[str], bytes] | None = None) -> None:
        self.url, self.collection, self.ttl = url.rstrip("/"), collection, ttl
        self._fetch = fetch or (lambda u: remote._req(u, headers={"Accept": "application/json"}, timeout=15))
        self._lock = threading.Lock()
        self._rows: list[dict] = []
        self._by_key: dict[tuple[str, str], list[dict]] = {}
        self.loaded_at = 0.0
        self.last_error = ""

    def _fetch_all(self) -> list[dict]:
        items: list[dict] = []
        page = 1
        while True:
            q = urllib.parse.urlencode({"page": page, "perPage": 500, "filter": "enabled=true", "skipTotal": 0})
            data = json.loads(self._fetch(
                f"{self.url}/api/collections/{urllib.parse.quote(self.collection, safe='')}/records?{q}"))
            batch = data.get("items") or []
            items.extend(batch)
            if page >= int(data.get("totalPages") or 1) or not batch:
                return items
            page += 1

    def rows(self, force: bool = False) -> list[dict]:
        if not self.url:
            raise ConfigError("GITOPS_MAP_URL kosong: isi URL dasar API PocketBase yang memuat collection mapping")
        with self._lock:
            if force or not self.loaded_at or time.time() - self.loaded_at >= self.ttl:
                try:
                    rows = self._fetch_all()
                    by_key: dict[tuple[str, str], list[dict]] = {}
                    for r in rows:
                        k = ((r.get("src_repo") or "").strip(), (r.get("src_ref") or "").strip())
                        by_key.setdefault(k, []).append(r)
                    self._rows, self._by_key, self.loaded_at, self.last_error = rows, by_key, time.time(), ""
                except Exception as e:  # noqa: BLE001 — stale-while-error
                    self.last_error = str(e)[:200]
                    if not self.loaded_at:
                        raise
            return self._rows

    def lookup(self, repo: str, ref: str) -> Target | None:
        key = normalize_ref(ref)
        if not key or not repo:
            return None
        self.rows()
        return choose(self._by_key.get((repo.strip(), key), []), repo.strip(), key, self.collection)

    def status(self) -> dict:
        return {"collection": self.collection, "url": self.url, "ttl_s": self.ttl, "rows": len(self._rows),
                "keys": len(self._by_key), "loaded_at": self.loaded_at or None, "last_error": self.last_error}


_STORES: dict[tuple[str, str], MapStore] = {}
_STORES_LOCK = threading.Lock()


def store_for(s: Settings) -> MapStore:
    k = (s.gitops_map_url, s.gitops_map_collection)
    with _STORES_LOCK:
        if k not in _STORES:
            _STORES[k] = MapStore(s.gitops_map_url, s.gitops_map_collection, s.gitops_map_ttl)
        return _STORES[k]


# ───────────────────────── manifest ─────────────────────────
def current_tags(content: str, image: str) -> list[str]:
    """Tag `image: <image>:<tag>` (deployment) dan `newTag` kustomize untuk image itu, urut kemunculan."""
    tags = re.findall(rf"image:\s*[\"']?{re.escape(image)}:({TAG_RE})", content)
    tags += re.findall(rf"- name:\s*{re.escape(image)}\s*\n\s+newName:[^\n]*\n\s+newTag:\s*[\"']?({TAG_RE})",
                       content)
    return tags


def apply_update(content: str, image: str, tag: str) -> tuple[str, bool]:
    """Ganti tag image di manifest. Return (konten baru, ada pola yang cocok).

    Deployment: `image: <image>:<tag>`; kustomize: `newTag` di blok `images:` untuk `- name: <image>`.
    """
    new, n1 = re.subn(rf"(image:\s*[\"']?{re.escape(image)}):{TAG_RE}", rf"\g<1>:{tag}", content)
    new, n2 = re.subn(rf"(- name:\s*{re.escape(image)}\s*\n\s+newName:[^\n]*\n\s+newTag:\s*[\"']?){TAG_RE}",
                      rf"\g<1>{tag}", new)
    return new, (n1 + n2) > 0


SEMVER_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(.*)$")


def is_downgrade(current: list[str], tag: str) -> str:
    """Tag saat ini yang LEBIH BARU dari `tag` (semver vX.Y.Z dengan akhiran sama, mis. -sls); "" bila bukan
    downgrade. Tag non-semver (sha7 build branch) tidak dibandingkan."""
    m = SEMVER_RE.match(tag)
    if not m:
        return ""
    new = (tuple(int(x) for x in m.groups()[:3]), m.group(4))
    for cur in current:
        c = SEMVER_RE.match(cur)
        if c and c.group(4) == new[1] and tuple(int(x) for x in c.groups()[:3]) > new[0]:
            return cur
    return ""


def unified_diff(old: str, new: str, path: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                        fromfile=f"a/{path}", tofile=f"b/{path}", n=1))


def pr_head_re(image: str, tag: str) -> re.Pattern:
    """Head branch PR update (`…update-<nama-image>-<tag>[-…]`), batas token eksplisit (v2.5.4 ≠ v2.5.40)."""
    short = image.split("/")[-1]
    return re.compile(rf"(^|/)update-{re.escape(short)}-{re.escape(tag)}(-|$)")


def find_open_pr(full_repo: str, path: str, image: str, tag: str,
                 gh: Callable[[str], Any] | None = None) -> dict | None:
    """PR open di repo GitOps yang sudah meng-update `path` ke tag yang sama (cegah PR duplikat)."""
    gh = gh or (lambda p: json.loads(remote._gh(p, "application/vnd.github+json")))
    head_re = pr_head_re(image, tag)
    for pr in gh(f"/repos/{full_repo}/pulls?state=open&per_page=100"):
        if not head_re.search(((pr.get("head") or {}).get("ref")) or ""):
            continue
        files = gh(f"/repos/{full_repo}/pulls/{pr.get('number')}/files?per_page=100")
        if any((f.get("filename") or "") == path for f in files):
            return {"number": pr.get("number"), "url": pr.get("html_url"), "title": pr.get("title")}
    return None


# ───────────────────────── rencana (dry-run) ─────────────────────────
@dataclass
class Plan:
    status: str          # would-push | would-pr | pr-exists | no-change | no-route | dead-repo | not-found |
    #                      no-match | image-missing | downgrade
    repo: str
    ref: str
    image: str           # <registry>/<nama>:<tag>
    target: dict | None = None
    current: list[str] = field(default_factory=list)
    image_ready: bool | None = None
    open_pr: dict | None = None
    diff: str = ""
    file_url: str = ""
    message: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def plan(s: Settings, repo: str, ref: str, image: str, *, store: MapStore | None = None,
         read: Callable[[str, str, str], str | None] = remote.read_text,
         hub: Callable[[str], dict | None] = remote.hub_tag,
         open_pr: Callable[..., dict | None] = find_open_pr, check_image: bool = True,
         allow_downgrade: bool = False) -> Plan:
    """Rencana update tanpa efek samping: resolve → baca manifest → cek image → diff → cek PR duplikat."""
    name, tag = image.rsplit(":", 1)
    p = Plan(status="no-route", repo=repo, ref=ref, image=image)
    t = (store or store_for(s)).lookup(repo, ref)
    if t is None:
        key = normalize_ref(ref)
        p.message = (f"tidak ada mapping untuk ({repo}, {key})" if key else
                     f"ref '{ref}' tidak dipetakan (hanya develop/development, staging, sandbox, tag v*)")
        return p
    p.target = asdict(t)
    if t.gitops_repo in s.gitops_dead_repos or not t.gitops_repo:
        p.status, p.message = "dead-repo", f"repo GitOps '{t.gitops_repo}' dilarang dipakai (GITOPS_DEAD_REPOS)"
        return p
    full = f"{s.gitops_org}/{t.gitops_repo}"
    p.file_url = f"https://github.com/{full}/blob/{t.branch}/{t.path}"
    content = read(full, t.branch, t.path)
    if content is None:
        p.status, p.message = "not-found", f"{t.path} tidak ada di {full}@{t.branch}"
        return p
    p.current = current_tags(content, name)
    new, matched = apply_update(content, name, tag)
    if not matched:
        p.status, p.message = "no-match", f"tidak ada `image: {name}:<tag>` di {t.path}"
        return p
    if check_image:
        try:
            p.image_ready = hub(image) is not None
        except ConfigError:     # mis. doa-api tanpa kredensial registry (hanya worker yang memegangnya)
            p.warnings.append("image tidak dicek: kredensial registry tidak tersedia di server ini")
        if p.image_ready is False:
            p.status, p.message = "image-missing", f"{image} belum ada di registry (build dulu)"
            return p
    if new == content:
        p.status, p.message = "no-change", f"{t.path} sudah memakai tag {tag}"
        return p
    p.diff = unified_diff(content, new, t.path)
    newer = is_downgrade(p.current, tag)
    if newer and not allow_downgrade:
        p.status, p.message = "downgrade", (f"{t.path} sudah memakai {newer} (lebih baru dari {tag}); "
                                            "ditolak kecuali --allow-downgrade")
        return p
    if t.mode == "pr":
        found = open_pr(full, t.path, name, tag)
        if found:
            p.open_pr = found
            p.status, p.message = "pr-exists", f"PR #{found['number']} sudah meng-update {t.path} ke {tag}"
            return p
        p.status, p.message = "would-pr", f"akan membuat PR ke {full}@{t.branch}"
    else:
        p.status, p.message = "would-push", f"akan push langsung ke {full}@{t.branch}"
    return p


# ───────────────────────── operasi tingkat atas (CLI direct / API) ─────────────────────────
class GitopsRequestError(ValueError):
    """Input tidak valid (API → 400)."""


def validate(repo: str, ref: str, tag: str = "") -> None:
    from .service import REF_RE, REPO_RE

    if not REPO_RE.match(repo or ""):
        raise GitopsRequestError("repo tidak valid")
    if ".." in (ref or "") or not REF_RE.match(ref or ""):
        raise GitopsRequestError("ref tidak valid")
    if tag and not re.fullmatch(TAG_RE, tag):
        raise GitopsRequestError("tag tidak valid")


def route(s: Settings, repo: str, ref: str) -> dict:
    """Resolve lokasi manifest tanpa efek samping (setara dry-run route layanan lama)."""
    validate(repo, ref)
    short = repo.split("/")[-1]
    st = store_for(s)
    st.rows()
    t = st.lookup(short, ref)
    return {"repo": short, "ref": ref, "key": normalize_ref(ref), "target": asdict(t) if t else None,
            "map": st.status()}


def dry_run(s: Settings, repo: str, ref: str, tag: str = "", allow_downgrade: bool = False) -> dict:
    """Rencana update untuk image yang akan/telah dibangun `doa build REPO REF` (tag = aturan build, atau --tag)."""
    from .activities import resolve_source_sync
    from .models import BuildRequest

    validate(repo, ref, tag)
    src = resolve_source_sync(BuildRequest(repo=repo, ref=ref))
    image = src.image if not tag else f"{src.image.rsplit(':', 1)[0]}:{tag}"
    d = plan(s, src.repo, ref, image, allow_downgrade=allow_downgrade).to_dict()
    d["sha"] = src.sha
    return d
