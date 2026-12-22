# TachyonPulse developer tasks (GNU make on Linux, macOS, or Windows).
ifeq ($(OS),Windows_NT)
VENV_PYTHON := .venv/Scripts/python.exe
else
VENV_PYTHON := .venv/bin/python
endif

ifeq ($(wildcard $(VENV_PYTHON)),)
PYTHON := python
else
PYTHON := $(VENV_PYTHON)
endif

.PHONY: help demo smoke test lint ui-test ui-build check

help:
	@echo "make demo      - run the end-to-end smoke test and open the report"
	@echo "make smoke     - run the end-to-end smoke test without opening a browser"
	@echo "make test      - run the Python test suite"
	@echo "make lint      - run ruff"
	@echo "make ui-test   - run the dashboard unit tests"
	@echo "make ui-build  - build the production dashboard bundle"
	@echo "make check     - lint + Python tests + UI tests"

demo:
	$(PYTHON) scripts/smoke.py

smoke:
	$(PYTHON) scripts/smoke.py --no-open

test:
	$(PYTHON) -m pytest

lint:
	$(PYTHON) -m ruff check .

ui-test:
	cd pulse/ui && npm test

ui-build:
	cd pulse/ui && npm run build

check: lint test ui-test
