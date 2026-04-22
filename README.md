# 🤖 DOA — DevOps AI Agents

> **D**evOps **O**rchestration **A**gents — Koleksi AI Agent berbasis **Google ADK (Agent Development Kit)** + **Gemini** untuk automasi workflow DevOps.

---

## 📖 Deskripsi

Project ini berisi dua AI Agent independen yang masing-masing memiliki tanggung jawab spesifik:

| Agent | File | Fungsi |
|-------|------|--------|
| **Git Manager Agent** | `agent-git.py` | Clone & analisa repository GitHub |
| **CI/CD Generator Agent** | `agent-cicd.py` | Generate `docker-compose.yml`, `Makefile`, `README-CICD.md` |

Kedua agent menggunakan **Google AI Studio (Gemini)** sebagai LLM backend dan memanfaatkan custom tools (Python functions) yang di-wrap otomatis oleh Google ADK.

---

## 🏗️ Arsitektur

```
┌─────────────────────────────────────────────┐
│                 DOA Project                 │
├─────────────────┬───────────────────────────┤
│  agent-git.py   │   agent-cicd.py           │
│  (Git Manager)  │   (CI/CD Generator)       │
├─────────────────┴───────────────────────────┤
│           Google ADK Framework              │
├─────────────────────────────────────────────┤
│         Gemini 2.5 Flash (LLM)              │
└─────────────────────────────────────────────┘
```

---

## 📦 Sub-Agents

### 1. [Git Manager Agent](./README-AGENT-GIT.md)
Clone repository dari organisasi GitHub, analisa struktur project, dan buat laporan.

### 2. [CI/CD Generator Agent](./README-AGENT-CICD.md)
Generate file infrastruktur CI/CD (`docker-compose.yml`, `Makefile`, `README-CICD.md`) berdasarkan Dockerfile dan `cicd/cicd.json`.

---

## ⚡ Quick Start (Docker One-Liner)

### Git Manager Agent
```bash
docker run --rm -it \
  -e GOOGLE_API_KEY=your-api-key \
  -e GIT_ORG=Qoin-Digital-Indonesia \
  -v $(pwd)/workspace:/app/workspace \
  newrahmat/doa-git:latest gitops-k8s develop
```

### CI/CD Generator Agent
```bash
docker run --rm -it \
  -e GOOGLE_API_KEY=your-api-key \
  -v $(pwd)/your-project:/app/workspace/your-project \
  newrahmat/doa-cicd:latest your-project
```

> 📘 Lihat README masing-masing agent untuk detail lengkap.

---

## 🛠️ Manual Setup (Python Virtualenv)

### Prerequisites

| Komponen | Minimum | Keterangan |
|----------|---------|------------|
| Python | 3.11+ | Direkomendasikan 3.12 |
| pip | latest | Sudah include di Python |
| Git | 2.x | Untuk `agent-git.py` |
| gh (GitHub CLI) | opsional | Fallback ke `git clone` jika tidak ada |
| Google API Key | - | [Dapatkan di sini](https://aistudio.google.com/apikey) |

### Step 1 — Clone Project

```bash
git clone https://github.com/newrahmat/doa.git
cd doa
```

### Step 2 — Buat Virtual Environment

```bash
# Buat virtualenv
python3 -m venv venv

# Aktivasi virtualenv
# macOS / Linux:
source venv/bin/activate

# Windows (PowerShell):
# .\venv\Scripts\Activate.ps1

# Windows (CMD):
# venv\Scripts\activate.bat
```

> ⚠️ Pastikan terminal menampilkan `(venv)` di depan prompt sebelum lanjut.

### Step 3 — Install Dependencies

```bash
pip install --upgrade pip
pip install -r requirements.txt
```

<details>
<summary>📦 Isi <code>requirements.txt</code></summary>

```
google-adk>=1.0.0
python-dotenv>=1.0.0
```
</details>

### Step 4 — Setup Environment Variables

```bash
# Copy template
cp .env.example .env

# Edit dan isi API key
nano .env   # atau: vim .env / code .env
```

Isi file `.env`:
```env
GOOGLE_API_KEY=your-google-ai-studio-api-key
GIT_ORG=Qoin-Digital-Indonesia
```

### Step 5 — Jalankan Agent

```bash
# Git Manager Agent — clone & analisa repo
python agent-git.py <repo_name> [branch/tag]
python agent-git.py gitops-k8s develop

# CI/CD Generator Agent — generate docker-compose, Makefile, README
python agent-cicd.py <project-directory>
python agent-cicd.py crypner-be-digitoken-module
```

### Step 6 — Deaktivasi Virtualenv (selesai)

```bash
deactivate
```

---

## 🐳 Docker Build & Release

Menggunakan Makefile untuk build dan push ke DockerHub (`newrahmat`):

```bash
# Login ke DockerHub
make login

# Build semua images
make build

# Push ke DockerHub
make release

# Atau build + release sekaligus
make all
```

| Command | Deskripsi |
|---------|-----------|
| `make build` | Build `newrahmat/doa-git` + `newrahmat/doa-cicd` |
| `make build-git` | Build image git agent saja |
| `make build-cicd` | Build image cicd agent saja |
| `make release` | Push semua ke DockerHub |
| `make all` | Build + Release (full flow) |
| `make clean` | Hapus local images |
| `make help` | Tampilkan semua commands |

---

## 📂 Struktur Project

```
doa/
├── agent-git.py           # Git Manager AI Agent
├── agent-cicd.py          # CI/CD Generator AI Agent
├── Dockerfile.git         # Docker image untuk agent-git
├── Dockerfile.cicd        # Docker image untuk agent-cicd
├── docker-compose.yml     # Compose file kedua agents
├── Makefile               # Build & release automation
├── requirements.txt       # Python dependencies
├── .env.example           # Template environment variables
├── .gitignore             # Git ignore rules
├── README.md              # README utama (file ini)
├── README-AGENT-GIT.md    # PRD & docs agent-git
├── README-AGENT-CICD.md   # PRD & docs agent-cicd
└── workspace/             # Output folder (git-ignored)
```

---

## 📄 License

MIT
