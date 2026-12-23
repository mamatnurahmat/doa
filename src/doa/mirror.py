"""Catatan status PipelineWorkflow ke PocketBase (opsional, best-effort).

Bila STATUS_PB_URL diisi, PipelineWorkflow memanggil activity `mirror_pipeline` setiap stage berubah. Activity
menulis satu record per pipeline ke collection STATUS_PB_TRIGGERS (dedup_key `doa:<workflow id>`,
pipelinerun_name = workflow id) dan satu record per stage ke STATUS_PB_STAGES (kunci pipelinerun_name + stage).
Dengan begitu dashboard yang sudah membaca kedua collection itu bisa menampilkan pipeline doa di samping
pipeline lain, dan membedakannya lewat dedup_key `doa:` / stage `source = doa`.

Catatan ini hanya tulis: Temporal tetap sumber kebenaran. Activity tidak pernah melempar error; PocketBase
lambat atau mati hanya membuat catatan tertinggal, pipeline tetap jalan.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime

from temporalio import activity

from . import remote
from .config import Settings, settings
from .models import MirrorResult, MirrorUpdate

ENGINE = "doa"
DEDUP_PREFIX = "doa:"
# status workflow → status record pipeline
TRIGGER_STATUS = {"running": "running", "succeeded": "succeeded", "failed": "failed", "cancelled": "failed"}
# status stage doa → status record stage (collection stage tidak punya "cancelled")
STAGE_STATUS = {"pending": "pending", "running": "running", "succeeded": "succeeded", "failed": "failed",
                "skipped": "skipped", "cancelled": "failed"}
# sumber pemicu doa → nilai source record pipeline (webhook | action | manual)
# source doa → pilihan `source` di pipeline_trigger (webhook | action | manual). `relay` tanpa origin = push
# GitHub lewat incoming-webhook; origin dari saklar webhook-trigger (manual/action/webhook) dipakai apa adanya.
TRIGGER_SOURCE = {"relay": "webhook", "hook": "webhook", "webhook": "webhook", "action": "action", "manual": "manual"}

Http = Callable[..., bytes]


def dedup_key(workflow_id: str) -> str:
    return DEDUP_PREFIX + workflow_id


def pb_time(iso: str) -> str:
    """ISO 8601 → format tanggal PocketBase (`2006-01-02 15:04:05.000Z`, UTC); kosong/tak valid → ""."""
    if not iso:
        return ""
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    t = t.astimezone(UTC)
    return t.strftime("%Y-%m-%d %H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _duration(started: str, ended: str) -> int:
    """Detik bulat (field durasi PocketBase hanya menerima bilangan bulat)."""
    try:
        a = datetime.fromisoformat(started)
        b = datetime.fromisoformat(ended)
    except ValueError:
        return 0
    return max(0, int((b - a).total_seconds() + 0.5))


def trigger_fields(u: MirrorUpdate, now: str) -> dict:
    status = TRIGGER_STATUS.get(u.status, "running")
    error = u.error or ("dibatalkan" if u.status == "cancelled" else "")
    return {
        "repo": u.repo[:200], "ref": u.ref[:200], "sha": u.sha[:7], "dedup_key": dedup_key(u.workflow_id)[:250],
        "source": TRIGGER_SOURCE.get(u.source, "manual"), "status": status,
        "pipelinerun_name": u.workflow_id[:200], "delivery_id": u.delivery_id[:100],
        "author": (u.author or u.requested_by)[:200], "commit_msg": u.commit_msg[:500],
        "error_message": error[:2000], "triggered_at": pb_time(u.started) or now, "updated_at": now,
    }


def stage_fields(u: MirrorUpdate, st: dict) -> dict:
    meta = {k: v for k, v in (st.get("meta") or {}).items() if v not in (None, "")}
    meta["engine"] = ENGINE
    if st.get("workflow_id"):
        meta["workflow_id"] = st["workflow_id"]
    if st.get("status") == "cancelled":
        meta["cancelled"] = True
    started, ended = st.get("started") or "", st.get("ended") or ""
    note = st.get("note") or ("dibatalkan" if st.get("status") == "cancelled" else "")
    return {
        "pipelinerun_name": u.workflow_id[:200], "dedup_key": dedup_key(u.workflow_id)[:250],
        "repo": u.repo[:200], "ref": u.ref[:200], "sha": u.sha[:7], "phase": st.get("phase") or "ci",
        "stage": st["stage"], "seq": st.get("seq") or 0, "status": STAGE_STATUS.get(st.get("status", ""), "pending"),
        "steps": (st.get("workflow_id") or "")[:200], "message": note[:1000], "meta": meta, "source": ENGINE,
        "started_at": pb_time(started), "finished_at": pb_time(ended),
        "duration_sec": _duration(started, ended) if started and ended else 0,
    }


class _Auth:
    """Token PocketBase (opsional) di-cache per proses worker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._token = ""
        self._until = 0.0

    def header(self, s: Settings, http: Http) -> dict:
        if not s.status_pb_identity:
            return {}
        with self._lock:
            if not self._token or time.time() >= self._until:
                col = urllib.parse.quote(s.status_pb_auth_collection, safe="")
                raw = http(f"{s.status_pb_url}/api/collections/{col}/auth-with-password", method="POST",
                           data={"identity": s.status_pb_identity, "password": s.status_pb_password}, timeout=10)
                self._token = json.loads(raw).get("token", "")
                self._until = time.time() + 600
            return {"Authorization": self._token} if self._token else {}

    def reset(self) -> None:
        with self._lock:
            self._token, self._until = "", 0.0


AUTH = _Auth()


def _q(v: str) -> str:
    return v.replace("\\", "\\\\").replace("'", "\\'")


def _upsert(s: Settings, http: Http, headers: dict, collection: str, rid: str, filt: str, body: dict) -> str:
    """PATCH record `rid` (bila ada), selain itu cari lewat filter lalu PATCH/POST. Mengembalikan id record."""
    base = f"{s.status_pb_url}/api/collections/{urllib.parse.quote(collection, safe='')}/records"
    if rid:
        try:
            http(f"{base}/{rid}", method="PATCH", data=body, headers=headers, timeout=10)
            return rid
        except remote.HttpError as e:
            if e.status != 404:
                raise
    q = urllib.parse.urlencode({"filter": filt, "perPage": 1, "skipTotal": 1, "fields": "id"})
    items = json.loads(http(f"{base}?{q}", headers=headers, timeout=10)).get("items") or []
    if items:
        http(f"{base}/{items[0]['id']}", method="PATCH", data=body, headers=headers, timeout=10)
        return items[0]["id"]
    return json.loads(http(base, method="POST", data=body, headers=headers, timeout=10)).get("id", "")


def push(s: Settings, u: MirrorUpdate, http: Http = remote._req) -> MirrorResult:
    """Tulis record pipeline + stage yang berubah. Tidak melempar error (hasil ok=False + pesan)."""
    res = MirrorResult(ok=False, trigger_id=u.trigger_id, stage_ids=dict(u.stage_ids))
    if not s.status_pb_url:
        res.error = "STATUS_PB_URL kosong"
        return res
    if not u.sha:
        res.error = "sha belum diketahui"
        return res
    now = pb_time(datetime.now(UTC).isoformat())
    try:
        headers = AUTH.header(s, http)
        res.trigger_id = _upsert(s, http, headers, s.status_pb_triggers, u.trigger_id,
                                 f"dedup_key='{_q(dedup_key(u.workflow_id))}'", trigger_fields(u, now))
        for st in u.stages:
            name = st["stage"]
            res.stage_ids[name] = _upsert(
                s, http, headers, s.status_pb_stages, res.stage_ids.get(name, ""),
                f"pipelinerun_name='{_q(u.workflow_id)}' && stage='{_q(name)}'", stage_fields(u, st))
        res.ok = True
    except remote.HttpError as e:
        if e.status in (401, 403):
            AUTH.reset()
        res.error = str(e)[:300]
    except Exception as e:  # noqa: BLE001 — catatan status tidak boleh menggagalkan pipeline
        res.error = f"{type(e).__name__}: {e}"[:300]
    return res


@activity.defn
async def mirror_pipeline(u: MirrorUpdate) -> MirrorResult:
    res = await asyncio.to_thread(push, settings(), u)
    if not res.ok:
        activity.logger.warning("catatan status %s ke PocketBase gagal: %s", u.workflow_id, res.error)
    return res
