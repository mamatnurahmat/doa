"""Informasi kuota Docker Build Cloud.

Sisa menit tidak tersedia lewat API Docker, jadi doa menampilkan perkiraan dari memo yang
ditulis BuildWorkflow di setiap run:
  - `build_min`: menit cloud_build yang berhasil (menit yang sudah terpakai);
  - `local_min`: menit local_build di mesin worker (tidak memakai kuota Build Cloud);
  - `outcome`: built | skipped | quota | failed (run yang berakhir karena kuota diberi `quota`).
Riwayat hanya tersedia selama retensi namespace Temporal (7 hari pada devops-tools).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping

DASHBOARD = "https://app.docker.com → pilih organisasi → Build Cloud → Build minutes"


@dataclass
class Record:
    workflow_id: str
    started: datetime
    status: str                      # nama WorkflowExecutionStatus: RUNNING, COMPLETED, FAILED, …
    memo: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class Hit:
    workflow_id: str
    started: datetime
    detail: str


@dataclass
class Usage:
    since: datetime
    until: datetime
    built: int = 0                   # build yang menjalankan cloud_build sampai selesai
    minutes: float = 0.0
    skipped: int = 0                 # tag sudah ada, tanpa build
    failed: int = 0                  # cloud_build gagal karena sebab selain kuota
    running: int = 0
    untracked: int = 0               # tanpa catatan: gagal sebelum build atau dibuat sebelum memo ada
    local_builds: int = 0            # build di mesin worker (mode local)
    local_minutes: float = 0.0
    quota: list[Hit] = field(default_factory=list)


async def collect(client, since: datetime) -> list[Record]:
    """Riwayat BuildWorkflow sejak `since` beserta memo-nya (decode saja, tanpa RPC tambahan)."""
    out: list[Record] = []
    async for w in client.list_workflows("WorkflowType = 'BuildWorkflow'"):
        if w.start_time < since:
            continue
        out.append(Record(w.id, w.start_time, w.status.name, await w.memo()))
    return out


def summarize(records: Iterable[Record], *, since: datetime, until: datetime) -> Usage:
    u = Usage(since=since, until=until)
    for r in records:
        if r.started < since:
            continue
        if r.status == "RUNNING":
            u.running += 1
            continue
        build_min = r.memo.get("build_min")
        if isinstance(build_min, (int, float)):
            u.built += 1
            u.minutes += float(build_min)
        local_min = r.memo.get("local_min")
        if isinstance(local_min, (int, float)):
            u.local_builds += 1
            u.local_minutes += float(local_min)
        outcome = r.memo.get("outcome")
        if outcome == "quota":
            u.quota.append(Hit(r.workflow_id, r.started, str(r.memo.get("detail", ""))))
        elif outcome == "skipped":
            u.skipped += 1
        elif outcome == "failed":
            u.failed += 1
        elif build_min is None and local_min is None:
            u.untracked += 1
    return u


def render(u: Usage, *, org: str, plan_minutes: int | None) -> list[str]:
    def local(ts: datetime) -> str:
        return ts.astimezone().strftime("%Y-%m-%d %H:%M")

    lines = [f"📊 Kuota Docker Build Cloud · builder {org}",
             f"   periode          : {local(u.since)} → {local(u.until)} (perkiraan dari riwayat Temporal)",
             "   sisa menit       : tidak tersedia lewat API. Cek di dashboard:",
             f"                      {DASHBOARD}"]
    if plan_minutes:
        pct = u.minutes / plan_minutes * 100
        lines.append(f"   kuota paket      : {plan_minutes} menit/bulan (CLOUD_MINUTES_PLAN)")
        lines.append(f"   terpakai (doa)   : {u.minutes:.1f} menit ≈ {pct:.0f}% kuota bulanan, "
                     f"dari {u.built} build yang selesai")
    else:
        lines.append("   kuota paket      : belum diisi. Tambahkan: doa config set CLOUD_MINUTES_PLAN=<menit>")
        lines.append(f"   terpakai (doa)   : {u.minutes:.1f} menit dari {u.built} build yang selesai")
    lines.append(f"   build lokal      : {u.local_builds} ({u.local_minutes:.1f} menit di worker, tidak memakai kuota)")
    lines.append(f"   dilewati         : {u.skipped} (tag sudah ada)")
    lines.append(f"   gagal (bukan kuota): {u.failed}  · menitnya tidak dihitung")
    lines.append(f"   berjalan         : {u.running}")
    lines.append(f"   tanpa catatan    : {u.untracked}  (gagal sebelum build, atau dibuat sebelum memo ada)")
    if u.quota:
        lines.append(f"   ⚠ terhenti kuota : {len(u.quota)}")
        for h in u.quota[-5:]:
            lines.append(f"       - {h.workflow_id}  {local(h.started)}")
            if h.detail:
                lines.append(f"         {h.detail[:160]}")
        lines.append("   → Isi ulang menit / tunggu reset kuota, lalu jalankan build lagi dengan ref yang sama.")
    else:
        lines.append("   terhenti kuota   : 0")
    lines.append("   Catatan: angka doa hanya menghitung build yang selesai dan masih ada di riwayat Temporal, "
                 "jadi merupakan batas bawah. Angka resmi ada di dashboard.")
    return lines
