# Mode aman build: kredensial bukan build-arg

Sejak v0.2.1, `doa build` **tidak pernah** mengirim kredensial sebagai `--build-arg`. Kredensial
GitHub hanya tersedia sebagai **BuildKit secret**. Halaman ini menjelaskan alasannya, apa yang
diperiksa doa, dan cara memigrasikan Dockerfile.

## Kenapa build-arg berbahaya

Nilai build-arg ikut tersimpan di metadata image yang di-push ke registry, dan bisa dibaca siapa
pun yang punya akses pull:

| Tempat | Kapan bocor | Cara melihat |
|---|---|---|
| History image | `ARG TOKEN` dipakai `RUN` di **stage akhir** | tab *Layers* di Docker Hub, `docker history` |
| Provenance attestation `mode=max` | **semua** build-arg, termasuk yang hanya dipakai stage builder | `docker buildx imagetools inspect IMG --format '{{json .Provenance}}'` |

Multi-stage build tidak cukup: dengan provenance `mode=max`, token yang hanya dipakai stage builder
tetap tercatat. BuildKit secret (`RUN --mount=type=secret`) tidak masuk layer, history, maupun provenance.

## Apa yang dilakukan doa

```mermaid
flowchart LR
  R["request build"] --> V{"build-arg mirip kredensial?<br/>TOKEN, PASSWORD, SECRET, KEY, *_USER"}
  V -- ya --> X1["ditolak: HTTP 400 / CLI exit 1<br/>(dicek di CLI sebelum dikirim)"]
  V -- tidak --> P{"pre-flight Dockerfile<br/>ARG kredensial dipakai<br/>tanpa --mount=type=secret?"}
  P -- ya --> X2["UnsafeDockerfile<br/>gagal sebelum login/build<br/>(menit build tidak terpakai)"]
  P -- tidak --> B["buildx build<br/>--secret github_user/github_token<br/>--provenance=mode=min<br/>tanpa --build-arg kredensial"]
  B --> C{"periksa image di registry<br/>history + provenance"}
  C -- "nilai token / build-arg kredensial ditemukan" --> X3["SecretLeak<br/>rotasi token, hapus tag"]
  C -- bersih --> OK["hasil build + ringkasan security"]
```

| Lapisan | Rincian |
|---|---|
| Validasi request | Build-arg dengan nama mirip kredensial ditolak di CLI (sebelum dikirim ke API) dan di `doa api` (HTTP 400). |
| Argumen buildx | Hanya `BRANCH`, `PORT`, `PORT2`, `PROJECT`, `IMAGE_TAG` (ref tag `v*`) dan build-arg tambahan yang lolos validasi. Kredensial lewat `--secret id=github_user`, `id=github_token`, `id=GIT_AUTH_TOKEN` (git context), dan `id=netrc` (file `BUILD_NETRC` bila ada; selain itu netrc sementara mode 0600 dari GITHUB_USER/GITHUB_TOKEN di folder sementara build, ditulis di dalam blok yang selalu menghapusnya, tidak pernah masuk argv/log). `--provenance=mode=min` dipasang eksplisit. |
| Pre-flight Dockerfile | Dockerfile pada commit yang di-build dibaca lewat GitHub API. Bila ARG kredensial dirujuk (`$X` / `${X}`) dan tidak ada `--mount=type=secret`, build gagal `UnsafeDockerfile` sebelum login dan sebelum memakai menit build. ARG kredensial yang tidak dipakai, atau yang berdampingan dengan secret mount, hanya diberi peringatan di log. |
| Pemeriksaan setelah push | `buildx imagetools inspect` membaca history dan provenance image yang baru di-push. Bila nilai token atau build-arg kredensial ditemukan, build gagal `SecretLeak`. Nilai token tidak pernah dicetak. |
| Hasil build | `result.build.security` berisi `dockerfile`, `provenance`, `credential_build_args`, `secret_values_found`, `scan`. |

## Migrasi Dockerfile

Pola lama (ditolak pre-flight):

```dockerfile
FROM golang:1.24-alpine AS builder
ARG GITHUB_USER
ARG GITHUB_TOKEN
RUN echo "machine github.com login ${GITHUB_USER} password ${GITHUB_TOKEN}" > ~/.netrc
RUN go mod download
```

Pola aman:

```dockerfile
FROM golang:1.24-alpine AS builder
RUN --mount=type=secret,id=github_user,required=true \
    --mount=type=secret,id=github_token,required=true \
    printf 'machine github.com login %s password %s\n' \
      "$(cat /run/secrets/github_user)" "$(cat /run/secrets/github_token)" > ~/.netrc
RUN go mod download
```

Taruh langkah ini di stage builder. File `~/.netrc` hanya ada di layer stage builder, yang tidak
di-push bila stage akhir hanya menyalin binary (`COPY --from=builder`).

Bila pipeline lain (mis. `docker compose build`) juga membangun Dockerfile yang sama, sediakan secret
dengan id yang sama di sana, contoh `compose.yaml`:

```yaml
services:
  app:
    build:
      context: .
      secrets: [github_user, github_token]
secrets:
  github_user:
    environment: GITHUB_USER
  github_token:
    environment: GITHUB_TOKEN
```

## Memeriksa image yang sudah ada

Hanya nama build-arg yang dicetak, bukan nilainya:

```bash
docker buildx imagetools inspect ORG/IMAGE:TAG --format '{{json .Provenance}}' \
  | jq -r '[.. | objects | to_entries[] | select(.key | startswith("build-arg:")) | .key] | unique[]'
```

Bila muncul `build-arg:GITHUB_TOKEN` (atau kredensial lain), anggap token itu bocor:

1. Cabut (revoke) token tersebut dan buat yang baru.
2. Hapus tag image yang terdampak, atau build ulang dengan Dockerfile yang sudah dimigrasi.
3. Periksa pipeline yang membuatnya: jangan pakai `--provenance=mode=max` bersama build-arg kredensial.

## DevSecOps scan

`doa scan` / `DevSecOpsWorkflow` (v0.3) memakai aturan yang sama: token git hanya lewat `GIT_ASKPASS` atau
key SSH yang disalin ke file 0600 sementara, token registry hanya lewat `TRIVY_USERNAME`/`TRIVY_PASSWORD`,
log dimasking, dan folder kerja dihapus setelah scan. Raw JSON Trivy fs bisa memuat potongan secret yang
ditemukan di repo, jadi repo laporan (`REPORT_REPO`) **wajib privat**. Rincian: [PRD-devsecops.md](PRD-devsecops.md#8-keamanan).
