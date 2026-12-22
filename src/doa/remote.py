"""Helper HTTP GitHub & Docker Hub (stdlib, sinkron) dan aturan ref → tag/BRANCH.

Token tidak pernah dicetak. Aturan tag & BRANCH sama dengan bq (build-q).
"""
from __future__ import annotations

import fnmatch
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .config import secret

UA = f"doa/{__version__}"
TAG_LIKE = re.compile(r"^v\d")          # sama dengan bq `_TAG_LIKE`
HUB = "https://hub.docker.com"


class HttpError(RuntimeError):
    def __init__(self, status: int, msg: str) -> None:
        super().__init__(f"HTTP {status}: {msg}")
        self.status = status


def _req(url: str, *, headers: dict | None = None, data: dict | None = None,
         method: str | None = None, timeout: int = 30) -> bytes:
    body = json.dumps(data).encode() if data is not None else None
    h = {"User-Agent": UA, **(headers or {})}
    if body is not None:
        h["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        raise HttpError(e.code, e.read()[:200].decode(errors="replace")) from None


# ───────────────────────── aturan ref ─────────────────────────
def ref_id(ref: str, sha: str) -> str:
    """Identitas tag image: tag versi (v*) apa adanya, selain itu short sha."""
    return ref if TAG_LIKE.match(ref) else sha[:7]


def is_fe_repo(repo: str, patterns: tuple[str, ...]) -> bool:
    name = repo.rsplit("/", 1)[-1].lower()
    return any(fnmatch.fnmatch(name, p.lower()) for p in patterns)


def env_from_ref(ref: str, repo: str, fe_patterns: tuple[str, ...] = ("*-fe-*", "*-web-*")) -> str:
    """Nilai build-arg BRANCH dari ref (aturan pipeline Tekton yang dipakai bq)."""
    if not ref:
        return "staging"
    r = ref.lower()
    if r.startswith(("v", "refs/tags/v")):
        return "production"
    if r == "develop" or (r == "development" and is_fe_repo(repo, fe_patterns)):
        return "develop"
    if r in ("staging", "sandbox"):
        return r
    return "staging"


# ───────────────────────── GitHub ─────────────────────────
def full_repo(repo: str, org: str) -> str:
    if "/" in repo:
        return repo
    if not org:
        raise ValueError("repo tanpa org dan GITHUB_ORG kosong")
    return f"{org}/{repo}"


def _gh(path: str, accept: str, *, token_key: str = "GITHUB_TOKEN", method: str | None = None,
        data: dict | None = None) -> bytes:
    return _req("https://api.github.com" + path, headers={
        "Authorization": f"Bearer {secret(token_key)}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }, method=method, data=data)


def gh_json(method: str, path: str, data: dict | None = None, *, token_key: str = "GITHUB_TOKEN"):
    """GitHub REST JSON (GET/POST/PUT/DELETE). Token dipilih lewat nama key, nilainya tidak pernah dicetak."""
    raw = _gh(path, "application/vnd.github+json", token_key=token_key, method=method, data=data)
    return json.loads(raw) if raw.strip() else None


def gh_login() -> str:
    return json.loads(_gh("/user", "application/vnd.github+json"))["login"]


def commit_sha(full: str, ref: str) -> str:
    q = urllib.parse.quote(ref, safe="")
    return _gh(f"/repos/{full}/commits/{q}", "application/vnd.github.sha").decode().strip()


def read_cicd(full: str, ref: str) -> tuple[dict, str]:
    """cicd/cicd.json lalu cicd.json (urutan sama dengan bq). ({}, "") bila tidak ada."""
    q = urllib.parse.quote(ref, safe="")
    for path in ("cicd/cicd.json", "cicd.json"):
        try:
            return json.loads(_gh(f"/repos/{full}/contents/{path}?ref={q}", "application/vnd.github.raw+json")), path
        except HttpError as e:
            if e.status == 404:
                continue
            raise
    return {}, ""


def read_text(full: str, ref: str, path: str) -> str | None:
    """Isi file teks di repo pada ref tertentu; None bila tidak ada."""
    q = urllib.parse.quote(ref, safe="")
    try:
        return _gh(f"/repos/{full}/contents/{urllib.parse.quote(path)}?ref={q}",
                   "application/vnd.github.raw+json").decode(errors="replace")
    except HttpError as e:
        if e.status == 404:
            return None
        raise


# ───────────────────────── Docker Hub ─────────────────────────
def hub_jwt() -> str:
    d = json.loads(_req(f"{HUB}/v2/users/login", method="POST", data={
        "username": secret("DOCKERHUB_USER"), "password": secret("DOCKERHUB_TOKEN")}))
    return d["token"]


def hub_tag(image: str) -> dict | None:
    """Metadata tag dari Docker Hub API, None bila tag tidak ada."""
    name, tag = image.rsplit(":", 1)
    org, repo = name.split("/", 1)
    try:
        return json.loads(_req(f"{HUB}/v2/repositories/{org}/{repo}/tags/{tag}",
                               headers={"Authorization": f"Bearer {hub_jwt()}"}))
    except HttpError as e:
        if e.status == 404:
            return None
        raise
