# PRD — Proses `doa build` (rinci)

| | |
|---|---|
| Dokumen induk | [PRD.md](PRD.md) |
| Versi | v0.1 |
| Tanggal | 2026-12-20 |
| Lingkup | Alur lengkap `doa build` dari perintah CLI sampai image terverifikasi di registry, termasuk pemantauan, retry, data yang tersimpan, dan skenario gagal |

Dokumen ini menjelaskan **apa yang terjadi di setiap langkah** `doa build`: siapa memanggil siapa,
data apa yang lewat, batas waktu dan retry, serta apa yang terlihat oleh pengguna. Angka waktu
berasal dari POC 2026-12-20 (rebuild service API gateway branch `develop`).

Isi:

1. [Gambaran komponen](#1-gambaran-komponen)
2. [Konfigurasi yang dipakai](#2-konfigurasi-yang-dipakai)
3. [Fase 0 — worker siap](#3-fase-0--worker-siap)
4. [Fase 1 — CLI memulai build](#4-fase-1--cli-memulai-build)
5. [Fase 2 — eksekusi BuildWorkflow](#5-fase-2--eksekusi-buildworkflow)
6. [Fase 3 — activity `cloud_build` dari dalam](#6-fase-3--activity-cloud_build-dari-dalam)
7. [Fase 4 — verifikasi & cek ref](#7-fase-4--verifikasi--cek-ref)
8. [Pemantauan: follow, status, list](#8-pemantauan-follow-status-list)
9. [Timeout & retry](#9-timeout--retry)
10. [Event history Temporal](#10-event-history-temporal)
11. [Data & keamanan](#11-data--keamanan)
12. [Skenario gagal](#12-skenario-gagal)
13. [Batasan v0.1 & rencana](#13-batasan-v01--rencana)
14. [Glosarium](#14-glosarium)

---

## 1. Gambaran komponen

```mermaid
flowchart LR
  subgraph L["Host CLI (laptop / CI)"]
    U(["Engineer / agent"])
    CLI["doa CLI<br/>build · follow · status · list"]
    CFG[("~/.doa/.env<br/>chmod 600")]
    TUN["doa tunnel<br/>kubectl port-forward :17233 → :7233"]
  end

  subgraph T["Kubernetes · namespace temporal"]
    FE["temporal-frontend<br/>gRPC :7233"]
    HI["history<br/>event log per run"]
    MA["matching<br/>task queue build-release"]
    DB[("persistence + visibility<br/>namespace devops-tools · retensi 7 hari")]
  end

  subgraph WH["Host worker (laptop v0.1 · pod v0.3)"]
    WK["doa worker"]
    WF["BuildWorkflow<br/>sandbox deterministik"]
    AC["Activities<br/>resolve_source · check_image · cloud_build<br/>verify_image · current_sha"]
    BX["docker-buildx driver cloud<br/>subprocess"]
    DC[("DOCKER_CONFIG sementara")]
    LG[("~/.doa/logs/WF_ID/RUN_ID.log")]
  end

  subgraph X["Layanan eksternal"]
    GH["GitHub REST API<br/>commits · contents"]
    GIT["GitHub git HTTPS<br/>sumber build"]
    HUB["Docker Hub API<br/>users/login · tags"]
    BC["Docker Build Cloud<br/>BuildKit remote"]
    REG[("Docker Hub registry<br/>ORG/IMAGE:TAG")]
  end

  U --> CLI
  CFG -. "kredensial" .-> CLI
  CFG -. "kredensial" .-> AC
  CLI -- "StartWorkflow · Describe · Query" --> TUN
  WK -- "poll workflow task + activity task" --> TUN
  TUN --> FE
  FE <--> HI
  FE <--> MA
  HI <--> DB
  WK --> WF
  WK --> AC
  AC --> BX
  BX --> DC
  AC --> LG
  CLI -. "tail log bila host sama" .-> LG
  CLI -- "pre-resolve sha untuk workflow id" --> GH
  AC -- "token GitHub" --> GH
  AC -- "login JWT" --> HUB
  BX -- "build + push" --> BC
  BC -- "clone ref + GIT_AUTH_TOKEN" --> GIT
  BC -- "push layer + manifest" --> REG
```

| Komponen | Peran dalam build |
|---|---|
| `doa` CLI | Menghitung workflow id, memulai workflow, lalu selesai (async). `follow/status/list` membaca progres. |
| `doa tunnel` | Port-forward ke frontend Temporal bila hanya ClusterIP. Dipakai CLI dan worker di laptop. |
| Temporal frontend/history/matching | Menyimpan event history, mengantre task ke `build-release`, menjalankan timeout & retry. |
| `doa worker` | Menjalankan kode workflow (deterministik) dan activity (I/O). Membaca kredensial dari `~/.doa/.env`. |
| Docker Build Cloud | Menjalankan BuildKit jarak jauh: clone sumber dari GitHub, build `linux/amd64`, push ke Docker Hub. |
| Docker Hub API | Mengecek tag sebelum build dan memverifikasi digest sesudahnya. |

## 2. Konfigurasi yang dipakai

```mermaid
flowchart LR
  D["default di kode<br/>config.KEYS"] --> F["~/.doa/.env<br/>atau DOA_ENV_FILE / --env-file"]
  F --> E["environment proses"]
  E --> I["-c KEY=VALUE"]
  I --> V(["nilai efektif"])
  V --> CLI["CLI<br/>alamat Temporal, GITHUB_ORG, DOCKERHUB_ORG"]
  V --> ACT["Activity di worker<br/>token, CLOUD_BUILDER, buildx, resource"]
  V -. "tidak pernah dibaca" .-> WFC["kode workflow"]
```

Key yang dibaca selama build:

| Dibaca oleh | Key |
|---|---|
| CLI (`build`) | TEMPORAL_ADDRESS, TEMPORAL_NAMESPACE, TEMPORAL_TASK_QUEUE, GITHUB_ORG, GITHUB_TOKEN, DOCKERHUB_ORG, FE_REPO_MATCH, BUILD_PLATFORM, BUILD_MODE |
| `resolve_source`, `current_sha` | GITHUB_ORG, GITHUB_TOKEN, DOCKERHUB_ORG, FE_REPO_MATCH |
| `check_image`, `verify_image` | DOCKERHUB_USER, DOCKERHUB_TOKEN |
| `cloud_build` | GITHUB_USER, GITHUB_TOKEN, DOCKERHUB_USER, DOCKERHUB_TOKEN, CLOUD_BUILDER, BUILDX_BIN, GIT_CONTEXT, BUILD_MEMORY, BUILD_CPU_PERIOD, BUILD_CPU_QUOTA, BUILD_NETRC, DOA_LOG_DIR |
| `local_build` | sama dengan `cloud_build` tanpa CLOUD_BUILDER, ditambah LOCAL_BUILDER dan DOCKER_HOST/context Docker aktif |

Konfigurasi dibaca ulang setiap activity berjalan, jadi perubahan `~/.doa/.env` berlaku untuk
activity berikutnya tanpa restart worker. Override `-c` hanya berlaku di proses yang menerimanya
(`doa -c BUILD_MEMORY=8g worker` mengubah worker, `doa -c … build` hanya mengubah sisi CLI).

## 3. Fase 0 — worker siap

```mermaid
sequenceDiagram
  autonumber
  participant O as Operator
  participant TN as doa tunnel
  participant K as kubectl
  participant WK as doa worker
  participant T as Temporal

  O->>TN: doa tunnel
  TN->>K: port-forward svc/temporal-frontend 17233:7233
  Note over TN,K: bila putus, sambung ulang setelah 3 detik
  O->>WK: doa worker [--concurrency 4]
  WK->>WK: cek key wajib (berhenti bila kosong)
  WK->>T: Client.connect(localhost:17233, namespace devops-tools)
  WK->>T: daftarkan BuildWorkflow + 5 activity, task queue build-release
  loop terus-menerus
    WK->>T: long-poll workflow task
    WK->>T: long-poll activity task (maks 4 activity bersamaan)
  end
```

Tanpa worker yang aktif, workflow tetap bisa dimulai. Task-nya menunggu di antrean `build-release`
tanpa batas waktu dan langsung diambil begitu worker hidup.

## 4. Fase 1 — CLI memulai build

```mermaid
flowchart TD
  A(["doa build REPO REF --rebuild"]) --> B["muat konfigurasi<br/>default, file, env, -c"]
  B --> C["resolve_source_sync di CLI<br/>GitHub: sha REF + cicd.json"]
  C --> D["ref_id = REF bila cocok pola v+angka<br/>selain itu 7 karakter pertama sha"]
  D --> E["workflow_id = build-REPO-ref_id<br/>contoh build-api-gateway-9b838f4"]
  E --> F{"StartWorkflowExecution<br/>id_conflict_policy FAIL<br/>id_reuse_policy ALLOW_DUPLICATE"}
  F -- "tidak ada run aktif dengan id ini" --> G(["run baru dengan run_id unik<br/>memo: repo, ref, sha, image"])
  F -- "run dengan id ini masih berjalan" --> H(["WorkflowAlreadyStarted<br/>CLI menempel ke run tersebut"])
  G --> I["cetak workflow_id + run_id"]
  H --> I
  I --> J{"--follow?"}
  J -- tidak --> K(["CLI selesai, build lanjut di worker"])
  J -- ya --> L(["masuk loop follow (bagian 8)"])
```

Hasil di terminal:

```
🚀 Build dimulai (async): acme/api-gateway:9b838f4  (acme-org/api-gateway@develop 9b838f4)
   workflow_id = build-api-gateway-9b838f4
   run_id      = 01a291d5-b265-76e4-8c0b-62cc9294827d
   ikuti       : doa follow build-api-gateway-9b838f4
```

Input workflow (`BuildRequest`) hanya berisi `repo, ref, rebuild, platform, build_args, requested_by`.
Tidak ada kredensial.

Workflow id diturunkan dari **tag image**, sehingga dua orang yang membangun commit yang sama
mendapat id yang sama. Selama satu run masih berjalan, build kedua tidak dibuat (mencegah dua push
ke tag yang sama saling membatalkan). Setelah run selesai, id yang sama boleh dipakai lagi dengan
`run_id` baru.

## 5. Fase 2 — eksekusi BuildWorkflow

### 5.1 Urutan lengkap

```mermaid
sequenceDiagram
  autonumber
  participant T as Temporal
  participant W as Worker · BuildWorkflow
  participant A as Worker · Activities
  participant G as GitHub API
  participant H as Docker Hub API
  participant B as Docker Build Cloud
  participant R as Registry

  T->>W: workflow task (WorkflowExecutionStarted)
  W->>T: ScheduleActivity resolve_source
  T->>A: activity task resolve_source
  A->>G: GET commits/REF (Accept sha)
  A->>G: GET contents/cicd/cicd.json?ref=SHA
  A-->>T: SourceInfo
  T->>W: workflow task
  W->>T: ScheduleActivity check_image
  T->>A: activity task check_image
  A->>H: POST users/login lalu GET repositories/ORG/IMAGE/tags/TAG
  H-->>A: metadata tag atau 404
  A-->>T: ImageInfo sebelum build
  T->>W: workflow task
  alt tag ada dan rebuild = false
    W->>T: CompleteWorkflow skipped-exists
  else tag belum ada atau rebuild = true
    W->>T: ScheduleActivity cloud_build (start-to-close 60m, heartbeat 2m)
    T->>A: activity task cloud_build attempt 1
    A->>R: docker login --password-stdin
    A->>B: buildx inspect / create --driver cloud
    A->>B: buildx build --push
    B->>G: clone REF lewat HTTPS + secret GIT_AUTH_TOKEN
    loop selama build berjalan
      A-)T: heartbeat tiap 5 detik (diteruskan SDK maks. tiap 60 detik)
    end
    B->>R: push layer, manifest, attestation
    B-->>A: buildx selesai rc 0
    A->>R: docker logout, hapus DOCKER_CONFIG
    A-->>T: BuildOutput
    T->>W: workflow task
    W->>T: ScheduleActivity verify_image
    T->>A: activity task verify_image
    A->>H: login lalu GET tags/TAG
    A-->>T: ImageInfo sesudah build
    T->>W: workflow task
    opt REF adalah branch
      W->>T: ScheduleActivity current_sha
      T->>A: activity task current_sha
      A->>G: GET commits/REF
      A-->>T: sha saat ini
      T->>W: workflow task
    end
    W->>T: CompleteWorkflow built
  end
```

### 5.2 Diagram keputusan

```mermaid
flowchart TD
  S(["WorkflowExecutionStarted<br/>input BuildRequest"]) --> P0["progress.status = starting<br/>started = workflow.now()"]
  P0 --> R1["resolve_source<br/>timeout 2m · 3 attempt"]
  R1 -- "gagal 3x" --> FAIL
  R1 -- "SourceInfo" --> C1["check_image<br/>timeout 1m · 3 attempt"]
  C1 -- "gagal 3x" --> FAIL
  C1 -- "ImageInfo before" --> D1{"tag ada dan<br/>rebuild = false?"}
  D1 -- ya --> SK(["Completed<br/>status skipped-exists"])
  D1 -- tidak --> DM{"BuildRequest.mode"}
  DM -- "cloud (default)" --> B1["cloud_build<br/>Docker Build Cloud<br/>start-to-close 60m · heartbeat 2m · 2 attempt"]
  DM -- "local (--local)" --> B2["local_build<br/>buildx docker-container di worker<br/>timeout & retry sama"]
  B1 -- "ActivityError" --> BF["progress: langkah build failed<br/>error = penyebab · memo outcome"]
  B2 -- "ActivityError" --> BF
  BF --> FAIL
  B2 -- "BuildOutput" --> V1
  B1 -- "BuildOutput" --> V1["verify_image<br/>timeout 1m · 6 attempt"]
  V1 -- "gagal 6x" --> FAIL
  V1 -- "ImageInfo after" --> D2{"REF branch?<br/>ref_id berbeda dari REF"}
  D2 -- "tag versi" --> OK
  D2 -- branch --> CS["current_sha<br/>timeout 1m · 3 attempt"]
  CS -- "gagal 3x" --> FAIL
  CS --> D3{"sha saat ini sama<br/>dengan sha build?"}
  D3 -- ya --> OK(["Completed<br/>status built"])
  D3 -- tidak --> OKW(["Completed<br/>status built, ref_moved = true"])
  FAIL(["Failed<br/>ActivityError atau ApplicationError"])
```

### 5.3 Rincian setiap langkah

| Langkah | Input | Panggilan eksternal | Output | Gagal bila |
|---|---|---|---|---|
| `resolve_source` | BuildRequest | GitHub `GET /repos/ORG/REPO/commits/REF` (Accept `application/vnd.github.sha`), `GET /repos/ORG/REPO/contents/cicd/cicd.json?ref=SHA` lalu `cicd.json` bila 404 | SourceInfo: full_repo, sha, ref_id, branch_env, cicd, image ref tidak ada (422/404), token ditolak (401); DOCKERHUB_ORG kosong langsung gagal tanpa retry |
| `check_image` | image | Docker Hub `POST /v2/users/login`, `GET /v2/repositories/ORG/IMAGE/tags/TAG` | ImageInfo: exists, digest, last_pushed, archs | login 401, API error selain 404 |
| `cloud_build` | BuildSpec (SourceInfo + platform + build_args) | `docker login`, `buildx inspect/create`, `buildx build --push` | BuildOutput: image, durasi, log_path, log_lines, argv | bagian 6 |
| `verify_image` | VerifyRequest (image, pushed_after = awal workflow − 2 menit) | Docker Hub login + tags | ImageInfo sesudah | tag tidak ada, atau `last_pushed` lebih tua dari awal build |
| `current_sha` | RefCheck (full_repo, ref) | GitHub commits | sha | API error |

Aturan yang sama dengan bq:

| Aturan | Nilai |
|---|---|
| Tag image | `ref_id` = REF bila cocok `^v\d`, selain itu `sha[:7]`; image = `DOCKERHUB_ORG/<nama repo>:ref_id` (sejak 0.9.1 selalu nama repo, sama dengan Tekton; `IMAGE` di cicd.json diabaikan karena sering nama lama/milik service lain) |
| BRANCH | `v*` → production · develop/staging/sandbox → sama · `development` pada repo yang cocok FE_REPO_MATCH → develop · lainnya → staging |
| Build-arg | BRANCH, PORT, PORT2, PROJECT (dari cicd.json bila ada), `IMAGE_TAG=<tag>` untuk ref tag `v*` (0.3.2, kecuali user mengirim IMAGE_TAG sendiri), lalu `--build-arg` tambahan. **Tidak ada build-arg kredensial** (mode aman, [SECURITY.md](SECURITY.md)): kredensial hanya BuildKit secret |

### 5.4 Status `progress`

Query `progress` mengembalikan status dan daftar langkah bertimestamp (waktu deterministik dari
Temporal). Nilai `status`:

```mermaid
stateDiagram-v2
  [*] --> starting
  starting --> resolve_source
  resolve_source --> check_image
  check_image --> skipped_exists: tag ada, tanpa rebuild
  check_image --> cloud_build
  cloud_build --> failed: ActivityError
  cloud_build --> verify_image
  verify_image --> built
  verify_image --> built_ref_moved: branch bergeser
  skipped_exists --> [*]
  built --> [*]
  built_ref_moved --> [*]
  failed --> [*]
```

Nama state di diagram memakai garis bawah; nilai aslinya `skipped-exists`, `built`, dan
`built (peringatan: ref bergeser selama build)`. Bila `resolve_source`, `check_image`,
`verify_image`, atau `current_sha` gagal, `status` tetap nama langkah itu (lihat bagian 13),
sedangkan status workflow di Temporal menjadi `FAILED`.

Contoh (diambil saat `cloud_build` berjalan):

```json
{
  "status": "cloud_build",
  "image": "acme/api-gateway:9b838f4",
  "sha": "9b838f4fa2038097f58d298cd3d80783cf25da5b",
  "error": "",
  "steps": [
    {"step": "resolve_source", "state": "done", "started": "…05:03:50.928Z", "ended": "…05:03:51.771Z",
     "note": "acme-org/api-gateway@develop = 9b838f4 → acme/api-gateway:9b838f4 (BRANCH=develop, cicd/cicd.json)"},
    {"step": "check_image", "state": "done", "note": "ada (sha256:58565525da3c…), rebuild dipaksa"},
    {"step": "cloud_build", "state": "running", "started": "…05:03:52.530Z"}
  ]
}
```

## 6. Fase 3 — activity `cloud_build` dari dalam

### 6.1 Alur

```mermaid
flowchart TD
  A0(["cloud_build(BuildSpec)"]) --> A1["baca kredensial dari konfigurasi<br/>GITHUB_USER, GITHUB_TOKEN, DOCKERHUB_USER,<br/>DOCKERHUB_TOKEN, CLOUD_BUILDER"]
  A1 --> A2["build_argv(spec)<br/>builder = cloud-ORG-BUILDER"]
  A2 --> A3["daftar masking = 2 token<br/>mkdtemp = DOCKER_CONFIG<br/>env proses + GITHUB_USER, GITHUB_TOKEN, GIT_AUTH_TOKEN"]
  A3 --> A4["buka log mode append<br/>~/.doa/logs/WF_ID/RUN_ID.log"]
  A4 --> A5["emit header: attempt, waktu UTC, image, sha"]
  A5 --> PF{"pre-flight Dockerfile<br/>ARG kredensial dipakai<br/>tanpa secret mount?"}
  PF -- "ya" --> EPF["raise UnsafeDockerfile<br/>non-retryable, sebelum login"]
  A5 --> HB[["task heartbeat paralel<br/>tiap 5 detik: step, lines, elapsed_s, tail 5, log"]]
  A5 --> L1["docker login -u USER --password-stdin"]
  L1 -- "rc bukan 0" --> E1["raise TransientBuildError"]
  L1 -- "rc 0" --> I1{"buildx inspect<br/>builder ada?"}
  I1 -- ya --> RUN
  I1 -- tidak --> C1["buildx create --driver cloud<br/>--name builder ORG/BUILDER"]
  C1 -- "rc bukan 0" --> E2["raise BuildFailed non-retryable"]
  C1 -- "rc 0" --> RUN["emit perintah buildx<br/>jalankan buildx: stdout+stderr digabung, batas 1 MiB per baris"]
  RUN --> LOOP{"ada baris berikut?"}
  LOOP -- ya --> EM["emit(baris)"]
  EM --> LOOP
  LOOP -- "EOF" --> WT["rc = tunggu proses"]
  RUN -. "activity dibatalkan" .-> KILL["kill buildx · emit dibatalkan · raise CancelledError"]
  WT --> FIN
  E1 --> FIN
  E2 --> FIN
  KILL --> FIN
  FIN["finally<br/>hentikan heartbeat · docker logout<br/>hapus DOCKER_CONFIG · emit selesai rc + durasi"]
  FIN -- "ada exception" --> PX(["exception diteruskan ke Temporal"])
  FIN -- "normal" --> D{"rc = 0?"}
  D -- ya --> OUT(["return BuildOutput"])
  D -- tidak --> CL{"20 baris terakhir memuat<br/>pola gangguan sementara?"}
  CL -- ya --> T1(["raise TransientBuildError<br/>retryable"])
  CL -- tidak --> T2(["raise BuildFailed<br/>non-retryable"])
```

### 6.2 Jalur setiap baris output (`emit`)

```mermaid
flowchart LR
  IN["baris dari buildx"] --> M["ganti setiap token<br/>dengan ***"]
  M --> S["buang newline"]
  S --> W["tulis + flush<br/>ke file log"]
  W --> T["masuk tail<br/>20 baris terakhir"]
  T --> N["lines + 1"]
  N --> R{"cocok #N teks-langkah?<br/>bukan DONE, CACHED, ERROR,<br/>sha256:, resolve, ..."}
  R -- ya --> ST["state.step = teks langkah<br/>maks 120 karakter"]
  R -- tidak --> X["step tetap"]
```

Pola yang dipakai: `^#\d+ ([^\d\s].*)`, yaitu baris BuildKit `#N` yang diikuti teks (bukan angka
detik). Contoh nilai `step` yang terbaca: `[builder 8/8] RUN krakend check -c /tmp/krakend.json`,
`exporting to image`, `pushing layers`.

### 6.3 Asal setiap argumen buildx

```
<buildx> build
  --builder cloud-ORG-BUILDER            ← CLOUD_BUILDER
  --progress=plain --no-cache            ← tetap (sama dengan bq)
  --provenance=mode=min                  ← mode aman: nilai build-arg tidak dicatat di attestation
  --memory 4g --cpu-period 100000 --cpu-quota 200000   ← BUILD_MEMORY / BUILD_CPU_PERIOD / BUILD_CPU_QUOTA
  --platform linux/amd64                 ← --platform atau BUILD_PLATFORM
  --secret id=GIT_AUTH_TOKEN,env=GIT_AUTH_TOKEN         ← hanya GIT_CONTEXT=https
  --secret id=netrc,src=~/.netrc         ← BUILD_NETRC bila file ada; selain itu netrc sementara (0600) dari GITHUB_USER/GITHUB_TOKEN
  --secret id=github_user,env=GITHUB_USER
  --secret id=github_token,env=GITHUB_TOKEN
  --build-arg BRANCH=develop             ← aturan BRANCH (bisa di-override --build-arg BRANCH=…)
  --build-arg PORT=8010 --build-arg PROJECT=demo        ← cicd.json
  --build-arg KEY=VALUE …                ← --build-arg tambahan; nama mirip kredensial ditolak
  (tidak ada --build-arg GITHUB_USER/GITHUB_TOKEN: kredensial hanya lewat --secret di atas)
  -t ORG/IMAGE:TAG --push -f Dockerfile
  https://github.com/ORG/REPO.git#REF    ← GIT_CONTEXT=https (ssh: git@github.com:ORG/REPO.git#REF)
```

### 6.4 Heartbeat

Activity memanggil `activity.heartbeat(...)` setiap 5 detik. SDK meneruskannya ke server paling
cepat setiap `min(0,8 × heartbeat_timeout, 60 detik)` = **60 detik**; detail terakhir yang dikirim
dipakai `doa status` dan `doa follow` (worker di host lain). Bila server tidak menerima heartbeat
dalam **2 menit**, attempt dianggap gagal (worker mati) dan dijadwalkan ulang.

```json
{"step": "[builder 8/8] RUN krakend check -c /tmp/krakend.json", "lines": 4410, "elapsed_s": 19,
 "tail": ["#12 0.099 Parsing configuration file: /tmp/krakend.json", "#12 0.148 Syntax OK!", "#12 DONE 0.2s", "", "#13 [stage-1 2/2] COPY …"],
 "log": "/home/user/.doa/logs/build-api-gateway-9b838f4/01a291d5-….log"}
```

### 6.5 Format file log

```
=== doa cloud_build attempt=1 2026-12-20T05:03:52.612345+00:00 image=acme/api-gateway:9b838f4 sha=9b838f4
Login Succeeded
$ <buildx> build --builder cloud-acme-default-builder --progress=plain --no-cache … https://github.com/acme-org/api-gateway.git#develop
#1 [internal] load git source https://github.com/acme-org/api-gateway.git#develop
…
#14 pushing manifest for docker.io/acme/api-gateway:9b838f4@sha256:ed232c69… 2.1s done
=== selesai rc=0 durasi=25s
```

Setiap attempt menulis ke file yang sama (satu file per run) dengan header `attempt=N`.

### 6.6 Mode lokal (`local_build`)

Docker Build Cloud tetap default. Mode lokal dipakai bila diminta per build (`doa build … --local`)
atau untuk semua build (`BUILD_MODE=local`), misalnya saat kuota Build Cloud habis. Build berjalan
di mesin worker, lalu image di-push ke Docker Hub yang sama.

```mermaid
flowchart TD
  M{"mode build"} -- "cloud (default)" --> C1["builder cloud-ORG-BUILDER<br/>buildx create --driver cloud ORG/BUILDER"]
  M -- "local" --> L0["DOCKER_HOST = context Docker aktif<br/>(dibaca sebelum DOCKER_CONFIG diganti)"]
  L0 --> L1["builder LOCAL_BUILDER (doa-local)<br/>buildx create --driver docker-container<br/>--driver-opt memory · cpu-period · cpu-quota"]
  L1 --> L2["container buildx_buildkit_doa-local0<br/>dibuat sekali, dipakai ulang"]
  C1 --> B["buildx build --push<br/>git context + secret yang sama"]
  L2 --> B
  B --> R[("Docker Hub")]
```

| Aspek | `cloud_build` (default) | `local_build` |
|---|---|---|
| Tempat build | Docker Build Cloud | mesin worker (Docker Desktop / OrbStack / Docker Engine) |
| Builder | `cloud-<org>-<builder>`, driver `cloud` | `LOCAL_BUILDER` (default `doa-local`), driver `docker-container` |
| Batas resource | flag `--memory/--cpu-*` (paritas bq) | `--driver-opt` saat builder dibuat (berlaku untuk container baru) |
| Kuota Build Cloud | terpakai; pesan kuota → `QuotaExceeded` | tidak terpakai; tidak ada deteksi kuota |
| `linux/amd64` di Apple Silicon | native di cloud | emulasi (QEMU bawaan image BuildKit), lebih lambat |
| Syarat | akses org Build Cloud | Docker daemon berjalan di mesin worker |
| Memo | `build_min` | `local_min` (dihitung terpisah di `doa quota`) |
| Langkah di progress / log | `cloud_build` / `=== doa cloud_build …` | `local_build` / `=== doa local_build …` |

Login Docker Hub, secret build, build-arg, argumen git context, tag, `verify_image`, dan aturan retry
sama dengan mode cloud. Uji 2026-12-20 di Mac Apple Silicon (OrbStack), dengan push diarahkan ke
alamat yang tidak bisa menerima image: build pertama 57 detik (termasuk menyiapkan container
BuildKit), build kedua 6 detik dengan builder yang sama. Push ke Docker Hub sungguhan pada mode
lokal belum diuji.

## 7. Fase 4 — verifikasi & cek ref

- `verify_image` memastikan tag ada dan `tag_last_pushed` ≥ awal workflow − 2 menit (toleransi
  selisih jam). Pada rebuild, digest sebelum dan sesudah dicatat di hasil (`before`, `after`).
- Retry 6 attempt (jeda 10, 20, 40, 80, 160 detik) menutup jeda konsistensi API Docker Hub.
- Untuk branch, `current_sha` membandingkan sha branch saat ini dengan sha saat build dimulai.
  Konteks build memakai **nama** ref (sama dengan bq), jadi bila branch bergeser selama build,
  isi image bisa berasal dari commit yang lebih baru. Hasilnya tetap `built` dengan `ref_moved: true`.

Hasil akhir (`BuildResult`):

```json
{
  "status": "built",
  "image": "acme/api-gateway:9b838f4",
  "sha": "9b838f4fa2038097f58d298cd3d80783cf25da5b",
  "before": {"exists": true, "digest": "sha256:58565525…", "last_pushed": "2026-12-13T15:57:59Z", "archs": ["amd64"]},
  "after":  {"exists": true, "digest": "sha256:ed232c69…", "last_pushed": "2026-12-20T05:04:14Z", "archs": ["amd64"]},
  "build":  {"duration_s": 24.6, "log_lines": 4734, "log_path": "…/build-api-gateway-9b838f4/01a291d5-….log", "argv": "<buildx> build …"},
  "ref_moved": false
}
```

## 8. Pemantauan: follow, status, list

```mermaid
flowchart TD
  S(["doa follow WF_ID"]) --> A["DescribeWorkflowExecution<br/>status, run_id, pending activities"]
  A --> B["Query progress<br/>dijawab oleh worker"]
  B --> C["cetak langkah baru<br/>running ▶ · done ✔ · failed ✖"]
  C --> D{"file log lokal<br/>~/.doa/logs/WF_ID/RUN_ID.log ada?"}
  D -- ya --> E["cetak baris baru sejak offset terakhir"]
  D -- tidak --> F["decode heartbeat_details activity yang berjalan<br/>cetak bila berubah"]
  E --> G{"status RUNNING?"}
  F --> G
  G -- ya --> SL["tunggu 3 detik"]
  SL --> A
  G -- tidak --> R["ambil hasil run"]
  R -- "sukses" --> OK(["cetak BuildResult JSON · exit 0"])
  R -- "WorkflowFailureError" --> NG(["cetak penyebab · exit 1"])
```

| Perintah | Sumber data | Catatan |
|---|---|---|
| `doa follow ID` | Describe + Query `progress` + file log lokal / heartbeat | Ctrl-C hanya menghentikan tampilan; build tetap berjalan |
| `doa status ID` | Describe, memo, Query `progress`, heartbeat terakhir | JSON sekali ambil, cocok untuk agent |
| `doa list` | Visibility `WorkflowType = 'BuildWorkflow'` | waktu mulai, status, durasi, id, run_id |
| Temporal UI / `temporal workflow show` | event history | lihat bagian 10 |

Query dijawab oleh worker. Bila worker mati, `follow` tetap menampilkan status dari Describe tetapi
daftar langkah tidak bertambah sampai worker hidup lagi.

## 9. Timeout & retry

| Langkah | Start-to-close | Heartbeat | Attempt | Jeda antar attempt | Non-retryable |
|---|---|---|---|---|---|
| resolve_source | 2 m | – | 3 | 5 s, 10 s | – |
| check_image | 1 m | – | 3 | 5 s, 10 s | – |
| cloud_build | 60 m | 2 m | 2 | 30 s | `BuildFailed` |
| verify_image | 1 m | – | 6 | 10, 20, 40, 80, 160 s | – |
| current_sha | 1 m | – | 3 | 5 s, 10 s | – |
| Workflow | tanpa batas (execution/run timeout tidak diset) | | | | |

Siklus attempt `cloud_build`:

```mermaid
stateDiagram-v2
  [*] --> Scheduled: workflow menjadwalkan cloud_build
  Scheduled --> Attempt1: worker mengambil task
  Attempt1 --> Completed: rc 0
  Attempt1 --> Backoff: TransientBuildError
  Attempt1 --> Backoff: heartbeat 2m terlewati (worker mati)
  Attempt1 --> Backoff: start-to-close 60m terlewati
  Attempt1 --> Failed: BuildFailed (non-retryable)
  Backoff --> Attempt2: jeda 30 detik
  Attempt2 --> Completed: rc 0
  Attempt2 --> Failed: error apa pun, attempt habis
  Completed --> [*]
  Failed --> [*]: ActivityError ke workflow, workflow Failed
```

Pola yang dianggap gangguan sementara (dicari di 20 baris terakhir): `TLS handshake timeout`,
`i/o timeout`, `connection reset by peer`, `context deadline exceeded`, `502 Bad Gateway`,
`503 Service Unavailable`, `504 Gateway`, `unexpected EOF`, `failed to fetch oauth token`,
`Client.Timeout`, `context canceled`.

## 10. Event history Temporal

Event nyata POC (run `built`, 35 event, total 27,55 detik):

| # | +detik | Event | Activity |
|---|---|---|---|
| 1 | 0,00 | WorkflowExecutionStarted | |
| 2–4 | 0,01–0,07 | WorkflowTask Scheduled → Started → Completed | |
| 5–7 | 0,08–0,88 | ActivityTask Scheduled → Started (attempt 1) → Completed | resolve_source |
| 8–10 | 0,88–0,90 | WorkflowTask Scheduled → Started → Completed | |
| 11–13 | 0,90–1,64 | ActivityTask Scheduled → Started → Completed | check_image |
| 14–16 | 1,64–1,66 | WorkflowTask | |
| 17–19 | 1,66–26,24 | ActivityTask Scheduled → Started → Completed | cloud_build |
| 20–22 | 26,24–26,28 | WorkflowTask | |
| 23–25 | 26,28–27,03 | ActivityTask Scheduled → Started → Completed | verify_image |
| 26–28 | 27,03–27,07 | WorkflowTask | |
| 29–31 | 27,07–27,53 | ActivityTask Scheduled → Started → Completed | current_sha |
| 32–34 | 27,53–27,55 | WorkflowTask | |
| 35 | 27,55 | WorkflowExecutionCompleted | |

Run `skipped-exists` hanya 17 event (berhenti setelah `check_image`, total 1,70 detik).
Heartbeat tidak menambah event; detailnya tersimpan di status activity yang sedang berjalan.

```mermaid
gantt
  title POC rebuild 2026-12-20 · total 27,55 detik
  dateFormat ss.SSS
  axisFormat %S s
  section Activity
  resolve_source 0,80 s :a1, 00.080, 800ms
  check_image 0,73 s    :a2, 00.910, 730ms
  cloud_build 24,57 s   :crit, a3, 01.670, 24570ms
  verify_image 0,75 s   :a4, 26.280, 750ms
  current_sha 0,45 s    :a5, 27.080, 450ms
```

## 11. Data & keamanan

```mermaid
flowchart LR
  subgraph HIST["Tersimpan di Temporal (apa adanya, retensi 7 hari)"]
    I1["BuildRequest<br/>repo, ref, rebuild, platform, build_args, requested_by"]
    I2["SourceInfo<br/>repo, sha, cicd.json, image, BRANCH"]
    I3["ImageInfo<br/>digest, last_pushed, arch"]
    I4["BuildOutput<br/>durasi, path log, argv tanpa nilai rahasia"]
    I5["heartbeat<br/>step, lines, tail 5 baris termasking"]
    I6["memo + progress<br/>repo, ref, sha, image, langkah"]
  end
  subgraph WRK["Hanya di proses worker"]
    S1["GITHUB_TOKEN, DOCKERHUB_TOKEN<br/>dari ~/.doa/.env"]
    S2["env proses buildx<br/>GITHUB_TOKEN, GIT_AUTH_TOKEN"]
    S3["docker login lewat stdin<br/>DOCKER_CONFIG sementara, dihapus"]
    S4["file log lokal<br/>baris sudah dimasking"]
  end
  S1 --> S2
  S1 --> S3
  S2 -. "masking *** sebelum ditulis" .-> S4
  S4 -. "5 baris terakhir" .-> I5
```

| Aturan | Penerapan |
|---|---|
| Tidak ada kredensial di payload Temporal | Model data tidak punya field kredensial; activity membaca token sendiri |
| Tidak ada kredensial di argv | `--secret …,env=…`; `docker login --password-stdin` |
| Tidak ada kredensial di image | Tanpa build-arg kredensial, `--provenance=mode=min`, pre-flight Dockerfile, pemeriksaan history/provenance setelah push ([SECURITY.md](SECURITY.md)) |
| Tidak ada kredensial di log/heartbeat | Setiap baris dimasking sebelum ditulis; heartbeat memakai tail yang sudah dimasking |
| Bersih setelah build | `docker logout` dan hapus `DOCKER_CONFIG` di blok `finally` |
| Build-arg dari pengguna | Nama mirip kredensial (TOKEN, PASSWORD, SECRET, KEY, `*_USER`) ditolak di CLI dan API, karena nilainya masuk input workflow dan metadata image |

Verifikasi POC: 0 token ditemukan di file log dan di 35 event history.

## 12. Skenario gagal

| Skenario | Yang terjadi | Terlihat di | Tindakan |
|---|---|---|---|
| Ref tidak ada | CLI berhenti saat pre-resolve (HttpError 404/422), workflow tidak dibuat | error di terminal | periksa nama branch/tag |
| Token GitHub ditolak | CLI gagal pre-resolve (atau `resolve_source` 3× lalu workflow Failed) | CLI / `doa status` | `doa config set GITHUB_TOKEN`, `doa doctor` |
| Docker Hub 401 | `check_image` 3× lalu workflow Failed | `doa follow` exit 1 | perbarui DOCKERHUB_TOKEN, `doa doctor` |
| Builder cloud tak bisa dibuat | `BuildFailed`, tanpa retry | progress cloud_build failed | cek akses akun ke org builder |
| Docker daemon tidak aktif (mode lokal) | `gagal membuat builder lokal …`, `BuildFailed` tanpa retry | progress local_build failed; `doa doctor` baris Docker daemon | jalankan Docker Desktop / OrbStack / Docker Engine, lalu build lagi |
| Kuota menit Docker Build Cloud habis | `QuotaExceeded` (non-retryable), satu attempt, sekitar 1 detik. Progress `cloud_build failed` dengan pesan kuota, memo `outcome=quota` | `doa follow` menampilkan petunjuk `doa quota`; `doa quota` menampilkan run yang terhenti | cek sisa menit di dashboard, isi ulang atau tunggu reset bulanan, lalu `doa build` lagi dengan ref yang sama |
| Dockerfile / compile error | `BuildFailed`, tanpa retry | log build + error tail | perbaiki repo, jalankan lagi |
| TLS handshake / i/o timeout | `TransientBuildError`, attempt 2 setelah 30 detik | log berisi 2 header attempt | tunggu; bila gagal lagi, ulang manual |
| Worker mati di tengah build | heartbeat 2 m terlewati → attempt 2 di worker lain/berikutnya | `doa status` (attempt 2) | hidupkan worker; build dimulai ulang dari awal |
| Tunnel putus | CLI/worker kehilangan koneksi; `doa tunnel` sambung ulang otomatis | error koneksi CLI | jalankan ulang perintah setelah tunnel hidup |
| Tidak ada worker | workflow menunggu di antrean tanpa batas | `doa status`: RUNNING tanpa langkah | jalankan `doa worker` |
| Build kedua untuk tag yang sama | menempel ke run yang berjalan | pesan "sedang berjalan" | ikuti id yang sama |
| Branch bergeser saat build | `built` + `ref_moved: true` | hasil JSON | rebuild sha baru bila perlu |
| Pembatalan | `temporal workflow cancel -n devops-tools -w ID`: activity dibatalkan, buildx di-kill | history | (perintah `doa cancel` direncanakan) |

## 13. Batasan v0.1 & rencana

| Batasan | Dampak | Rencana |
|---|---|---|
| Workflow id dihitung CLI dari sha saat itu, workflow me-resolve ulang | Bila branch bergeser di antara keduanya, id dan tag image bisa berbeda | v0.2: kirim sha hasil CLI ke workflow dan pakai sha sebagai context |
| Progress hanya menandai `failed` untuk `cloud_build` | Langkah lain yang gagal tetap tampil "running" di progress (status workflow tetap Failed) | v0.2: tandai gagal di semua langkah |
| Error konfigurasi di activity ikut di-retry | Membuang 2 attempt untuk kesalahan yang pasti | v0.2: ConfigError → non-retryable |
| Worker mati menghabiskan 1 attempt `cloud_build` | Gangguan jaringan berikutnya tidak di-retry | v0.3: worker di cluster, attempt dinaikkan |
| Heartbeat ke server maks. tiap 60 detik | `status` dari host lain tertinggal ≤ 60 detik | log terpusat (v0.4) |
| Log lengkap hanya di host worker | `follow` dari host lain hanya ringkasan | v0.3/0.4: unggah log / Loki |
| Tidak ada `doa cancel` | Pembatalan lewat Temporal CLI/UI | v0.2 |
| Login Docker Hub API per pemanggilan | Tambahan permintaan ke API | cache JWT per activity |
| Sisa menit Docker Build Cloud tidak ada di API | `doa quota` hanya perkiraan dari build yang selesai dan masih ada di riwayat Temporal (retensi 7 hari) | pantau dashboard; bila Docker menyediakan API usage, pakai untuk angka resmi |
| Pola pesan kuota belum dari contoh asli | Deteksi memakai frasa tebakan (`build minutes`, `quota exceeded`, dan lain-lain); pesan yang tidak cocok jatuh ke `BuildFailed` | catat pesan asli saat kejadian pertama, lalu perbarui `QUOTA_HINTS` |
| Tidak ada fallback otomatis saat kuota habis | Build berhenti; pindah ke build lokal harus manual (`--local`) | keputusan tim: fallback otomatis ke `local_build`, atau tunggu-lalu-coba (timer Temporal) |

## 14. Glosarium

| Istilah | Arti |
|---|---|
| Workflow id | Nama tetap eksekusi (`build-REPO-TAG`); satu yang aktif per id |
| Run id | Id unik setiap eksekusi; berbeda pada setiap rebuild |
| Workflow task | Giliran worker menjalankan kode workflow sampai menunggu activity berikutnya |
| Activity task | Satu attempt activity (I/O nyata: API, buildx) |
| Heartbeat | Sinyal hidup activity panjang beserta detail progres |
| Query `progress` | Baca state workflow tanpa mengubahnya |
| Memo | Metadata run (repo, ref, sha, image) yang tampil di Describe/UI |
| `skipped-exists` | Tag sudah ada dan `--rebuild` tidak dipakai; tidak ada build |
| `ref_moved` | Branch berpindah commit selama build berlangsung |
