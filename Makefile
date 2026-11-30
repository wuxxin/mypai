# Modern Makefile for MyPAI

SHELL := /usr/bin/env bash
.SHELLFLAGS := -euo pipefail -c
.DEFAULT_GOAL := help

# Virtual environment configuration
VENV ?= .venv
VENV_BIN = $(VENV)/bin
PYTHON = $(if $(wildcard $(VENV_BIN)/python),$(VENV_BIN)/python,python3)
PYTEST = $(if $(wildcard $(VENV_BIN)/pytest),$(VENV_BIN)/pytest,pytest)
RUFF = $(if $(wildcard $(VENV_BIN)/ruff),$(VENV_BIN)/ruff,ruff)
MYPY = $(if $(wildcard $(VENV_BIN)/mypy),$(VENV_BIN)/mypy,mypy)

.PHONY: help buildenv test test-unit test-e2e bridge-test overlay-test bridge-smoke coverage lint format typecheck docs docs-online-build docs-serve docs-clean clean cleanenv all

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
buildenv: ## Provision local virtual environment with uv and install test dependencies
	@echo "==> Creating virtual environment in $(VENV)..."
	@if [ ! -d "$(VENV)" ]; then uv venv $(VENV); fi
	@echo "==> Installing mypai_runtime in editable mode with test and docs dependencies..."
	@uv pip install --python $(VENV_BIN)/python -e ".[test,docs]"
	@echo "==> Environment ready: $(VENV_BIN)/python"

## Testing Targets
test: ## Run complete test suite (unit + e2e)
	@echo "==> Running complete test suite..."
	@PYTHONPATH="src:.:$${PYTHONPATH:-}" $(PYTEST) tests -v

test-unit: ## Run fast unit tests only
	@echo "==> Running unit tests..."
	@PYTHONPATH="src:.:$${PYTHONPATH:-}" $(PYTEST) tests/unit -v

test-e2e: ## Run end-to-end multi-session and protocol integration tests
	@echo "==> Running end-to-end integration tests..."
	@PYTHONPATH="src:.:$${PYTHONPATH:-}" $(PYTEST) tests/e2e -v

bridge-test: ## Run the OmpHooksBridge behavior suite (bun test, hermetic fixtures only)
	@echo "==> Running OmpHooksBridge behavior tests..."
	@bun test omp/agent/extensions/tests/OmpHooksBridge.test.ts

overlay-test: ## Run the LifeOS overlay suites (State signed roster; runs against the live tree)
	@echo "==> Running overlay tests..."
	@bun test src/omp-lifeos-overlay/tests/

bridge-smoke: ## Probe the live LifeOS hooks bridge end-to-end via its audit log (needs omp + registry)
	@echo "==> Running OmpHooksBridge headless probe..."
	@log=$$(mktemp /tmp/bridge-smoke.XXXXXX.jsonl); \
	trap 'rm -f $$log' EXIT; \
	OMP_BRIDGE_LOG=$$log timeout 120 omp --cwd $${LIFEOS_CWD:-$$HOME/agent-private/lifeos} -p --auto-approve "run: echo bridge-test" >/dev/null 2>&1 || true; \
	jq -r '.event // .cc' $$log | sort | uniq -c; \
	for want in bridge_init user_message tool_call Stop SessionEnd; do \
		jq -e --arg w "$$want" 'select((.event // .cc) == $$w)' $$log >/dev/null || { echo "==> FAIL: no $$want in audit log"; exit 1; }; \
	done; \
	jq -e 'select(.event=="bridge_init") | select(.hooks > 0)' $$log >/dev/null || { echo "==> FAIL: bridge_init with zero hooks"; exit 1; }; \
	jq -e 'select((.err == "timeout") or (.ok == false))' $$log >/dev/null && { echo "==> FAIL: hook timeout/failure in audit log"; exit 1; }; \
	echo "==> PASS: full event sequence, non-zero registry, zero hook failures"

coverage: ## Run test suite with line-level code coverage report
	@echo "==> Running test suite with coverage..."
	@PYTHONPATH="src:.:$${PYTHONPATH:-}" $(PYTEST) tests --cov=mypai_runtime --cov-report=term-missing --cov-report=xml

## Linting & Formatting Targets
lint: ## Run ruff linter and format checking across codebase
	@echo "==> Running ruff code quality checks..."
	@$(RUFF) check src/ tests/ bin/
	@echo "==> Running ruff format verification..."
	@$(RUFF) format --check src/ tests/ bin/

format: ## Automatically fix and format all Python code
	@echo "==> Auto-fixing linter findings with ruff..."
	@$(RUFF) check --fix src/ tests/ bin/
	@echo "==> Formatting code with ruff..."
	@$(RUFF) format src/ tests/ bin/

typecheck: ## Run static type analysis with mypy
	@echo "==> Running mypy static type analysis..."
	@PYTHONPATH="src:$${PYTHONPATH:-}" $(MYPY) src/

## Documentation Targets (MkDocs)
docs: buildenv ## Build docs for local file:// browsing
	@echo "==> Building MkDocs site for local usage..."
	@mkdir -p build/docs
	@$(VENV_BIN)/mkdocs build --no-directory-urls -d build/docs -f mkdocs.yml
	@echo "Finished. Browse at file://$(CURDIR)/build/docs/index.html"

docs-online-build: buildenv ## Build docs for HTTP serving
	@echo "==> Building MkDocs site for HTTP serving..."
	@mkdir -p build/docs-online
	@$(VENV_BIN)/mkdocs build -d build/docs-online -f mkdocs.yml
	@echo "Finished. Serve with: $(PYTHON) -m http.server --directory build/docs-online"

docs-serve: buildenv ## Rebuild and serve docs with autoreload
	@$(VENV_BIN)/mkdocs serve -f mkdocs.yml

docs-clean: ## Remove generated MkDocs output
	@rm -rf build/docs build/docs-online

## Pipeline Target
all: format lint typecheck test coverage ## Run complete CI pipeline (format, lint, typecheck, test, coverage)
	@echo "==> All CI checks and tests passed successfully!"

## Cleanup Targets
clean: ## Remove temporary caches, coverage reports, and Python bytecode
	@echo "==> Cleaning caches, build output, and bytecode (project tree only)..."
	@find . \( -name .git -o -path ./submodules -o -path ./scratch \) -prune -o \
	    -type d \( -name __pycache__ -o -name .pytest_cache -o -name .ruff_cache \
	               -o -name .mypy_cache -o -name '*.egg-info' -o -name build -o -name dist \) \
	        -exec rm -rf {} + \
	    -o -type f \( -name '*.py[cod]' -o -name '*$$py.class' \) -print0 2>/dev/null \
	    | xargs -0 -r rm -f
	@rm -f .coverage coverage.xml
	@echo "==> Clean complete."

cleanenv: clean ## Remove virtual environment and all caches
	@echo "==> Removing virtual environment $(VENV)..."
	@rm -rf $(VENV)
	@echo "==> Environment removed."
