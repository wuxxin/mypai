# Modern Makefile for MyPAI

SHELL := /usr/bin/env bash
.SHELLFLAGS := -euo pipefail -c
.DEFAULT_GOAL := help

# Virtual environment configuration
VENV ?= .venv
VENV_BIN = $(VENV)/bin
PYTHON = $(if $(wildcard $(VENV_BIN)/python),$(VENV_BIN)/python,python3)
PYTEST = $(if $(wildcard $(VENV_BIN)/pytest),$(VENV_BIN)/pytest,pytest)
PYTEST_ENV := PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
PYTEST_ASYNC_PLUGINS := -p pytest_asyncio.plugin
PYTEST_XDIST_PLUGINS := $(PYTEST_ASYNC_PLUGINS) -p xdist.plugin
RUFF = $(if $(wildcard $(VENV_BIN)/ruff),$(VENV_BIN)/ruff,ruff)
TY = $(if $(wildcard $(VENV_BIN)/ty),$(VENV_BIN)/ty,ty)
TSC ?= $(if $(wildcard node_modules/.bin/tsc),node_modules/.bin/tsc,tsc)

.PHONY: help buildenv test test-pg web-e2e console-e2e gnome-e2e e2e bridge-test ts-typecheck web-build web-check web-test overlay-test bridge-smoke lint format typecheck docs docs-online-build docs-serve docs-clean clean cleanenv ci all

## Help & Target Reconstruction
help: ## Show this help message and reconstruct all primary targets
	@echo "========================================================================"
	@echo "                   MyPAI Build & Test Matrix            "
	@echo "========================================================================"
	@echo "Usage: make [target]"
	@echo ""
	@echo "Primary Targets:"
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'
	@echo ""
	@echo "Active Runtime Configuration:"
	@echo "  Virtualenv:       $(VENV)"
	@echo "  Python Binary:    $(PYTHON)"
	@echo "  Pytest Binary:    $(PYTEST)"
	@echo "========================================================================"

## Environment Provisioning
buildenv: ## Provision local virtual environment with uv and install test and docs dependencies
	@echo "==> Creating virtual environment in $(VENV)..."
	@if [ ! -d "$(VENV)" ]; then uv venv --system-site-packages $(VENV); fi
	@echo "==> Installing test and docs dependencies..."
	@uv pip install --python $(VENV_BIN)/python -e ".[test,docs]"
	@echo "==> Environment ready: $(VENV_BIN)/python"

## Testing Targets
test: ## Run Python unit test suite in parallel (pytest-xdist, excludes E2E layers)
	@echo "==> Running Python unit test suite..."
	@$(PYTEST_ENV) $(PYTEST) $(PYTEST_XDIST_PLUGINS) -n auto -q tests --ignore=tests/e2e

web-e2e: web-build ## Run Layer 2 Playwright WebKit WebUI E2E suite (axe-core + Half/Full screenshots)
	@echo "==> Running Layer 2 Playwright WebUI E2E suite..."
	@cd tests/e2e/webui && { [ -d node_modules ] && [ ! bun.lock -nt node_modules ] || bun install --frozen-lockfile; }
	@$(PYTEST_ENV) $(PYTEST) $(PYTEST_ASYNC_PLUGINS) -v tests/e2e/webui

console-e2e: web-build ## Run Layer 3 real mypai-console (GTK4 + WebKitGTK 6.0) headless Weston E2E suite
	@echo "==> Running Layer 3 real mypai-console headless Weston E2E suite..."
	@$(PYTEST_ENV) $(PYTEST) $(PYTEST_ASYNC_PLUGINS) -v tests/e2e/console

gnome-e2e: ## Run Layer 4 headless GNOME Shell 51 E2E suite for mypai@mypai (local Arch host)
	@echo "==> Running Layer 4 headless GNOME Shell 51 E2E suite..."
	@$(PYTEST_ENV) $(PYTEST) $(PYTEST_ASYNC_PLUGINS) -v tests/e2e/gnome

e2e: web-e2e console-e2e ## Run full E2E matrix (Layers 2-3 everywhere + Layer 4 when gnome-shell is available)
	@if command -v gnome-shell >/dev/null 2>&1; then \
		$(MAKE) gnome-e2e; \
	else \
		echo "==> Skipping Layer 4 gnome-e2e (gnome-shell not present in this environment)"; \
	fi
	@echo "==> E2E matrix completed successfully!"

test-pg: ## Run isolated Postgres live_db tests against mypai_gateway_test
	@echo "==> Running isolated Postgres live_db tests..."
	@if [ -x tests/test-pg.sh ]; then \
		$(PYTEST_ENV) tests/test-pg.sh $(PYTEST) $(PYTEST_ASYNC_PLUGINS); \
	else \
		echo "tests/test-pg.sh not installed yet"; \
		exit 1; \
	fi

bridge-test: ## Run TypeScript extension & overlay-tool tests (bun test, hermetic fixtures only)
	@echo "==> Running TypeScript test suite (bun test)..."
	@bun test tests/ts/omp-extensions/ tests/ts/omp-lifeos-overlay/overlay-tools.test.ts tests/ts/omp-lifeos-overlay/transcribe.test.ts tests/ts/omp-lifeos-overlay/State.signed.test.ts tests/ts/omp-lifeos-overlay/secret-canary.test.ts tests/ts/omp-lifeos-overlay/eval-runner.test.ts tests/ts/omp-lifeos-overlay/project-persona.test.ts tests/ts/omp-lifeos-overlay/pulse-auth.test.ts tests/ts/omp-lifeos-overlay/mypai-vigil-workflows.test.ts tests/ts/omp-lifeos-overlay/doctor-voice.test.ts tests/ts/omp-lifeos-overlay/transcript-source-inference.test.ts

ts-typecheck: ## Run TypeScript compiler type checks (tsc --noEmit)
	@echo "==> Running TypeScript type checks..."
	@$(TSC) --noEmit

web-build: ## Install frozen deps (when missing/stale) and build Svelte 5 + Tailwind v4 SPA into src/webui/dist
	@echo "==> Building Svelte 5 SPA (src/webui/)..."
	@cd src/webui && { [ -d node_modules ] && [ ! bun.lock -nt node_modules ] || bun install --frozen-lockfile; } && bun run build

web-check: ## Run svelte-check + production Vite build check for src/webui/
	@echo "==> Type-checking & building Svelte 5 SPA (src/webui/)..."
	@cd src/webui && { [ -d node_modules ] && [ ! bun.lock -nt node_modules ] || bun install --frozen-lockfile; } && bun run check && bun run build

web-test: ## Run Svelte 5 SPA unit tests (bun test)
	@echo "==> Running Svelte 5 SPA unit tests..."
	@cd src/webui && bun run test

overlay-test: ## Run the LifeOS overlay suites (State signed roster; runs against the live tree)
	@echo "==> Running overlay tests..."
	@bun test tests/ts/omp-lifeos-overlay/

bridge-smoke: ## Probe the live LifeOS hooks bridge end-to-end via its audit log (needs omp + registry)
	@echo "==> Running OmpHooksBridge headless probe..."
	@mkdir -p scratch; \
	log=$$(mktemp "$$PWD/scratch/bridge-smoke.XXXXXX.jsonl"); \
	trap 'rm -f $$log' EXIT; \
	OMP_BRIDGE_LOG=$$log timeout 120 omp --cwd $${LIFEOS_CWD:-$$HOME/agent-private/lifeos} -p --auto-approve "run: echo bridge-test" >/dev/null 2>&1 || true; \
	jq -r '.event // .cc' $$log | sort | uniq -c; \
	for want in bridge_init user_message tool_call Stop SessionEnd; do \
		jq -e --arg w "$$want" 'select((.event // .cc) == $$w)' $$log >/dev/null || { echo "==> FAIL: no $$want in audit log"; exit 1; }; \
	done; \
	jq -e 'select(.event=="bridge_init") | select(.hooks > 0)' $$log >/dev/null || { echo "==> FAIL: bridge_init with zero hooks"; exit 1; }; \
	jq -e 'select((.err == "timeout") or (.ok == false))' $$log >/dev/null && { echo "==> FAIL: hook timeout/failure in audit log"; exit 1; }; \
	echo "==> PASS: full event sequence, non-zero registry, zero hook failures"

## Linting & Formatting Targets
lint: ## Run ruff linter and format checking across codebase
	@echo "==> Running ruff code quality checks..."
	@$(RUFF) check bin/ src/mypai/ tests/
	@echo "==> Running ruff format verification..."
	@$(RUFF) format --check bin/ src/mypai/ tests/

format: ## Automatically fix and format all Python code
	@echo "==> Auto-fixing linter findings with ruff..."
	@$(RUFF) check --fix bin/ src/mypai/ tests/
	@echo "==> Formatting code with ruff..."
	@$(RUFF) format bin/ src/mypai/ tests/

typecheck: ## Run ty type checker across codebase
	@echo "==> Running ty type checks..."
	@PYTHONPATH= $(TY) check $(if $(wildcard $(VENV_BIN)/python),--python $(VENV),) bin/ src/mypai/ tests/

## Documentation Targets (MkDocs)
docs: ## Verify Mermaid <=9-block & link gate, then build docs strictly for local file:// browsing
	@if [ ! -x "$(VENV_BIN)/mkdocs" ] || [ ! -x "$(VENV_BIN)/pytest" ]; then $(MAKE) buildenv; fi
	@echo "==> Running Mermaid <=9-block & internal link gate..."
	@$(PYTEST_ENV) $(VENV_BIN)/pytest $(PYTEST_ASYNC_PLUGINS) tests/contracts/test_docs_mermaid.py -q
	@echo "==> Building MkDocs site strictly for local usage..."
	@mkdir -p build/docs
	@NO_MKDOCS_2_WARNING=1 $(VENV_BIN)/mkdocs build --strict --no-directory-urls -d build/docs -f mkdocs.yml
	@echo "Finished. Browse at file://$(CURDIR)/build/docs/index.html"

docs-online-build: ## Verify Mermaid <=9-block & link gate, then build docs strictly for HTTP serving
	@if [ ! -x "$(VENV_BIN)/mkdocs" ] || [ ! -x "$(VENV_BIN)/pytest" ]; then $(MAKE) buildenv; fi
	@echo "==> Running Mermaid <=9-block & internal link gate..."
	@$(PYTEST_ENV) $(VENV_BIN)/pytest $(PYTEST_ASYNC_PLUGINS) tests/contracts/test_docs_mermaid.py -q
	@echo "==> Building MkDocs site strictly for HTTP serving..."
	@mkdir -p build/docs-online
	@NO_MKDOCS_2_WARNING=1 $(VENV_BIN)/mkdocs build --strict -d build/docs-online -f mkdocs.yml
	@echo "Finished. Serve with: $(VENV_BIN)/python -m http.server --directory build/docs-online"

docs-serve: ## Rebuild and serve docs with autoreload
	@if [ ! -x "$(VENV_BIN)/mkdocs" ]; then $(MAKE) buildenv; fi
	@NO_MKDOCS_2_WARNING=1 $(VENV_BIN)/mkdocs serve -f mkdocs.yml

docs-clean: ## Remove generated MkDocs output
	@rm -rf build/docs build/docs-online

## Pipeline Targets
ci: lint typecheck ts-typecheck web-check web-test test bridge-test ## Run non-mutating CI pipeline (lint, typecheck, ts-typecheck, web-check, web-test, test, bridge-test)
	@echo "==> All CI checks and tests passed successfully!"

all: format lint typecheck ts-typecheck web-check web-test test bridge-test ## Run complete CI pipeline (format, lint, typecheck, ts-typecheck, web-check, web-test, test, bridge-test)
	@echo "==> All CI checks and tests passed successfully!"

## Cleanup Targets
clean: ## Remove temporary caches, coverage reports, and Python bytecode
	@echo "==> Cleaning caches, build output, and bytecode (project tree only)..."
	@find . \( -name .git -o -path ./submodules -o -path ./scratch \) -prune -o \
	    -type d \( -name __pycache__ -o -name .pytest_cache -o -name .ruff_cache \
	               -o -name '*.egg-info' -o -name build -o -name dist \) \
	        -exec rm -rf {} + \
	    -o -type f \( -name '*.py[cod]' -o -name '*$$py.class' \) -print0 2>/dev/null \
	    | xargs -0 -r rm -f
	@rm -f .coverage coverage.xml
	@echo "==> Clean complete."

cleanenv: clean ## Remove virtual environment and all caches
	@echo "==> Removing virtual environment $(VENV)..."
	@rm -rf $(VENV)
	@echo "==> Environment removed."
