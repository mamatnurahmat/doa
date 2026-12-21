# PRD — doa gitops (update tag image di repo GitOps)

Status: **F1 (0.4.0–0.4.1): read-only** — `doa gitops resolve` dan `doa gitops deploy --dry-run`. Penulisan ke repo
GitOps (push/PR) adalah F2 dan belum aktif; doa **tidak pernah me-merge PR**.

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

- Tag image default mengikuti `doa build`: tag `v*` apa adanya, branch → sha7 HEAD; nama image dari
  `cicd.json` `IMAGE` atau nama repo. `--tag` menimpa tag.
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
```

API (token Bearer doa, sama dengan `/v1/builds`):

| Method | Path | Keterangan |
|---|---|---|
| `GET` | `/v1/gitops/routes?repo=&ref=` | hasil resolve + status cache mapping |
| `POST` | `/v1/gitops` `{repo, ref, tag?, dry_run: true, allow_downgrade?}` | rencana + diff; tanpa `dry_run: true` → 501 (F1) |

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

## 6. Fase berikutnya

1. **F2**: `GitopsWorkflow` (activity: resolve → read → check image → commit lewat GitHub Contents API dengan cek
   `sha` → push langsung atau branch + PR, dedupe) + `doa gitops deploy` tanpa `--dry-run` + `doa build --deploy`
   (child workflow setelah `verify_image`). Tidak pernah merge. Kredensial tulis sebaiknya akun bot.
2. **F3**: step CI pemanggil layanan lama dialihkan ke `POST /v1/gitops` di belakang flag; layanan lama tetap
   melayani UI (PR open, lockdown, manual PR) sampai dipindah terpisah.
