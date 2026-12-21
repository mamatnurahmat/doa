# Deploy doa di Kubernetes (worker + API) dan CLI mode klien

Panduan ini memindahkan worker dari laptop ke cluster dan membuka API HTTP kecil, sehingga
pengguna cukup memasang `doa` lalu mengisi dua nilai: `DOA_API_URL` dan `DOA_API_TOKEN`.
Laptop pengguna tidak lagi butuh Temporal, `doa tunnel`, `doa worker`, buildx, Docker, atau
token GitHub/Docker Hub.

```mermaid
flowchart LR
  U["doa CLI<br/>(DOA_API_URL + DOA_API_TOKEN)"] -->|HTTPS Bearer| GW["API gateway / ingress<br/>/doa/* → doa-api"]
  GW --> API["Deployment doa-api<br/>doa api :8080"]
  API -->|gRPC start / describe / query| T[("Temporal<br/>namespace + task queue")]
  W["Deployment doa-worker<br/>doa worker --grace 600"] -->|long-poll| T
  W -->|buildx driver cloud| BC["Docker Build Cloud"]
  BC -->|push| R[("Docker Hub")]
  S["Deployment doa-scanner (opsional)<br/>doa worker --role scan"] -->|long-poll queue scan| T
  S -->|trivy image| R
  S -->|commit laporan| RP[("Repo laporan")]
```

## 1. Image

`Dockerfile` di root repo: Python 3.11, doa, docker CLI, dan buildx 0.38 (punya driver `cloud`).
Mode cloud tidak butuh Docker daemon, jadi pod biasa tanpa `privileged` sudah cukup.

```bash
docker buildx build --platform linux/amd64 -t <registry>/doa:<versi> --push .
```

Default image: `DOA_LOG_STDOUT=true` (log build ikut ke stdout pod), `DOA_LOG_DIR=/var/lib/doa/logs`,
`BUILDX_BIN` menunjuk buildx bawaan image, dan tidak ada file `.env` di dalam image. Worker tidak butuh file
netrc: sejak 0.3.3, bila `BUILD_NETRC` tidak ada, doa membuat netrc sementara (0600) dari `GITHUB_USER`/`GITHUB_TOKEN`
untuk secret build `netrc` dan menghapusnya setelah build.

Worker DevSecOps memakai target `scanner` (git, openssh, Trivy 0.58.1, Semgrep 1.175.0; default
`CMD worker --role scan`):

```bash
docker buildx build --platform linux/amd64 --target scanner -t <registry>/doa:<versi>-scanner --push .
```

## 2. Konfigurasi dari environment

| Komponen | Non-rahasia (ConfigMap) | Rahasia (Secret) |
|---|---|---|
| worker | TEMPORAL_ADDRESS, TEMPORAL_NAMESPACE, TEMPORAL_TASK_QUEUE, GITHUB_ORG, DOCKERHUB_ORG, BUILD_MODE=cloud | GITHUB_USER, GITHUB_TOKEN, DOCKERHUB_USER, DOCKERHUB_TOKEN, CLOUD_BUILDER |
| api | sama + API_LISTEN, API_ALLOWED_MODES=cloud, TEMPORAL_SCAN_QUEUE | GITHUB_USER, GITHUB_TOKEN, API_TOKENS |
| worker scan | TEMPORAL_*, TEMPORAL_SCAN_QUEUE, GITHUB_ORG, DOCKERHUB_ORG, REPORT_REPO, REPORT_*, NOTIF_URL, SCAN_HOOK, GIT_CONTEXT | GITHUB_USER, GITHUB_TOKEN (atau key SSH via GIT_SSH_KEY_FILE), DOCKERHUB_USER, DOCKERHUB_TOKEN |

- `API_TOKENS` = `nama:token[,nama2:token2]`, token minimal 16 karakter. Nama dicatat sebagai
  `requested_by` di memo workflow (audit). Buat token: `python3 -c "import secrets;print(secrets.token_urlsafe(32))"`.
- Pakai akun service untuk GitHub dan Docker Hub: semua build pengguna API memakai token ini.
  Akun Docker Hub wajib punya akses ke builder Docker Build Cloud organisasi.
- `API_ALLOWED_MODES=cloud`: pod tidak punya Docker daemon, jadi `--local` ditolak API (HTTP 400).

## 3. Manifest (ringkas)

- **doa-worker**: `args: ["worker", "--concurrency", "4", "--grace", "600"]`,
  `terminationGracePeriodSeconds: 660`, rolling update `maxSurge: 1, maxUnavailable: 0`.
  Saat SIGTERM worker berhenti mengambil tugas baru dan menunggu build berjalan hingga `--grace` detik.
- **doa-api**: `args: ["api"]`, port 8080, probe `GET /healthz`, Service ClusterIP `doa-api:80`.
- **doa-scanner** (opsional): image target `scanner`, `args: ["worker", "--role", "scan", "--concurrency", "2"]`,
  memori ±1–3 GiB (Semgrep), emptyDir untuk `/var/lib/doa` (folder kerja + cache DB Trivy). Detail:
  [PRD-devsecops.md](PRD-devsecops.md).
- Keduanya: `runAsNonRoot` (uid 10001), `readOnlyRootFilesystem`, emptyDir untuk `/tmp`,
  `/home/doa`, dan `/var/lib/doa` (worker), `enableServiceLinks: false`.

Uji tanpa menyimpan apa pun: `kubectl apply --dry-run=server -k <folder>`.

## 4. API HTTP

| Method & path | Auth | Keterangan |
|---|---|---|
| `GET /healthz` | – | `{"ok": true, "version": …}` |
| `POST /v1/builds` | Bearer | body `{repo, ref, rebuild?, platform?, build_args?, mode?, requested_by?}` → 202 |
| `GET /v1/builds?limit=N` | Bearer | build terakhir (maks 50) |
| `GET /v1/builds/<workflow_id>` | Bearer | status, progress, tail log (heartbeat), hasil/error |
| `GET /v1/quota?days=N` | Bearer | ringkasan pemakaian Docker Build Cloud (maks 30 hari) |
| `POST /v1/scans` | Bearer | body `{repo, ref, scanners?, fail_on?, force?, requested_by?}` → 202 |
| `GET /v1/scans?limit=N` | Bearer | scan terakhir (maks 50) |
| `GET /v1/scans/<workflow_id>` | Bearer | status, progress, tail log, ringkasan temuan / error |

Kode status: 400 input tidak valid (repo/ref/build-arg/mode), 401 token salah, 404 workflow atau
repo/ref tidak ada, 413 body > 16 KiB. Repo dibatasi ke `GITHUB_ORG`.

Di gateway, petakan `/doa/*` ke Service `doa-api` dengan header `Authorization` diteruskan, tanpa
cache, dan batasi laju `POST /doa/v1/builds` dan `POST /doa/v1/scans` per token (build memakai menit
Build Cloud; scan memakai CPU/memori worker scan).

## 5. CLI mode klien

```bash
doa config set DOA_API_URL=https://<gateway>/doa
doa config set DOA_API_TOKEN          # input tersembunyi
doa doctor                            # cek API + token
doa build api-gateway develop --follow
doa list
doa quota
```

`follow` mem-polling `GET /v1/builds/<id>` tiap 3 detik dan mencetak tail log dari heartbeat
worker. Log lengkap ada di stdout pod worker (`kubectl logs deploy/doa-worker`).

## 6. Migrasi dari worker laptop

1. Deploy worker + API, cek pod worker sudah polling task queue.
2. Hentikan `doa worker` dan `doa tunnel` di laptop agar tidak berebut task queue yang sama.
3. Isi `DOA_API_URL` + `DOA_API_TOKEN` di setiap laptop pengguna; kredensial lain di
   `~/.doa/.env` boleh dihapus.
