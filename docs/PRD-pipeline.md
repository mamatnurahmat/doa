# PRD — doa pipeline (CI/CD end-to-end native Temporal)

Status: **v0.8.1**, dipakai tim: manual/API, stage gitops membuat PR (`GITOPS_WRITE` aktif di cluster sejak 2026-12-23), relay dari pipeline lama lewat saklar engine per repo (§4a), dan catatan status ke PocketBase (§4b). Dokumen ini menjelaskan `PipelineWorkflow`. Workflow ini menjalankan
seluruh alur CI/CD sebagai satu workflow Temporal: checkout → build → push → scan → gitops.

## 1. Latar belakang & tujuan

Pipeline CI/CD yang umum dipakai (Tekton PipelineRun yang dipicu webhook, ditambah tracker status di database)
tersebar di beberapa komponen. Ada webhook receiver, pembuat PipelineRun, watcher status, layanan GitOps, dan
tabel status. Saat satu komponen lambat, status menjadi tidak konsisten. Retry juga harus disusun ulang manual
dari step yang gagal.

doa sudah memiliki tiap stage sebagai workflow Temporal yang teruji:

- `BuildWorkflow`: build dan push image, dilewati bila image sudah ada.
- `DevSecOpsWorkflow`: Trivy dan Semgrep, laporan, notifikasi.
- `GitopsWorkflow`: update tag image, push atau PR, tidak pernah merge.

`PipelineWorkflow` merangkai ketiganya menjadi satu pipeline. Tujuannya:

1. **Native Temporal.** Status, riwayat, retry, dan pembatalan tersimpan di Temporal (history, memo, query
   `progress`). Tidak ada tabel status atau watcher terpisah.
2. **Berdiri sendiri.** Pipeline ini tidak membaca atau menulis pipeline lama (Tekton, receiver webhook lama,
   tabel status lama), sehingga bisa berjalan berdampingan tanpa saling ganggu. Pipeline lama tidak diubah.
3. **Alternatif ke depan.** Pemicu bisa dari CLI, API, atau webhook GitHub milik doa sendiri. Saat siap,
   repo dapat dialihkan satu per satu.

## 2. Alur

```mermaid
flowchart LR
  T[CLI / API / webhook] --> P[PipelineWorkflow\npipe-repo-ref]
  P --> C[checkout\nresolve_source]
  C --> B[build + push\nchild BuildWorkflow\nbuild-repo-tag]
  B --> S[scan\nchild DevSecOpsWorkflow\nscan-repo-tag]
  B --> G[gitops\ngitops_plan → child GitopsWorkflow\ngitops-repo-tag]
  S -. paralel .- G
```

| Stage | Isi | Hasil |
|---|---|---|
| checkout | `resolve_source`: sha commit, `cicd.json`, nama image (aturan tag sama dengan `doa build`) | `succeeded` |
| build | child `BuildWorkflow` (cloud/lokal, mode aman) | `succeeded`; `skipped` bila image sudah ada |
| push | hasil `verify_image` dari child build (digest, arsitektur) | `succeeded` / `skipped` (cache) |
| scan | child `DevSecOpsWorkflow`, **paralel** dengan gitops; tanpa `fail_on` non-fatal | `succeeded` / `skipped` (mis. main/master) / `failed` (peringatan) |
| gitops | `gitops_plan` (rencana). `no-route` → `skipped`; masalah → `failed`; `no-change`/`pr-exists` → `succeeded`; lainnya: tulis lewat child `GitopsWorkflow` **hanya bila `GITOPS_WRITE=true`**, selain itu rencana saja (`plan:would-pr`) | `succeeded` / `skipped` / `failed` |

Aturan:

- **Id workflow.** Tag memakai `pipe-<repo>-<tag>`. Branch memakai `pipe-<repo>-<branch>-<sha7>`. Satu run aktif
  per commit, dan pemicu kedua mendapat run yang sama.
- **Id child.** Child memakai id yang sama dengan perintah per stage (`build-…`, `scan-…`, `gitops-…`), sehingga
  `doa build` atau `doa scan` manual tidak menghasilkan kerja ganda. Bila id itu sedang berjalan di luar
  pipeline, stage gagal dengan pesan yang jelas.
- **Gerbang scan.** Dengan `fail_on`, scan ditunggu sebelum gitops, dan temuan di atas ambang menggagalkan
  pipeline sebelum deploy.
- **Kegagalan.** Stage wajib yang gagal (build, gitops) membuat sisa stage `skipped` dan workflow gagal dengan
  tipe `PipelineFailed`.
- **Pembatalan.** `cancel` diteruskan ke child (`REQUEST_CANCEL`). Stage yang berjalan menjadi `cancelled`,
  sisanya `skipped`.
- **Retry.** Retry hanya untuk run yang gagal atau dibatalkan, pada commit yang sama. Bila branch sudah bergeser,
  retry ditolak dan diminta run baru. Build, push, dan gitops idempoten (image ada → dilewati, PR ada →
  `pr-exists`). Scan yang sudah sukses tidak diulang.

## 3. Antarmuka

CLI (mode klien lewat `DOA_API_URL`, atau langsung ke Temporal):

```bash
doa pipeline run REPO REF [--follow] [--no-scan] [--no-deploy] [--fail-on CRITICAL|HIGH]
                          [--force-scan] [--rebuild] [--local|--cloud] [--build-arg K=V] [--sha SHA]
doa pipeline status pipe-…  [--json]     # status per stage + tautan laporan/PR
doa pipeline retry  pipe-…  [--follow]   # ulangi commit yang sama
doa pipeline cancel pipe-…
doa pipelines [--repo R] [--limit N]     # = doa pipeline list
doa follow pipe-…                         # stage + langkah & tail log child yang sedang berjalan
```

API (`Authorization: Bearer`, kecuali webhook):

| Method | Path | Keterangan |
|---|---|---|
| POST | `/v1/pipelines` | `{repo, ref, scan?, deploy?, fail_on?, force_scan?, rebuild?, mode?, platform?, build_args?, sha?, requested_by?}` → 202 |
| GET | `/v1/pipelines?limit=&repo=` | daftar (maks 50) dari visibility Temporal |
| GET | `/v1/pipelines/<id>` | status, `progress.stages[]`, `child` aktif (progres + tail log), hasil/error |
| POST | `/v1/pipelines/<id>/retry` | 202; 409 bila masih berjalan, sudah sukses, atau ref bergeser |
| POST | `/v1/pipelines/<id>/cancel` | 202; 409 bila tidak berjalan |
| POST | `/v1/hooks/github` | webhook `push` GitHub, HMAC `X-Hub-Signature-256`; 404 selama `PIPELINE_HOOK_SECRET` kosong |

Mode stage gitops (`write` / `plan` / `off`) ditentukan server dari `GITOPS_WRITE`, tidak bisa dinyalakan klien.

Bentuk stage (`progress.stages[]`, juga `result.stages`):

```json
{"stage": "gitops", "phase": "cd", "seq": 5, "status": "succeeded", "started": "…", "ended": "…",
 "note": "pr-exists: PR #12 sudah meng-update …", "workflow_id": "",
 "meta": {"result": "pr-exists", "url": "https://github.com/…/pull/12", "repo": "…", "file": "…", "namespace": "…"}}
```

Memo workflow (untuk daftar & UI): `repo, ref, sha, image, kind=pipeline, source, requested_by, deploy_mode,
outcome, stages` (ringkas: `checkout:ok build:skip …`), `gitops`, `pr`, `request` (untuk retry), `retry_of`.

## 4. Webhook (opsional, fase berikutnya)

`POST /v1/hooks/github` memverifikasi HMAC terlebih dahulu, baru membaca payload.

- **Event yang dipicu.** Hanya event `push`. `ping`, event lain, ref yang dihapus, repo di luar
  `PIPELINE_HOOK_REPOS` (glob; kosong = tidak ada), dan ref di luar `PIPELINE_HOOK_REFS` (default
  `develop,staging,sandbox,v*`) dijawab 200 `{"ignored": …}`.
- **Batas body.** 1 MiB khusus path ini; endpoint lain tetap 16 KiB.
- **Pengaktifan.** Secret berisi kata `dummy` dianggap kosong, jadi `.env.example` tidak menyalakan webhook.
- **Prasyarat.** Agar dipakai, repo GitHub perlu webhook baru yang menunjuk endpoint ini, dan path tersebut harus
  bisa dijangkau GitHub (aturan WAF/gateway). Webhook lama tidak perlu diubah: pindahkan per repo, lalu matikan
  pemicu lama untuk repo itu.

## 4a. Relay dari pipeline lama (saklar engine per repo, v0.7.0)

Cara pindah bertahap tanpa memasang webhook baru: receiver webhook lama tetap menerima push GitHub (HMAC,
pencatatan commit), lalu me-relay payload yang sama ke engine yang dipilih **per repo**. Pemilihan engine
berada di luar doa: tabel saklar `{repo → legacy|doa}` (default `*`) dan gateway yang memetakan
`/<switch>/<engine>/trigger` → backend. Rollback 1 repo = ubah tabel; rollback semua = ubah mapping gateway
`doa → legacy`.

`POST /v1/pipelines/relay` (Bearer):

| Body (format relay lama) | Arti |
|---|---|
| `repo`, `ref` (wajib) | nama repo tanpa org, branch/tag |
| `sha` | sha pemicu (7–40 hex); beda dengan hasil resolve → peringatan, bukan galat |
| `author` | penulis commit; dicatat sebagai `requested_by = <nama token>/<author>` bila valid |
| `requested_by` | (v0.8.1, opsional) identitas pemicu, mis. user devops-app; menggantikan `author` di `requested_by` |
| `origin` | (v0.8.1, opsional) asal pemicu sebelum saklar: `manual` (user devops-app), `action` (CI), `webhook` (push). Hanya untuk label `source` di catatan status; nilai lain diabaikan |
| `delivery_id` | diteruskan di respons |
| `force` | `true` = jalankan lagi walau commit sudah sukses |

| Respons | Kapan |
|---|---|
| 200 `skipped` | `main`/`master` (rilis produksi lewat tag, sama dengan pipeline lama) |
| 200 `duplicate` | pipeline commit ini sudah `COMPLETED` (redelivery webhook / pemicu ganda) |
| 202 `running` | run untuk commit ini masih berjalan (id workflow per commit, policy FAIL) |
| 202 `started` | pipeline baru (`source=relay`; scan + deploy default, mode & platform default server) |
| 400 / 404 / 409 | validasi, repo/ref tidak ada, konflik |

- **Dedup.** `start_pipeline(..., once=True)` mengecek status run terakhir id `pipe-…`: hanya `COMPLETED` yang
  dilewati; gagal/dibatalkan/tidak ada → jalan lagi. Pemicu ganda (webhook + CI action) untuk commit yang sama
  menjadi satu workflow.
- **Token sempit.** Entri `API_TOKENS` bernama `relay` hanya diterima di endpoint ini; endpoint lain menjawab 403.
  Nilainya boleh sama dengan token relay pipeline lama, sehingga gateway cukup meneruskan header Authorization.
- **Pipeline lama tidak ikut jalan** untuk repo ber-engine doa (receiver tidak me-relay ke backend lama), jadi
  tidak ada build/scan/PR ganda.

## 4b. Catatan status ke PocketBase (opsional, v0.8.0)

Supaya dashboard yang sudah membaca tabel status pipeline lama bisa menampilkan pipeline doa di daftar yang
sama, `PipelineWorkflow` dapat mencatat statusnya ke PocketBase. Aktif bila `STATUS_PB_URL` diisi
(`service.start_pipeline` mengisi `PipelineRequest.mirror`).

- **Kapan.** Activity `mirror_pipeline` dipanggil saat build dimulai, setelah build/push, sebelum dan sesudah
  gitops, lalu sekali di akhir (`succeeded` / `failed` / `cancelled`). Hanya stage yang berubah yang dikirim;
  id record disimpan di state workflow sehingga update berikutnya cukup satu PATCH per record.
- **Record pipeline** (`STATUS_PB_TRIGGERS`, default `pipeline_trigger`): `dedup_key = doa:<workflow id>`,
  `pipelinerun_name = <workflow id>`, `source` = `origin` relay bila ada (manual/action/webhook), selain itu
  webhook (relay/hook) atau manual, `status`
  running → succeeded/failed (dibatalkan = failed + `error_message: dibatalkan`), author/commit_msg/delivery_id
  dari pemicu relay.
- **Record stage** (`STATUS_PB_STAGES`, default `pipeline_stage`): kunci `pipelinerun_name + stage`,
  `source = doa`, `meta.engine = doa`, `meta.workflow_id` = child (build-/scan-/gitops-…), durasi detik bulat.
- **Best-effort.** Activity tidak pernah melempar error (gagal → `ok=false`, stage dikirim ulang di catatan
  berikutnya); timeout/PocketBase mati tidak menggagalkan pipeline. Pembatalan tetap diteruskan.
- **Replay aman.** Dibungkus `workflow.patched("doa-pipeline-mirror-v1")`; run lama tidak memanggil activity.
- **Login opsional.** `STATUS_PB_IDENTITY` + `STATUS_PB_PASSWORD` (collection `STATUS_PB_AUTH_COLLECTION`,
  default `_superusers`) bila rule collection butuh login; token di-cache 10 menit.
- Prefix `doa:` pada dedup_key tidak pernah bentrok dengan kunci dedup pipeline lama (`<repo>:<sha7>[:<ref>]`),
  sehingga catatan doa tidak membuat pemicu lama menganggap commit sudah diproses.

## 5. Isolasi dari pipeline lama

| Aspek | Pipeline lama | doa pipeline |
|---|---|---|
| Pemicu | webhook ke receiver lama | CLI/API doa; relay receiver lama via saklar per repo (§4a); webhook doa sendiri (nonaktif default) |
| Status | tabel status + watcher | Temporal (history, memo, query); salinan best-effort ke tabel status bila `STATUS_PB_URL` diisi (§4b) |
| Build | PipelineRun | `BuildWorkflow` (melewati image yang sudah ada, tidak menimpa) |
| GitOps | layanan GitOps lama | `gitops_plan`/`GitopsWorkflow` (rencana saja sampai `GITOPS_WRITE=true`) |

- **Commit yang sama.** Bila kedua pipeline berjalan pada commit yang sama, image yang sudah ada tidak dibangun
  ulang. PR GitOps yang sama terdeteksi sebagai `pr-exists` (pola nama branch PR kedua sistem dikenali).
- **Pengaman uji.** E2E memakai worker uji di task queue terpisah dengan pengaman yang memblokir semua
  panggilan GitHub selain GET.

## 6. Hasil uji (v0.6.0)

- **Unit + server uji Temporal.** 26 test pipeline (114 total) memakai child dan activity palsu:
  - jalur cache image + scan + rencana gitops
  - build gagal → sisa stage dilewati
  - branch tanpa route → gitops dilewati
  - gerbang scan menahan gitops
  - scan gagal tanpa gerbang → non-fatal
  - mode tulis → child GitopsWorkflow; `pr-exists` tanpa child
  - masalah gitops (downgrade) → gagal
  - pembatalan → `cancelled` dan child scan ikut dibatalkan
- **E2E di Temporal nyata** (worker uji ber-pengaman, `GITOPS_WRITE=false`):
  - tag `v1.0.8` (image sudah ada, PR terbuka): build/push `skipped`, gitops `pr-exists` → COMPLETED.
  - Run pertama gagal karena worker uji tanpa `GITOPS_MAP_URL`; `doa pipeline retry` pada commit yang sama →
    COMPLETED.
  - branch `develop`: gitops `no-change` → COMPLETED.
  - retry run yang sudah sukses → ditolak dengan pesan jelas.
  - pengaman mencatat 0 panggilan tulis ke GitHub.

### Uji di cluster (v0.6.1–v0.6.2)

Worker, API, dan gateway yang sebenarnya dipakai. `GITOPS_WRITE` tetap mati. Stage scan memakai worker scan
sementara pada task queue uji dengan `REPORT_REPO`, `NOTIF_URL`, dan `SCAN_HOOK` dikosongkan, sehingga tidak ada
laporan yang di-commit dan tidak ada notifikasi.

| Uji | Hasil |
|---|---|
| Start dua kali untuk commit yang sama | run kedua `started=false`, `run_id` sama (tanpa kerja ganda) |
| Cancel saat `buildx build` sedang berjalan | pipeline CANCELED ±4 dtk, child build CANCELED, proses buildx dihentikan, image **tidak** ter-push |
| Retry run yang dibatalkan | build penuh di Build Cloud ±26 dtk → push → COMPLETED |
| Scan nyata, `--fail-on CRITICAL` | trivy fs + semgrep + trivy image selesai (CRITICAL 0 · HIGH 4) → gerbang lolos → gitops `no-change` |
| Scan nyata, `--fail-on HIGH` | gerbang gagal `image.HIGH=4` → gitops dilewati, pipeline FAILED + saran retry |
| Scanner gagal semua, `--fail-on CRITICAL` | gerbang gagal "trivy-image/trivy-fs gagal (tanpa hasil)" (gagal-tertutup) |
| Dua pipeline paralel (tag + branch) | keduanya COMPLETED |
| `sha` pemicu beda dengan ref | run tetap jalan dengan peringatan |
| Klien mengirim `gitops_write: true` | diabaikan, `deploy_mode=plan` (hanya server yang menentukan) |
| Validasi input | repo/ref tidak ada → 404; nama repo tidak valid, `fail_on`, mode, `limit` salah → 400; id bukan `pipe-…` → 400 |
| Gateway | POST per token > 6/menit → 429 (rate limit) |

Bug yang ditemukan dan diperbaiki dari uji ini:

- **v0.6.1, pembatalan build.** Sebelumnya cancel hanya menghentikan workflow. Activity build baru menerima
  pembatalan lewat heartbeat yang di-throttle SDK sampai ±60 dtk, sehingga buildx tetap jalan dan mem-push image.
  Perbaikan:
  - worker memakai `max_heartbeat_throttle_interval=5s`;
  - `BuildWorkflow` menunggu activity benar-benar berhenti (`WAIT_CANCELLATION_COMPLETED`, di balik
    `workflow.patched`), lalu berakhir CANCELED, bukan FAILED.
- **v0.6.2, gerbang scan gagal-terbuka.** Bila scanner gagal, hasilnya dihitung sebagai 0 temuan: gerbang
  `fail_on` lolos dan stage tampil "CRITICAL 0 · HIGH 0". Perbaikan:
  - `evaluate_gate` kini gagal bila scanner trivy yang diminta tidak menghasilkan data;
  - stage scan pipeline tampil `failed` ("semua scanner gagal") atau memberi tanda ⚠ untuk scanner yang gagal.

## 7. Fase berikutnya

1. **UI.** Tampilkan daftar `/v1/pipelines` dan status per stage di dashboard (perlu token baca/akses gateway
   untuk UI).
2. **Mode tulis: aktif sejak 2026-12-23.** Sisa: pastikan token tulis milik akun bot.
3. **Saklar per repo (v0.7.0): berjalan** (§4a). Perluas bertahap dan pantau tiap repo; webhook
   doa sendiri (§4) tetap opsi bila receiver lama akan dipensiunkan.
4. **Stage CD read-only** (`sync`/`rollout`): amati health dan sinkronisasi ArgoCD serta image live setelah PR
   di-merge, tanpa sync otomatis ke production.
