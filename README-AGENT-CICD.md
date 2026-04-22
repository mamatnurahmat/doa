# ⚙️ CI/CD Generator AI Agent

> AI Agent untuk **generate** file infrastruktur CI/CD (`docker-compose.yml`, `Makefile`, `README-CICD.md`) berdasarkan analisa **Dockerfile** dan **cicd/cicd.json** dari project target.

---

## 📖 Deskripsi (PRD)

### Problem Statement
Setiap project baru membutuhkan file CI/CD standar (docker-compose, Makefile, README) yang konsisten dengan konvensi organisasi. Proses manual ini repetitif, error-prone, dan tidak scalable.

### Solution
**CI/CD Generator Agent** membaca metadata project (`cicd/cicd.json` dan `Dockerfile`), lalu men-generate **3 file** CI/CD secara otomatis:

1. **`docker-compose.yml`** — Build config dengan ARG dinamis dari Dockerfile
2. **`Makefile`** — Automation targets (build, release, deploy per environment)
3. **`README-CICD.md`** — Dokumentasi setup & deployment

### Key Features
| Feature | Deskripsi |
|---------|-----------|
| **Auto ARG Detection** | Parse Dockerfile, deteksi semua `ARG` declaration |
| **Template-Based Generation** | Gunakan template standar organisasi |
| **Smart Naming** | Jika file asli sudah ada, output ke `*-generated` |
| **Dynamic Build Args** | ARG di docker-compose otomatis match dengan Dockerfile |
| **Multi-Environment Support** | Makefile mendukung staging & production |
| **3-File Output** | Selalu generate docker-compose + Makefile + README |

### Tools yang Digunakan
| Tool | Fungsi |
|------|--------|
| `read_file` | Baca `cicd/cicd.json` dan file lainnya |
| `write_file` | Tulis output file ke disk |
| `list_directory` | List isi folder project |
| `parse_dockerfile_args` | Ekstrak semua `ARG` dari Dockerfile |
| `get_docker_compose_template` | Ambil template docker-compose standar |
| `get_makefile_template` | Ambil template Makefile standar |

### Workflow Agent
```
cicd/cicd.json ──┐
                 ├──► Agent ──► docker-compose.yml
Dockerfile ──────┘              Makefile
                                README-CICD.md
```

### Format `cicd/cicd.json`
Project target harus memiliki file `cicd/cicd.json` dengan format:
```json
{
  "IMAGE": "nama-image",
  "PORT": "8080",
  "ENV": "production"
}
```

---

## 📋 Requirements

### System Requirements
| Komponen | Minimum | Rekomendasi |
|----------|---------|-------------|
| Python | 3.11 | 3.12+ |
| RAM | 512 MB | 1 GB |
| Disk | 100 MB | 500 MB |
| Network | Internet access | Broadband |

### Dependencies
```
google-adk>=1.0.0
python-dotenv>=1.0.0
```

### Environment Variables
| Variable | Required | Default | Deskripsi |
|----------|----------|---------|-----------|
| `GOOGLE_API_KEY` | ✅ Ya | - | API Key dari Google AI Studio |

### Project Target Requirements
Project yang akan di-generate CI/CD-nya **harus memiliki**:

| File | Required | Deskripsi |
|------|----------|-----------|
| `Dockerfile` | ✅ Ya | Dockerfile project |
| `cicd/cicd.json` | ✅ Ya | Metadata CI/CD (IMAGE, PORT, dll) |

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
EOF

# 4. Pastikan project target ada (dengan Dockerfile dan cicd/cicd.json)
ls your-project/Dockerfile
ls your-project/cicd/cicd.json

# 5. Jalankan agent
python agent-cicd.py <project-directory>

# Contoh:
python agent-cicd.py crypner-be-digitoken-module
```

### Metode 2: Docker Build

```bash
# 1. Build image
docker build -f Dockerfile.cicd -t doa-cicd:latest .

# 2. Jalankan (mount project target ke container)
docker run --rm -it \
  -e GOOGLE_API_KEY=your-api-key \
  -v $(pwd)/your-project:/app/workspace/your-project \
  doa-cicd:latest your-project
```

### Metode 3: Docker One-Liner (Tanpa Build)

```bash
docker run --rm -it \
  -e GOOGLE_API_KEY=your-api-key \
  -v $(pwd)/your-project:/app/workspace/your-project \
  -v $(pwd)/agent-cicd.py:/app/agent-cicd.py \
  --workdir /app/workspace \
  python:3.12-slim \
  bash -c "pip install -q google-adk python-dotenv && python /app/agent-cicd.py your-project"
```

---

## 🐳 Docker Run One-Liner (Recommended)

Cara paling simpel, **dengan pre-built image**:

```bash
docker run --rm -it \
  -e GOOGLE_API_KEY=your-api-key \
  -v $(pwd)/your-project:/app/workspace/your-project \
  doa-cicd:latest <project-directory>
```

**Contoh penggunaan:**

```bash
# Generate CI/CD untuk project 'crypner-be-digitoken-module'
docker run --rm -it \
  -e GOOGLE_API_KEY=sk-xxxxx \
  -v $(pwd)/crypner-be-digitoken-module:/app/workspace/crypner-be-digitoken-module \
  doa-cicd:latest crypner-be-digitoken-module

# Generate CI/CD untuk project 'my-api-service'
docker run --rm -it \
  -e GOOGLE_API_KEY=sk-xxxxx \
  -v $(pwd)/my-api-service:/app/workspace/my-api-service \
  doa-cicd:latest my-api-service
```

---

## 📂 Output

Agent akan menghasilkan **3 file** di dalam folder project target:

| File | Deskripsi |
|------|-----------|
| `docker-compose.yml` (atau `-generated.yml`) | Docker Compose config dengan build args |
| `Makefile` (atau `-generated`) | Build, release, deploy automation |
| `README-CICD.md` | Panduan CI/CD setup & deployment |

> 📝 Jika file asli (`docker-compose.yml` / `Makefile`) sudah ada, agent akan menulis ke versi `-generated` agar tidak menimpa file existing.

### Contoh Output: docker-compose.yml
```yaml
services:
  crypner-be-digitoken-module:
    build:
      context: .
      dockerfile: Dockerfile
      platforms:
        - linux/amd64
      args:
        - BUILD_ENV=${BUILD_ENV:-production}
        - NODE_VERSION=${NODE_VERSION:-18}
    image: ${ORG_REGISTRY}/crypner-be-digitoken-module:${IMAGE_TAG:-local}
    ports:
      - "${PORT:-8080}:8080"
    environment:
      - NODE_ENV=${NODE_ENV:-production}
```

### Contoh Output: Makefile
```makefile
ORG_REGISTRY=loyaltolpi
IMAGE_NAME=crypner-be-digitoken-module
IMAGE_TAG=$(shell git describe --tags --exact-match 2>/dev/null || git rev-parse --short HEAD)
ENV?=staging

.PHONY: staging production build release deploy
staging:
	@$(MAKE) build ENV=staging
	@$(MAKE) release ENV=staging
	@$(MAKE) deploy ENV=staging
# ... (full targets)
```

---

## 🔧 Troubleshooting

| Error | Solusi |
|-------|--------|
| `GOOGLE_API_KEY tidak ditemukan` | Set `GOOGLE_API_KEY` di `.env` atau environment |
| `Direktori tidak ditemukan` | Pastikan path project target benar |
| `Dockerfile tidak ditemukan` | Project target harus punya `Dockerfile` |
| `cicd.json tidak ditemukan` | Buat `cicd/cicd.json` di project target |
| `429 Rate limit` | Tunggu beberapa saat, Google AI Studio ada quota |
| `Agent belum membuat semua file` | Agent akan otomatis retry sampai 3x |
