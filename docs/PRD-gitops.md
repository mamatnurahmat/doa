# PRD — doa gitops (update tag image di repo GitOps)

Status:
- **F1 (0.4.0–0.4.1): read-only** — `doa gitops resolve` dan `doa gitops deploy --dry-run`.
- **F2 (0.5.0): `GitopsWorkflow`** — push langsung atau branch + PR, `doa build --deploy`. Terkunci flag
  `GITOPS_WRITE` (default `false`). doa **tidak pernah me-merge PR** (tidak ada kode merge sama sekali).

## 1. Latar belakang

Setelah image dibangun, pipeline CI memperbarui tag image di manifest deploy pada repo GitOps (Argo CD lalu
menyinkronkan cluster). Di banyak tim langkah ini dilayani sebuah layanan HTTP sinkron:

| Masalah layanan sinkron | Dampak |
|---|---|
| Pemanggil (step CI) menunggu seluruh langkah: resolve, baca file, cek image, clone, commit, push/PR | step CI bergantung pada umur satu request HTTP |
| Worker HTTP sedikit, dipakai bersama UI dan health check | request macet saat ramai; polling bisa menghabiskan worker |
| Status request hanya di memori, satu replika | pod restart di tengah proses = step CI gagal, jejak hanya di log pod |
| Tidak membandingkan versi | tag lama yang terkirim ulang membuat PR **downgrade** |

doa memindahkan langkah ini ke Temporal (F2): setiap langkah menjadi activity dengan retry, progres bisa diikuti
(`doa follow`), workflow id mencegah PR ganda, dan riwayat tersimpan di Temporal.

## 2. Sumber kebenaran lokasi manifest

Collection PocketBase (`GITOPS_MAP_URL` + `GITOPS_MAP_COLLECTION`), satu baris per target:

| Field | Arti |
|---|---|
| `src_repo`, `src_ref` | repo sumber + kunci ref: `develop`, `staging`, `sandbox`, `vX.Y.Z`, `vX.Y.Z-sls` |
| `dest_gitops_repo`, `dest_gitops_branch`, `dest_yaml_path` | file manifest yang diubah |
| `dest_namespace`, `dest_infra`, `env` | informasi tampilan |
| `update_mode` | `pr` atau `direct` (branch tujuan main/master selalu PR) |
| `repo_matched`, `enabled` | prioritas bila >1 baris per kunci; baris nonaktif diabaikan |

Normalisasi ref: `develop`/`development` → `develop`; `staging`; `sandbox`; tag `v*` → `vX.Y.Z`, tag `v*-sls` →
`vX.Y.Z-sls`; ref lain tidak dipetakan. Lebih dari satu baris untuk satu kunci: `repo_matched=true` lebih dulu, lalu
`dest_yaml_path` terurut (deterministik). Mapping di-cache di memori (`GITOPS_MAP_TTL`, default 60 dtk); bila
PocketBase gagal, cache terakhir tetap dipakai.

## 3. Rencana update (`deploy --dry-run`)

```mermaid
flowchart LR
  A[resolve_target<br/>collection mapping] --> B[read_manifest<br/>GitHub Contents API]
  B --> C{image line<br/>cocok?}
  C -- tidak --> NM[no-match]
  C -- ya --> D[check_image<br/>registry]
  D -- tidak ada --> IM[image-missing]
  D -- ada --> E{tag sama?}
  E -- ya --> NC[no-change]
  E -- tidak --> F{semver lebih lama?}
  F -- ya --> DG[downgrade]
  F -- tidak --> G{mode}
  G -- direct --> WP[would-push]
  G -- pr --> H{PR open<br/>path + tag sama?}
  H -- ya --> PE[pr-exists]
  H -- tidak --> WR[would-pr]
```

- Tag image default mengikuti `doa build`: tag `v*` apa adanya, branch → sha7 HEAD; nama image = nama
  repo (sejak 0.9.1; `IMAGE` di cicd.json diabaikan). `--tag` menimpa tag.
- Pola manifest: `image: <org>/<nama>:<tag>` (deployment) dan `newTag` di blok kustomize `images:`; image lain
  (sidecar) tidak disentuh.
- **Pengaman downgrade**: tag semver lebih lama dari yang sedang dipakai (akhiran sama, mis. `-sls`) → status
  `downgrade`, ditolak kecuali `--allow-downgrade`. Tag sha7 tidak dibandingkan.
- Dedupe PR: PR open dengan head `…update-<nama-image>-<tag>[-…]` (batas token: `v2.5.4` ≠ `v2.5.40`) yang
  mengubah file yang sama → `pr-exists`.
- `GITOPS_DEAD_REPOS`: repo GitOps lama yang tidak boleh dipakai → `dead-repo`.
- Cek image butuh kredensial registry. Server API yang sengaja tidak memegangnya (hanya worker) tetap menghitung
  rencana: `image_ready` = `null` dan `warnings` berisi "image tidak dicek". Pada F2 cek image dijalankan worker.

Status masalah (`no-route`, `dead-repo`, `not-found`, `no-match`, `image-missing`, `downgrade`) → exit code 1.

## 4. Antarmuka

```bash
doa gitops resolve REPO REF [--json]                       # repo GitOps, branch, file, mode PR/push
doa gitops deploy REPO REF --dry-run [--tag T] [--allow-downgrade] [--json]
doa gitops deploy REPO REF [--tag T] [--allow-downgrade] [--follow]   # F2: GitopsWorkflow (GITOPS_WRITE=true)
doa build REPO REF --deploy [--follow]                                 # F2: build lalu update GitOps (child async)
```

API (token Bearer doa, sama dengan `/v1/builds`):

| Method | Path | Keterangan |
|---|---|---|
| `GET` | `/v1/gitops/routes?repo=&ref=` | hasil resolve + status cache mapping |
| `POST` | `/v1/gitops` `{repo, ref, tag?, dry_run: true, allow_downgrade?}` | 200 rencana + diff |
| `POST` | `/v1/gitops` `{repo, ref, tag?, allow_downgrade?}` | 202 `GitopsWorkflow`; 403 bila `GITOPS_WRITE` server bukan true |
| `GET` | `/v1/gitops/<workflow_id>` | status, progress, hasil (`gitops-…`) |
| `POST` | `/v1/builds` `{…, deploy: true}` | build lalu `GitopsWorkflow` child; 403 bila `GITOPS_WRITE` bukan true |

## 5. Hasil uji F1 (data nyata, read-only)

| Uji | Hasil |
|---|---|
| Unit (`pytest`) | 12 tes gitops (normalisasi, pilihan target, paging + cache stale, pola manifest, regex PR, semua status, downgrade, API) |
| Paritas resolve vs layanan GitOps lama (fungsi resolve aslinya dijalankan offline pada data yang sama) | **582/582 lookup identik** (583 baris, 560 kunci, alias `development` ikut diuji) |
| Paritas live (10 sampel ke layanan lama, jeda 1 dtk) | 10/10 identik (develop, development, sandbox, tag, tag `-sls`, kunci multi-target) |
| Cakupan manifest (583 file dibaca via GitHub API) | 562 cocok; 21 `no-match` karena nama image di manifest ≠ nama repo (salah ketik nama image, image bersama, image infrastruktur) — layanan lama juga tidak bisa mengubahnya |
| Gateway (rate limit router) | `max_rate 30/1m` tanpa `capacity` → bucket global 1 token (POST kedua dalam 2 dtk ditolak 503). Route POST diberi `capacity` = `max_rate`; status backend 400/401/501 kini diteruskan apa adanya |
| Mode klien (CLI → `doa api` lokal) | resolve, dry-run, `downgrade` exit 1, `--allow-downgrade` → `would-pr`, tanpa `dry_run` → 501, tanpa token → 401 |

Temuan data: 18 repo punya dua target untuk kunci `vX.Y.Z` (keduanya `repo_matched=true`); kedua alat memilih
target yang sama, target kedua tidak pernah diperbarui — rapikan baris yang sudah tidak dipakai.

## 6. F2 — GitopsWorkflow (0.5.0)

```mermaid
sequenceDiagram
  participant C as CLI / API / BuildWorkflow
  participant T as Temporal
  participant W as worker (queue build)
  participant G as GitHub (repo GitOps)
  C->>T: start GitopsWorkflow (id gitops-<repo>-<tag>)
  T->>W: activity gitops_update
  W->>G: GET manifest (isi + blob sha), PR open
  W->>W: rencana: no-change / pr-exists / masalah → selesai tanpa tulis
  alt mode direct (bukan main/master)
    W->>G: PUT contents (branch, sha lama)
  else mode pr
    W->>G: POST git/refs gitops/update-<image>-<tag>-<infra>-<hex>
    W->>G: PUT contents di branch itu
    W->>G: POST pulls (base = branch tujuan)
  end
  W-->>T: pushed / pr-created (+ link)
```

| Aspek | Perilaku |
|---|---|
| Gerbang | `GITOPS_WRITE=true` wajib di worker (yang memegang token) **dan** di API (403 sebelum workflow dimulai). Default mati |
| Kredensial | `GITOPS_TOKEN` (akun bot, butuh contents + pull requests write); kosong = `GITHUB_TOKEN`. Committer `GITOPS_GIT_NAME`/`GITOPS_GIT_EMAIL` |
| Idempoten | Setiap percobaan membaca ulang isi terbaru. Percobaan ulang setelah tulis berhasil menemukan `no-change`/`pr-exists` |
| Konkurensi | Workflow id `gitops-<repo>-<tag>` (permintaan sama menempel ke run yang berjalan); update memakai blob sha → file berubah di antara baca & tulis = 409 → diulang dari baca |
| Retry | 4× jeda 10 dtk untuk 409/5xx/jaringan; gagal permanen untuk `GITOPS_WRITE` mati, input salah, 401/403/404/422 GitHub |
| Ditolak | status masalah (`downgrade`, `image-missing`, `no-route`, …) → workflow FAILED `GitopsRejected`, tanpa tulis |
| PR | branch `gitops/update-<image>-<tag>-<infra>-<hex>` (dikenali dedupe layanan lama dan doa); body memuat sumber, tag sebelumnya, diff, "tidak di-merge otomatis". Gagal setelah branch dibuat → branch milik doa itu dihapus |
| Pertahanan berlapis | mode direct ke main/master ditolak walau mapping menyatakan direct; hanya baris `image:`/`newTag` image yang cocok yang berubah |
| `build --deploy` | child async setelah `verify_image` (atau `skipped-exists`); gagal memicu tidak menggagalkan build; `doa follow` ikut mengikuti child |

### Hasil uji F2

| Uji | Hasil |
|---|---|
| Unit (`pytest`, GitHub palsu) | push direct hanya mengubah tag image (sidecar utuh, committer & blob sha benar); mode PR membuat branch + PR, base tidak disentuh, tanpa panggilan merge; `no-change`/`downgrade`/`no-route` tanpa tulis; blob basi → 409; gagal setelah branch dibuat → branch dihapus; gerbang API 403/202; total 87 tes |
| E2E Temporal sungguhan (worker uji di queue terpisah; harness memblokir semua panggilan GitHub selain GET) | `downgrade` → FAILED `GitopsRejected` · tag yang sudah terpasang → COMPLETED `no-change` · `--allow-downgrade` mode PR → sampai ke tulis pertama (`POST git/refs` repo GitOps yang benar), diblokir, 4 percobaan · `build --deploy` → `skipped-exists` → child `gitops-…` → `no-change`, `follow` mengikuti child |
| Bukti tanpa tulis | branch & commit repo GitOps diperiksa setelah uji: tidak ada yang dibuat doa |
| Uji tulis pertama (repo GitOps nyata, mode PR) | tag patch baru di commit yang sama dengan tag sebelumnya → pipeline lama membangun image & membuka PR; doa mendeteksinya sebagai `pr-exists` (diff identik). PR lama ditutup → `doa gitops deploy` membuat PR pengganti dalam 12 dtk (1 file, +1/−1, diff identik dengan PR lama, committer bot doa, branch tujuan tidak tersentuh); dijalankan ulang → `pr-exists`, tidak ada PR ganda |

## 7. Fase berikutnya

1. **Aktivasi F2**: tentukan akun bot untuk `GITOPS_TOKEN`, deploy dengan `GITOPS_WRITE=true`, uji pertama di
   branch non-produksi (mode direct develop) lalu satu PR produksi yang di-review tim.
2. **F3**: step CI pemanggil layanan lama dialihkan ke `POST /v1/gitops` di belakang flag; layanan lama tetap
   melayani UI (PR open, lockdown, manual PR) sampai dipindah terpisah.
