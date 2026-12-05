.PHONY: up build-rust test-backend test-frontend backup-db lint

ROOT_DIR := $(CURDIR)
VENV_DIR ?= $(ROOT_DIR)/backend/.venv
VENV_BIN := $(VENV_DIR)/bin
PYTHON := $(VENV_BIN)/python
PYTEST := $(VENV_BIN)/pytest
RUFF := $(VENV_BIN)/ruff
MATURIN := $(VENV_BIN)/maturin

up:
	./run.sh

build-rust:
	@unset PYTHONPATH && PYTHONDONTWRITEBYTECODE=1 \
	cd $(ROOT_DIR)/backend/crates/finengine-core && \
	if [ -x "$(MATURIN)" ]; then \
		"$(MATURIN)" develop --release; \
	else \
		VIRTUAL_ENV="$(VENV_DIR)" maturin develop --release; \
	fi

test-backend:
	@unset PYTHONPATH && PYTHONDONTWRITEBYTECODE=1 \
	cd $(ROOT_DIR)/backend && "$(PYTHON)" -m pytest -q

test-frontend:
	@cd $(ROOT_DIR)/frontend && bun run test:run

backup-db:
	@unset PYTHONPATH && PYTHONDONTWRITEBYTECODE=1 \
	cd $(ROOT_DIR)/backend && "$(PYTHON)" -m app.services.sqlite_backup_service

lint:
	@unset PYTHONPATH && PYTHONDONTWRITEBYTECODE=1 \
	"$(PYTHON)" -m ruff check --select E9,F,W $(ROOT_DIR)/backend/app $(ROOT_DIR)/backend/tests
