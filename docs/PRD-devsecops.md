# PRD — doa DevSecOps scan (`DevSecOpsWorkflow`)

Status: **0.3.3** — berjalan di cluster (fase 1: scan manual). Fitur scan tidak berubah sejak 0.3.1; 0.3.2–0.3.3
hanya perbaikan build (`IMAGE_TAG` untuk tag `v*`, secret `netrc` sementara). Kondisi terkini dan hasil uji: §10.
Melengkapi [PRD.md](PRD.md) (build) dan [SECURITY.md](SECURITY.md) (mode aman build).

## 1. Latar belakang

Pipeline DevSecOps lama berjalan sebagai PipelineRun Tekton yang dipicu webhook:
clone → Trivy (fs + image) → Semgrep → laporan Markdown ke repo laporan → notifikasi → hook sinkron CVE.
Masalahnya:

- tidak ada id yang bisa diikuti dari CLI; progres hanya terlihat di dashboard Tekton;
- satu PipelineRun = satu pod baru (image Trivy/Semgrep ditarik ulang, cache DB Trivy hilang setiap kali);
- tidak bisa dipicu manual dengan aturan yang sama, dan tidak terhubung dengan hasil `doa build`.

`DevSecOpsWorkflow` memindahkan pipeline itu ke Temporal, dilayani oleh **API doa yang sama** dengan build
(`/v1/scans` di samping `/v1/builds`), dengan aturan, format laporan, dan pesan notifikasi yang **sama** agar
laporan lama dan baru bisa dibandingkan langsung.

## 2. Sasaran & non-sasaran

Sasaran:

1. `doa scan REPO REF` (async) dan `doa build … --scan` (scan otomatis setelah image ter-push).
2. Aturan env/tag identik dengan pipeline lama (lihat §4).
3. Laporan `<repo>/<env>/latest.md` + `history/<stamp>.md` + raw JSON di repo laporan, format identik.
4. Notifikasi JSON `{title, message, repo, priority}` identik; prioritas 7 bila ada CRITICAL image atau SAST ERROR.
5. Hook setelah laporan (mis. sinkron CVE ke database) — non-fatal, seperti langkah terakhir pipeline lama.
6. Gerbang opsional `fail_on=CRITICAL|HIGH` (default: hanya laporan, tidak menggagalkan apa pun).
7. Kredensial tidak pernah masuk argv, log, heartbeat, atau payload/history Temporal.

Non-sasaran (fase ini): mengganti trigger webhook (fase 2, di belakang flag), DAST, scan IaC terpisah,
dashboard baru.

## 3. Arsitektur

```mermaid
flowchart LR
    subgraph klien["Klien"]
        CLI["doa scan / doa build --scan"]
        CURL["curl / webhook (fase 2)"]
    end
    subgraph gw["Gateway (opsional)"]
        GW["/doa/v1/scans<br/>rate limit per token"]
    end
    subgraph k8s["Kubernetes"]
        API["doa api<br/>(satu Service)"]
        T[("Temporal")]
        WB["doa worker --role build<br/>queue TEMPORAL_TASK_QUEUE"]
        WS["doa worker --role scan<br/>queue TEMPORAL_SCAN_QUEUE<br/>git + trivy + semgrep"]
    end
    REG[("Registry image")]
    GH[("Git host<br/>repo sumber")]
    REP[("Repo laporan")]
    NOTIF["Notifikasi"]
    HOOK["SCAN_HOOK<br/>(mis. sinkron CVE)"]

    CLI --> GW --> API
    CURL --> GW
    CLI -. mode langsung .-> T
    API --> T
    T --> WB
    T --> WS
    WB -- "child workflow<br/>(--scan)" --> T
    WS -- clone depth 1 --> GH
    WS -- trivy image --> REG
    WS -- commit + push --> REP
    WS --> NOTIF
    WS --> HOOK
```

Worker scan dipisah dari worker build: image-nya lebih besar (Trivy + Semgrep), memorinya lebih tinggi
(Semgrep), dan scan yang lama tidak boleh menahan slot build. Keduanya memakai **satu** `doa api`.

## 4. Aturan target (sama dengan pipeline lama)

| Ref | env | tag image | Catatan |
|---|---|---|---|
| `v*` (tag) | `production` | nama tag | |
| `staging`, `sandbox` | sama dengan ref | sha7 | |
| `develop`, `development` | `develop` | sha7 | |
| `master`, `main` | `production` | sha7 | **dilewati** (rilis lewat tag); `--force` untuk memaksa |
| lainnya | `staging` | sha7 | |

Image yang dipindai: `<DOCKERHUB_ORG>/<repo>:<tag>`. Workflow id: `scan-<repo>-<tag>` — selama berjalan,
permintaan yang sama menempel ke run yang ada (tidak ada scan ganda).

## 5. Alur workflow

```mermaid
flowchart TD
    S([POST /v1/scans · doa scan · build --scan]) --> R["resolve_scan<br/>sha ref, env, tag, image"]
    R --> SK{"master/main<br/>tanpa --force?"}
    SK -- ya --> X([selesai: skipped])
    SK -- tidak --> SRC["scan_source<br/>git fetch --depth 1 sha<br/>trivy fs (vuln,secret,misconfig)<br/>semgrep p/default"]
    SRC -->|gagal → dicatat, lanjut| IMG
    SRC --> IMG["scan_image<br/>trivy image --scanners vuln<br/>retry 6× / 10 detik"]
    IMG -->|gagal → lanjut tanpa image scan| PUB
    IMG --> PUB["publish_report<br/>latest.md + history + raw JSON<br/>commit + push (rebase bila ditolak)<br/>notifikasi · SCAN_HOOK"]
    PUB --> CL["cleanup_scan<br/>hapus folder kerja"]
    CL --> G{"fail_on diisi &<br/>temuan ≥ ambang?"}
    G -- ya --> F([FAILED: ScanGateFailed<br/>laporan tetap terbit])
    G -- tidak --> OK([COMPLETED: scanned])
```

| Activity | Timeout | Heartbeat | Retry | Gagal berarti |
|---|---|---|---|---|
| `resolve_scan` | 2 menit | — | 3× | workflow gagal |
| `scan_source` | 45 menit | 2 menit | 3× | dicatat di laporan ("_scan tidak tersedia_"), lanjut |
| `scan_image` | 20 menit | 2 menit | 6×, jeda tetap 10 detik | lanjut tanpa image scan (sama dengan pipeline lama) |
| `publish_report` | 15 menit | 2 menit | 3× | dicatat di progres; ringkasan tetap di hasil workflow |
| `cleanup_scan` | 2 menit | — | 3× | — |

Semgrep exit 0 (bersih) dan 1 (ada temuan) dianggap sukses; JSON tidak valid dibuang. Trivy fs yang gagal
tidak menghentikan Semgrep. Trivy fs dan Semgrep dijalankan dari root clone dengan target `.` (sejak 0.3.1),
sehingga path temuan relatif terhadap repo (`base/app.yaml`, bukan folder kerja ber-run-id) dan laporan
antar-run bisa dibandingkan baris per baris.

### `doa build --scan`

```mermaid
sequenceDiagram
    participant U as doa build --scan
    participant B as BuildWorkflow
    participant D as DevSecOpsWorkflow
    U->>B: start (scan=true)
    B->>B: resolve → check → build → verify
    B->>D: start_child_workflow (ParentClosePolicy ABANDON)
    B-->>U: COMPLETED + scan_workflow_id
    U->>D: doa follow (otomatis lanjut)
    D-->>U: scanned + report_url
```

Child dipicu juga saat image sudah ada (`skipped-exists`). Gagal memicu child (mis. scan yang sama sedang
berjalan) tidak menggagalkan build. Workflow build lama yang sedang berjalan saat upgrade tetap
deterministik (patch `doa-scan-child-v1`).

## 6. Antarmuka

### CLI

```bash
doa scan api-gateway develop                          # async → workflow id scan-api-gateway-9b838f4
doa scan api-gateway v1.4.2 --follow                  # ikuti sampai selesai
doa scan api-gateway develop --only trivy-fs,semgrep  # tanpa image scan
doa scan api-gateway v1.4.2 --fail-on CRITICAL        # gerbang: exit 1 bila ada CRITICAL
doa scan api-gateway main --force                     # master/main biasanya dilewati
doa scans                                             # scan terakhir (C/H = jumlah CRITICAL/HIGH)
doa build api-gateway develop --scan --follow         # build lalu scan, follow menyambung
doa follow scan-api-gateway-9b838f4
doa worker --role scan                                # worker DevSecOps (image target scanner)
```

### HTTP

| Method | Path | Body / query | Jawaban |
|---|---|---|---|
| POST | `/v1/scans` | `{repo, ref, scanners?, fail_on?, force?, requested_by?}` | 202 `{workflow_id, run_id, started, image, env, skip, …}` |
| GET | `/v1/scans` | `limit` (1–50) | daftar scan (status, env, critical, high, report_url) |
| GET | `/v1/scans/<id>` | — | status, progress, heartbeat (tail log), result / error |
| POST | `/v1/builds` | `{…, scan: true}` | build + child scan |

`scanners` subset dari `trivy-fs`, `trivy-image`, `semgrep` (default semua). `fail_on`: kosong, `CRITICAL`,
atau `HIGH`. Kode error sama dengan `/v1/builds` (400 validasi, 401 token, 404 id tidak ada, 503 Temporal).

```bash
curl -sS -X POST "$DOA_API_URL/v1/scans" -H "Authorization: Bearer $DOA_API_TOKEN" \
  -H 'Content-Type: application/json' -d '{"repo":"api-gateway","ref":"develop"}'
curl -sS "$DOA_API_URL/v1/scans/scan-api-gateway-9b838f4" -H "Authorization: Bearer $DOA_API_TOKEN"
```

## 7. Konfigurasi (bagian `devsecops`)

| Key | Default | Fungsi |
|---|---|---|
| `TEMPORAL_SCAN_QUEUE` | `devsecops` | task queue worker scan |
| `TRIVY_BIN`, `SEMGREP_BIN` | `trivy`, `semgrep` | path tool |
| `TRIVY_FS_SCANNERS` | `vuln,secret,misconfig` | scanner `trivy fs` |
| `SEMGREP_CONFIG` | `p/default` | ruleset Semgrep |
| `SCAN_WORK_DIR` | `~/.doa/scans` | folder kerja (dihapus setelah selesai) |
| `GIT_CONTEXT` | `https` | `ssh` → `GIT_SSH_KEY_FILE` + `GIT_SSH_KNOWN_HOSTS` |
| `REPORT_REPO` | kosong | `org/repo` laporan; kosong = tidak commit |
| `REPORT_BRANCH`, `REPORT_GIT_NAME`, `REPORT_GIT_EMAIL` | `main`, `doa-devsecops` | commit laporan |
| `NOTIF_URL` | kosong | POST JSON notifikasi |
| `SCAN_HOOK` | kosong | perintah setelah laporan; env `DOA_SCAN_*` |

`SCAN_HOOK` menerima env `DOA_SCAN_REPO`, `DOA_SCAN_ENV`, `DOA_SCAN_REF`, `DOA_SCAN_SHA`, `DOA_SCAN_IMAGE`,
`DOA_SCAN_WORKFLOW_ID`, `DOA_SCAN_REPORT_URL`, `DOA_SCAN_DIR`, `DOA_SCAN_IMAGE_JSON`, `DOA_SCAN_FS_JSON`,
`DOA_SCAN_SEMGREP_JSON` (path kosong bila scan itu gagal).

## 8. Keamanan

- **Git https**: token dibaca `GIT_ASKPASS` dari environment proses; URL clone tidak memuat kredensial.
- **Git ssh**: private key disalin ke file 600 sementara (Secret Kubernetes biasanya ter-mount 0440), dipakai
  lewat `GIT_SSH_COMMAND` dengan `StrictHostKeyChecking=yes`, lalu dihapus.
- **Registry**: `TRIVY_USERNAME` / `TRIVY_PASSWORD` di environment Trivy, bukan argumen.
- Payload Temporal hanya berisi repo, ref, sha, nama image, jumlah temuan, dan URL laporan.
- Log dimasking (nilai token → `***`) sebelum ditulis ke file, stdout, dan heartbeat.
- Folder kerja (clone + JSON) dihapus di akhir workflow; clone sumber dihapus begitu `scan_source` selesai.
- Raw JSON Trivy fs bisa memuat potongan secret yang ditemukan: **repo laporan harus privat**.

## 9. Operasional

- Image worker scan: `docker build --target scanner` (Trivy 0.58.1, Semgrep 1.175.0, git, openssh).
- Sumber daya awal: request 100m / 512Mi, limit 1 CPU / 3Gi; `--concurrency 2`.
  Cache DB Trivy di `TRIVY_CACHE_DIR` (emptyDir): diunduh sekali per pod, bukan per scan.
- Rollout bertahap: fase 1 manual (`doa scan`, `--scan`) berdampingan dengan pipeline lama; fase 2 trigger
  webhook dipindah ke `/v1/scans` di belakang flag setelah hasil paritas cocok.
- Rollback: hapus worker scan dan route `/v1/scans` di gateway; pipeline lama tetap berjalan di fase 1.

## 10. Kondisi terkini & hasil uji (2026-12-20, diperbarui 2026-12-21)

### Yang sudah berjalan

| Komponen | Status |
|---|---|
| `DevSecOpsWorkflow` + activity `resolve_scan`, `scan_source`, `scan_image`, `publish_report`, `cleanup_scan` | ✔ 0.3.0, perbaikan path 0.3.1 |
| CLI `doa scan`, `doa scans`, `doa build --scan`, `doa worker --role scan`, `doa follow/status scan-…` | ✔ |
| API `POST/GET /v1/scans`, `GET /v1/scans/<id>`; `POST /v1/builds` dengan `scan: true` | ✔ |
| Image target `scanner` (Trivy 0.58.1, Semgrep 1.175.0, git, openssh) | ✔ |
| Worker scan di Kubernetes (queue `devsecops`, kredensial bot yang sama dengan pipeline lama) | ✔ fase 1 |
| Route gateway `/doa/v1/scans*` dengan rate limit per token | ✔ |
| Trigger webhook otomatis ke `/v1/scans` (menggantikan pipeline lama) | ✖ fase 2, belum |

### Hasil uji

| Uji | Hasil |
|---|---|
| Unit + integrasi (`pytest`, 67 test sejak 0.3.3; 8 khusus scan: activity end-to-end dengan Trivy/Semgrep palsu, repo laporan bare, server notifikasi) | ✔ lulus |
| Token tidak muncul di argv Trivy, file log, maupun heartbeat | ✔ diuji otomatis |
| Endpoint gateway: tanpa token 401, POST tanpa header `Authorization` 429, id tidak ada 404, input salah 400 | ✔ |
| Paritas 3 repo yang punya laporan pipeline lama (1 gateway, 2 service Go), commit sama | CVE image, CVE source, dan SAST **identik** di ketiganya; 1 repo gateway tambahan tanpa laporan lama juga selesai normal |
| Scan nyata dari cluster: laporan ter-commit, notifikasi terkirim, hook sinkron CVE | ✔ 1 m 40 d; hook melaporkan 0 temuan baru (konsisten dengan katalog dari pipeline lama) |

Selisih yang diketahui:

- **Secrets / misconfiguration** di satu dari tiga repo (service Go): doa menemukan lebih banyak (2 vs 1 secret pada file yang
  sama, 64 vs 22 misconfig pada file yang sama). Arahnya superset (tidak ada temuan lama yang hilang). Dugaan:
  bundle checks Trivy yang diunduh saat scan berbeda versi; belum dibuktikan.
- **Path temuan Semgrep** di 0.3.0 memuat folder kerja ber-run-id. Diperbaiki di 0.3.1 (path relatif root repo).

### Pekerjaan berikutnya

1. Fase 2: trigger webhook memanggil `/v1/scans` di belakang flag; pipeline lama dimatikan setelah 1–2 minggu
   hasil berdampingan cocok.
2. Telusuri selisih secrets/misconfig (sematkan versi bundle checks Trivy bila perlu).
3. Tulis `report_url` ke tahap `scan` di pencatat stage pipeline (saat ini hanya ada di hasil workflow dan notifikasi).
4. Gerbang `fail_on` di `doa build --scan` untuk rilis production (saat ini scan child selalu report-only).
