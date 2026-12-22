# PRD — doa (devops anything)

| | |
|---|---|
| Status | v0.3.3: build (cloud / lokal), API + CLI mode klien, mode aman build, DevSecOps scan — berjalan di cluster (0.3.2–0.3.3: `IMAGE_TAG` untuk tag `v*`, secret `netrc` sementara) · ReleaseWorkflow (v0.2) dan v0.4 direncanakan |
| Tanggal | 2026-12-21 |
| Pemilik | @mamatnurahmat |
| Repo | https://github.com/mamatnurahmat/doa |
| Dokumen terkait | [PRD-build.md](PRD-build.md) (rincian proses build) · [PRD-devsecops.md](PRD-devsecops.md) (DevSecOps scan) · [SECURITY.md](SECURITY.md) (mode aman) · [DEPLOY.md](DEPLOY.md) (Kubernetes + API) · [QUICKSTART.md](QUICKSTART.md) (pemasangan pengguna baru) |

## 1. Ringkasan

`doa` adalah CLI Python yang menjalankan pekerjaan DevOps sebagai **Temporal workflow**.
Rilis pertama menggantikan fungsi build `bq` (build-q): build image dari git remote di
Docker Build Cloud lalu push ke Docker Hub. Hasilnya sama dengan bq, tetapi:

- **async**: perintah build langsung kembali dengan workflow id;
- **durable**: worker mati atau laptop tidur, workflow lanjut saat worker hidup lagi;
- **bisa diikuti** dari mana saja (`doa follow <id>`, `doa status <id>`, Temporal UI);
- **satu sumber konfigurasi** inline `~/.doa/.env` yang bisa dimigrasi dari bq.

## 2. Latar belakang & masalah

bq adalah CLI build yang berjalan sinkron di terminal. Masalah yang ditemukan:

| # | Masalah | Dampak |
|---|---|---|
| P1 | Build terikat terminal; terminal tertutup/laptop tidur = build hilang | Build harus diulang, status tidak jelas |
| P2 | Tidak ada id build untuk diikuti orang lain atau agent | Pemantauan manual, tidak ada jejak audit |
| P3 | Build ganda ke tag yang sama dicegah dengan `ps` (skrip pembungkus) | Push saling membatalkan (`context canceled`) |
| P4 | Kredensial tersebar: env, `~/.build-q/.env`, cache PocketBase, `gh` CLI | Saat POC, cache berisi token Docker Hub & GitHub kedaluwarsa (401) tanpa terdeteksi |
| P5 | Retry dilakukan manual (TLS handshake timeout, i/o timeout) | Gangguan jaringan sesaat menggagalkan build |

## 3. Tujuan & non-tujuan

**Tujuan v0.1**

- G1 Paritas hasil dengan `bq <repo> <ref> --remote --cloud [--rebuild]`: tag image, build-arg, secret, builder cloud, `--push`.
- G2 Build async dengan workflow id deterministik; status, langkah, dan log bisa diikuti.
- G3 Tidak ada build ganda ke tag image yang sama selama build berjalan.
- G4 Konfigurasi & kredensial di satu file `~/.doa/.env` (600), override inline, migrasi dari bq.
- G5 Kredensial tidak pernah masuk history Temporal, argv, heartbeat, maupun log.
- G6 Retry otomatis hanya untuk gangguan sementara; error build nyata gagal cepat.

**Non-tujuan v0.1**

- Membuat/menghapus tag git, PR GitOps, deploy, atau sync ArgoCD (v0.2+).
- Mengganti fitur bq lain (TUI, MCP, manifest check, sops, bootstrap).
- Build lokal tanpa Docker Build Cloud.
- Menjadi pengganti pipeline CI utama (Jenkins X/Tekton); doa untuk build di luar pipeline.

## 4. Pengguna & skenario

| Pengguna | Skenario |
|---|---|
| DevOps engineer | Rebuild image branch (develop/staging/sandbox) tanpa menunggu terminal |
| DevOps engineer | Build ulang tag rilis setelah gangguan registry, dengan retry otomatis |
| Agent AI / otomasi | Memulai build dan memantau lewat workflow id tanpa membaca terminal |
| Tim | Melihat build yang sedang/telah berjalan (`doa list`, Temporal UI) |

## 5. Arsitektur

```
 doa CLI (laptop/CI) ──gRPC──► Temporal frontend ── namespace devops-tools ── task queue build-release
        │                                                         │
        │ follow/status: query `progress` + heartbeat             ▼
        │                                               doa worker (laptop → pod, v0.3)
        │                                                 ├─ GitHub API   : sha, cicd.json
        └── log lokal ~/.doa/logs/<wf>/<run>.log ◄────────┤─ buildx --driver cloud : build + push
                                                          └─ Docker Hub API : cek & verifikasi tag
```

- **Temporal**: server ≥ 1.2x dengan dukungan `id_conflict_policy`; namespace `devops-tools`, retensi 7 hari.
- **Akses**: bila frontend hanya ClusterIP, `doa tunnel` menjalankan `kubectl port-forward` (dengan sambung ulang).
- **Builder**: Docker Build Cloud (`buildx create --driver cloud <org>/<builder>`), dibuat otomatis per build dalam `DOCKER_CONFIG` sementara.

## 6. Konfigurasi

### 6.1 Lokasi & prioritas

| Item | Nilai |
|---|---|
| File | `~/.doa/.env` (override `DOA_HOME`, `DOA_ENV_FILE`, atau `--env-file`) |
| Izin | folder 700, file 600; setiap tulis membuat cadangan `.env.bak-<waktu>` (600) |
| Prioritas | `default < file < environment proses < -c KEY=VALUE` |
| Validasi | key tidak dikenal ditolak; key wajib dicek `doa config show`, `doa doctor`, dan saat worker start |

### 6.2 Daftar key

| Key | Default | Wajib | Rahasia | Keterangan |
|---|---|---|---|---|
| TEMPORAL_ADDRESS | localhost:7233 | | | host:port frontend Temporal |
| TEMPORAL_NAMESPACE | devops-tools | | | namespace |
| TEMPORAL_TASK_QUEUE | build-release | | | task queue worker |
| KUBE_CONTEXT | | | | context kubectl untuk `doa tunnel` |
| TEMPORAL_K8S_NAMESPACE | temporal | | | namespace K8s Temporal |
| TEMPORAL_K8S_SERVICE | temporal-frontend | | | service frontend |
| GITHUB_ORG | | ✔ | | org default untuk repo tanpa org |
| GITHUB_USER | | | | secret build `github_user` |
| GITHUB_TOKEN | | ✔ | ✔ | API, git context (`GIT_AUTH_TOKEN`), secret build |
| DOCKERHUB_ORG | | ✔ | | namespace image |
| DOCKERHUB_USER | | ✔ | | user Docker Hub |
| DOCKERHUB_TOKEN | | ✔ | ✔ | access token Docker Hub |
| CLOUD_BUILDER | | ✔ | | `<org>/<builder>` Docker Build Cloud |
| BUILD_MODE | cloud | | | `cloud` = Docker Build Cloud (default), `local` = build di mesin worker lalu push; per build: `--local` / `--cloud` |
| LOCAL_BUILDER | doa-local | | | nama builder buildx lokal (driver `docker-container`) untuk mode local |
| CLOUD_MINUTES_PLAN | | | | menit build per bulan dari paket Docker, untuk `quota` (kosong = belum diisi) |
| BUILDX_BIN | (auto) | | | buildx dengan driver cloud; auto: `~/.doa/bin`, buildx bq, PATH |
| GIT_CONTEXT | https | | | `https` (+secret `GIT_AUTH_TOKEN`) atau `ssh` (butuh `SSH_AUTH_SOCK`) |
| BUILD_PLATFORM | linux/amd64 | | | platform default |
| BUILD_MEMORY / BUILD_CPU_PERIOD / BUILD_CPU_QUOTA | 4g / 100000 / 200000 | | | sama dengan default bq |
| BUILD_NETRC | ~/.netrc | | | secret build `netrc` bila file ada; bila tidak ada (mis. worker di cluster), doa membuat netrc sementara 0600 dari GITHUB_USER/GITHUB_TOKEN dan menghapusnya setelah build (0.3.3) |
| FE_REPO_MATCH | `*-fe-*,*-web-*` | | | pola repo frontend (branch `development` → `BRANCH=develop`) |
| DOA_LOG_DIR | ~/.doa/logs | | | folder log build |
| DOA_LOG_STDOUT | false | | | log build juga ke stdout (worker di container) |
| DOA_API_URL | | | | mode klien: URL `doa api`; bila diisi, build/follow/status/list/quota lewat HTTP |
| DOA_API_TOKEN | | | ✔ | mode klien: token Bearer |
| API_LISTEN | 0.0.0.0:8080 | | | server `doa api`: alamat listen |
| API_TOKENS | | | ✔ | server `doa api`: `nama:token[,…]`, nama dicatat sebagai `requested_by` |
| API_ALLOWED_MODES | cloud | | | server `doa api`: mode build yang boleh diminta |

Contoh lengkap bernilai dummy: [`.env.example`](../.env.example). Test memastikan file ini memuat
semua key dan semua key rahasia bernilai dummy.

### 6.3 Migrasi dari bq

`doa config migrate --from-bq [--bq-env PATH] [--no-gh] [--from FILE]… [--set KEY=VALUE]…`

| bq (`~/.build-q/.env`) | doa | Catatan |
|---|---|---|
| GITHUB_ORG, GITHUB_USER, GITHUB_TOKEN | sama | bila `GH_CLI=true` atau token kosong: `gh auth token` + `gh api user` |
| DOCKERHUB_ORG / REGISTRY_URL | DOCKERHUB_ORG | REGISTRY_URL dipakai bila DOCKERHUB_ORG kosong |
| DOCKERHUB_USER, DOCKERHUB_TOKEN | sama | |
| CLOUD_BUILDER | sama | bila tidak ada di bq, isi dengan `--set CLOUD_BUILDER=…` |
| BQ_BUILDX_BIN / `~/.build-q/bin/docker-buildx` | BUILDX_BIN | |
| DEFAULT_MEMORY, DEFAULT_CPU_PERIOD, DEFAULT_CPU_QUOTA | BUILD_MEMORY, BUILD_CPU_PERIOD, BUILD_CPU_QUOTA | |
| PB_API_* , GH_CLI, lainnya | (tidak dibawa) | doa tidak memakai cache PocketBase |

Urutan gabung: isi `~/.doa/.env` yang ada < sumber sesuai urutan argumen < `--set`. Setelah
migrasi, `doa doctor` memvalidasi token GitHub dan Docker Hub secara nyata.

## 7. Spesifikasi CLI

Global: `doa [-c KEY=VALUE]… [--env-file PATH] <perintah>`, `doa --version`.

| Perintah | Fungsi | Exit |
|---|---|---|
| `config init [--force]` | tulis template | 0 / 1 bila sudah ada |
| `config migrate …` | migrasi (6.3) | 0 / 1 tanpa sumber |
| `config show` | nilai efektif + sumber, rahasia `****** (n karakter)` | 0 |
| `config set KEY=VALUE…` / `config set KEY` | ubah nilai; tanpa nilai → input tersembunyi | 0 |
| `config path` | lokasi file | 0 |
| `doctor` | izin file, key wajib, buildx cloud, docker CLI, GitHub, Docker Hub, namespace Temporal | 0 semua ✔ / 1 |
| `tunnel` | `kubectl port-forward svc/<service> <port>:7233` dengan sambung ulang | berjalan terus |
| `worker [--role build\|scan] [--concurrency N] [--grace S]` | `build` (default): BuildWorkflow di `TEMPORAL_TASK_QUEUE`; `scan`: DevSecOpsWorkflow di `TEMPORAL_SCAN_QUEUE` (butuh trivy, semgrep, git). SIGTERM → berhenti ambil tugas, tunggu tugas berjalan maks S detik | berjalan terus |
| `api [--listen HOST:PORT]` | server HTTP untuk CLI mode klien (lihat [DEPLOY.md](DEPLOY.md)) | berjalan terus |
| `build <repo> <ref> [--rebuild] [--local\|--cloud] [--platform P] [--build-arg K=V]… [--scan] [--follow]` | mulai build async; cetak `workflow_id`, `run_id`. Default Docker Build Cloud (`BUILD_MODE`), `--local` = build di worker, `--scan` = DevSecOps scan setelah image siap (child workflow) | 0 |
| `scan <repo> <ref> [--only S1,S2] [--fail-on CRITICAL\|HIGH] [--force] [--follow]` | DevSecOps scan async (Trivy fs + image, Semgrep) → laporan, notifikasi, hook ([PRD-devsecops.md](PRD-devsecops.md)) | 0 / 1 gerbang gagal (dengan `--follow`) |
| `scans [--limit N]` | scan terakhir: status, env, jumlah CRITICAL/HIGH | 0 |
| `follow <id> [--interval S]` | build (`build-…`) atau scan (`scan-…`): cetak langkah, log (worker lokal) atau ringkasan heartbeat (worker remote), lalu hasil JSON; build dengan `--scan` menyambung ke scan | 0 sukses / 1 gagal |
| `status <id>` | JSON: status, memo, progress, heartbeat | 0 |
| `list [--limit N]` | build terakhir | 0 |
| `quota [--days N]` | perkiraan pemakaian Docker Build Cloud dari riwayat Temporal (default 7 hari), jumlah build terhenti kuota, dan link dashboard untuk sisa menit | 0 |

## 8. Spesifikasi workflow

### 8.1 BuildWorkflow (v0.1)

Input `BuildRequest{repo, ref, rebuild, platform, build_args, requested_by, mode}`; tidak ada kredensial.
`mode` = `cloud` (default) atau `local`.

| # | Activity | Timeout | Retry | Keluaran |
|---|---|---|---|---|
| 1 | `resolve_source` | 2 m | 3× | `SourceInfo` (sha, cicd.json, `ref_id`, `branch_env`, image) |
| 2 | `check_image` | 1 m | 3× | `ImageInfo` sebelum build; ada & tanpa rebuild → `skipped-exists` |
| 3 | `cloud_build` (default) atau `local_build` (`--local`) | 60 m, heartbeat 2 m | 2×, `BuildFailed`/`QuotaExceeded` non-retryable | `BuildOutput` (durasi, path log, argv tanpa rahasia) |
| 4 | `verify_image` | 1 m | 6× (konsistensi API) | `ImageInfo` sesudah; `last_pushed` ≥ awal build − 2 m |
| 5 | `current_sha` | 1 m | 3× | `ref_moved=true` bila branch bergeser selama build |

Aturan (paritas bq):

- `ref_id`: ref cocok `^v\d` → ref apa adanya; selain itu 7 karakter pertama sha.
- `BRANCH`: `v*` → production; develop/staging/sandbox → sama; `development` di repo FE → develop; lainnya → staging.
- Build-arg: `BRANCH`, `PORT`, `PORT2`, `PROJECT` dari cicd.json, plus `IMAGE_TAG=<tag>` untuk ref tag `v*` (sejak 0.3.2; padanan file `.ref` pipeline Tekton, nilai dari `--build-arg IMAGE_TAG=` menang). Tidak ada build-arg kredensial (mode aman, [SECURITY.md](SECURITY.md)); `--provenance=mode=min`.
- Secret: `GIT_AUTH_TOKEN` (mode https), `netrc` (bila ada), `github_user`, `github_token`.
- Klasifikasi gagal: pola TLS handshake timeout, i/o timeout, connection reset, 50x, unexpected EOF, context canceled → `TransientBuildError` (retry); pesan kuota (hanya mode cloud) → `QuotaExceeded`; selain itu `BuildFailed`.
- Mode lokal: builder buildx `docker-container` di mesin worker (batas resource lewat `--driver-opt`), `DOCKER_HOST` dari context Docker aktif, push ke Docker Hub dengan login yang sama. Rincian: [PRD-build §6.6](PRD-build.md#66-mode-lokal-local_build).

Identitas & konkurensi: workflow id `build-<repo>-<ref_id>`, `id_conflict_policy=FAIL`
(CLI menempel ke run yang sedang berjalan), `id_reuse_policy=ALLOW_DUPLICATE` (rebuild berikutnya
boleh). Query `progress` mengembalikan status, image, sha, error, dan daftar langkah bertimestamp.

### 8.2 DevSecOpsWorkflow (v0.3)

Input `ScanRequest{repo, ref, scanners, fail_on, force, requested_by}`; tidak ada kredensial. Workflow id
`scan-<repo>-<tag>` (aturan tag/env sama dengan pipeline DevSecOps lama; master/main dilewati kecuali `force`).
Langkah: `resolve_scan` → `scan_source` (Trivy fs + Semgrep) → `scan_image` (Trivy image) → `publish_report`
(repo laporan, notifikasi, `SCAN_HOOK`) → `cleanup_scan` → gerbang `fail_on` opsional. Kegagalan satu scanner
dicatat di laporan tanpa menghentikan yang lain. Dipicu juga oleh `BuildWorkflow` bila `scan=true`
(child, `ParentClosePolicy.ABANDON`, patch `doa-scan-child-v1`). Spesifikasi lengkap: [PRD-devsecops.md](PRD-devsecops.md).

### 8.3 ReleaseWorkflow (v0.2, rencana)

1. Baca HEAD branch default dan tag terakhir, hitung tag berikut (`--bump patch|minor|major`); tolak bila HEAD sudah bertag.
2. **Gerbang persetujuan**: tunggu signal `approve`/`reject` maksimal 24 jam.
3. Buat tag di commit HEAD lewat GitHub API (tidak pernah push ke branch default).
4. Child BuildWorkflow untuk tag itu **atau** pantau pipeline CI (lihat keputusan K1).
5. Opsional: branch `release/<repo>-<tag>`, ubah `image:` manifest GitOps, buka PR. **Tidak pernah merge.**

## 9. Keamanan

- Kredensial hanya di `~/.doa/.env` (600) atau environment worker; dibaca activity saat dibutuhkan.
- Tidak ada kredensial di input/hasil workflow, memo, query, heartbeat (history Temporal tersimpan apa adanya).
- Proses buildx menerima token lewat environment; argv hanya berisi nama key. Log dimasking (`***`).
- Mode aman (v0.2.1): kredensial hanya BuildKit secret, tidak pernah build-arg; provenance `mode=min`; pre-flight
  Dockerfile menolak ARG kredensial tanpa secret mount; image diperiksa setelah push. Rincian: [SECURITY.md](SECURITY.md).
- `docker login` memakai `DOCKER_CONFIG` sementara yang dihapus setelah build.
- `config set KEY` tanpa nilai memakai input tersembunyi agar token tidak masuk shell history.
- Repo publik: `.env*` (kecuali `.env.example` dummy) dan `*.bak-*` di-ignore; test memastikan `.env.example` hanya dummy.
- Verifikasi POC: 0 token ditemukan di file log dan di 35 event history Temporal.
- DevSecOps scan (v0.3): token git lewat `GIT_ASKPASS` / key SSH 0600 sementara, token registry lewat
  `TRIVY_USERNAME`/`TRIVY_PASSWORD`; folder kerja dihapus setelah scan. Raw JSON Trivy fs bisa memuat potongan
  secret yang ditemukan, jadi repo laporan wajib privat.

## 10. Observability

- `doa follow/status/list`, Temporal UI (namespace `devops-tools`), `temporal workflow list -n devops-tools`.
- Log build per run: `~/.doa/logs/<workflow-id>/<run-id>.log` (berisi header attempt, perintah, output buildx, rc).
- Heartbeat 5 detik: langkah buildx terakhir, jumlah baris, durasi, 5 baris terakhir.

## 11. Instalasi & operasi

| Mode | Cara | Catatan |
|---|---|---|
| Laptop (v0.1) | `uv tool install …` → `doa config migrate` → `doa tunnel` + `doa worker` | Worker berhenti saat laptop tidur; workflow menunggu dan lanjut |
| In-cluster (v0.3) | Deployment worker + Secret dari `~/.doa/.env` (terenkripsi SOPS di repo infra) | Tanpa tunnel; konek `temporal-frontend.<ns>.svc:7233` |

Namespace Temporal dibuat sekali:
`temporal operator namespace create -n devops-tools --retention 168h --description "doa"`.

## 12. Kriteria penerimaan v0.1

| # | Kriteria | Hasil POC 2026-12-20 |
|---|---|---|
| A1 | Rebuild branch menghasilkan tag image sama dengan bq (`sha7`) | ✔ tag sama, digest baru terverifikasi |
| A2 | Argumen buildx sama dengan bq (kecuali mode git context), tanpa build-arg kredensial sejak v0.2.1 | ✔ dicek test `test_build_argv_safe_mode` |
| A3 | `build` kembali < 5 detik dengan workflow id | ✔ |
| A4 | Permintaan build kedua saat berjalan tidak membuat build ganda | ✔ menempel ke run yang ada |
| A5 | `follow` menampilkan langkah + log sampai selesai, `status` mengembalikan JSON | ✔ |
| A6 | 0 kredensial di log dan history Temporal | ✔ 0 / 0 |
| A7 | Migrasi dari bq menghasilkan `~/.doa/.env` 600 yang lolos `doa doctor` | ✔ |
| A8 | Unit test lulus | ✔ `uv run --group dev pytest` |

POC: rebuild service API gateway branch develop, build 25 detik, total 28 detik, digest lama → baru terverifikasi di Docker Hub.

### Kriteria penerimaan v0.3 (DevSecOps)

| # | Kriteria | Hasil 2026-12-20 |
|---|---|---|
| D1 | Aturan env/tag dan format laporan sama dengan pipeline DevSecOps lama | ✔ diff laporan hanya tanggal, baris pemindai, path temuan |
| D2 | Jumlah CVE (image, source) dan SAST sama untuk commit yang sama | ✔ 3 dari 3 repo pembanding identik |
| D3 | Laporan ter-commit, notifikasi terkirim, hook sinkron CVE berjalan dari worker cluster | ✔ |
| D4 | 0 kredensial di argv, log, heartbeat | ✔ test otomatis |
| D5 | Endpoint gateway: 401 / 429 / 404 / 400 sesuai | ✔ |
| D6 | Secrets/misconfig sama dengan pipeline lama | △ doa superset di 1 dari 3 repo (lihat PRD-devsecops §10) |

## 13. Risiko & mitigasi

| Risiko | Mitigasi |
|---|---|
| Worker di laptop mati | Workflow durable; v0.3 worker di cluster |
| Branch bergeser saat build (context memakai nama ref, sama dengan bq) | Flag `ref_moved`; opsi v0.2 memakai sha di context |
| Token kedaluwarsa | `doa doctor` menguji token nyata; satu sumber konfigurasi |
| Kuota/biaya Docker Build Cloud | `check_image` melewati build bila tag sudah ada (tanpa `--rebuild`). Pesan kuota dikenali sebagai `QuotaExceeded` (tidak di-retry) dan ditampilkan di `follow`. `doa quota` menampilkan perkiraan pemakaian dan link dashboard. Sisa menit resmi tidak tersedia lewat API, jadi tetap dicek di dashboard. Pola pesan kuota masih tebakan sampai contoh pesan asli tercatat di log. |
| Rebuild menimpa digest tag yang sedang dipakai | Hanya dengan `--rebuild` eksplisit; digest sebelum/sesudah dicatat |
| Retensi history 7 hari | Log lokal tetap; perpanjang retensi bila perlu audit lebih lama |
| Build lokal memakai resource dan Docker milik mesin worker; `linux/amd64` di Apple Silicon lewat emulasi | Hanya bila diminta (`--local` / `BUILD_MODE=local`); batas memory/CPU di builder; `doa doctor` mengecek Docker daemon |
| Scan doa dan pipeline lama menulis laporan yang sama selama masa transisi | Format identik; commit doa diberi akhiran `via doa` dan baris pemindai; history menyimpan keduanya |
| Hasil misconfig/secret bergantung versi bundle checks Trivy yang diunduh saat scan | Selisih dicatat; opsi menyematkan versi bundle |
| Semgrep memakai memori besar pada repo besar | Worker scan terpisah dengan limit memori sendiri, `--concurrency 2` |

## 14. Keputusan terbuka

- **K1** ReleaseWorkflow: membuat tag memicu pipeline CI via webhook. Pilihan: (a) doa hanya membuat tag lalu memantau pipeline, atau (b) doa membangun image dan pipeline dilewati. Rekomendasi: (a) agar tidak ada build ganda ke tag yang sama.
- **K2** ~~Lokasi worker permanen~~ → terjawab: worker build, worker scan, dan API berjalan sebagai pod; kredensial di Secret Kubernetes (sisa: ganti token pribadi dengan akun service).
- **K3** Retensi namespace (7 hari vs 30 hari).
- **K4** Kapan trigger webhook dipindah ke `/v1/scans` (fase 2) dan pipeline DevSecOps lama dimatikan.

## 15. Roadmap

| Versi | Isi |
|---|---|
| v0.1 | BuildWorkflow (Docker Build Cloud default, mode lokal `--local`), deteksi kuota + `doa quota`, konfigurasi inline + migrasi bq, CLI build/follow/status/list/quota/doctor/tunnel/worker |
| v0.2 | ReleaseWorkflow + gerbang persetujuan, context build ber-sha, PR GitOps (tanpa merge) |
| v0.2 (sebagian) | Dockerfile, `doa api` + CLI mode klien, worker graceful shutdown, panduan [DEPLOY.md](DEPLOY.md) |
| v0.2.1 | Mode aman build: tanpa build-arg kredensial, pre-flight Dockerfile, pemeriksaan image ([SECURITY.md](SECURITY.md)) |
| v0.6.2 | Gerbang scan gagal-tertutup: scanner trivy yang diminta tetapi gagal menggagalkan `fail_on` (sebelumnya dihitung 0 temuan); stage scan pipeline menandai scanner gagal |
| v0.6.1 | Cancel build menghentikan buildx sebelum push (heartbeat throttle 5 dtk + `WAIT_CANCELLATION_COMPLETED`), child build berakhir CANCELED |
| v0.6.0 | `PipelineWorkflow`: pipeline end-to-end native Temporal (checkout → build → push → scan → gitops) dengan child yang sudah ada; `doa pipeline run/list/status/retry/cancel`, `doa follow pipe-…`; API `/v1/pipelines*` + webhook GitHub opsional `/v1/hooks/github` (HMAC, nonaktif default); stage gitops rencana saja selama `GITOPS_WRITE` mati: [PRD-pipeline.md](PRD-pipeline.md) |
| v0.5.0 | `GitopsWorkflow`: `doa gitops deploy` (push/PR, tidak pernah merge), `doa build --deploy` (child async), `/v1/gitops` 202 + `/v1/gitops/<id>`; terkunci `GITOPS_WRITE` (default mati), token tulis `GITOPS_TOKEN`: [PRD-gitops.md](PRD-gitops.md) |
| v0.4.1 | `deploy --dry-run` lewat API tetap jalan tanpa kredensial registry di pod API (`image_ready` = tidak dicek + peringatan); route gateway POST doa diberi `capacity` = `max_rate` |
| v0.4.0 | `doa gitops resolve` + `deploy --dry-run` (F1 read-only, mapping PocketBase, pengaman downgrade, dedupe PR); API `/v1/gitops*`: [PRD-gitops.md](PRD-gitops.md) |
| v0.3.3 | Secret build `netrc` selalu tersedia: tanpa file `BUILD_NETRC`, doa membuat netrc sementara (0600) dari GITHUB_USER/GITHUB_TOKEN, padanan langkah pipeline Tekton; Dockerfile Go dengan `RUN --mount=type=secret,id=netrc` tidak gagal lagi di worker cluster |
| v0.3.2 | Build ref tag `v*` otomatis mengirim `--build-arg IMAGE_TAG=<tag>` (padanan file `.ref` Tekton), sehingga Dockerfile yang memilih konfigurasi per tag tidak gagal; nilai dari user tetap menang |
| v0.3.1 | Path temuan Semgrep/Trivy relatif terhadap root repo (laporan antar-run bisa dibandingkan) |
| v0.3.0 | DevSecOpsWorkflow (`doa scan`, `build --scan`, `/v1/scans`, worker `--role scan`): [PRD-devsecops.md](PRD-devsecops.md) |
| v0.3 | Worker in-cluster di produksi tim, search attribute `Repo/Ref/ImageTag` |
| v0.4 | Integrasi agent (MCP/skill), notifikasi selesai, pemantauan pipeline CI |
