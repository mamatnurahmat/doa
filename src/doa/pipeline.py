"""Pipeline end-to-end (native Temporal): helper murni tanpa SDK Temporal.

`PipelineWorkflow` (workflows.py) menjalankan checkout → build → push → scan → gitops dengan child workflow
yang sudah ada (BuildWorkflow, DevSecOpsWorkflow, GitopsWorkflow). Status tersimpan di Temporal; tidak
membaca/menulis pipeline lama (Tekton, webhook-trigger, PocketBase pipeline_*).

Modul ini memuat: id workflow, stage awal, ringkasan, serta verifikasi & parsing webhook GitHub
(`POST /v1/hooks/github`, nonaktif selama PIPELINE_HOOK_SECRET kosong).
"""
from __future__ import annotations

import fnmatch
import hashlib
import hmac
import re

from .models import PIPELINE_STAGES

SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
STAGE_ICON = {"succeeded": "✔", "failed": "✖", "skipped": "⏭", "running": "▶", "pending": "·", "cancelled": "⊘"}


def ref_slug(ref: str) -> str:
    return SLUG_RE.sub("-", ref).strip("-")[:60] or "ref"


def pipeline_id(repo: str, ref: str, ref_id: str) -> str:
    """Satu id per (repo, ref, commit): tag → `pipe-<repo>-<tag>`, branch → `pipe-<repo>-<branch>-<sha7>`."""
    slug = ref_slug(ref)
    return f"pipe-{repo}-{ref_id}" if slug == ref_id else f"pipe-{repo}-{slug}-{ref_id}"


def initial_stages() -> list[dict]:
    return [{"stage": name, "phase": phase, "seq": i + 1, "status": "pending", "started": "", "ended": "",
             "note": "", "workflow_id": "", "meta": {}} for i, (name, phase) in enumerate(PIPELINE_STAGES)]


def summary(stages: list[dict]) -> str:
    """`checkout:succeeded build:skipped …` → ringkas untuk memo/list."""
    short = {"succeeded": "ok", "failed": "fail", "skipped": "skip", "running": "run", "pending": "-",
             "cancelled": "cancel"}
    return " ".join(f"{s['stage']}:{short.get(s['status'], s['status'])}" for s in stages)


def retry_skip(stages: list[dict] | None) -> list[str]:
    """Stage yang tidak perlu diulang. Build/push/gitops idempoten (image ada → dilewati, PR ada →
    pr-exists), jadi hanya scan yang sudah sukses yang dilewati agar tidak memindai ulang."""
    return [s["stage"] for s in stages or [] if s["stage"] == "scan" and s["status"] == "succeeded"]


# ───────────────────────── webhook GitHub ─────────────────────────
class HookIgnored(Exception):
    """Event valid tapi tidak memicu pipeline (alasan di pesan)."""


def verify_signature(secret: str, body: bytes, header: str) -> bool:
    """X-Hub-Signature-256 = sha256=<hex HMAC body> (constant-time)."""
    if not secret or not header.startswith("sha256="):
        return False
    want = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, header[7:].strip())


def _match(value: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(value, p) for p in patterns)


def parse_push(event: str, payload: dict, *, org: str, repos: tuple[str, ...], refs: tuple[str, ...]) -> dict:
    """Event `push` → {repo, ref, sha, pusher}. Event lain / ref di luar pola / repo di luar allow-list →
    HookIgnored. Allow-list repo kosong = tidak ada repo yang dipicu (aman secara default)."""
    if event == "ping":
        raise HookIgnored("ping")
    if event != "push":
        raise HookIgnored(f"event {event or '-'} tidak dipakai (hanya push)")
    if payload.get("deleted"):
        raise HookIgnored("push menghapus ref")
    full = str((payload.get("repository") or {}).get("full_name") or "")
    owner, _, repo = full.partition("/")
    if not repo or (org and owner.lower() != org.lower()):
        raise HookIgnored(f"repo {full or '-'} bukan milik org {org}")
    if not _match(repo, repos):
        raise HookIgnored(f"repo {repo} tidak ada di PIPELINE_HOOK_REPOS")
    raw = str(payload.get("ref") or "")
    if raw.startswith("refs/heads/"):
        ref = raw[len("refs/heads/"):]
    elif raw.startswith("refs/tags/"):
        ref = raw[len("refs/tags/"):]
    else:
        raise HookIgnored(f"ref {raw or '-'} tidak dikenal")
    if not _match(ref, refs):
        raise HookIgnored(f"ref {ref} di luar PIPELINE_HOOK_REFS")
    sha = str(payload.get("after") or "").lower()
    if not SHA_RE.match(sha):
        raise HookIgnored("sha commit tidak valid")
    pusher = str((payload.get("pusher") or {}).get("name") or (payload.get("sender") or {}).get("login") or "")
    return {"repo": repo, "ref": ref, "sha": sha, "pusher": re.sub(r"[^A-Za-z0-9._@-]", "", pusher)[:40]}
