# Quickstart — memasang `doa` di perangkat baru

Panduan ini untuk siapa saja yang baru pertama kali memakai `doa`, termasuk yang belum terbiasa
dengan terminal. Ikuti dari atas ke bawah; waktu yang dibutuhkan sekitar 20–30 menit.

Setelah selesai, Anda bisa mengetik satu perintah seperti:

```
doa build api-gateway develop --follow
```

lalu `doa` akan membangun image aplikasi di Docker Build Cloud, mengirimnya ke Docker Hub, dan
menampilkan progresnya sampai selesai.

Isi:

1. [Cara kerja singkat](#1-cara-kerja-singkat)
2. [Yang perlu disiapkan](#2-yang-perlu-disiapkan)
3. [Langkah 1 — pasang alat dasar](#3-langkah-1--pasang-alat-dasar) ([macOS](#macos) · [Windows](#windows) · [Linux](#linux))
4. [Langkah 2 — pasang doa](#4-langkah-2--pasang-doa)
5. [Langkah 3 — buat token](#5-langkah-3--buat-token)
6. [Langkah 4 — isi konfigurasi](#6-langkah-4--isi-konfigurasi)
7. [Langkah 5 — cek dengan doa doctor](#7-langkah-5--cek-dengan-doa-doctor)
8. [Langkah 6 — build pertama](#8-langkah-6--build-pertama)
9. [Pemakaian sehari-hari](#9-pemakaian-sehari-hari)
10. [Memperbarui dan menghapus](#10-memperbarui-dan-menghapus)
11. [Masalah umum](#11-masalah-umum)
12. [Daftar istilah](#12-daftar-istilah)

---

## 1. Cara kerja singkat

```mermaid
flowchart LR
  A(["Anda<br/>doa build"]) --> T["Temporal<br/>pencatat & antrean pekerjaan"]
  T --> W["doa worker<br/>pekerja yang menjalankan build"]
  W --> B["Docker Build Cloud<br/>membangun image"]
  B --> H[("Docker Hub<br/>tempat image disimpan")]
  A -. "doa follow<br/>lihat progres" .-> T
```

- **Temporal** mencatat setiap build dan memberinya nama unik (*workflow id*). Build tetap
  berjalan walau terminal Anda ditutup, dan progresnya bisa dilihat lagi kapan saja.
- **Worker** adalah program `doa worker` yang benar-benar mengerjakan build. Bisa berjalan di
  laptop Anda atau di server bersama tim.
- **Kredensial** (token) disimpan hanya di satu file di komputer Anda: `~/.doa/.env`.

> **Jalan pintas: mode klien.** Bila tim Anda sudah menjalankan worker dan API doa di server
> ([DEPLOY.md](DEPLOY.md)), Anda cukup memasang doa (Langkah 1–2), lalu minta **URL API** dan
> **token API** ke admin:
>
> ```bash
> doa config set DOA_API_URL=https://<alamat-dari-admin>/doa
> doa config set DOA_API_TOKEN          # tempel token, tidak terlihat di layar
> doa doctor
> doa build <repo> <branch-atau-tag> --follow
> ```
>
> Langkah 3–6 (token GitHub/Docker Hub, tunnel, worker) tidak diperlukan.

## 2. Yang perlu disiapkan

### Akun

| Akun | Kegunaan | Catatan |
|---|---|---|
| GitHub | membaca kode sumber repo | harus punya akses baca ke repo organisasi |
| Docker (Docker Hub) | menyimpan image dan memakai Docker Build Cloud | harus anggota organisasi Docker yang punya Build Cloud, dengan izin push |

### Informasi dari admin / tim DevOps

Minta nilai-nilai ini ke admin sebelum mulai. Simpan di catatan sementara.

| Nama | Contoh | Arti |
|---|---|---|
| `GITHUB_ORG` | `acme-org` | nama organisasi GitHub tempat repo berada |
| `DOCKERHUB_ORG` | `acme` | nama organisasi Docker Hub tujuan image |
| `CLOUD_BUILDER` | `acme/default-builder` | nama builder Docker Build Cloud |
| Cara terhubung ke Temporal | lihat di bawah | salah satu dari dua cara |

Dua cara terhubung ke Temporal (admin akan memberi tahu yang mana):

- **Cara A — alamat langsung.** Admin memberi alamat, mis. `temporal.internal.example:7233`
  (biasanya lewat VPN kantor).
- **Cara B — lewat Kubernetes.** Admin memberi file *kubeconfig* dan nama *context*-nya, mis.
  `dev-cluster`. `doa tunnel` akan membuka jalur ke Temporal memakai `kubectl`.

Tanyakan juga: **apakah tim sudah punya worker bersama?** Bila sudah, Anda tidak perlu menjalankan
worker sendiri.

### Perangkat

| Sistem operasi | Status |
|---|---|
| macOS 12 atau lebih baru (Apple Silicon / Intel) | diuji |
| Windows 10/11 (PowerShell) | didukung, belum diuji menyeluruh |
| Windows 10/11 lewat WSL2 (Ubuntu) | didukung, ikuti langkah Linux |
| Linux (Ubuntu/Debian, Fedora, dan sejenisnya) | didukung, belum diuji menyeluruh |

Koneksi internet harus bisa membuka `github.com`, `api.github.com`, `hub.docker.com`, dan
`docker.io`. Bila memakai jaringan kantor dengan proxy, minta bantuan admin.

### Gambaran langkah

```mermaid
flowchart TD
  S(["Mulai"]) --> OS{"Sistem operasi?"}
  OS -- macOS --> M["Docker Desktop · uv<br/>(+ kubectl bila Cara B)"]
  OS -- Windows --> WN["Docker Desktop · uv di PowerShell<br/>(+ kubectl bila Cara B)"]
  OS -- Linux --> LX["Docker Engine + buildx ≥ 0.37 · uv<br/>(+ kubectl bila Cara B)"]
  M --> I["uv tool install doa"]
  WN --> I
  LX --> I
  I --> TK["buat token GitHub + Docker Hub"]
  TK --> CF["doa config init · doa config set …"]
  CF --> TM{"Cara ke Temporal?"}
  TM -- "A: alamat langsung" --> DA["TEMPORAL_ADDRESS = alamat dari admin"]
  TM -- "B: Kubernetes" --> DB["KUBE_CONTEXT + TEMPORAL_ADDRESS=localhost:17233<br/>jalankan doa tunnel"]
  DA --> DR["doa doctor"]
  DB --> DR
  DR -- "ada ✖" --> FX["perbaiki sesuai tabel bagian 7"]
  FX --> DR
  DR -- "semua ✔" --> WK{"tim punya worker bersama?"}
  WK -- ya --> BLD["doa build REPO REF --follow"]
  WK -- tidak --> OWN["jalankan doa worker<br/>di terminal terpisah"]
  OWN --> BLD
  BLD --> E(["Selesai 🎉"])
```

## 3. Langkah 1 — pasang alat dasar

Yang dipasang:

- **Docker** (Docker Desktop atau Docker Engine): menyediakan perintah `docker` dan plugin
  `buildx` versi **0.37 atau lebih baru**, yang punya *driver cloud* untuk Docker Build Cloud.
  Bila ingin build di mesin sendiri (`--local`), Docker juga harus dalam keadaan berjalan.
- **uv**: pemasang program Python. uv juga mengunduh Python 3.11+ sendiri bila belum ada, jadi
  Anda tidak perlu memasang Python terpisah.
- **kubectl**: hanya untuk **Cara B**.

### macOS

Buka aplikasi **Terminal** (Cmd+Spasi, ketik "Terminal").

1. **Docker Desktop.** Unduh dari https://www.docker.com/products/docker-desktop/, pilih versi
   Apple Silicon atau Intel sesuai Mac Anda, pasang, lalu buka aplikasinya sampai ikon paus muncul
   di menu bar. Masuk (sign in) dengan akun Docker Anda.
2. **uv:**

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

   Tutup Terminal, lalu buka lagi.
3. **kubectl (Cara B saja).** Bila sudah punya [Homebrew](https://brew.sh): `brew install kubectl`.
   Simpan file kubeconfig dari admin sebagai `~/.kube/config`.
4. Cek:

   ```bash
   docker buildx version     # harus v0.37.0 atau lebih baru
   uv --version
   kubectl version --client  # Cara B saja
   ```

### Windows

Buka **PowerShell** (tombol Start, ketik "PowerShell"). Disarankan memakai aplikasi
**Windows Terminal** agar simbol ✔ dan ✖ tampil dengan benar.

1. **Docker Desktop.** Unduh dari https://www.docker.com/products/docker-desktop/, pasang
   (biarkan opsi WSL2 aktif), mulai ulang komputer bila diminta, buka Docker Desktop, lalu sign in.
2. **uv:**

   ```powershell
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```

   Tutup PowerShell, lalu buka lagi.
3. **kubectl (Cara B saja):**

   ```powershell
   winget install -e --id Kubernetes.kubectl
   ```

   Simpan file kubeconfig dari admin sebagai `C:\Users\<nama-anda>\.kube\config`.
4. Cek:

   ```powershell
   docker buildx version     # harus v0.37.0 atau lebih baru
   uv --version
   kubectl version --client  # Cara B saja
   ```

> **Alternatif: WSL2.** Bila Anda lebih nyaman dengan Linux, buka Ubuntu di WSL2 lalu ikuti
> langkah [Linux](#linux). Aktifkan *Settings → Resources → WSL integration* di Docker Desktop
> agar perintah `docker` tersedia di dalam Ubuntu.

### Linux

Contoh untuk Ubuntu/Debian. Untuk distro lain, ikuti panduan Docker Engine di
https://docs.docker.com/engine/install/.

1. **Docker Engine:**

   ```bash
   curl -fsSL https://get.docker.com | sh
   sudo usermod -aG docker "$USER"     # agar docker bisa dipakai tanpa sudo
   ```

   Keluar lalu masuk lagi (logout/login) agar perubahan grup berlaku.
2. **Pastikan buildx ≥ 0.37:**

   ```bash
   docker buildx version
   ```

   Bila versinya di bawah 0.37.0, pasang buildx terbaru sebagai plugin pengguna. Buka
   https://github.com/docker/buildx/releases, unduh berkas `buildx-vX.Y.Z.linux-amd64`
   (atau `linux-arm64`), lalu:

   ```bash
   mkdir -p ~/.docker/cli-plugins
   mv ~/Downloads/buildx-v*.linux-amd64 ~/.docker/cli-plugins/docker-buildx
   chmod +x ~/.docker/cli-plugins/docker-buildx
   docker buildx version
   ```
3. **uv:**

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

   Tutup terminal, lalu buka lagi.
4. **kubectl (Cara B saja):** ikuti https://kubernetes.io/docs/tasks/tools/install-kubectl-linux/
   atau `sudo snap install kubectl --classic`. Simpan kubeconfig dari admin sebagai `~/.kube/config`.

## 4. Langkah 2 — pasang doa

Perintahnya sama untuk semua sistem operasi:

```bash
uv tool install git+https://github.com/mamatnurahmat/doa
uv tool update-shell
```

Tutup terminal, buka lagi, lalu cek:

```bash
doa --version
```

Hasilnya harus seperti `doa 0.2.1`.

## 5. Langkah 3 — buat token

Token adalah "kata sandi khusus aplikasi". Perlakukan seperti kata sandi: jangan dikirim lewat
chat, jangan ditempel di dokumen, dan jangan di-commit ke repo.

### Token GitHub

Pilih salah satu:

- **Paling mudah (bila memakai GitHub CLI):** pasang `gh` dari https://cli.github.com, jalankan
  `gh auth login`, lalu ambil token dengan `gh auth token`.
- **Personal access token (classic):** buka https://github.com/settings/tokens → *Generate new
  token (classic)* → centang scope **`repo`** → atur masa berlaku → *Generate*. Salin tokennya
  (diawali `ghp_`).

Bila organisasi memakai SSO, klik **Configure SSO → Authorize** di samping token untuk organisasi
tersebut. Token ini juga dipakai saat build untuk mengunduh dependensi privat, jadi harus bisa
membaca repo yang dibutuhkan aplikasi.

### Token Docker Hub

1. Buka https://app.docker.com → klik avatar → **Account settings** → **Personal access tokens**.
2. **Generate new token**, beri nama mis. `doa-laptop`, izin **Read & Write**.
3. Salin tokennya (diawali `dckr_pat_`). Token hanya ditampilkan sekali.

## 6. Langkah 4 — isi konfigurasi

Semua pengaturan disimpan di satu file:

| OS | Lokasi |
|---|---|
| macOS / Linux | `~/.doa/.env` |
| Windows | `C:\Users\<nama-anda>\.doa\.env` |

1. **Buat file template:**

   ```bash
   doa config init
   ```
2. **Isi nilai dari admin dan nama akun Anda** (ganti contoh dengan nilai sebenarnya):

   ```bash
   doa config set GITHUB_ORG=acme-org DOCKERHUB_ORG=acme CLOUD_BUILDER=acme/default-builder
   doa config set GITHUB_USER=nama-github-anda DOCKERHUB_USER=nama-docker-anda
   ```
3. **Isi token.** Ketik nama key-nya saja; `doa` akan meminta nilainya tanpa menampilkannya di
   layar (tempel token lalu tekan Enter):

   ```bash
   doa config set GITHUB_TOKEN
   doa config set DOCKERHUB_TOKEN
   ```
4. **Atur koneksi Temporal:**

   ```bash
   # Cara A — alamat langsung dari admin
   doa config set TEMPORAL_ADDRESS=temporal.internal.example:7233

   # Cara B — lewat Kubernetes
   doa config set KUBE_CONTEXT=dev-cluster TEMPORAL_ADDRESS=localhost:17233
   ```

   Bila admin memberi nama namespace Temporal yang berbeda dari `devops-tools`, tambahkan
   `doa config set TEMPORAL_NAMESPACE=<nama>`.
5. **Lihat hasilnya** (token otomatis disamarkan):

   ```bash
   doa config show
   ```

   Key yang masih wajib diisi ditandai `*`.

> **Sudah memakai `bq` (build-q)?** Cukup `doa config migrate --from-bq`. Pengaturan dari
> `~/.build-q/.env` dipindahkan otomatis, lalu lanjutkan ke langkah 5.

Daftar lengkap key ada di [.env.example](../.env.example) dan [PRD §6](PRD.md).

## 7. Langkah 5 — cek dengan `doa doctor`

**Cara B saja:** buka terminal baru dan biarkan perintah ini tetap berjalan selama memakai `doa`:

```bash
doa tunnel
```

Lalu di terminal lain:

```bash
doa doctor
```

Bila semuanya siap, hasilnya seperti ini:

```
✔ file konfigurasi /Users/nama/.doa/.env — mode 0o600
✔ key wajib — lengkap
✔ buildx driver cloud (/Users/nama/.docker/cli-plugins/docker-buildx)
✔ docker CLI
✔ GitHub token — login nama-github-anda
✔ Docker Hub login — acme
✔ Temporal localhost:17233 — namespace devops-tools, retention 7 days, 0:00:00
```

Bila ada tanda ✖:

| Baris ✖ | Penyebab umum | Perbaikan |
|---|---|---|
| file konfigurasi | file belum dibuat, atau izin bukan 600 (macOS/Linux) | `doa config init`, atau `chmod 600 ~/.doa/.env` |
| key wajib | ada nilai yang belum diisi | lihat `doa config show`, isi dengan `doa config set` |
| buildx driver cloud | buildx lama atau tidak ditemukan | perbarui Docker Desktop / buildx ≥ 0.37; atau isi lokasinya: `doa config set BUILDX_BIN=/path/ke/docker-buildx` |
| docker CLI | Docker belum terpasang / belum ada di PATH | pasang Docker, buka terminal baru |
| GitHub token | token salah, kedaluwarsa, atau belum di-authorize SSO | buat token baru, `doa config set GITHUB_TOKEN` |
| Docker Hub login | nama pengguna/token salah | cek `DOCKERHUB_USER`, buat token baru |
| Temporal | Cara A: VPN belum tersambung. Cara B: `doa tunnel` tidak berjalan atau kubeconfig salah | sambungkan VPN; jalankan `doa tunnel`; cek `kubectl --context <nama> get ns` |

Ulangi `doa doctor` sampai semua ✔.

## 8. Langkah 6 — build pertama

### Bila perlu, jalankan worker

Lewati bagian ini bila tim sudah punya worker bersama.

Buka terminal baru dan biarkan tetap berjalan:

```bash
doa worker
```

Muncul baris `👷 worker aktif …`. Selama build berjalan, terminal ini dan laptop harus tetap hidup.

> **Penting:** worker memakai **token Anda** untuk build apa pun yang ia ambil dari antrean.
> Bila beberapa orang menjalankan worker pada antrean yang sama, build orang lain bisa berjalan di
> laptop Anda. Untuk mencoba sendiri, pakai antrean pribadi di **semua** terminal Anda:
>
> ```bash
> doa config set TEMPORAL_TASK_QUEUE=build-nama-anda
> ```

### Jalankan build

Susunan terminal (Cara B dengan worker sendiri):

```mermaid
flowchart LR
  T1["Terminal 1<br/>doa tunnel"] --- T2["Terminal 2<br/>doa worker"] --- T3["Terminal 3<br/>doa build … --follow"]
```

Di terminal ketiga:

```bash
doa build api-gateway develop --follow
```

- `api-gateway` = nama repo di organisasi GitHub (`GITHUB_ORG`); bisa juga ditulis `org/repo`.
- `develop` = nama branch atau tag (mis. `v1.2.3`).

Contoh tampilan:

```
🚀 Build dimulai (async): acme/api-gateway:9b838f4  (acme-org/api-gateway@develop 9b838f4)
   workflow_id = build-api-gateway-9b838f4
   run_id      = 01a291d5-b265-76e4-8c0b-62cc9294827d
   ikuti       : doa follow build-api-gateway-9b838f4
[12:03:51] ▶ resolve_source  running
[12:03:51] ✔ resolve_source  done     acme-org/api-gateway@develop = 9b838f4 → acme/api-gateway:9b838f4 …
[12:03:52] ✔ check_image     done     belum ada
[12:03:52] ▶ cloud_build     running
    │ #1 [internal] load git source https://github.com/acme-org/api-gateway.git#develop
    │ …
[12:04:17] ✔ cloud_build     done     25s, 4734 baris log
[12:04:18] ✔ verify_image    done     sha256:ed232c69… arch=amd64 pushed=…

[12:04:19] status workflow: COMPLETED
{ "status": "built", "image": "acme/api-gateway:9b838f4", … }
```

Hal yang perlu diketahui:

- **Tag sudah ada?** Hasilnya `skipped-exists` dan tidak ada build. Tambahkan `--rebuild` untuk
  membangun ulang.
- **Menutup terminal tidak membatalkan build.** Lihat lagi kapan saja dengan
  `doa follow <workflow_id>`.
- Rincian setiap langkah ada di [PRD-build.md](PRD-build.md).

## 9. Pemakaian sehari-hari

| Kebutuhan | Perintah |
|---|---|
| Build branch / tag | `doa build REPO REF` |
| Build ulang walau tag sudah ada | `doa build REPO REF --rebuild` |
| Build di mesin worker, tanpa kuota Build Cloud | `doa build REPO REF --local` |
| Langsung ikuti progres | tambahkan `--follow` |
| Tambah build-arg | `--build-arg KEY=VALUE` (nama mirip kredensial ditolak, lihat [SECURITY.md](SECURITY.md)) |
| Ikuti build yang berjalan | `doa follow WORKFLOW_ID` |
| Status sekali lihat (JSON) | `doa status WORKFLOW_ID` |
| 10 build terakhir | `doa list` |
| Lihat / ubah pengaturan | `doa config show` · `doa config set KEY=VALUE` |
| Ubah nilai untuk satu perintah saja | `doa -c BUILD_MEMORY=8g build …` |
| Cek kesiapan | `doa doctor` |
| Perkiraan pemakaian & kuota Docker Build Cloud | `doa quota` |
| Status aplikasi ArgoCD (opsional, butuh `DOA_ARGOCD_URL` + `DOA_ARGOCD_TOKEN`) | `doa argocd app list`, `doa argocd app get APP` |
| DevSecOps scan (Trivy + Semgrep) sebuah branch / tag | `doa scan REPO REF --follow` |
| Build lalu langsung scan | `doa build REPO REF --scan --follow` |
| Hanya sebagian scanner | `doa scan REPO REF --only trivy-fs,semgrep` |
| Gagal (exit 1) bila ada temuan CRITICAL | `doa scan REPO REF --fail-on CRITICAL --follow` |
| 10 scan terakhir | `doa scans` |

Log build lengkap tersimpan di `~/.doa/logs/<workflow_id>/` pada komputer yang menjalankan worker.

## 10. Memperbarui dan menghapus

```bash
uv tool upgrade doa                 # perbarui ke versi terbaru
uv tool upgrade doa --reinstall     # bila versi belum berubah
```

Menghapus:

```bash
uv tool uninstall doa
rm -rf ~/.doa                                 # macOS / Linux — menghapus token dan log
```

```powershell
Remove-Item -Recurse -Force "$HOME\.doa"      # Windows
```

Setelah menghapus, cabut juga token yang tidak dipakai lagi di halaman token GitHub dan Docker Hub.

## 11. Masalah umum

| Gejala | Penyebab | Solusi |
|---|---|---|
| `doa: command not found` / `doa is not recognized` | folder program uv belum ada di PATH | `uv tool update-shell`, lalu buka terminal baru |
| PowerShell menolak menjalankan skrip pemasang uv | kebijakan eksekusi | pakai perintah pemasang persis seperti di atas (`-ExecutionPolicy ByPass`) |
| `❌ Tidak bisa konek Temporal …` | VPN belum tersambung, atau `doa tunnel` belum berjalan | sambungkan VPN / jalankan `doa tunnel` |
| `doa tunnel` terus "sambung ulang" | kubeconfig atau `KUBE_CONTEXT` salah, atau tidak punya akses | `kubectl config get-contexts`, minta akses ke admin |
| Build diam di status RUNNING tanpa langkah | tidak ada worker yang aktif pada antrean | jalankan `doa worker`, atau cek `TEMPORAL_TASK_QUEUE` sama dengan worker |
| `docker login Docker Hub gagal` | token Docker Hub salah/kedaluwarsa | buat token baru, `doa config set DOCKERHUB_TOKEN` |
| `gagal membuat builder cloud` | akun tidak punya akses ke builder organisasi | minta admin menambahkan Anda ke organisasi Docker / Build Cloud |
| `QuotaExceeded` / `kuota Docker Build Cloud habis` | menit build bulan ini sudah habis | jalankan `doa quota` untuk ringkasan dan link dashboard; isi ulang menit atau tunggu reset bulanan, lalu build lagi, atau build di worker dengan `--local` |
| `gagal membuat builder lokal doa-local` | Docker belum berjalan di mesin worker | jalankan Docker Desktop / OrbStack / Docker Engine; cek baris Docker daemon di `doa doctor` |
| `buildx exit 1` | error di Dockerfile atau kode aplikasi | baca log di `~/.doa/logs/…`; perbaiki repo, jalankan lagi |
| Simbol ✔/✖ tampil sebagai kotak (Windows) | terminal lama | pakai Windows Terminal |
| `HTTP 404` saat `doa build` | nama repo atau branch/tag salah, atau token tak punya akses | cek ejaan; pastikan token bisa membaca repo |
| `HTTP 404: 404 page not found` untuk **semua** perintah (`doa list`, `doa quota`, `doa build`) | route doa hilang di API gateway (config gateway diganti versi tanpa `/doa/*`) | cek `curl <DOA_API_URL>/healthz` (harus 200); minta admin memasang ulang route doa di gateway |
| `vite-api-url: ERROR … IMAGE_TAG/VERSION/.ref bukan tag rilis` (atau Dockerfile lain yang butuh tag) | Dockerfile membaca tag rilis dari `IMAGE_TAG`; worker < 0.3.2 tidak mengirimnya | perbarui worker ke ≥ 0.3.2, atau tambahkan `--build-arg IMAGE_TAG=<tag>` |
| `awk: /root/.netrc: No such file or directory` | Dockerfile memakai `--mount=type=secret,id=netrc`; worker < 0.3.3 tanpa file `BUILD_NETRC` tidak mengirim secret itu | perbarui worker ke ≥ 0.3.3, atau isi `BUILD_NETRC` dengan file netrc yang ada |
| `failed to initialize builder … DeadlineExceeded` | gangguan sesaat koneksi ke Docker Build Cloud | jalankan build lagi |
| Scan diam di RUNNING tanpa langkah | tidak ada worker scan pada `TEMPORAL_SCAN_QUEUE` | minta admin memeriksa worker scan, atau jalankan `doa worker --role scan` (butuh trivy, semgrep) |
| `⏭ master/main tidak di-scan` | branch rilis dipindai lewat tag `v*` | scan tag-nya, atau tambahkan `--force` |
| Langkah `scan_image` gagal, laporan menulis "_scan tidak tersedia_" untuk image | image `<org>/<repo>:<tag>` belum ada di registry | build dulu (`doa build REPO REF --scan`), lalu scan ulang |
| `gerbang fail_on=CRITICAL gagal` | ada temuan di atas ambang | laporan tetap terbit; perbaiki dependensi / base image lalu scan ulang |

Masih buntu? Jalankan `doa doctor`, lalu kirim hasilnya ke tim DevOps. Hasil `doa doctor` dan
`doa config show` aman dibagikan karena token sudah disamarkan.

## 12. Daftar istilah

| Istilah | Arti sederhana |
|---|---|
| Image | paket aplikasi siap jalan yang disimpan di Docker Hub |
| Tag | label versi image, mis. `v1.2.3` atau `9b838f4` |
| Branch / ref | cabang kode di GitHub (mis. `develop`) atau tag rilis |
| Docker Build Cloud | layanan Docker yang membangun image di server mereka, bukan di laptop |
| Temporal | sistem yang mencatat dan mengatur jalannya setiap build |
| Workflow id | nama unik sebuah build, dipakai untuk `follow` dan `status` |
| Worker | program `doa worker` yang mengerjakan build |
| Token | kata sandi khusus aplikasi untuk GitHub / Docker Hub |
| kubeconfig / context | berkas dan nama koneksi ke cluster Kubernetes (Cara B) |
