# PRD — doa (devops anything)

| | |
|---|---|
| Status | **v0.9.1**: build image, DevSecOps scan, update GitOps, dan pipeline end-to-end sebagai workflow Temporal, ditambah pemantauan ArgoCD (hanya baca) dari CLI. Di cluster berjalan **0.8.1** (API + worker build + worker scan); 0.9.0 hanya menambah perintah CLI, sedangkan perbaikan nama image 0.9.1 baru berlaku di sana setelah worker dan API di-deploy ulang |
| Tanggal | 2026-12-25 |
| Pemilik | @mamatnurahmat |
| Repo | https://github.com/mamatnurahmat/doa |
| Dokumen terkait | [PRD-build.md](PRD-build.md) · [PRD-devsecops.md](PRD-devsecops.md) · [PRD-gitops.md](PRD-gitops.md) · [PRD-pipeline.md](PRD-pipeline.md) · [SECURITY.md](SECURITY.md) · [DEPLOY.md](DEPLOY.md) · [QUICKSTART.md](QUICKSTART.md) |

Dokumen ini adalah PRD induk: gambaran utuh semua fitur doa, arsitektur, antarmuka (CLI, HTTP, webhook),
konfigurasi, keamanan, operasi, pengujian, dan roadmap. Rincian setiap fitur ada di PRD per fitur yang
ditautkan di setiap bagian.

## Daftar isi

1. [Ringkasan](#1-ringkasan)
2. [Latar belakang & masalah](#2-latar-belakang--masalah)
3. [Tujuan & non-tujuan](#3-tujuan--non-tujuan)
4. [Pengguna & skenario](#4-pengguna--skenario)
5. [Arsitektur](#5-arsitektur)
6. [Model eksekusi Temporal](#6-model-eksekusi-temporal)
7. [Spesifikasi fitur](#7-spesifikasi-fitur)
8. [Spesifikasi CLI](#8-spesifikasi-cli)
9. [Spesifikasi HTTP API & webhook](#9-spesifikasi-http-api--webhook)
10. [Konfigurasi](#10-konfigurasi)
11. [Keamanan](#11-keamanan)
12. [Observability & operasi](#12-observability--operasi)
13. [Berdampingan dengan pipeline lama & migrasi](#13-berdampingan-dengan-pipeline-lama--migrasi)
14. [Pengujian & kriteria penerimaan](#14-pengujian--kriteria-penerimaan)
15. [Risiko & mitigasi](#15-risiko--mitigasi)
16. [Keputusan terbuka](#16-keputusan-terbuka)
17. [Roadmap & riwayat versi](#17-roadmap--riwayat-versi)
18. [Glosarium](#18-glosarium)

---

## 1. Ringkasan

`doa` adalah CLI Python yang menjalankan pekerjaan DevOps sebagai **workflow Temporal**. Awalnya doa
menggantikan fungsi build `bq` (build-q). Sekarang doa menjalankan seluruh alur rilis sebuah commit:
build image, scan keamanan, dan update tag image di repo GitOps, baik per langkah maupun sebagai satu
pipeline. Pemicunya bisa manual, API, atau push GitHub yang dialihkan dari pipeline lama per repo.

Sifat yang sama di semua fitur (kecuali `doa argocd`, yang membaca ArgoCD langsung tanpa workflow):

| Sifat | Arti |
|---|---|
| **Async** | Setiap perintah langsung kembali dengan workflow id; pekerjaan berjalan di worker. |
| **Durable** | Worker restart atau laptop tidur tidak menghilangkan pekerjaan; workflow lanjut saat worker hidup lagi. |
| **Bisa diikuti** | `doa follow <id>`, `doa status <id>`, Temporal UI, atau HTTP API: langkah, log terakhir, hasil. |
| **Idempoten per commit** | Workflow id dibentuk dari repo + tag/sha. Permintaan ganda menempel ke run yang sedang berjalan; image yang sudah ada tidak dibangun ulang. |
| **Aman secara default** | Kredensial tidak pernah masuk history Temporal, argv, heartbeat, atau log. Penulisan ke repo GitOps mati secara default dan hanya bisa diaktifkan di server. PR GitOps tidak pernah di-merge oleh doa. |
| **Satu sumber konfigurasi** | `~/.doa/.env` (600) atau environment pod; bisa dimigrasi dari bq. |
| **Dua cara pakai** | Mode langsung (CLI ↔ Temporal) atau mode klien (CLI ↔ HTTP API saja, tanpa token GitHub/Docker Hub di laptop). |

### Peta fitur

| Fitur | Perintah utama | Workflow | Sejak | Status |
|---|---|---|---|---|
| Build & push image | `doa build REPO REF` | `BuildWorkflow` | v0.1 | Produksi tim |
| Build lokal (tanpa kuota Build Cloud) | `doa build … --local` | `BuildWorkflow` (activity `local_build`) | v0.1 | Tersedia, dibatasi `API_ALLOWED_MODES` |
| Mode aman build | otomatis | pre-flight Dockerfile + pemeriksaan image | v0.2.1 | Produksi tim |
| HTTP API + CLI mode klien | `doa api`, `DOA_API_URL` | — | v0.2 | Produksi tim |
| DevSecOps scan | `doa scan REPO REF`, `doa build --scan` | `DevSecOpsWorkflow` | v0.3.0 | Produksi tim |
| Lokasi manifest GitOps | `doa gitops resolve REPO REF` | — (activity langsung) | v0.4.0 | Produksi tim (read-only) |
| Rencana update GitOps | `doa gitops deploy … --dry-run` | — | v0.4.0 | Produksi tim (read-only) |
| Update GitOps (push/PR) | `doa gitops deploy`, `doa build --deploy` | `GitopsWorkflow` | v0.5.0 | Aktif di cluster sejak 2026-12-23 (`GITOPS_WRITE=true`); default kode tetap mati |
| Pipeline end-to-end | `doa pipeline run REPO REF` | `PipelineWorkflow` | v0.6.0 | Dipakai tim; stage gitops membuat PR |
| Relay dari pipeline lama (saklar engine per repo) | `POST /v1/pipelines/relay` | `PipelineWorkflow` | v0.7.0 | Aktif untuk repo yang dipindahkan |
| Catatan status ke PocketBase | otomatis bila `STATUS_PB_URL` diisi | activity `mirror_pipeline` | v0.8.0 | Aktif di cluster |
| Webhook GitHub → pipeline | `POST /v1/hooks/github` | `PipelineWorkflow` | v0.6.0 | Ada, nonaktif (tanpa secret) |
| Perkiraan kuota Build Cloud | `doa quota` | — | v0.1 | Produksi tim |
| Status ArgoCD (hanya baca) | `doa argocd app …` | — (REST API langsung) | v0.9.0 | Tersedia di CLI |
| Login ArgoCD | `doa argocd login` | — | v0.9.0 | Tersedia di CLI |

## 2. Latar belakang & masalah

| # | Masalah | Dampak |
|---|---|---|
| P1 | Build terikat terminal (bq sinkron); terminal tertutup = build hilang | Build diulang, status tidak jelas |
| P2 | Tidak ada id untuk diikuti orang lain atau agent | Pemantauan manual, tidak ada jejak audit |
| P3 | Build ganda ke tag yang sama hanya dicegah skrip `ps` | Push saling membatalkan (`context canceled`) |
| P4 | Kredensial tersebar di banyak tempat (env, file bq, cache database, `gh`) | Token kedaluwarsa tidak terdeteksi (401) |
| P5 | Retry manual untuk gangguan sementara (TLS/i-o timeout) | Gangguan jaringan sesaat menggagalkan build |
| P6 | Status satu rilis tersebar: webhook service, CI runner, tabel status, layanan GitOps | Sulit menjawab "commit ini sudah sampai mana?" |
| P7 | Scan keamanan berjalan di pipeline terpisah tanpa gerbang ke deploy | Temuan CRITICAL tetap bisa ter-deploy |
| P8 | Update manifest GitOps lewat layanan terpisah yang rapuh | Satu layanan lambat menghentikan rilis semua repo |
| P9 | Retry dan pembatalan pipeline dilakukan manual lewat beberapa UI | Pekerjaan berulang, kerja setengah jalan |
| P10 | Build lama memakai build-arg kredensial dan provenance penuh | Token bisa tersimpan di metadata image |
| P11 | Status setelah PR di-merge hanya terlihat di UI atau CLI ArgoCD yang perlu sesi login sendiri | Pemeriksaan hasil deploy terpisah dari alur rilis |

## 3. Tujuan & non-tujuan

**Tujuan**

| # | Tujuan | Dipenuhi oleh |
|---|---|---|
| G1 | Paritas hasil build dengan bq (tag, build-arg, secret, builder cloud, push) | `BuildWorkflow` (v0.1) |
| G2 | Semua pekerjaan async dengan id deterministik, bisa diikuti dari mana saja | Workflow id per commit, query `progress` |
| G3 | Tidak ada kerja ganda untuk commit yang sama | `id_conflict_policy=FAIL` + cek image + id child yang sama |
| G4 | Konfigurasi & kredensial di satu tempat; laptop pengguna tidak perlu kredensial | `~/.doa/.env`, mode klien |
| G5 | Kredensial tidak pernah masuk history, argv, heartbeat, log, maupun image | Mode aman, masking, BuildKit secret |
| G6 | Retry otomatis hanya untuk gangguan sementara; error nyata gagal cepat | Klasifikasi error per activity |
| G7 | Scan keamanan dengan gerbang opsional sebelum deploy | `DevSecOpsWorkflow`, `--fail-on` |
| G8 | Update GitOps lewat PR/push yang dapat diaudit, tanpa merge otomatis | `GitopsWorkflow` |
| G9 | Satu id untuk seluruh rilis satu commit: checkout → build → push → scan → gitops | `PipelineWorkflow` |
| G10 | Bisa berjalan berdampingan dengan pipeline lama dan dipindah per repo | Isolasi, dedupe, relay per repo (v0.7.0), status di dashboard yang sama (v0.8.0) |
| G11 | Hasil deploy bisa diperiksa dari CLI yang sama tanpa hak mengubah cluster | `doa argocd app` dengan token read-only (v0.9.0) |

**Non-tujuan**

- Me-merge PR GitOps atau melakukan sync ArgoCD (`doa argocd` hanya baca).
- Membuat tag git atau commit ke branch default repo aplikasi.
- Menggantikan semua fungsi bq (TUI, MCP, sops, bootstrap manifest).
- Deploy aplikasi frontend berbasis Docker Compose.
- Mematikan pipeline lama sekaligus; perpindahan dilakukan per repo.

## 4. Pengguna & skenario

| Pengguna | Skenario | Perintah |
|---|---|---|
| DevOps engineer | Rebuild image branch tanpa menunggu terminal | `doa build svc develop --rebuild --follow` |
| DevOps engineer | Rilis tag: build, scan, lalu rencana/PR GitOps dalam satu perintah | `doa pipeline run svc v1.2.3 --fail-on CRITICAL --follow` |
| DevOps engineer | Cek ke mana sebuah ref akan di-deploy | `doa gitops resolve svc v1.2.3` |
| Security | Scan ulang commit tertentu dan lihat ringkasan temuan | `doa scan svc v1.2.3 --follow`, `doa scans` |
| Tim | Melihat riwayat pipeline per repo | `doa pipelines --repo svc` |
| Agent AI / otomasi | Memulai pekerjaan dan memantau lewat HTTP tanpa kredensial | `POST /v1/pipelines`, `GET /v1/pipelines/<id>` |
| DevOps engineer | Memastikan hasil deploy setelah PR di-merge | `doa argocd app wait APP`, `doa argocd app diff APP` |
| Pipeline lama | Meneruskan push repo yang engine-nya `doa` | `POST /v1/pipelines/relay` |
| GitHub (opsional) | Push branch/tag memicu pipeline langsung | `POST /v1/hooks/github` |

---

## 5. Arsitektur

### 5.1 Diagram konteks

```mermaid
flowchart LR
  subgraph user["Pengguna"]
    cli["doa CLI<br/>(laptop / CI / agent)"]
    gh_hook["GitHub webhook<br/>(opsional)"]
    old["Receiver pipeline lama<br/>(saklar engine per repo)"]
  end

  subgraph edge["Gateway (opsional)"]
    gw["API gateway<br/>rate limit, prefix /doa"]
  end

  subgraph cluster["Kubernetes"]
    api["doa api<br/>HTTP :8080"]
    wb["doa worker --role build<br/>queue build-release"]
    ws["doa worker --role scan<br/>queue devsecops"]
    tf["Temporal frontend<br/>namespace devops-tools"]
  end

  subgraph ext["Layanan luar"]
    ghapi["GitHub API & git"]
    hub["Docker Hub"]
    bc["Docker Build Cloud"]
    map["Mapping GitOps<br/>(PocketBase)"]
    rep["Repo laporan scan"]
    notif["Notifikasi"]
    gitops["Repo GitOps"]
    spb["Status pipeline<br/>(PocketBase)"]
    argo["ArgoCD API"]
  end

  cli -- "mode klien: HTTPS + Bearer" --> gw --> api
  gh_hook -. "HMAC" .-> gw
  old -- "relay: token relay" --> gw
  cli -- "doa argocd: HTTPS + token read-only" --> argo
  cli -- "mode langsung: gRPC (tunnel)" --> tf
  api -- gRPC --> tf
  tf <--> wb
  tf <--> ws
  wb --> ghapi
  wb --> bc --> hub
  wb --> hub
  wb --> map
  wb -- "PR / push (GITOPS_WRITE)" --> gitops
  wb -. "best-effort" .-> spb
  ws --> ghapi
  ws --> hub
  ws --> rep
  ws --> notif
```

### 5.2 Mode pemakaian

```mermaid
flowchart TB
  subgraph B["Mode klien: DOA_API_URL + DOA_API_TOKEN (disarankan)"]
    direction LR
    b1["doa CLI<br/>kredensial: hanya token API"] -- "HTTPS Bearer" --> b2["gateway → doa api"] --> b3["Temporal"]
  end
  subgraph A["Mode langsung: DOA_API_URL kosong"]
    direction LR
    a1["doa CLI<br/>kredensial: token GitHub & Docker Hub"] -- "gRPC localhost" --> a2["doa tunnel<br/>kubectl port-forward"] --> a3["Temporal"]
  end
  subgraph C["Worker"]
    direction LR
    c1["doa worker<br/>pod / laptop"] -- "poll task queue" --> c2["Temporal"]
  end
```

| Perintah | Mode langsung | Mode klien |
|---|---|---|
| `build`, `follow`, `status`, `list`, `quota` | ✔ | ✔ |
| `scan`, `scans` | ✔ | ✔ |
| `gitops resolve`, `gitops deploy` | ✔ | ✔ |
| `pipeline run/list/status/retry/cancel`, `pipelines` | ✔ | ✔ |
| `worker`, `api`, `tunnel` | ✔ | — (dijalankan di server / mesin worker) |
| `doctor` | ✔ | ✔ (hanya memeriksa API, token API, dan ArgoCD) |
| `config …` | ✔ | ✔ (file lokal) |
| `argocd app …`, `argocd login` | ✔ | ✔ (langsung ke ArgoCD, tidak lewat `doa api`) |

### 5.3 Komponen deployment

```mermaid
flowchart LR
  subgraph ns["namespace aplikasi CI"]
    direction TB
    API["Deployment doa-api<br/>image doa:X.Y.Z<br/>1 replika · /healthz"]
    WB["Deployment doa-worker<br/>image doa:X.Y.Z<br/>--role build · concurrency 4<br/>grace 600 dtk"]
    WS["Deployment doa-scanner<br/>image doa:X.Y.Z-scanner<br/>--role scan · concurrency 2<br/>trivy + semgrep · limit 1 CPU / 3Gi"]
    SEC["Secret doa-env<br/>(kredensial)"]
    SEC -.-> API
    SEC -.-> WB
    SEC -.-> WS
  end
  T["Temporal frontend :7233<br/>namespace devops-tools"]
  API --> T
  WB --> T
  WS --> T
```

| Komponen | Image | Task queue | Workflow & activity yang dijalankan |
|---|---|---|---|
| `doa api` | `doa:X.Y.Z` | — | Hanya client Temporal (start, query, cancel, list) + activity `gitops resolve/plan` dijalankan inline untuk rencana read-only |
| `doa worker --role build` | `doa:X.Y.Z` | `TEMPORAL_TASK_QUEUE` (`build-release`) | `BuildWorkflow`, `GitopsWorkflow`, `PipelineWorkflow`; activity build, `gitops_update`, `gitops_plan`, `mirror_pipeline` |
| `doa worker --role scan` | `doa:X.Y.Z-scanner` | `TEMPORAL_SCAN_QUEUE` (`devsecops`) | `DevSecOpsWorkflow`; activity `resolve_scan`, `scan_source`, `scan_image`, `publish_report`, `cleanup_scan` |

Image `-scanner` menambah Trivy, Semgrep, dan git di atas image dasar. Worker scan dipisah agar pemakaian
memori Semgrep tidak mengganggu build.

---

## 6. Model eksekusi Temporal

### 6.1 Peta workflow & child

```mermaid
flowchart TB
  P["PipelineWorkflow<br/>pipe-REPO-REF[-SHA7]"]
  B["BuildWorkflow<br/>build-REPO-REFID"]
  S["DevSecOpsWorkflow<br/>scan-REPO-REFID"]
  G["GitopsWorkflow<br/>gitops-REPO-TAG"]

  P -- "child · REQUEST_CANCEL" --> B
  P -- "child · REQUEST_CANCEL<br/>queue scan" --> S
  P -- "child · REQUEST_CANCEL<br/>hanya bila GITOPS_WRITE" --> G
  B -. "child · ABANDON<br/>doa build --scan" .-> S
  B -. "child · ABANDON<br/>doa build --deploy" .-> G

  CLI1["doa build"] --> B
  CLI2["doa scan"] --> S
  CLI3["doa gitops deploy"] --> G
  CLI4["doa pipeline run"] --> P
  RLY["relay pipeline lama"] --> P
```

Pipeline memakai **id child yang sama** dengan perintah per langkah. Bila `doa build svc v1.2.3` sudah berjalan,
pipeline untuk ref yang sama menempel ke build itu, tidak membuat build kedua.

### 6.2 Identitas workflow & kebijakan id

| Workflow | Id | `ref_id` | Kebijakan |
|---|---|---|---|
| Build | `build-<repo>-<ref_id>` | tag `v*` apa adanya; selain itu sha 7 karakter | conflict `FAIL` (CLI menempel ke run berjalan), reuse `ALLOW_DUPLICATE` |
| Scan | `scan-<repo>-<ref_id>` | sama | sama |
| GitOps | `gitops-<repo>-<tag>` | tag image | sama |
| Pipeline | tag: `pipe-<repo>-<tag>`; branch: `pipe-<repo>-<slug-branch>-<sha7>` | sama | sama; retry memakai id yang sama (run baru) |

Repo ditulis tanpa org memakai `GITHUB_ORG`. Nama repo dan ref divalidasi (pola karakter, tanpa `..`) sebelum
workflow dimulai.

### 6.3 Progres & status stage

Setiap workflow menyediakan query `progress`:
`{status, image, sha, error, steps[]}`. Pipeline menambah `stages[]`, `active_child`, dan `warnings[]`.
`steps[]` berisi langkah bertimestamp (`step`, `state`, `note`, `started`, `ended`).

```mermaid
stateDiagram-v2
  [*] --> pending
  pending --> running: stage dimulai
  pending --> skipped: tidak diminta / tidak berlaku
  running --> succeeded
  running --> failed
  running --> skipped: image sudah ada, ref tidak dipetakan, main/master
  running --> cancelled: pipeline dibatalkan
  pending --> cancelled: pipeline dibatalkan
  succeeded --> [*]
  failed --> [*]
  skipped --> [*]
  cancelled --> [*]
```

Status run (Temporal): `RUNNING`, `COMPLETED`, `FAILED`, `CANCELED`, `TERMINATED`, `TIMED_OUT`. Kegagalan
pipeline dilempar sebagai `ApplicationError` tipe `PipelineFailed`; gerbang scan sebagai `ScanGateFailed`.

### 6.4 Memo & daftar riwayat

Workflow menulis memo (bukan search attribute) agar `doa list/scans/pipelines` dan `GET /v1/*` bisa
menampilkan riwayat tanpa membuka history:

| Workflow | Kunci memo |
|---|---|
| Build | `repo`, `ref`, `sha`, `image`, `mode`, `requested_by`, `trigger` (id induk bila child), `outcome` (`skipped`/`failed`/`quota`/`cancelled`; kosong = sukses), `detail`, `build_min`/`local_min` |
| Scan | `kind=scan`, `repo`, `ref`, `sha`, `image`, `env`, `requested_by`, `outcome` (`scanned`/`gate-failed`/`skipped`), `critical`, `high`, `report_url` |
| GitOps | `kind=gitops`, `repo`, `ref`, `sha`, `image`, `requested_by`, `outcome` (status 7.3), `detail`, `pr`, `commit` |
| Pipeline | `kind=pipeline`, `repo`, `ref`, `sha`, `image`, `source` (`manual`/`api`/`hook`/`retry`/`relay`), `requested_by`, `deploy_mode`, `request` (untuk retry), `retry_of`, `outcome`, ringkasan `stages`, `gitops`, `pr` |

### 6.5 Versioning (replay aman)

Perubahan logika workflow yang mengubah urutan perintah dibungkus `workflow.patched(...)`. Run lama tetap
di-replay dengan jalur lama.

| Marker | Versi | Isi |
|---|---|---|
| `doa-memo-v1` | 0.2 | Memo di BuildWorkflow |
| `doa-scan-child-v1` | 0.3.0 | `doa build --scan` sebagai child |
| `doa-gitops-child-v1` | 0.5.0 | `doa build --deploy` sebagai child |
| `doa-build-cancel-v1` | 0.6.1 | Cancel menunggu activity build benar-benar berhenti |
| `doa-pipeline-mirror-v1` | 0.8.0 | Catatan status pipeline ke PocketBase |

Aturan deploy: sebelum mengganti image worker, cek `workflow berjalan = 0` atau pastikan perubahan
memakai marker baru.

### 6.6 Timeout & retry

| Activity | Timeout | Heartbeat | Retry | Non-retryable |
|---|---|---|---|---|
| `resolve_source`, `current_sha` | 2 m / 1 m | — | 3× (5 dtk) | repo/ref tidak ada |
| `check_image` | 1 m | — | 3× | — |
| `cloud_build` / `local_build` | 60 m | 2 m (kirim tiap 5 dtk) | 2× (30 dtk) | `BuildFailed`, `QuotaExceeded`, `UnsafeDockerfile`, `SecretLeak` |
| `verify_image` | 1 m | — | 6× (10 dtk) | — |
| `resolve_scan` | 2 m | — | 3× | — |
| `scan_source` | 45 m | 2 m | 3× (10 dtk) | — |
| `scan_image` | 20 m | 2 m | 6× (10 dtk, konstan) | — |
| `publish_report` | 15 m | 2 m | 3× | — |
| `gitops_plan` | 2 m | — | 3× | `GitopsRequestError`, `ConfigError` |
| `gitops_update` | 3 m | — | 4× (10 dtk) | masalah rencana (lihat 7.3) |
| `mirror_pipeline` | 45 dtk | — | 2× (2 dtk) | — (tidak pernah menggagalkan pipeline) |

### 6.7 Semantik pembatalan

Pembatalan sampai ke activity lewat respons heartbeat. SDK Python men-throttle heartbeat sampai 60 detik
secara default (0,8 × heartbeat timeout), jadi sejak 0.6.1 worker memakai
`max_heartbeat_throttle_interval=5s`, dan `BuildWorkflow` memakai `WAIT_CANCELLATION_COMPLETED`.

```mermaid
sequenceDiagram
  autonumber
  participant U as doa CLI
  participant A as doa api
  participant P as PipelineWorkflow
  participant B as BuildWorkflow (child)
  participant W as activity cloud_build
  participant X as proses buildx

  U->>A: POST /v1/pipelines/{id}/cancel
  A->>P: request cancel
  A-->>U: 202 {cancel_requested: true}
  P->>B: cancel child (REQUEST_CANCEL)
  B->>W: request cancel activity
  Note over W: diterima pada respons heartbeat berikutnya (≤ 5 dtk)
  W->>X: kill()
  X-->>W: exit
  W-->>B: CancelledError (activity selesai)
  B-->>P: child CANCELED (memo outcome=cancelled)
  Note over P: pipeline CANCELED · build=cancelled, stage lain skipped
  U->>A: GET /v1/pipelines/{id} (doa follow)
  A-->>U: status CANCELED + stages
```

Child yang dibatalkan muncul di workflow induk sebagai `ChildWorkflowError` dengan cause `CancelledError`,
bukan `asyncio.CancelledError`. Helper `_is_cancel` mendeteksinya agar pipeline tercatat `cancelled`, bukan
`succeeded` atau `failed`.

---

## 7. Spesifikasi fitur

### 7.1 Build image (`BuildWorkflow`) — rincian: [PRD-build.md](PRD-build.md)

```mermaid
flowchart TD
  s([doa build REPO REF]) --> r["resolve_source<br/>sha, cicd.json, ref_id, BRANCH, image"]
  r --> c{"check_image<br/>tag sudah ada?"}
  c -- "ya, tanpa --rebuild" --> sk(["skipped-exists"])
  c -- "tidak / --rebuild" --> pf["pre-flight Dockerfile<br/>(mode aman)"]
  pf -- "ARG kredensial tanpa secret mount" --> uf(["gagal UnsafeDockerfile"])
  pf --> b["cloud_build / local_build<br/>buildx build --push"]
  b -- "gangguan sementara" --> b
  b -- "pesan kuota" --> q(["gagal QuotaExceeded"])
  b --> sec["cek kebocoran kredensial<br/>history + provenance"]
  sec -- "token ditemukan" --> lk(["gagal SecretLeak"])
  sec --> v["verify_image<br/>digest & last_pushed"]
  v --> m["current_sha<br/>ref_moved?"]
  m --> ok(["built"])
  ok -. "--scan" .-> S["child DevSecOpsWorkflow"]
  ok -. "--deploy" .-> G["child GitopsWorkflow"]
```

| Aturan | Isi |
|---|---|
| `ref_id` | ref cocok `^v\d` → ref apa adanya; selain itu 7 karakter sha |
| Nama image (0.9.1) | selalu `DOCKERHUB_ORG/<nama repo>`; `IMAGE` di `cicd.json` diabaikan karena sering berisi nama lama atau milik service lain. Versi 0.8.1 ke bawah masih memakai `IMAGE` |
| `BRANCH` (build-arg) | `v*` → `production`; `develop`/`staging`/`sandbox` → sama; `development` di repo FE → `develop`; lainnya → `staging` |
| Build-arg otomatis | `BRANCH`, `PORT`, `PORT2`, `PROJECT` dari `cicd.json`; `IMAGE_TAG=<tag>` untuk tag `v*` |
| Build-arg dari pengguna | `--build-arg K=V`; nama mirip kredensial (`TOKEN`, `PASSWORD`, `SECRET`, …) ditolak |
| Secret BuildKit | `GIT_AUTH_TOKEN` (git context https), `netrc` (file atau dibuat sementara 0600), `github_user`, `github_token` |
| Provenance | `mode=min` |
| Klasifikasi error | TLS/i-o timeout, connection reset, 50x, EOF, context canceled → `TransientBuildError` (retry); pesan kuota → `QuotaExceeded`; lainnya → `BuildFailed` |
| Mode lokal | builder `docker-container` di mesin worker, batas memory/CPU, push dengan login yang sama |
| Cancel | buildx di-kill sebelum push (0.6.1); child berakhir `CANCELED` |

### 7.2 DevSecOps scan (`DevSecOpsWorkflow`) — rincian: [PRD-devsecops.md](PRD-devsecops.md)

```mermaid
flowchart TD
  s([doa scan REPO REF]) --> t["resolve_scan<br/>env, tag, image, path laporan"]
  t --> sk{"main/master<br/>tanpa --force?"}
  sk -- ya --> skip(["skipped"])
  sk -- tidak --> src["scan_source<br/>trivy fs (vuln, secret, misconfig) + semgrep"]
  src --> img["scan_image<br/>trivy image"]
  img --> pub["publish_report<br/>commit laporan · notifikasi · SCAN_HOOK"]
  pub --> cl["cleanup_scan"]
  cl --> g{"--fail-on?"}
  g -- tidak --> done(["scanned (report-only)"])
  g -- ya --> ev{"temuan ≥ ambang<br/>atau scanner trivy gagal?"}
  ev -- ya --> gf(["gagal ScanGateFailed"])
  ev -- tidak --> done
```

| Aturan | Isi |
|---|---|
| Env & tag target | `develop`/`staging`/`sandbox` → env sama, tag sha7; `v*` → `production`, tag apa adanya; `main`/`master` dilewati kecuali `--force` |
| Scanner | `trivy-fs`, `trivy-image`, `semgrep` (subset lewat `--only`); satu scanner gagal tidak menghentikan yang lain |
| Laporan | `REPORT_REPO/<repo>/<env>/latest.md` + `history/<waktu>.md` + JSON mentah; kosong = tidak di-commit |
| Notifikasi | `NOTIF_URL` (POST JSON), kosong = tanpa notif; `SCAN_HOOK` opsional (non-fatal) |
| Gerbang | `CRITICAL` → gagal bila ada CRITICAL di image/source; `HIGH` → CRITICAL atau HIGH |
| Gagal-tertutup (0.6.2) | scanner trivy yang diminta tetapi tidak menghasilkan data menggagalkan gerbang ("trivy-image gagal (tanpa hasil)") |

### 7.3 Update GitOps (`doa gitops`, `GitopsWorkflow`) — rincian: [PRD-gitops.md](PRD-gitops.md)

```mermaid
flowchart TD
  s([REPO REF TAG]) --> m["mapping (cache TTL 60 dtk)<br/>src_repo + src_ref → repo GitOps, branch, file, namespace, mode"]
  m --> nr{"ada rute?"}
  nr -- tidak --> P1(["no-route"])
  nr -- ya --> dead{"repo GitOps mati?"}
  dead -- ya --> P2(["dead-repo"])
  dead -- tidak --> f{"file & baris image<br/>ditemukan?"}
  f -- tidak --> P3(["not-found / no-match"])
  f -- ya --> im{"image tag ada<br/>di registry?"}
  im -- tidak --> P4(["image-missing"])
  im -- ya --> dg{"tag lebih lama<br/>dari yang dipakai?"}
  dg -- "ya, tanpa --allow-downgrade" --> P5(["downgrade"])
  dg -- tidak --> same{"sudah memakai tag ini?"}
  same -- ya --> NC(["no-change"])
  same -- tidak --> pr{"PR terbuka untuk<br/>file + tag ini?"}
  pr -- ya --> PE(["pr-exists"])
  pr -- tidak --> plan(["rencana: would-pr / would-push"])
  plan -- "GITOPS_WRITE=true" --> w["gitops_update"]
  w --> R1(["pr-created / pushed"])
```

| Status | Arti | Dianggap |
|---|---|---|
| `would-pr`, `would-push` | rencana (dry-run) | sukses (rencana) |
| `pr-created`, `pushed` | doa menulis branch + PR, atau push langsung (mode push dari mapping) | sukses |
| `pr-exists` | PR untuk file + tag yang sama sudah terbuka (oleh siapa pun) | sukses, tanpa tulis |
| `no-change` | manifest sudah memakai tag ini | sukses |
| `no-route`, `dead-repo`, `not-found`, `no-match`, `image-missing`, `downgrade` | masalah | gagal (`no-route` di pipeline = stage dilewati) |

Ref yang dipetakan: branch `develop`/`development`, `staging`, `sandbox`, tag `v*` dan `v*-sls`. doa **tidak pernah
me-merge PR**. Penulisan hanya bila `GITOPS_WRITE=true` di worker **dan** API; token tulis `GITOPS_TOKEN`
(sebaiknya akun bot).

### 7.4 Pipeline end-to-end (`PipelineWorkflow`) — rincian: [PRD-pipeline.md](PRD-pipeline.md)

```mermaid
flowchart LR
  ck["checkout<br/>resolve_source"] --> bd["build<br/>child BuildWorkflow"]
  bd --> ps["push<br/>digest dari build"]
  ps -- paralel --> sc["scan<br/>child DevSecOpsWorkflow<br/>(queue scan)"]
  ps -- paralel --> go["gitops<br/>gitops_plan → child GitopsWorkflow"]
  sc -. "--fail-on: gitops menunggu scan lolos" .-> go
  classDef ci fill:#e8f1ff,stroke:#5b8def
  classDef cd fill:#eafbea,stroke:#3fa34d
  class ck,bd,ps,sc ci
  class go cd
```

| Stage | Fase | Isi | Dilewati bila |
|---|---|---|---|
| `checkout` | CI | sha, image, `cicd.json`; peringatan bila `sha` pemicu ≠ sha ref | — |
| `build` | CI | child `BuildWorkflow` (id sama dengan `doa build`) | image sudah ada (tanpa `--rebuild`) |
| `push` | CI | digest & arsitektur dari hasil build | tidak ada build |
| `scan` | CI | child `DevSecOpsWorkflow`; paralel dengan gitops, kecuali ada `--fail-on` | `--no-scan`, main/master tanpa `--force-scan`, retry dengan scan sebelumnya sukses |
| `gitops` | CD | `gitops_plan`; tulis lewat child `GitopsWorkflow` hanya bila `GITOPS_WRITE` | `--no-deploy`, `no-route` |

Aturan hasil:

- Build gagal → pipeline gagal; stage sisanya `skipped`.
- Scan gagal tanpa gerbang → non-fatal (peringatan). Semua scanner gagal → stage `failed` + peringatan, bukan "CRITICAL 0".
- Gerbang scan gagal → gitops dilewati, pipeline gagal.
- Masalah gitops (selain `no-route`) → pipeline gagal.
- `retry` hanya untuk run gagal/dibatalkan, pada commit yang sama (409 bila ref sudah bergeser, masih berjalan, atau sudah sukses).

```mermaid
sequenceDiagram
  autonumber
  participant U as doa CLI (mode klien)
  participant A as doa api
  participant T as Temporal
  participant P as PipelineWorkflow
  participant B as BuildWorkflow
  participant S as DevSecOpsWorkflow
  participant G as gitops_plan / GitopsWorkflow

  U->>A: POST /v1/pipelines {repo, ref, fail_on}
  A->>A: validasi + resolve sha (GitHub API)
  A->>T: start pipe-REPO-REF (conflict FAIL → kembalikan run berjalan)
  A-->>U: 202 {workflow_id, run_id, started, deploy_mode}
  T->>P: run
  P->>P: checkout (resolve_source)
  P->>B: child build-REPO-REFID
  B-->>P: built / skipped-exists (digest)
  P->>S: child scan-REPO-REFID (queue scan)
  alt tanpa --fail-on
    P->>G: gitops_plan (paralel dengan scan)
    S-->>P: ringkasan temuan (non-fatal)
  else dengan --fail-on
    S-->>P: lolos / ScanGateFailed
    P->>G: gitops_plan (hanya bila lolos)
  end
  G-->>P: no-change / pr-exists / would-pr / pr-created
  loop doa follow (tiap 2–5 dtk)
    U->>A: GET /v1/pipelines/{id}
    A->>T: query progress + heartbeat child aktif
    A-->>U: stages, langkah child, tail log
  end
```

### 7.5 Catatan status ke PocketBase (v0.8.0) — rincian: [PRD-pipeline.md](PRD-pipeline.md) §4b

Bila `STATUS_PB_URL` diisi, `PipelineWorkflow` menyalin statusnya ke tabel yang sudah dibaca dashboard pipeline
lama, sehingga pipeline doa dan pipeline lama tampil di satu daftar.

| Aturan | Isi |
|---|---|
| Waktu | saat build dimulai, setelah push, sebelum dan sesudah gitops, lalu di akhir; hanya stage yang berubah yang dikirim |
| Record pipeline | `dedup_key = doa:<workflow id>`; `source` = `manual` / `action` / `webhook` sesuai asal pemicu |
| Record stage | satu per stage, `source = doa`; stage yang dibatalkan dicatat `failed` |
| Kegagalan | best-effort: PocketBase lambat atau mati tidak menggagalkan pipeline |
| Sumber kebenaran | tetap Temporal; doa tidak membaca kembali tabel ini |

### 7.6 ArgoCD (`doa argocd`, v0.9.0)

Pemeriksaan harian ArgoCD lewat REST API dan token, tanpa binary `argocd`. Nama perintah mengikuti CLI asli.
Fitur ini berjalan di mesin pemakai: tidak lewat Temporal maupun `doa api`.

```mermaid
sequenceDiagram
  autonumber
  participant U as Pengguna
  participant D as doa CLI
  participant B as Browser (SSO)
  participant A as ArgoCD API

  U->>D: doa argocd app list
  D->>A: GET applications (token tersimpan)
  alt token berlaku
    A-->>D: daftar aplikasi
  else kedaluwarsa / dicabut / kosong
    D-->>U: tawarkan login ulang (hanya di terminal)
    D->>B: buka login OIDC + PKCE
    B-->>D: kode login ke localhost
    D->>D: tukar kode menjadi sesi (di memori)
    D->>A: terbitkan token DOA_ARGOCD_ACCOUNT
    A-->>D: token baru, disimpan ke .env (600)
    D->>A: ulangi perintah awal
    A-->>D: daftar aplikasi
  end
  D-->>U: tabel atau JSON
```

| Aturan | Isi |
|---|---|
| Hanya baca | tidak ada `sync`, `delete`, atau perintah lain yang mengubah cluster; `--refresh` hanya meminta perbandingan ulang dengan git |
| Token | hanya dipakai di mesin pemakai; URL wajib HTTPS; redirect ditolak |
| Tanpa hak menerbitkan token | sesi login sendiri yang disimpan: umur lebih pendek, hak akses sama dengan pemakai |
| Di skrip / CI | tidak ada pertanyaan; perintah gagal dengan petunjuk `doa argocd login` |
| `diff` | hasil perbandingan server; data `Secret` dan env mirip kredensial disamarkan. `logs` tampil apa adanya |

---

## 8. Spesifikasi CLI

### 8.1 Pohon perintah

```mermaid
flowchart LR
  doa((doa)) --> cfg[config] --> c1["init · show · path · set · migrate"]
  doa --> diag["doctor · tunnel · quota"]
  doa --> srv["worker · api"]
  doa --> bld["build"]
  doa --> scn["scan · scans"]
  doa --> gop["gitops"] --> g1["resolve · deploy"]
  doa --> pip["pipeline"] --> p1["run · list · status · retry · cancel"]
  doa --> pips["pipelines"]
  doa --> arg["argocd"] --> a1["login · app list/get/diff/history/logs/wait"]
  doa --> mon["follow · status · list"]
```

Global: `doa [-c KEY=VALUE]… [--env-file PATH] <perintah>`, `doa --version`. `REPO` boleh `nama` (org dari
`GITHUB_ORG`) atau `org/nama`.

### 8.2 Konfigurasi & diagnosis

| Perintah | Fungsi | Exit |
|---|---|---|
| `config init [--force]` | tulis template `~/.doa/.env` (700/600) | 0 / 1 bila sudah ada |
| `config migrate [--from-bq] [--bq-env PATH] [--no-gh] [--from FILE]… [--set K=V]…` | migrasi dari bq / file env lain | 0 / 1 tanpa sumber |
| `config show` | nilai efektif + sumber (`default`/`file`/`env`/`cli`); rahasia `****** (n karakter)` | 0 |
| `config set KEY=VALUE…` / `config set KEY` | ubah nilai; tanpa nilai → input tersembunyi; cadangan `.env.bak-<waktu>` | 0 |
| `config path` | lokasi file | 0 |
| `doctor` | izin file, key wajib, buildx cloud, docker CLI, token GitHub & Docker Hub (uji nyata), namespace Temporal; baris ArgoCD opsional (akun, umur token) dan tidak menggagalkan pemeriksaan | 0 semua ✔ / 1 |
| `tunnel` | `kubectl port-forward` ke frontend Temporal dengan sambung ulang | berjalan terus |
| `quota [--days N]` | perkiraan pemakaian Docker Build Cloud dari riwayat (default 7 hari), build terhenti kuota, link dashboard | 0 |

### 8.3 Server

| Perintah | Fungsi |
|---|---|
| `worker [--role build\|scan] [--concurrency N] [--grace S]` | `build`: Build/Gitops/PipelineWorkflow di `TEMPORAL_TASK_QUEUE`; `scan`: DevSecOpsWorkflow di `TEMPORAL_SCAN_QUEUE`. SIGTERM → berhenti ambil tugas, tunggu tugas berjalan maks S detik (pod: 600). Heartbeat throttle 5 dtk |
| `api [--listen HOST:PORT]` | HTTP API (bagian 9); banner menampilkan `gitops write=on/off · webhook pipeline=on/off` |

### 8.4 Build, scan, gitops

| Perintah | Opsi | Keterangan |
|---|---|---|
| `build REPO REF` | `--rebuild`, `--local`\|`--cloud`, `--platform P`, `--build-arg K=V`…, `--scan`, `--deploy`, `--follow` | build async; `--scan`/`--deploy` sebagai child setelah image siap |
| `scan REPO REF` | `--only S1,S2`, `--fail-on CRITICAL\|HIGH`, `--force`, `--follow` | exit 1 bila gerbang gagal (dengan `--follow`) |
| `scans` | `--limit N` | scan terakhir: status, env, CRITICAL/HIGH |
| `gitops resolve REPO REF` | `--json` | repo GitOps, branch, file, namespace, mode (PR/push), sumber mapping |
| `gitops deploy REPO REF` | `--tag T`, `--dry-run`, `--allow-downgrade`, `--follow`, `--json` | `--dry-run` = rencana + diff; tanpa itu → `GitopsWorkflow` (403 bila `GITOPS_WRITE` mati) |

### 8.5 Pipeline

| Perintah | Opsi | Keterangan |
|---|---|---|
| `pipeline run REPO REF` | `--no-scan`, `--no-deploy`, `--fail-on CRITICAL\|HIGH`, `--force-scan`, `--rebuild`, `--local`\|`--cloud`, `--platform`, `--build-arg K=V`…, `--sha SHA`, `--follow` | mulai pipeline; permintaan ganda menempel ke run berjalan |
| `pipeline list` / `pipelines` | `--limit N`, `--repo R` | riwayat: waktu, status, durasi, id, status per stage, peminta |
| `pipeline status ID` | — | status per stage (teks) |
| `pipeline retry ID` | `--follow` | ulangi commit yang sama; scan yang sudah sukses tidak diulang |
| `pipeline cancel ID` | — | batalkan; child build/scan/gitops ikut dibatalkan |

### 8.6 Pemantauan

| Perintah | Fungsi |
|---|---|
| `follow ID [--interval S]` | `build-…`, `scan-…`, `gitops-…`, `pipe-…`: cetak langkah, tail log (heartbeat) atau log lokal, lalu ringkasan. `build --scan/--deploy` menyambung ke child; `pipe-…` menampilkan child aktif tanpa menyambung |
| `status ID` | JSON: status, memo, progress, heartbeat; untuk pipeline juga `child` (progress + heartbeat child aktif) |
| `list [--limit N]` | build terakhir |

Contoh keluaran `doa pipeline run svc v1.2.3 --fail-on CRITICAL --follow`:

```text
🚀 Pipeline dimulai (async): <org>/svc:v1.2.3  (<org>/svc@v1.2.3 bd8439d)
   stage       : checkout → build → push → scan → gitops
   gitops      : rencana saja (GITOPS_WRITE mati)
[12:47:45] ▶ checkout        running
[12:47:48] ✔ checkout        done     <org>/svc@v1.2.3 = bd8439d → <org>/svc:v1.2.3 (BRANCH=production)
[12:47:48]   ▶ cloud_build   running
    │ #14 pushing manifest for docker.io/<org>/svc:v1.2.3@sha256:… done
[12:49:11] ✔ build           done     79s
[12:49:11] ✔ push            done     sha256:f4de80a897e9… amd64
[12:53:00]   ✔ scan_source   done     trivy fs: 1 CRITICAL / 3 HIGH, secret 0 · semgrep: 1 ERROR / 7 WARNING
[12:53:25] ✖ scan            failed   gerbang fail_on=CRITICAL gagal: image.CRITICAL=1, source.CRITICAL=1

[12:53:25] status workflow: FAILED
   ⏭ gitops    skipped    dilewati: scan gagal (gerbang) …
❌ scan gagal (gerbang): gerbang fail_on=CRITICAL gagal: image.CRITICAL=1, source.CRITICAL=1
   ulangi (commit yang sama): doa pipeline retry pipe-svc-v1.2.3
```

### 8.7 ArgoCD

| Perintah | Opsi | Keterangan |
|---|---|---|
| `argocd login` | `--username U`, `--no-browser`, `--days N` (90) | SSO lewat browser, atau password akun lokal dengan `--username`; token disimpan ke `~/.doa/.env` |
| `argocd app list` | `--context C`, `--project P`, `--oos` | sync, health, revision, context; `--oos` = belum Synced |
| `argocd app get APP` | `--refresh`\|`--hard-refresh` | detail, kondisi error, resource bermasalah, image |
| `argocd app diff APP` | — | beda live → git; exit 1 bila ada beda |
| `argocd app history APP` | — | riwayat deploy |
| `argocd app logs APP` | `--name N`, `--kind K`, `--container C`, `--tail N` | log pod |
| `argocd app wait APP` | `--timeout S`, `--interval S` | tunggu Synced dan Healthy; exit 1 bila waktu habis |

Semua perintah `app` mendukung `--json`.

### 8.8 Exit code

| Kode | Arti |
|---|---|
| 0 | perintah diterima / workflow sukses (dengan `--follow`) |
| 1 | workflow gagal/dibatalkan (dengan `--follow`), gerbang scan gagal, validasi/konfigurasi gagal, HTTP 4xx/5xx di mode klien, `argocd app diff` menemukan beda, `argocd app wait` kehabisan waktu |
| 2 | argumen tidak valid (argparse) |

---

## 9. Spesifikasi HTTP API & webhook

### 9.1 Umum

| Hal | Nilai |
|---|---|
| Implementasi | stdlib `ThreadingHTTPServer` + satu event loop asyncio di thread terpisah yang memegang client Temporal |
| Auth | `Authorization: Bearer <token>`; token dari `API_TOKENS` (`nama:token,…`, min 16 karakter); nama dicatat sebagai `requested_by`. Token bernama `relay` hanya diterima di `POST /v1/pipelines/relay` |
| Batas body | 16 KiB (webhook 1 MiB) |
| `limit` daftar | 1–50 (default 10) |
| Klien tidak bisa menentukan | `gitops_write`, `scan_queue`, `skip`, `source` (diisi server) |

### 9.2 Endpoint

| Method & path | Body / query | Respons | Kode lain |
|---|---|---|---|
| `GET /healthz` | — | `{ok, version}` (tanpa token) | — |
| `POST /v1/builds` | `{repo, ref, rebuild?, platform?, build_args?, mode?, scan?, deploy?}` | 202 `{workflow_id, run_id, started, image, …}` | 400, 403 (`deploy` saat write mati) |
| `GET /v1/builds` | `limit` | daftar build | — |
| `GET /v1/builds/<id>` | — | status, memo, progress, heartbeat, hasil/error | 400, 404 |
| `GET /v1/quota` | `days` (≤ 30) | ringkasan pemakaian | — |
| `POST /v1/scans` | `{repo, ref, scanners?, fail_on?, force?}` | 202 | 400 |
| `GET /v1/scans`, `GET /v1/scans/<id>` | `limit` | daftar / status scan | 400, 404 |
| `GET /v1/gitops/routes` | `repo`, `ref` | lokasi manifest | 400, 404 |
| `POST /v1/gitops` | `{repo, ref, tag?, allow_downgrade?, dry_run?}` | 200 rencana (`dry_run: true`) / 202 `GitopsWorkflow` | 403 bila write mati |
| `GET /v1/gitops/<id>` | — | status update GitOps | 400, 404 |
| `POST /v1/pipelines` | `{repo, ref, scan?, deploy?, fail_on?, force_scan?, rebuild?, mode?, platform?, build_args?, sha?}` | 202 `{workflow_id, run_id, started, deploy_mode, warnings}` | 400, 404 (repo/ref) |
| `GET /v1/pipelines` | `limit`, `repo` | daftar pipeline (memo) | 400 |
| `GET /v1/pipelines/<id>` | — | status, `progress.stages`, `child` (progress + heartbeat child aktif), hasil/error | 400 (bukan `pipe-…`), 404 |
| `POST /v1/pipelines/<id>/retry` | — | 202 run baru (`retry_of`) | 409 berjalan / sudah sukses / ref bergeser, 404 |
| `POST /v1/pipelines/<id>/cancel` | — | 202 `{cancel_requested: true}` | 409 tidak berjalan, 404 |
| `POST /v1/pipelines/relay` | `{repo, ref, sha?, author?, requested_by?, origin?, commit_msg?, delivery_id?, force?}` | 202 `started`/`running`, 200 `duplicate`/`skipped` | 400, 404 |
| `POST /v1/hooks/github` | payload GitHub | 202 pipeline / 200 `{ignored}` | 404 nonaktif, 401 signature, 400 |

### 9.3 Kode status

| Kode | Kapan |
|---|---|
| 200 / 202 | sukses / workflow dimulai atau menempel ke run berjalan (`started=false`) |
| 400 | input tidak valid (repo, ref, `fail_on`, mode, `limit`, id bukan prefix yang benar, build-arg kredensial) |
| 401 | token tidak ada/salah; signature webhook salah |
| 403 | penulisan GitOps diminta saat `GITOPS_WRITE=false`; token `relay` dipakai di endpoint lain |
| 404 | endpoint/workflow tidak ada; repo/ref tidak ditemukan; webhook nonaktif |
| 409 | konflik status (retry/cancel tidak berlaku) |
| 429 | dibatasi gateway (rate limit) |
| 500 | error tak terduga (pesan dipotong 200 karakter) |

### 9.4 Webhook GitHub → pipeline

```mermaid
sequenceDiagram
  autonumber
  participant GH as GitHub
  participant GW as Gateway
  participant A as doa api
  participant T as Temporal

  GH->>GW: POST /v1/hooks/github (X-Hub-Signature-256, X-GitHub-Event)
  GW->>A: teruskan (tanpa Bearer)
  alt PIPELINE_HOOK_SECRET kosong / dummy
    A-->>GH: 404 nonaktif
  else signature salah
    A-->>GH: 401
  else event bukan push / ref dihapus / repo di luar allow-list / ref di luar pola
    A-->>GH: 200 {ignored: alasan}
  else push valid
    A->>T: start PipelineRequest(source=hook, expect_sha, requested_by=github/PUSHER)
    A-->>GH: 202 {workflow_id, delivery}
  end
```

Allow-list: `PIPELINE_HOOK_REPOS` (glob, kosong = tidak ada repo) dan `PIPELINE_HOOK_REFS` (default
`develop,staging,sandbox,v*`). HMAC diverifikasi sebelum JSON di-parse.

### 9.5 Relay dari pipeline lama (v0.7.0) — rincian: [PRD-pipeline.md](PRD-pipeline.md) §4a

Receiver webhook lama tetap menerima push GitHub, lalu meneruskan payload ke engine yang dipilih **per repo**.
Tabel saklar dan pemetaan gateway berada di luar doa. Rollback satu repo cukup dengan mengubah tabel.

```mermaid
flowchart LR
  gh["push GitHub / CI / dashboard"] --> rc["receiver pipeline lama"]
  rc --> sw{"engine repo ini?"}
  sw -- legacy --> old["pipeline lama"]
  sw -- doa --> rl["POST /v1/pipelines/relay"]
  rl --> mm{"main / master?"}
  mm -- ya --> sk(["200 skipped"])
  mm -- tidak --> dn{"commit ini sudah<br/>COMPLETED?"}
  dn -- "ya, tanpa force" --> dp(["200 duplicate"])
  dn -- tidak --> rn{"masih berjalan?"}
  rn -- ya --> ru(["202 running"])
  rn -- tidak --> st(["202 started<br/>PipelineWorkflow"])
```

`origin` (`manual` / `action` / `webhook`) dan `requested_by` (v0.8.1) hanya untuk catatan; keduanya tidak
mengubah jalannya pipeline.

### 9.6 Gateway (contoh penerapan)

doa api bisa dipasang di belakang API gateway (contoh: KrakenD) dengan prefix `/doa/*` → `doa-api:80`.
Penerapan tim saat v0.6 memakai 16 route `/doa/*` (belum termasuk jalur relay):
- GET: 20 permintaan/detik.
- POST: 30/menit total (`capacity` 30) dan 6/menit per token (kunci header `Authorization`).

`/v1/hooks/github` **tidak** diekspos sampai webhook diaktifkan.

---

## 10. Konfigurasi

### 10.1 Lokasi & prioritas

```mermaid
flowchart LR
  d["default di kode"] --> f["~/.doa/.env<br/>(DOA_HOME, DOA_ENV_FILE, --env-file)"] --> e["environment proses<br/>(pod: Secret doa-env)"] --> c["-c KEY=VALUE"]
  c --> eff(["nilai efektif"])
```

| Item | Nilai |
|---|---|
| Izin | folder 700, file 600; setiap tulis membuat cadangan `.env.bak-<waktu>` (600) |
| Validasi | key tidak dikenal ditolak; key wajib dicek `config show`, `doctor`, dan saat worker start |
| Template | `config init` dan `.env.example` (nilai dummy; test memastikan semua key ada dan rahasia dummy) |
| Section | `temporal`, `github`, `registry`, `build`, `runtime`, `api`, `devsecops`, `gitops`, `pipeline`, `argocd`. Sejak 0.6.0 `gitops` dan `pipeline` ikut ditulis `config set` (sebelumnya key `GITOPS_*` hilang saat tulis ulang). `config set` dan `migrate` membuang key yang belum dikenal versinya, jadi pakai versi yang sama atau lebih baru |

### 10.2 Daftar key

| Key | Default | Wajib | Rahasia | Keterangan |
|---|---|---|---|---|
| **temporal** | | | | |
| TEMPORAL_ADDRESS | localhost:7233 | | | host:port frontend (port lokal `doa tunnel`) |
| TEMPORAL_NAMESPACE | devops-tools | | | namespace |
| TEMPORAL_TASK_QUEUE | build-release | | | queue worker build |
| KUBE_CONTEXT | | | | context kubectl untuk `tunnel` |
| TEMPORAL_K8S_NAMESPACE / TEMPORAL_K8S_SERVICE | temporal / temporal-frontend | | | target `tunnel` |
| **github** | | | | |
| GITHUB_ORG | | ✔ | | org default |
| GITHUB_USER | | | | secret build `github_user`, netrc |
| GITHUB_TOKEN | | ✔ | ✔ | API, git context, secret build |
| **registry** | | | | |
| DOCKERHUB_ORG / DOCKERHUB_USER | | ✔ | | namespace image / user |
| DOCKERHUB_TOKEN | | ✔ | ✔ | access token |
| **build** | | | | |
| CLOUD_BUILDER | | ✔ | | `<org>/<builder>` Docker Build Cloud |
| BUILD_MODE | cloud | | | `cloud` / `local` |
| LOCAL_BUILDER | doa-local | | | builder buildx lokal |
| CLOUD_MINUTES_PLAN | | | | kuota menit/bulan untuk `quota` |
| BUILDX_BIN | (auto) | | | buildx dengan driver cloud |
| GIT_CONTEXT | https | | | `https` / `ssh` |
| BUILD_PLATFORM | linux/amd64 | | | platform default |
| BUILD_MEMORY / BUILD_CPU_PERIOD / BUILD_CPU_QUOTA | 4g / 100000 / 200000 | | | batas resource build |
| BUILD_NETRC | ~/.netrc | | | file netrc; bila tidak ada dibuat sementara |
| FE_REPO_MATCH | `*-fe-*,*-web-*` | | | pola repo frontend |
| **runtime** | | | | |
| DOA_LOG_DIR | ~/.doa/logs | | | log build |
| DOA_LOG_STDOUT | false | | | log build juga ke stdout (container) |
| **api** | | | | |
| DOA_API_URL | | | | mode klien: URL API |
| DOA_API_TOKEN | | | ✔ | mode klien: token Bearer |
| API_LISTEN | 0.0.0.0:8080 | | | server: alamat listen |
| API_TOKENS | | | ✔ | server: `nama:token[,…]` (min 16 karakter) |
| API_ALLOWED_MODES | cloud | | | server: mode build yang boleh diminta |
| **devsecops** | | | | |
| TEMPORAL_SCAN_QUEUE | devsecops | | | queue worker scan |
| TRIVY_BIN / SEMGREP_BIN | trivy / semgrep | | | binary |
| TRIVY_FS_SCANNERS | vuln,secret,misconfig | | | `trivy fs --scanners` |
| SEMGREP_CONFIG | p/default | | | `semgrep --config` |
| SCAN_WORK_DIR | ~/.doa/scans | | | folder kerja (dihapus setelah scan) |
| GIT_SSH_KEY_FILE / GIT_SSH_KNOWN_HOSTS | | | | git ssh untuk scan |
| REPORT_REPO / REPORT_BRANCH | – / main | | | repo laporan (kosong = tidak di-commit) |
| REPORT_GIT_NAME / REPORT_GIT_EMAIL | doa-devsecops / noreply | | | author commit laporan |
| NOTIF_URL | | | | notifikasi (kosong = tanpa notif) |
| SCAN_HOOK | | | | perintah setelah laporan (non-fatal) |
| **gitops** | | | | |
| GITOPS_MAP_URL | | | | URL API mapping (PocketBase) |
| GITOPS_MAP_COLLECTION | gitops_map | | | nama collection mapping |
| GITOPS_MAP_TTL | 60 | | | detik cache mapping |
| GITOPS_ORG | (GITHUB_ORG) | | | org repo GitOps |
| GITOPS_DEAD_REPOS | | | | repo GitOps yang tidak boleh dipakai |
| GITOPS_WRITE | false | | | **kunci tulis**: push/PR ke repo GitOps (worker & API) |
| GITOPS_TOKEN | (GITHUB_TOKEN) | | ✔ | token tulis (sebaiknya akun bot) |
| GITOPS_GIT_NAME / GITOPS_GIT_EMAIL | doa-gitops / noreply | | | committer |
| **pipeline** | | | | |
| PIPELINE_HOOK_SECRET | | | ✔ | secret webhook; kosong/dummy = webhook nonaktif |
| PIPELINE_HOOK_REPOS | | | | glob repo yang boleh dipicu (kosong = tidak ada) |
| PIPELINE_HOOK_REFS | develop,staging,sandbox,v* | | | ref yang memicu |
| STATUS_PB_URL | | | | PocketBase untuk catatan status (kosong = tidak dicatat) |
| STATUS_PB_TRIGGERS / STATUS_PB_STAGES | pipeline_trigger / pipeline_stage | | | collection record pipeline / stage |
| STATUS_PB_IDENTITY / STATUS_PB_AUTH_COLLECTION | – / _superusers | | | akun PocketBase bila perlu login |
| STATUS_PB_PASSWORD | | | ✔ | password akun tersebut |
| **argocd** | | | | |
| DOA_ARGOCD_URL | | | | URL ArgoCD termasuk sub-path |
| DOA_ARGOCD_IN_CLUSTER | in-cluster | | | nama context cluster tempat ArgoCD berjalan |
| DOA_ARGOCD_ACCOUNT | | | | akun read-only yang tokennya diterbitkan `doa argocd login` |
| DOA_ARGOCD_TOKEN | | | ✔ | token API, diisi `doa argocd login` |

### 10.3 Migrasi dari bq

`doa config migrate --from-bq [--bq-env PATH] [--no-gh] [--from FILE]… [--set KEY=VALUE]…`

| bq (`~/.build-q/.env`) | doa | Catatan |
|---|---|---|
| GITHUB_ORG, GITHUB_USER, GITHUB_TOKEN | sama | bila `GH_CLI=true` atau token kosong: `gh auth token` + `gh api user` |
| DOCKERHUB_ORG / REGISTRY_URL | DOCKERHUB_ORG | REGISTRY_URL dipakai bila DOCKERHUB_ORG kosong |
| DOCKERHUB_USER, DOCKERHUB_TOKEN | sama | |
| CLOUD_BUILDER | sama | bila tidak ada: `--set CLOUD_BUILDER=…` |
| BQ_BUILDX_BIN / `~/.build-q/bin/docker-buildx` | BUILDX_BIN | |
| DEFAULT_MEMORY, DEFAULT_CPU_PERIOD, DEFAULT_CPU_QUOTA | BUILD_MEMORY, BUILD_CPU_PERIOD, BUILD_CPU_QUOTA | |
| PB_API_*, GH_CLI, lainnya | (tidak dibawa) | doa tidak memakai cache database untuk kredensial |

---

## 11. Keamanan

### 11.1 Aliran kredensial

```mermaid
flowchart LR
  subgraph store["Penyimpanan"]
    env["~/.doa/.env (600)<br/>atau Secret Kubernetes"]
  end
  subgraph act["Activity (proses worker)"]
    rd["dibaca saat dibutuhkan"]
  end
  subgraph use["Pemakaian"]
    bk["BuildKit secret<br/>(GIT_AUTH_TOKEN, netrc, github_token)"]
    dl["docker login<br/>DOCKER_CONFIG sementara"]
    ga["GIT_ASKPASS / key SSH 0600 sementara"]
    tv["TRIVY_USERNAME / TRIVY_PASSWORD"]
    api_gh["GitHub API (header)"]
  end
  subgraph never["Tidak pernah berisi kredensial"]
    hist["history Temporal<br/>(input, hasil, memo, query, heartbeat)"]
    argv["argv proses"]
    logs["log (dimasking ***)"]
    img["image (history & provenance)"]
  end
  env --> rd --> bk & dl & ga & tv & api_gh
  rd -. "×" .-> hist
  rd -. "×" .-> argv
  rd -. "×" .-> logs
  bk -. "diperiksa setelah push" .-> img
```

### 11.2 Aturan

| Area | Aturan |
|---|---|
| Penyimpanan | Kredensial hanya di `~/.doa/.env` (600) atau environment pod; `config set KEY` tanpa nilai memakai input tersembunyi |
| Workflow | Tidak ada kredensial di input/hasil workflow, memo, query, heartbeat (diverifikasi: 0 token di 35 event history POC) |
| Build | Mode aman: kredensial hanya BuildKit secret; build-arg bernama kredensial ditolak; pre-flight Dockerfile; provenance `mode=min`; image diperiksa setelah push (`SecretLeak` bila token ditemukan) |
| Scan | Token git lewat `GIT_ASKPASS`; token registry lewat env Trivy; folder kerja dihapus; repo laporan wajib privat (JSON mentah bisa memuat potongan secret yang ditemukan) |
| GitOps | Tulis hanya bila `GITOPS_WRITE=true` di server; klien API tidak bisa menyalakannya; tidak pernah merge; pengaman downgrade; token terpisah `GITOPS_TOKEN` |
| API | Bearer min 16 karakter; nama token dicatat sebagai peminta; validasi nama repo/ref; batas body; rate limit di gateway |
| Webhook | HMAC-SHA256 diverifikasi sebelum parse; nonaktif bila secret kosong/dummy; allow-list repo & ref |
| Relay | token khusus bernama `relay` hanya bisa memulai pipeline lewat satu endpoint; mode tulis tetap ditentukan server |
| ArgoCD | token read-only, hanya di mesin pemakai; HTTPS wajib, redirect ditolak; login memakai PKCE, `state`, dan `nonce`; password SSO tidak melewati doa |
| Repo publik | `.env*` (kecuali `.env.example` dummy) dan `*.bak-*` di-ignore; test memastikan `.env.example` hanya dummy |

Rincian mode aman build: [SECURITY.md](SECURITY.md).

---

## 12. Observability & operasi

### 12.1 Pemantauan

| Sumber | Isi |
|---|---|
| `doa follow/status` | langkah, status stage, tail log child aktif (heartbeat), hasil/error |
| `doa list/scans/pipelines` | riwayat dari memo (retensi namespace, default 7 hari) |
| Temporal UI | namespace `devops-tools`; history lengkap tiap run |
| Log build | `~/.doa/logs/<workflow-id>/<run-id>.log` (worker), juga stdout pod bila `DOA_LOG_STDOUT=true` |
| Heartbeat build | tiap 5 dtk: langkah buildx, jumlah baris, durasi, 5 baris terakhir |
| `/healthz` | versi yang berjalan |
| Dashboard pipeline lama | pipeline doa ikut tampil bila `STATUS_PB_URL` diisi (7.5) |
| `doa argocd app` | sync, health, diff, dan log setelah PR di-merge |

### 12.2 Rilis versi doa

```mermaid
flowchart LR
  t["test (pytest)<br/>+ ruff"] --> img["build image<br/>doa:X.Y.Z + doa:X.Y.Z-scanner"]
  img --> chk{"workflow berjalan = 0<br/>atau perubahan di balik patched?"}
  chk -- tidak --> wait["tunggu / tambah marker"] --> chk
  chk -- ya --> ap["kubectl apply -k (api, worker, scanner)"]
  ap --> ro["rollout status"] --> hz["GET /healthz → versi baru"]
  hz --> e2e["uji E2E lewat gateway"]
```

Panduan pemasangan: [DEPLOY.md](DEPLOY.md). Namespace Temporal dibuat sekali:
`temporal operator namespace create -n devops-tools --retention 168h --description "doa"`.

---

## 13. Berdampingan dengan pipeline lama & migrasi

```mermaid
flowchart TB
  push["push branch / tag ke GitHub"]
  push --> rc["Receiver webhook lama"] --> sw{"saklar engine<br/>per repo"}
  sw -- legacy --> old["Pipeline lama<br/>(CI runner → layanan GitOps)"]
  sw -- doa --> rl["doa /v1/pipelines/relay"]
  push -. "opsional" .-> hook["doa /v1/hooks/github"]
  man["doa pipeline run / API"] --> P["PipelineWorkflow"]
  rl --> P
  hook -.-> P
  old --> img[("tag image di registry")]
  P --> img
  old --> pr[("PR GitOps")]
  P -- "pr-exists / no-change<br/>(tidak membuat PR ganda)" --> pr
```

| Prinsip | Penerapan |
|---|---|
| Tidak bergantung pada pipeline lama | doa tidak memakai runner CI atau layanan GitOps lama; tabel status hanya ditulisi salinan (7.5), dengan kunci `doa:` agar tidak bentrok |
| Tidak ada kerja ganda di doa | id per commit; image yang sudah ada dilewati; PR yang sama dikenali `pr-exists` |
| Satu sumber mapping | mapping GitOps yang sama dengan pipeline lama (dibaca saja) |
| Batas yang diketahui | Bila pemicu lama dan doa sama-sama berjalan untuk tag baru, keduanya bisa membangun tag yang sama; push terakhir yang tersimpan. Repo ber-engine `doa` di saklar tidak diteruskan ke pipeline lama |

Fase migrasi:

| Fase | Isi | Status |
|---|---|---|
| 1 | Pipeline opt-in lewat CLI/API | **Selesai (v0.6)** |
| 2 | `GITOPS_WRITE=true`: stage gitops membuat PR | **Berjalan sejak 2026-12-23**; kepemilikan token tulis oleh akun bot perlu dipastikan |
| 3 | Pindah per repo lewat relay (v0.7.0), status di dashboard yang sama (v0.8.0) | **Berjalan**; webhook doa sendiri tetap nonaktif |
| 4 | Pantau sync & health ArgoCD setelah PR di-merge | **Sebagian**: manual lewat `doa argocd app wait` (v0.9.0); belum menjadi stage pipeline |
| 5 | Tampilan UI | **Sebagian**: lewat dashboard pipeline lama (7.5); UI langsung dari `/v1/pipelines` masih rencana |

Pemakaian relay pada 2026-12-23 (hari pertama): 17 run, 15 sukses dan 2 gagal. Satu gagal di build aplikasi;
satu lagi gagal `no-match` karena `IMAGE` di `cicd.json` menunjuk service lain, yang diperbaiki di 0.9.1.

---

## 14. Pengujian & kriteria penerimaan

### 14.1 Test otomatis

162 test (`uv run --group dev pytest`):
- **Unit murni**: aturan ref, argv build, mode aman, klasifikasi error, ringkasan scan & gerbang, mapping & rencana gitops, parser webhook & HMAC, konfigurasi, nama image.
- **API**: route, kode status, auth, webhook dengan header; ops palsu.
- **CLI mode klien**: build, follow, list, pipeline run/follow/list/retry/cancel.
- **Relay & catatan status**: dedup, token sempit, pemetaan record, PocketBase gagal.
- **ArgoCD**: ringkasan, diff dan penyamaran nilai, umur token, serta login terhadap server OIDC tiruan (PKCE, `state`, `nonce`, token dicabut, akun lokal).
- **Workflow di server uji Temporal** (`WorkflowEnvironment.start_time_skipping`), dengan child/activity palsu:
  - jalur cache, build gagal, branch tanpa rute
  - gerbang scan, scan non-fatal, scanner gagal (semua / sebagian)
  - mode tulis + `pr-exists`, downgrade
  - pembatalan saat scan dan saat build (dengan `BuildWorkflow` asli)

### 14.2 Kriteria penerimaan per versi

**v0.1 (build)**: POC 2026-12-20

| # | Kriteria | Hasil |
|---|---|---|
| A1 | Rebuild branch menghasilkan tag image sama dengan bq (`sha7`) | ✔ |
| A2 | Argumen buildx sama dengan bq, tanpa build-arg kredensial | ✔ `test_build_argv_safe_mode` |
| A3 | `build` kembali < 5 detik dengan workflow id | ✔ |
| A4 | Permintaan kedua saat berjalan tidak membuat build ganda | ✔ menempel ke run yang ada |
| A5 | `follow` menampilkan langkah + log; `status` JSON | ✔ |
| A6 | 0 kredensial di log dan history Temporal | ✔ 0 / 0 |
| A7 | Migrasi dari bq lolos `doa doctor` | ✔ |

**v0.3 (DevSecOps)**: 2026-12-20

| # | Kriteria | Hasil |
|---|---|---|
| D1 | Aturan env/tag dan format laporan sama dengan pipeline lama | ✔ |
| D2 | Jumlah CVE & SAST sama untuk commit yang sama | ✔ 3/3 repo |
| D3 | Laporan, notifikasi, hook berjalan dari worker cluster | ✔ |
| D4 | 0 kredensial di argv, log, heartbeat | ✔ |
| D5 | Gateway 401 / 429 / 404 / 400 | ✔ |

**v0.4–v0.5 (GitOps)**: rencana read-only untuk data nyata cocok dengan manifest; mode tulis diuji di server
uji dan terkunci di cluster. Rincian: [PRD-gitops.md](PRD-gitops.md).

**v0.6 (pipeline)**: uji di cluster 2026-12-22 lewat gateway dan worker sungguhan, `GITOPS_WRITE` mati,
scan memakai worker scan sementara di queue uji tanpa laporan/notifikasi:

| # | Kriteria | Hasil |
|---|---|---|
| E1 | Semua stage CI sungguhan dalam satu run (build → push → scan → gerbang) | ✔ build 36 dtk, scan CRITICAL 0 · HIGH 4, lolos |
| E2 | Cancel saat buildx berjalan tidak mem-push image | ✔ CANCELED ±4–6 dtk, digest tidak berubah |
| E3 | Retry run yang dibatalkan menyelesaikan build | ✔ build 26–28 dtk → push → COMPLETED |
| E4 | Gerbang menahan gitops bila ada temuan | ✔ `--fail-on HIGH` → `image.HIGH=4`; repo layanan baru: `--fail-on CRITICAL` → CRITICAL nyata → gitops dilewati |
| E5 | Scanner gagal tidak dihitung 0 temuan | ✔ gerbang gagal "tanpa hasil" |
| E6 | Stage gitops: rute develop/sandbox/production terbaca | ✔ `no-change` ×2, `pr-exists` (PR dari pipeline lama dikenali) |
| E7 | Permintaan ganda / paralel | ✔ menempel ke run sama; tag + branch paralel COMPLETED |
| E8 | Pengaman API | ✔ retry/cancel tidak berlaku → 409, tanpa token → 401, webhook → 404, `gitops_write` dari klien diabaikan, input salah → 400, > 6 POST/menit → 429 |
| E9 | Pipeline lama tidak terganggu | ✔ pod tidak restart, CI runner tetap sukses |
| E10 | Repo nyata dengan tag baru (commit kosong, tree identik) | ✔ build 79 dtk + push; image hasil dicek bersih dari token |

**v0.7–v0.8 (relay & catatan status)**: test otomatis dan uji integrasi ke PocketBase lokal; pemakaian nyata di
cluster diringkas di bagian 13.

**v0.9 (ArgoCD)**: uji 2026-12-25 terhadap ArgoCD nyata, tanpa mengubah aplikasi:

| # | Kriteria | Hasil |
|---|---|---|
| R1 | `app list` sama dengan CLI asli | ✔ 30 aplikasi: project, sync, health, revision |
| R2 | `get`, `diff`, `history`, `logs`, `wait` berjalan | ✔ |
| R3 | Token kedaluwarsa / tidak sah memberi petunjuk login | ✔ |
| R4 | Login menerbitkan token read-only | ✔ hak sync ditolak ArgoCD |

### 14.3 Bug yang ditemukan lewat pengujian

| Versi | Bug | Perbaikan |
|---|---|---|
| 0.3.3 | Dockerfile dengan secret `netrc` gagal di worker cluster (file tidak ada) | netrc sementara 0600 dari GITHUB_USER/TOKEN |
| 0.6.0 | `config set` membuang key `GITOPS_*` (section tidak terdaftar) | section `gitops` & `pipeline` |
| 0.6.0 | Pipeline yang dibatalkan saat menunggu child tercatat sukses | deteksi `ChildWorkflowError` + `CancelledError` |
| 0.6.1 | Cancel build terlambat ±60 dtk → image tetap ter-push | heartbeat throttle 5 dtk + `WAIT_CANCELLATION_COMPLETED` |
| 0.6.2 | Gerbang scan gagal-terbuka saat scanner gagal | `evaluate_gate(…, scanners)` gagal-tertutup |
| 0.8.0 | PocketBase menolak durasi desimal | durasi dibulatkan |
| 0.8.1 | Semua relay tercatat `webhook`, termasuk pemicu manual | field `origin` |
| 0.9.1 | `IMAGE` di `cicd.json` milik service lain → image salah nama, gitops `no-match` | nama image selalu nama repo |

---

## 15. Risiko & mitigasi

| Risiko | Mitigasi |
|---|---|
| Worker mati / restart saat build | Workflow durable; grace 600 dtk saat SIGTERM; retry activity |
| Branch bergeser saat build | Flag `ref_moved`; pipeline memberi peringatan bila `sha` pemicu ≠ sha ref; retry ditolak bila ref bergeser |
| Token kedaluwarsa | `doa doctor` menguji token nyata; satu sumber konfigurasi |
| Kuota/biaya Docker Build Cloud | Lewati build bila tag ada; `QuotaExceeded` tidak di-retry; `doa quota`; mode lokal |
| Rebuild menimpa digest tag yang dipakai | Hanya dengan `--rebuild`; digest sebelum/sesudah dicatat |
| Build ganda saat pemicu lama & doa aktif bersamaan | Saklar engine per repo: satu repo hanya diteruskan ke satu engine |
| Penulisan GitOps tidak sengaja | `GITOPS_WRITE` default mati; klien tidak bisa menyalakan; doa tidak pernah me-merge PR. Rute mode push menulis langsung ke branch, jadi periksa mode di mapping sebelum memindahkan repo |
| Temuan scan tidak lengkap terlihat "bersih" | Gerbang gagal-tertutup; stage scan menandai scanner gagal |
| Retensi history 7 hari | Log lokal & laporan scan tetap; perpanjang retensi bila perlu audit |
| Perubahan kode workflow merusak replay | `workflow.patched`; deploy saat 0 workflow berjalan |
| Semgrep memakai memori besar | Worker scan terpisah dengan limit sendiri, concurrency 2 |
| Mapping GitOps basi / layanan mapping lambat | Cache TTL 60 dtk; `no-route` terlihat jelas di rencana; `GITOPS_DEAD_REPOS` |
| Nama image berubah setelah 0.9.1 untuk repo yang `IMAGE`-nya berbeda | Cek manifest GitOps memakai nama repo sebelum deploy 0.9.1 ke cluster |
| Temuan CRITICAL tetap menghasilkan PR | Relay tidak memakai gerbang (`fail_on` kosong); hasil scan perlu dilihat saat review PR |
| Token ArgoCD di laptop bocor | Akun read-only, berkas 600, masa berlaku 90 hari |

## 16. Keputusan terbuka

| # | Pertanyaan | Status |
|---|---|---|
| K1 | ReleaseWorkflow (doa membuat tag) | Digantikan `PipelineWorkflow`; pembuatan tag tetap manual/CI |
| K2 | Lokasi worker permanen | **Terjawab**: pod di cluster; sisa: ganti token pribadi dengan akun service/bot |
| K3 | Retensi namespace (7 vs 30 hari) | Terbuka |
| K4 | Kapan scan pindah penuh ke doa dan pipeline DevSecOps lama dimatikan | Terbuka |
| K5 | Akun bot & aktivasi `GITOPS_WRITE` | **Aktif** di cluster; sisa: pastikan token tulis milik akun bot |
| K6 | Repo pilot pipeline & pemicu per repo | **Terjawab**: relay lewat saklar engine; webhook doa tetap opsional |
| K7 | Akses baca UI ke `/v1/pipelines` (token baca terpisah?) | Terbuka |
| K8 | Gerbang scan (`fail_on`) untuk pipeline dari relay | Terbuka |
| K9 | Jadwal deploy 0.9.1 ke cluster | Terbuka |

## 17. Roadmap & riwayat versi

| Versi | Isi |
|---|---|
| v0.1 | `BuildWorkflow` (Build Cloud default, `--local`), deteksi kuota + `doa quota`, konfigurasi inline + migrasi bq, CLI build/follow/status/list/doctor/tunnel/worker |
| v0.2 | Dockerfile, `doa api` + CLI mode klien, graceful shutdown worker, [DEPLOY.md](DEPLOY.md) |
| v0.2.1 | Mode aman build: tanpa build-arg kredensial, pre-flight Dockerfile, pemeriksaan image ([SECURITY.md](SECURITY.md)) |
| v0.3.0 | `DevSecOpsWorkflow` (`doa scan`, `build --scan`, `/v1/scans`, worker `--role scan`) |
| v0.3.1 | Path temuan relatif terhadap root repo |
| v0.3.2 | `IMAGE_TAG=<tag>` otomatis untuk tag `v*` |
| v0.3.3 | Secret `netrc` sementara bila file tidak ada |
| v0.4.0 | `doa gitops resolve` + `deploy --dry-run` (read-only, mapping, pengaman downgrade, dedupe PR); `/v1/gitops*` |
| v0.4.1 | Rencana gitops lewat API tanpa kredensial registry di pod API; `capacity` rate limit gateway |
| v0.5.0 | `GitopsWorkflow`: `gitops deploy` (push/PR, tidak pernah merge), `build --deploy`; terkunci `GITOPS_WRITE` |
| v0.6.0 | `PipelineWorkflow`: pipeline end-to-end native Temporal; `doa pipeline …`, `/v1/pipelines*`, webhook opsional |
| v0.6.1 | Cancel build menghentikan buildx sebelum push; child build `CANCELED` |
| v0.6.2 | Gerbang scan gagal-tertutup; stage scan menandai scanner gagal |
| v0.7.0 | `POST /v1/pipelines/relay`: saklar engine per repo, dedup commit yang sudah sukses, token sempit `relay` |
| v0.8.0 | Catatan status pipeline ke PocketBase (`STATUS_PB_*`), best-effort |
| v0.8.1 | Relay mencatat asal (`origin`) dan identitas pemicu |
| v0.9.0 | `doa argocd app` (hanya baca) dan `doa argocd login` |
| v0.9.1 | Nama image selalu nama repo; `IMAGE` di `cicd.json` diabaikan |
| berikutnya | Deploy 0.9.1 ke cluster; perluasan repo lewat relay; stage CD read-only di pipeline; UI dari `/v1/pipelines`; integrasi agent (MCP/skill) |

## 18. Glosarium

| Istilah | Arti |
|---|---|
| Workflow | Proses durable di Temporal; state disimpan sebagai event history |
| Activity | Langkah yang menyentuh dunia luar (GitHub, registry, buildx, git); bisa di-retry |
| Child workflow | Workflow yang dimulai workflow lain; pembatalan bergantung `ParentClosePolicy` |
| Task queue | Antrean tempat worker mengambil tugas (`build-release`, `devsecops`) |
| `ref_id` | Tag `v*` apa adanya atau sha 7 karakter; bagian dari tag image & workflow id |
| Heartbeat | Sinyal berkala activity: progres + jalur penerimaan pembatalan |
| Memo | Metadata ringkas di run workflow untuk daftar riwayat |
| `workflow.patched` | Penanda versi agar run lama di-replay dengan logika lama |
| Gerbang (`fail_on`) | Ambang temuan scan yang menggagalkan workflow/pipeline |
| Mapping GitOps | Data `src_repo + src_ref → repo GitOps, branch, file, namespace, mode` |
| Relay | Penerusan push dari receiver pipeline lama ke doa untuk repo yang dipilih |
| Saklar engine | Tabel di luar doa: repo → `legacy` atau `doa` |
| Mode klien | CLI yang hanya bicara ke `doa api` lewat HTTPS |
| Pipeline lama | Rantai webhook → CI runner → layanan GitOps yang sudah ada sebelum doa |
