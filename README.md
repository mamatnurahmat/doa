# doa — devops anything

`doa` adalah CLI untuk **build & release image container lewat Temporal workflow**.
Versi awal menggantikan perintah build `bq` (build-q) `bq <repo> <ref> --remote --cloud [--rebuild]`:
hasil image dan argumen buildx sama, tetapi build berjalan **async**, **durable**, dan bisa
diikuti dari mana saja memakai **workflow id**. Fitur berikutnya:

- **0.3.0** — **DevSecOps scan** (Trivy fs + image, Semgrep → laporan Markdown, notifikasi, hook)
- **0.4–0.5** — **update tag image di repo GitOps** (rencana, PR/push, tidak pernah merge)
- **0.6** — **pipeline end-to-end** checkout → build → push → scan → gitops dalam satu workflow
- **0.7–0.8** — **relay per repo** dari pipeline lama dan catatan status ke PocketBase
- **0.9** — **status ArgoCD** (hanya baca) dan login SSO dari CLI

- Konfigurasi **inline satu file**: `~/.doa/.env` (chmod 600), override sekali jalan `doa -c KEY=VALUE …`
- **Migrasi** dari bq: `doa config migrate --from-bq`
- Kredensial **tidak pernah** masuk input/hasil workflow, history Temporal, argv, maupun log

Dokumentasi:

- **Baru pertama kali?** Ikuti [docs/QUICKSTART.md](docs/QUICKSTART.md): pemasangan langkah demi langkah
  untuk macOS, Windows, dan Linux.
- **Spesifikasi produk lengkap** (arsitektur, semua perintah CLI, HTTP API & webhook, konfigurasi, keamanan,
  operasi, pengujian, roadmap, beserta diagram): [docs/PRD.md](docs/PRD.md).
- Rincian proses `doa build` beserta diagram workflow: [docs/PRD-build.md](docs/PRD-build.md).
- Worker & API di Kubernetes, plus CLI mode klien (cukup `DOA_API_URL` + `DOA_API_TOKEN`):
  [docs/DEPLOY.md](docs/DEPLOY.md).
- Mode aman build (kredensial hanya BuildKit secret, tidak pernah build-arg) dan migrasi Dockerfile:
  [docs/SECURITY.md](docs/SECURITY.md).
- DevSecOps scan (`doa scan`, `doa build --scan`, `/v1/scans`) beserta diagram:
  [docs/PRD-devsecops.md](docs/PRD-devsecops.md).
- Update GitOps (`doa gitops resolve|deploy`, `doa build --deploy`, `/v1/gitops`):
  [docs/PRD-gitops.md](docs/PRD-gitops.md).
- Pipeline end-to-end (`doa pipeline run|list|status|retry|cancel`, `/v1/pipelines`, relay, webhook):
  [docs/PRD-pipeline.md](docs/PRD-pipeline.md).

### Dua cara memakai doa

| Mode | Yang dibutuhkan di laptop | Cocok untuk |
|---|---|---|
| **Klien** (`DOA_API_URL` diisi) | `doa` + token API | pengguna sehari-hari; worker & kredensial ada di cluster |
| **Langsung** (default) | Temporal (`doa tunnel`), token GitHub/Docker Hub, buildx; worker sendiri bila perlu | admin, pengembangan doa |

## Instalasi

Butuh Python ≥ 3.11, [uv](https://docs.astral.sh/uv/), Docker CLI, buildx resmi dengan driver
`cloud` (Docker Build Cloud), dan akses ke server Temporal.

```bash
uv tool install git+https://github.com/mamatnurahmat/doa      # CLI `doa` di PATH
# pengembangan
git clone https://github.com/mamatnurahmat/doa && cd doa && uv sync && uv tool install -e .
```

## Konfigurasi

```bash
doa config init                         # tulis template ~/.doa/.env (600)
doa config migrate --from-bq            # atau: petakan ~/.build-q/.env (+ token `gh` bila bq memakai GH_CLI)
doa config set GITHUB_TOKEN             # tanpa nilai → input tersembunyi (tidak masuk shell history)
doa config set KUBE_CONTEXT=dev-cluster CLOUD_BUILDER=acme/default-builder
doa config show                         # nilai efektif + sumber (default|file|env|inline), rahasia disamarkan
doa doctor                              # cek file, key wajib, buildx cloud, GitHub, Docker Hub, Temporal
```

Prioritas nilai: `default < ~/.doa/.env < environment < -c KEY=VALUE`. Contoh isi (dummy):
[.env.example](.env.example).

## Pakai

```bash
doa tunnel                                      # bila frontend Temporal hanya ClusterIP (kubectl port-forward)
doa worker                                      # worker task queue build-release

doa build api-gateway develop --rebuild         # async → cetak workflow id
doa build api-gateway develop --local           # build di worker (tanpa kuota Build Cloud), lalu push
doa follow build-api-gateway-9b838f4            # langkah + log buildx sampai selesai
doa status build-api-gateway-9b838f4            # JSON: progress + heartbeat
doa list                                        # build terakhir
doa quota                                       # perkiraan pemakaian & kuota Docker Build Cloud
doa -c BUILD_MEMORY=8g build api-gateway v1.2.3 # override inline sekali jalan

doa scan api-gateway develop --follow           # DevSecOps: trivy fs + image, semgrep → laporan
doa build api-gateway develop --scan            # build lalu scan (child workflow, async)
doa scans                                       # scan terakhir
doa worker --role scan                          # worker DevSecOps (butuh trivy, semgrep, git)

doa gitops resolve api-gateway v1.2.3           # repo GitOps, branch, file manifest, mode PR/push
doa gitops deploy api-gateway v1.2.3 --dry-run  # rencana update tag + diff (read-only)
doa gitops deploy api-gateway v1.2.3 --follow   # push/PR sungguhan (GITOPS_WRITE=true; tidak pernah merge)
doa build api-gateway develop --deploy          # build lalu update tag di repo GitOps (child async)
```

Contoh `follow`:

```
[12:03:51] ✔ resolve_source  done     acme-org/api-gateway@develop = 9b838f4 → acme/api-gateway:9b838f4 (BRANCH=develop, cicd/cicd.json)
[12:03:52] ✔ check_image     done     ada (sha256:58565525da3c…), rebuild dipaksa
[12:03:52] ▶ cloud_build     running
    │ #12 [builder 8/8] RUN krakend check -c /tmp/krakend.json
    │ ...
[12:04:17] ✔ cloud_build     done     25s, 4734 baris log
[12:04:20] ✔ verify_image    done     sha256:ed232c696fe4… arch=amd64 pushed=2026-12-20T05:04:14Z
[12:04:20] status workflow: COMPLETED
```

## Alur BuildWorkflow

| Langkah | Isi | Retry |
|---|---|---|
| `resolve_source` | GitHub API: sha ref, `cicd/cicd.json`, tag image (`v*` → tag, branch → sha7), BRANCH | 3× |
| `check_image` | Docker Hub API. Tag ada & tanpa `--rebuild` → selesai `skipped-exists` | 3× |
| `cloud_build` | buildx `--push` di Docker Build Cloud, heartbeat 5 detik, log `~/.doa/logs/<id>/<run>.log` | 2× hanya `TransientBuildError` |
| `verify_image` | digest, arsitektur, `last_pushed` ≥ awal build | 6× |
| `current_sha` | peringatan `ref_moved` bila branch bergeser selama build | 3× |

Workflow id `build-<repo>-<tag>`: selama berjalan, permintaan yang sama menempel ke run yang
ada (tidak ada build ganda ke tag yang sama). Setiap eksekusi punya `run_id` unik.

## Alur DevSecOpsWorkflow

| Langkah | Isi | Bila gagal |
|---|---|---|
| `resolve_scan` | sha ref, env + tag (aturan sama dengan pipeline DevSecOps lama), image `<org>/<repo>:<tag>`; master/main dilewati kecuali `--force` | workflow gagal |
| `scan_source` | clone commit (depth 1), `trivy fs` (vuln, secret, misconfig), `semgrep` (`p/default`) | dicatat, lanjut |
| `scan_image` | `trivy image` (vuln), 6 percobaan berjarak 10 detik | lanjut tanpa image scan |
| `publish_report` | `<repo>/<env>/latest.md` + `history/` + raw JSON di `REPORT_REPO`, notifikasi `NOTIF_URL`, `SCAN_HOOK` | dicatat |
| gerbang | `--fail-on CRITICAL\|HIGH` → workflow gagal bila ada temuan di atas ambang (laporan tetap terbit) | — |

Workflow id `scan-<repo>-<tag>`. Rincian, diagram, dan hasil uji: [docs/PRD-devsecops.md](docs/PRD-devsecops.md).

## GitOps

Lokasi manifest deploy dibaca dari collection mapping PocketBase (`GITOPS_MAP_URL`, `GITOPS_MAP_COLLECTION`).
`doa gitops deploy --dry-run` menghitung rencana: `would-push`, `would-pr`, `pr-exists`, `no-change`, atau masalah
(`no-route`, `not-found`, `no-match`, `image-missing`, `downgrade` → exit 1). Tag semver lebih lama dari yang
sedang dipakai ditolak kecuali `--allow-downgrade`.

Tanpa `--dry-run`, `GitopsWorkflow` menulis: push langsung (mode direct) atau branch + PR (mode pr, selalu untuk
main/master), dengan blob sha agar tidak menimpa perubahan orang lain. Penulisan hanya aktif bila
`GITOPS_WRITE=true` di worker dan API; token tulis `GITOPS_TOKEN` (akun bot, kosong = `GITHUB_TOKEN`).
doa tidak pernah me-merge PR. Rincian dan hasil uji: [docs/PRD-gitops.md](docs/PRD-gitops.md).

## Pipeline end-to-end

`doa pipeline run REPO REF --follow` menjalankan seluruh alur CI/CD sebagai satu workflow Temporal
(`PipelineWorkflow`): checkout → build → push → scan → gitops. Child-nya adalah `BuildWorkflow`,
`DevSecOpsWorkflow`, dan `GitopsWorkflow`.

- **Status:** status per stage, retry (`doa pipeline retry pipe-…`), pembatalan, dan riwayat tersimpan di Temporal.
  Tidak ada tabel status atau watcher terpisah, dan pipeline lain tidak tersentuh.
- **Stage gitops:** hanya menulis bila `GITOPS_WRITE=true`. Selain itu stage gitops berhenti di rencana
  (`plan:would-pr`).
- **Webhook GitHub (`POST /v1/hooks/github`):** tersedia tetapi nonaktif selama `PIPELINE_HOOK_SECRET` kosong.

Rincian: [docs/PRD-pipeline.md](docs/PRD-pipeline.md).

## ArgoCD

`doa argocd app …` membaca ArgoCD langsung lewat REST API dan token, tanpa binary `argocd` atau sesi login.
Nama perintahnya mengikuti CLI asli.

```bash
doa config set DOA_ARGOCD_URL=https://<host>/argocd
doa config set DOA_ARGOCD_ACCOUNT=<akun-readonly>  # opsional, lihat "Login dan token kedaluwarsa"
doa argocd login                                 # SSO lewat browser; token disimpan otomatis

doa argocd app list --context dev             # juga --project P, --oos (yang belum Synced)
doa argocd app get APP --refresh                 # detail, kondisi error, resource bermasalah
doa argocd app diff APP                          # beda live → git; exit 1 bila ada beda
doa argocd app history APP
doa argocd app logs APP --name DEPLOYMENT --tail 50
doa argocd app wait APP --timeout 300            # exit 1 bila belum Synced dan Healthy
```

- **Hanya baca.** Tidak ada `sync`, `delete`, atau perintah lain yang mengubah cluster; `--refresh` hanya meminta
  ArgoCD membandingkan ulang dengan git (pada app auto-sync, hal ini bisa mempercepat sync yang memang tertunda).
- **Token tetap di mesin ini:** tidak dikirim ke Temporal atau `doa api`. URL wajib HTTPS dan redirect ditolak.
- **Nilai rahasia disamarkan** di `diff`: data `Secret` dan env bernama mirip kredensial. `logs` tampil apa adanya.
- `diff` memakai hasil server, sejalan dengan status Synced. CLI asli menghitung ulang di klien, sehingga bisa
  menampilkan anotasi `tracking-id` yang diabaikan server.
- Semua perintah `app` mendukung `--json`. Umur token terlihat di `doa doctor`; peringatan muncul 7 hari sebelum habis.

### Login dan token kedaluwarsa

Saat token kedaluwarsa atau dicabut, perintah di terminal menawarkan login ulang lalu mengulang dirinya sendiri.
Di skrip atau CI tidak ada pertanyaan: perintah gagal dengan petunjuk menjalankan `doa argocd login`.

1. Browser membuka halaman SSO ArgoCD (OIDC + PKCE, callback `localhost:8085`). Password tidak melewati `doa`.
2. Bila `DOA_ARGOCD_ACCOUNT` diisi dan Anda berhak (`accounts, update`), sesi itu dipakai sekali untuk menerbitkan
   token akun tersebut (90 hari, ubah dengan `--days`), lalu dibuang.
3. Bila tidak, sesi login Anda sendiri yang disimpan: umurnya lebih pendek dan hak aksesnya sama dengan Anda.

`doa argocd login --username <akun-lokal>` memakai password lokal bila SSO mati; `--no-browser` hanya mencetak URL.
Token lama yang belum kedaluwarsa tidak dicabut otomatis.

## Pengembangan

```bash
uv sync && uv run --group dev pytest -q
```

Jangan commit `.env` apa pun: kredensial hanya di `~/.doa/.env`.
