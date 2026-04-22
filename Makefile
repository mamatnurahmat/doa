# ============================================================
# DOA - DevOps AI Agents
# Makefile untuk Build & Release ke DockerHub
# Org: newrahmat
# ============================================================

ORG_REGISTRY := newrahmat
IMAGE_DOA    := doa-agents
IMAGE_TAG    := $(shell git describe --tags --exact-match 2>/dev/null || git rev-parse --short HEAD 2>/dev/null || echo "latest")

.PHONY: help build build-doa release release-doa login all clean

# ──────────────────────────────────────────────
# Default target
# ──────────────────────────────────────────────
help: ## Show this help
	@echo ""
	@echo "  🤖 DOA — DevOps AI Agents"
	@echo "  ORG: $(ORG_REGISTRY) | TAG: $(IMAGE_TAG)"
	@echo ""
	@echo "  Images:"
	@echo "    $(ORG_REGISTRY)/$(IMAGE_DOA):$(IMAGE_TAG)"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'
	@echo ""

# ──────────────────────────────────────────────
# Build
# ──────────────────────────────────────────────
build: build-doa ## Build semua images

build-doa: ## Build image doa-git
	@echo "🔨 Building $(ORG_REGISTRY)/$(IMAGE_DOA):$(IMAGE_TAG)..."
	docker build -f Dockerfile -t $(ORG_REGISTRY)/$(IMAGE_DOA):$(IMAGE_TAG) -t $(ORG_REGISTRY)/$(IMAGE_DOA):latest .
	@echo "✅ Build $(IMAGE_DOA) selesai"


# ──────────────────────────────────────────────
# Release (Push ke DockerHub)
# ──────────────────────────────────────────────
release: release-doa ## Push semua images ke DockerHub

release-doa: ## Push doa-git ke DockerHub
	@echo "🚀 Pushing $(ORG_REGISTRY)/$(IMAGE_DOA):$(IMAGE_TAG)..."
	docker push $(ORG_REGISTRY)/$(IMAGE_DOA):$(IMAGE_TAG)
	docker push $(ORG_REGISTRY)/$(IMAGE_DOA):latest
	@echo "✅ Push $(IMAGE_DOA) selesai"

# ──────────────────────────────────────────────
# Full Flow: Build + Release
# ──────────────────────────────────────────────
all: build release ## Build + Release semua images

# ──────────────────────────────────────────────
# Utilities
# ──────────────────────────────────────────────
login: ## Login ke DockerHub
	docker login

clean: ## Remove local images
	@echo "🧹 Removing local images..."
	-docker rmi $(ORG_REGISTRY)/$(IMAGE_DOA):$(IMAGE_TAG) 2>/dev/null
	-docker rmi $(ORG_REGISTRY)/$(IMAGE_DOA):latest 2>/dev/null
	@echo "✅ Cleanup selesai"
