# 🌿 Git Manager AI Agent

> AI Agent untuk melakukan **git clone** repository dari organisasi GitHub dengan single-branch mode, lalu **menganalisa** struktur project secara otomatis.

---

## 📖 Deskripsi (PRD)

### Problem Statement
DevOps engineer sering perlu meng-clone repository dari organisasi, switch branch/tag, dan memahami struktur project sebelum melakukan perubahan. Proses ini manual dan repetitif.

### Solution
**Git Manager Agent** mengotomasi seluruh flow:
1. Clone repository (via `gh` CLI atau `git` native) dengan single-branch mode
2. Cek status git, branch, dan tags
3. Analisa struktur folder & file
4. Generate laporan lengkap tentang repository

### Key Features
| Feature | Deskripsi |
|---------|-----------|
| **Dual Clone Strategy** | Coba `gh repo clone` dulu, fallback ke `git clone` |
| **Single-Branch Mode** | Clone cepat, hemat disk & bandwidth |
| **Auto Analysis** | Otomatis list folder, git log, branch, tag |
| **Safe Shell Commands** | Hanya allow read-only commands (ls, cat, find, dll) |
| **Intelligent Report** | AI generate ringkasan project berdasarkan file yang ada |

### Tools yang Digunakan
| Tool | Fungsi |
|------|--------|
| `git_clone` | Clone via native git |
| `git_clone_gh` | Clone via GitHub CLI |
| `git_status` | Cek status repository |
| `git_log` | Tampilkan commit history |
| `git_branch_list` | List semua branch |
| `git_tag_list` | List semua tag |
| `list_directory` | List isi folder |
| `read_file` | Baca isi file |
| `run_shell_command` | Jalankan command shell (read-only) |

---

## 📋 Requirements

### System Requirements
| Komponen | Minimum | Rekomendasi |
|----------|---------|-------------|
| Python | 3.11 | 3.12+ |
| RAM | 512 MB | 1 GB |
| Disk | 100 MB + repo size | 1 GB |
| Network | Internet access | Broadband |

### Dependencies
```
google-adk>=1.0.0
python-dotenv>=1.0.0
```

### External Tools
| Tool | Required | Keterangan |
|------|----------|------------|
| `git` | ✅ Ya | Untuk clone repository |
| `gh` | ⚠️ Opsional | GitHub CLI, auto-fallback ke git jika tidak ada |

### Environment Variables
| Variable | Required | Default | Deskripsi |
|----------|----------|---------|-----------|
| `GOOGLE_API_KEY` | ✅ Ya | - | API Key dari Google AI Studio |
| `GIT_ORG` | ❌ Tidak | `Qoin-Digital-Indonesia` | Default GitHub organization |

---

## 🛠️ Setup & Instalasi

### Metode 1: Local Python

```bash
# 1. Clone/masuk ke project
cd /path/to/doa

# 2. Install dependencies
pip install google-adk python-dotenv

# 3. Setup environment
cat > .env << 'EOF'
GOOGLE_API_KEY=your-google-ai-studio-api-key
GIT_ORG=Qoin-Digital-Indonesia
EOF

# 4. Jalankan agent
python agent-git.py <repo_name> [branch/tag]

# Contoh:
python agent-git.py gitops-k8s
python agent-git.py gitops-k8s develop
python agent-git.py crypner-be-digitoken-module v1.2.3
```

### Metode 2: Docker Build

```bash
# 1. Build image
docker build -f Dockerfile.git -t doa-git:latest .

# 2. Jalankan
docker run --rm -it \
  -e GOOGLE_API_KEY=your-api-key \
  -v $(pwd)/workspace:/app/workspace \
  doa-git:latest gitops-k8s develop
```

### Metode 3: Docker One-Liner (Tanpa Build)

```bash
# Clone repository ke folder lokal (mount workspace)
docker run --rm -it \
  -e GOOGLE_API_KEY=your-api-key \
  -e GIT_ORG=Qoin-Digital-Indonesia \
  -v $(pwd)/workspace:/app/workspace \
  --workdir /app/workspace \
  python:3.12-slim \
  bash -c "pip install -q google-adk python-dotenv && apt-get update && apt-get install -y -qq git && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg && chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg && echo 'deb [arch=\$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main' | tee /etc/apt/sources.list.d/github-cli.list > /dev/null && apt-get update && apt-get install -y -qq gh && cp /app/workspace/agent-git.py /tmp/agent-git.py && python /tmp/agent-git.py gitops-k8s develop"
```

> ⚠️ Metode ini install dependencies on-the-fly. Gunakan **Metode 2** (Docker Build) untuk production.

---

## 🐳 Docker Run One-Liner (Recommended)

Cara paling simpel, **dengan pre-built image**:

```bash
docker run --rm -it \
  -e GOOGLE_API_KEY=your-api-key \
  -e GIT_ORG=Qoin-Digital-Indonesia \
  -v $(pwd)/workspace:/app/workspace \
  doa-git:latest <repo_name> [branch/tag]
```

**Contoh penggunaan:**

```bash
# Clone repo 'gitops-k8s' branch 'main'
docker run --rm -it \
  -e GOOGLE_API_KEY=sk-xxxxx \
  -v $(pwd)/workspace:/app/workspace \
  doa-git:latest gitops-k8s

# Clone repo 'crypner-be-digitoken-module' tag 'v1.2.3'
docker run --rm -it \
  -e GOOGLE_API_KEY=sk-xxxxx \
  -v $(pwd)/workspace:/app/workspace \
  doa-git:latest crypner-be-digitoken-module v1.2.3

# Clone dari organisasi lain
docker run --rm -it \
  -e GOOGLE_API_KEY=sk-xxxxx \
  -e GIT_ORG=my-other-org \
  -v $(pwd)/workspace:/app/workspace \
  doa-git:latest my-repo develop
```

---

## 📂 Output

Agent akan menghasilkan:
1. **Repository clone** di folder workspace
2. **Laporan terminal** berisi:
   - Status clone (berhasil/sudah ada)
   - Branch/tag aktif
   - Struktur folder
   - 5 commit terakhir
   - Ringkasan project

---

## 🔧 Troubleshooting

| Error | Solusi |
|-------|--------|
| `GOOGLE_API_KEY tidak ditemukan` | Set `GOOGLE_API_KEY` di `.env` atau environment |
| `gh clone failed` | Pastikan `gh` terinstall atau biarkan fallback ke `git` |
| `Git clone timed out` | Cek koneksi internet, timeout default 120s |
| `429 Rate limit` | Tunggu beberapa saat, Google AI Studio ada quota |
| `403 API Error` | Cek API Key, pastikan sudah benar |
