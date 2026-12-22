"""DevSecOps scan: Trivy (fs + image) + Semgrep → laporan Markdown, notifikasi, hook.

Setara pipeline devsecops berbasis Tekton (clone → trivy-scan → semgrep-sast → report → hook):
aturan env/tag, format laporan `<repo>/<env>/latest.md` + `history/`, raw JSON, dan pesan notifikasi
dibuat sama agar laporan lama dan baru bisa dibandingkan langsung.

Kredensial hanya lewat environment proses (GIT_ASKPASS / GIT_SSH_COMMAND / TRIVY_PASSWORD):
tidak masuk argv, log, heartbeat, maupun payload Temporal. Log dimasking.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import stat
import tempfile
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from .config import Settings, secret, settings, values
from .models import (SCANNERS, BuildRequest, PublishRequest, ScanPart, ScanReport, ScanRequest, ScanTarget,
                     SourceInfo)

SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
SAST_LEVELS = ("ERROR", "WARNING", "INFO")
TAG_RE = re.compile(r"^v\d")


# ───────────────────────── aturan target (sama dengan pipeline devsecops) ─────────────────────────
def scan_target(src: SourceInfo, *, scanners: list[str] | None = None, force: bool = False) -> ScanTarget:
    """env/tag dari ref: v* → production (tag), staging/sandbox → sama, develop|development → develop,
    master|main → production tetapi DILEWATI (rilis lewat tag), lainnya → staging. Tag selain v* = sha7."""
    ref = src.ref
    skip = ""
    if TAG_RE.match(ref):
        env, tag = "production", ref.rsplit("/", 1)[-1]
    elif ref in ("staging", "sandbox"):
        env, tag = ref, src.sha[:7]
    elif ref in ("develop", "development"):
        env, tag = "develop", src.sha[:7]
    elif ref in ("master", "main"):
        env, tag = "production", src.sha[:7]
        if not force:
            skip = "master/main tidak di-scan (rilis lewat tag v*); pakai --force untuk memaksa"
    else:
        env, tag = "staging", src.sha[:7]
    name = src.image.rsplit(":", 1)[0]
    return ScanTarget(source=src, env=env, tag=tag, image=f"{name}:{tag}", report_path=f"{src.repo}/{env}",
                      skip=skip, scanners=list(scanners or SCANNERS))


# ───────────────────────── parser hasil ─────────────────────────
def load_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _results(data: dict | None) -> list[dict]:
    return [r for r in (data or {}).get("Results") or [] if isinstance(r, dict)]


def trivy_counts(data: dict | None) -> dict[str, int]:
    out = {s: 0 for s in SEVERITIES}
    out["SECRET"] = out["MISCONFIG"] = 0
    for r in _results(data):
        for v in r.get("Vulnerabilities") or []:
            if v.get("Severity") in out:
                out[v["Severity"]] += 1
        out["SECRET"] += len(r.get("Secrets") or [])
        out["MISCONFIG"] += len(r.get("Misconfigurations") or [])
    return out


def semgrep_counts(data: dict | None) -> dict[str, int]:
    out = {s: 0 for s in SAST_LEVELS}
    for r in (data or {}).get("results") or []:
        sev = ((r.get("extra") or {}).get("severity") or "").upper()
        if sev in out:
            out[sev] += 1
    return out


def summarize(parts: list[ScanPart]) -> dict:
    by = {p.name: p for p in parts}

    def counts(name: str) -> dict | None:
        p = by.get(name)
        return dict(p.counts) if p and p.ok else None

    return {"image": counts("trivy-image"), "source": counts("trivy-fs"), "sast": counts("semgrep")}


GATED = (("image", "trivy-image"), ("source", "trivy-fs"))


def evaluate_gate(fail_on: str, summary: dict, scanners: list[str] | None = None) -> dict:
    """fail_on CRITICAL: ada CRITICAL di image/source → gagal. HIGH: CRITICAL atau HIGH → gagal.

    Gagal-tertutup: scanner trivy yang diminta (`scanners`) tetapi gagal/tidak menghasilkan data juga
    menggagalkan gerbang — hasil yang tidak ada tidak boleh dihitung sebagai 0 temuan.
    """
    if not fail_on:
        return {}
    levels = ("CRITICAL",) if fail_on == "CRITICAL" else ("CRITICAL", "HIGH")
    found = {f"{part}.{lv}": (summary.get(part) or {}).get(lv, 0)
             for part in ("image", "source") for lv in levels}
    hits = {k: v for k, v in found.items() if v}
    missing = [name for part, name in GATED if scanners is not None and name in scanners and summary.get(part) is None]
    out = {"fail_on": fail_on, "passed": not hits and not missing, "hits": hits}
    if missing:
        out["missing"] = missing
    return out


# ───────────────────────── laporan Markdown (format pipeline devsecops) ─────────────────────────
def _n(counts: dict | None, key: str) -> str:
    return "?" if counts is None else str(counts.get(key, 0))


def _cell(text: str, n: int = 100) -> str:
    return (text or "-").replace("|", "/").replace("\r", " ").replace("\n", " ")[:n]


def _sev_table(data: dict | None, sev: str) -> list[str]:
    if data is None:
        return ["| _scan tidak tersedia_ | | | | |"]
    rows = []
    for r in _results(data):
        for v in r.get("Vulnerabilities") or []:
            if v.get("Severity") != sev:
                continue
            vid = v.get("VulnerabilityID", "-")
            url = v.get("PrimaryURL") or f"https://nvd.nist.gov/vuln/detail/{vid}"
            rows.append(f"| [{vid}]({url}) | {v.get('PkgName') or '-'} | {v.get('InstalledVersion') or '-'} | "
                        f"{v.get('FixedVersion') or 'belum ada fix'} | {_cell(v.get('Title') or '-')} |")
    return rows or ["| _tidak ada temuan_ | | | | |"]


def _list(data: dict | None, fmt) -> list[str]:
    if data is None:
        return ["- _scan tidak tersedia_"]
    rows = fmt(data)
    return rows or ["- _tidak ada temuan_"]


def _secrets(data: dict) -> list[str]:
    return [f"- **{s.get('RuleID', '-')}** — {s.get('Title') or '-'} (line {s.get('StartLine', 0)}, "
            f"severity: {s.get('Severity') or '-'})" for r in _results(data) for s in r.get("Secrets") or []]


def _misconfigs(data: dict) -> list[str]:
    return [f"- **{m.get('ID', '-')}** ({m.get('Severity') or '-'}) — {m.get('Title') or '-'}"
            for r in _results(data) for m in r.get("Misconfigurations") or []]


def _sast(data: dict) -> list[str]:
    out = []
    for r in data.get("results") or []:
        ex = r.get("extra") or {}
        msg = re.sub(r"[\r\n]+", " ", ex.get("message") or "-")[:200]
        out.append(f"- **[{ex.get('severity') or '-'}] {r.get('check_id') or '-'}** — {msg} — "
                   f"`{r.get('path', '')}:{(r.get('start') or {}).get('line', 0)}`")
    return out


def render_report(t: ScanTarget, img: dict | None, fs: dict | None, sg: dict | None, stamp: str,
                  workflow_id: str) -> str:
    ic = trivy_counts(img) if img is not None else None
    fc = trivy_counts(fs) if fs is not None else None
    sc = semgrep_counts(sg) if sg is not None else None
    sha = t.source.sha[:7]
    L = [f"# 🔒 Trivy Scan — {t.source.repo} [{t.env}]", "",
         f"- **Tanggal**: {stamp} UTC",
         f"- **Ref**: `{t.source.ref}` | **Commit**: `{sha}`",
         f"- **Image**: `{t.image}`",
         f"- **Pemindai**: doa DevSecOpsWorkflow `{workflow_id}`", "",
         "## 📊 Ringkasan", "",
         "| Scan | 🔴 CRITICAL | 🟠 HIGH | 🟡 MEDIUM | 🔵 LOW |", "|---|---|---|---|---|",
         f"| 🐳 Image | {_n(ic, 'CRITICAL')} | {_n(ic, 'HIGH')} | {_n(ic, 'MEDIUM')} | {_n(ic, 'LOW')} |",
         f"| 📁 Source (fs) | {_n(fc, 'CRITICAL')} | {_n(fc, 'HIGH')} | {_n(fc, 'MEDIUM')} | {_n(fc, 'LOW')} |",
         ""]
    icons = {"CRITICAL": "🔴", "HIGH": "🟠", "MEDIUM": "🟡", "LOW": "🔵"}
    for title, data, counts in (("## 🐳 Image Vulnerabilities", img, ic),
                                ("## 📁 Source Scan — Vulnerabilities", fs, fc)):
        L += [title, ""]
        for sev in SEVERITIES:
            L += [f"### {icons[sev]} {sev} ({_n(counts, sev)})", "",
                  "| CVE | Package | Installed | Fixed | Title |", "|---|---|---|---|---|",
                  *_sev_table(data, sev), ""]
    L += ["## 🔬 SAST — Semgrep", "", "| Severity | Jumlah |", "|---|---|",
          f"| 🔴 ERROR | {_n(sc, 'ERROR')} |", f"| 🟠 WARNING | {_n(sc, 'WARNING')} |",
          f"| 🔵 INFO | {_n(sc, 'INFO')} |", "", "### Temuan", "", *_list(sg, _sast), "",
          f"## 🔑 Secrets ({_n(fc, 'SECRET')})", "", *_list(fs, _secrets), "",
          f"## ⚙️ Misconfiguration ({_n(fc, 'MISCONFIG')})", "", *_list(fs, _misconfigs), "",
          "---", "",
          "> Raw JSON: `trivy-image.json`, `trivy-fs.json`, `semgrep.json` | Riwayat: `history/`"]
    return "\n".join(L) + "\n"


def notif_payload(t: ScanTarget, summary: dict, report_url: str) -> dict:
    ic, fc, sc = summary.get("image"), summary.get("source"), summary.get("sast")
    prio = 7 if (ic and ic.get("CRITICAL")) or (sc and sc.get("ERROR")) else 4
    msg = (f"🐳 Image: 🔴{_n(ic, 'CRITICAL')} CRITICAL / 🟠{_n(ic, 'HIGH')} HIGH | "
           f"📁 Source: 🔴{_n(fc, 'CRITICAL')} CRITICAL / 🟠{_n(fc, 'HIGH')} HIGH | "
           f"🔬 SAST: 🔴{_n(sc, 'ERROR')} / 🟠{_n(sc, 'WARNING')} | 🔑 Secrets: {_n(fc, 'SECRET')} | "
           f"⚙️ Misconfig: {_n(fc, 'MISCONFIG')} | 🌿 {t.source.ref}@{t.source.sha[:7]}"
           + (f" | 📄 {report_url}" if report_url else ""))
    return {"title": f"🔒 DevSecOps Scan - {t.source.repo} [{t.env}]", "message": msg,
            "repo": t.source.repo, "priority": prio}


# ───────────────────────── git tanpa kredensial di argv ─────────────────────────
ASKPASS = "#!/bin/sh\ncase \"$1\" in\n  Username*) printf '%s\\n' \"$DOA_GIT_USER\" ;;\n" \
          "  *) printf '%s\\n' \"$DOA_GIT_TOKEN\" ;;\nesac\n"


def git_url(s: Settings, full_repo: str) -> str:
    if "://" in full_repo or full_repo.startswith("/"):         # URL/path lokal (test, mirror)
        return full_repo
    if s.git_context == "ssh":
        return f"git@github.com:{full_repo}.git"
    return f"https://github.com/{full_repo}.git"


def git_env(s: Settings, tmp: Path) -> dict:
    """Environment git: ssh (key disalin ke file 600) atau https (GIT_ASKPASS membaca token dari env)."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(tmp)}
    if s.git_context == "ssh":
        opts = ["-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes"]
        if s.git_ssh_key_file:
            key = tmp / "id_key"
            shutil.copyfile(Path(s.git_ssh_key_file).expanduser(), key)
            key.chmod(stat.S_IRUSR | stat.S_IWUSR)
            opts = ["-i", str(key), *opts]
        if s.git_ssh_known_hosts:
            opts += ["-o", f"UserKnownHostsFile={Path(s.git_ssh_known_hosts).expanduser()}",
                     "-o", "StrictHostKeyChecking=yes"]
        env["GIT_SSH_COMMAND"] = "ssh " + " ".join(shlex.quote(o) for o in opts)
    else:
        ask = tmp / "askpass.sh"
        ask.write_text(ASKPASS)
        ask.chmod(stat.S_IRWXU)
        env.update(GIT_ASKPASS=str(ask), DOA_GIT_USER=values().get("GITHUB_USER") or "x-access-token",
                   DOA_GIT_TOKEN=secret("GITHUB_TOKEN"))
    return env


# ───────────────────────── eksekusi dengan heartbeat & log termasking ─────────────────────────
class Runner:
    def __init__(self, s: Settings, masks: list[str], label: str) -> None:
        info = activity.info()
        self.s, self.masks, self.label = s, [m for m in masks if m and len(m) >= 6], label
        self.tail: deque[str] = deque(maxlen=20)
        self.step = "prepare"
        self.t0 = time.monotonic()
        self.wf = info.workflow_id
        path = s.log_dir / info.workflow_id / f"{info.workflow_run_id}.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.log = path.open("a", encoding="utf-8")

    def emit(self, line: str) -> None:
        for m in self.masks:
            line = line.replace(m, "***")
        line = line.rstrip("\n")
        self.log.write(line + "\n")
        self.log.flush()
        if self.s.log_stdout:
            print(f"[{self.wf}] {line}", flush=True)
        self.tail.append(line)

    def beat(self) -> None:
        activity.heartbeat({"step": self.step, "elapsed_s": round(time.monotonic() - self.t0),
                            "tail": list(self.tail)[-5:]})

    async def run(self, step: str, argv: list[str], env: dict, cwd: str | None = None, timeout: int = 1800) -> int:
        self.step = step
        self.emit(f"$ {' '.join(shlex.quote(a) for a in argv)}")
        proc = await asyncio.create_subprocess_exec(*argv, env=env, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT, limit=1024 * 1024)

        async def pump() -> None:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                self.emit(raw.decode(errors="replace"))

        async def hb() -> None:
            while True:
                self.beat()
                await asyncio.sleep(5)

        beat = asyncio.create_task(hb())
        try:
            await asyncio.wait_for(pump(), timeout)
            return await proc.wait()
        except (asyncio.TimeoutError, asyncio.CancelledError):
            proc.kill()
            await proc.wait()
            self.emit(f"⛔ {step} dihentikan (timeout/cancel)")
            raise
        finally:
            beat.cancel()

    def close(self) -> None:
        self.log.close()


def _workdir(s: Settings, t: ScanTarget) -> Path:
    return Path(t.workdir) if t.workdir else s.scan_dir / "manual"


# ───────────────────────── activities ─────────────────────────
@activity.defn
async def resolve_scan(req: ScanRequest) -> ScanTarget:
    from .activities import resolve_source_sync

    src = await asyncio.to_thread(resolve_source_sync, BuildRequest(repo=req.repo, ref=req.ref))
    t = scan_target(src, scanners=req.scanners, force=req.force)
    info = activity.info()
    t.workdir = str(settings().scan_dir / info.workflow_id / info.workflow_run_id)
    return t


@activity.defn
async def scan_source(t: ScanTarget) -> list[ScanPart]:
    """Clone commit yang di-resolve (depth 1), Trivy fs, Semgrep. Hasil JSON di folder kerja worker."""
    s = settings()
    work = _workdir(s, t)
    src_dir = work / "src"
    shutil.rmtree(src_dir, ignore_errors=True)
    src_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="doa-git-"))
    r = Runner(s, [values().get("GITHUB_TOKEN", "")], "scan_source")
    parts: list[ScanPart] = []
    try:
        env = git_env(s, tmp)
        url = git_url(s, t.source.full_repo)
        r.emit(f"=== doa scan_source {t.source.full_repo}@{t.source.ref} {t.source.sha[:7]} → {work}")
        for step, argv in (("git init", ["git", "init", "-q", str(src_dir)]),
                           ("git fetch", ["git", "-C", str(src_dir), "fetch", "-q", "--depth", "1", url,
                                          t.source.sha]),
                           ("git checkout", ["git", "-C", str(src_dir), "checkout", "-q", "FETCH_HEAD"])):
            if await r.run(step, argv, env, timeout=600) != 0:
                raise ApplicationError(f"{step} gagal: {list(r.tail)[-1] if r.tail else ''}"[:300],
                                       type="ScanCloneFailed")
        tool_env = {**os.environ, "EIO_BACKEND": "posix", "SEMGREP_SEND_METRICS": "off",
                    "SEMGREP_ENABLE_VERSION_CHECK": "0"}
        if "trivy-fs" in t.scanners:
            out = work / "trivy-fs.json"
            rc = await r.run("trivy fs", [s.trivy_bin, "fs", "--scanners", s.trivy_fs_scanners, "--skip-dirs", ".git",
                                          "--format", "json", "--output", str(out), "--quiet", "."], tool_env,
                             cwd=str(src_dir))
            data = load_json(out)
            if data is None:
                out.unlink(missing_ok=True)
            parts.append(ScanPart("trivy-fs", data is not None, trivy_counts(data) if data else {},
                                  "" if data else f"trivy fs gagal (rc={rc})"))
        if "semgrep" in t.scanners:
            out = work / "semgrep.json"
            # dijalankan dari folder sumber dengan target "." → path temuan relatif terhadap root repo
            # (bukan folder kerja ber-run-id), sehingga laporan antar-run bisa dibandingkan
            rc = await r.run("semgrep", [s.semgrep_bin, "scan", "--config", s.semgrep_config, "--metrics", "off",
                                         "--json", "--output", str(out), "--quiet", "."], tool_env,
                             cwd=str(src_dir))
            data = load_json(out)
            if data is None:                           # 0 = bersih, 1 = ada temuan, 2+ = error tooling
                out.unlink(missing_ok=True)
            parts.append(ScanPart("semgrep", data is not None, semgrep_counts(data) if data else {},
                                  f"exit={rc}" if data else f"semgrep tidak menghasilkan JSON valid (rc={rc})"))
        r.emit("=== scan_source selesai: " + ", ".join(f"{p.name}={'ok' if p.ok else 'gagal'}" for p in parts))
        return parts
    finally:
        shutil.rmtree(src_dir, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)
        r.close()


@activity.defn
async def scan_image(t: ScanTarget) -> ScanPart:
    """Trivy image (vuln) untuk image yang sudah ada di registry. Gagal → retry oleh Temporal."""
    s = settings()
    work = _workdir(s, t)
    work.mkdir(parents=True, exist_ok=True)
    token = secret("DOCKERHUB_TOKEN")
    r = Runner(s, [token], "scan_image")
    try:
        out = work / "trivy-image.json"
        env = {**os.environ, "TRIVY_USERNAME": values().get("DOCKERHUB_USER", ""), "TRIVY_PASSWORD": token}
        rc = await r.run("trivy image", [s.trivy_bin, "image", "--scanners", "vuln", "--format", "json",
                                         "--output", str(out), "--quiet", t.image], env)
        data = load_json(out) if rc == 0 else None
        if data is None:
            out.unlink(missing_ok=True)
            raise ApplicationError(f"trivy image {t.image} gagal (rc={rc}): {list(r.tail)[-1] if r.tail else ''}"[:300],
                                   type="ScanImageFailed")
        return ScanPart("trivy-image", True, trivy_counts(data))
    finally:
        r.close()


def _post_json(url: str, payload: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


@activity.defn
async def publish_report(p: PublishRequest) -> ScanReport:
    """Tulis laporan ke repo laporan (commit + push, retry bila ditolak), kirim notifikasi, jalankan hook."""
    s = settings()
    t = p.target
    work = _workdir(s, t)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    img, fs, sg = (load_json(work / n) for n in ("trivy-image.json", "trivy-fs.json", "semgrep.json"))
    md = render_report(t, img, fs, sg, stamp, p.workflow_id)
    (work).mkdir(parents=True, exist_ok=True)
    (work / "latest.md").write_text(md, encoding="utf-8")
    summary = summarize(p.parts)
    rep = ScanReport()
    notes = []
    tmp = Path(tempfile.mkdtemp(prefix="doa-report-"))
    r = Runner(s, [values().get("GITHUB_TOKEN", "")], "publish_report")
    try:
        if s.report_repo:
            env = git_env(s, tmp)
            clone = tmp / "report"
            url = git_url(s, s.report_repo)
            if await r.run("clone laporan", ["git", "clone", "-q", "--depth", "1", "--branch", s.report_branch, url,
                                             str(clone)], env, timeout=300) != 0:
                raise ApplicationError("clone repo laporan gagal", type="ReportFailed")
            d = clone / t.report_path
            (d / "history").mkdir(parents=True, exist_ok=True)
            (d / "latest.md").write_text(md, encoding="utf-8")
            (d / "history" / f"{stamp}.md").write_text(md, encoding="utf-8")
            for n in ("trivy-image.json", "trivy-fs.json", "semgrep.json"):
                if (work / n).is_file():
                    shutil.copyfile(work / n, d / n)
            g = ["git", "-C", str(clone), "-c", f"user.name={s.report_git_name}",
                 "-c", f"user.email={s.report_git_email}"]
            await r.run("git add", [*g, "add", "-A"], env)
            if await r.run("git diff", [*g, "diff", "--cached", "--quiet"], env) == 0:
                notes.append("laporan tidak berubah")
            else:
                msg = f"scan: {t.source.repo} [{t.env}] {t.source.ref}@{t.source.sha[:7]} ({stamp}) via doa"
                await r.run("git commit", [*g, "commit", "-q", "-m", msg], env)
                for attempt in range(1, 4):
                    if await r.run("git push", [*g, "push", "-q", "origin", f"HEAD:{s.report_branch}"], env) == 0:
                        rep.committed = True
                        break
                    r.emit(f"push ditolak (percobaan {attempt}/3), rebase ke {s.report_branch} terbaru")
                    await r.run("git pull", [*g, "pull", "-q", "--rebase", "origin", s.report_branch], env)
                if not rep.committed:
                    raise ApplicationError("push repo laporan gagal setelah 3 percobaan", type="ReportFailed")
            if "://" not in s.report_repo and not s.report_repo.startswith("/"):
                rep.report_url = f"https://github.com/{s.report_repo}/blob/{s.report_branch}/{t.report_path}/latest.md"
        if s.notif_url:
            try:
                await asyncio.to_thread(_post_json, s.notif_url, notif_payload(t, summary, rep.report_url))
                rep.notified = True
            except Exception as e:  # noqa: BLE001 — notifikasi tidak boleh menggagalkan scan
                notes.append(f"notif gagal: {type(e).__name__}")
        if s.scan_hook:
            henv = {**os.environ, "DOA_SCAN_REPO": t.source.repo, "DOA_SCAN_ENV": t.env, "DOA_SCAN_REF": t.source.ref,
                    "DOA_SCAN_SHA": t.source.sha[:7], "DOA_SCAN_IMAGE": t.image, "DOA_SCAN_WORKFLOW_ID": p.workflow_id,
                    "DOA_SCAN_REPORT_URL": rep.report_url, "DOA_SCAN_DIR": str(work)}
            for n, key in (("trivy-image.json", "DOA_SCAN_IMAGE_JSON"), ("trivy-fs.json", "DOA_SCAN_FS_JSON"),
                           ("semgrep.json", "DOA_SCAN_SEMGREP_JSON")):
                henv[key] = str(work / n) if (work / n).is_file() else ""
            try:
                rc = await r.run("hook", shlex.split(s.scan_hook), henv, timeout=600)
                rep.hook = "ok" if rc == 0 else f"gagal: exit {rc}"
            except Exception as e:  # noqa: BLE001 — hook non-fatal (sama dengan cve-sync di pipeline)
                rep.hook = f"gagal: {type(e).__name__}"
        rep.note = "; ".join(notes)
        r.emit(f"=== publish_report: commit={rep.committed} notif={rep.notified} hook={rep.hook or '-'} "
               f"{rep.report_url}")
        return rep
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        r.close()


@activity.defn
async def cleanup_scan(t: ScanTarget) -> None:
    shutil.rmtree(_workdir(settings(), t), ignore_errors=True)


ALL = [resolve_scan, scan_source, scan_image, publish_report, cleanup_scan]
