.PHONY: help install lint typecheck test test-js eval fuzz bench synth cfn-lint bundle sale-check demo-offline preview demo-data dashboard aws aws-access aws-wait aws-upgrade aws-smoke up down all

PY ?= .venv/bin/python

.DEFAULT_GOAL := help

help:
	@echo "Bug Time Machine"
	@echo ""
	@echo "  Try it (no AWS):"
	@echo "    make install        set up .venv (Python 3.12+)"
	@echo "    make demo-offline   three planted bugs: capture, replay 500, patch, replay 200"
	@echo "    make sale-check     compare 100 holiday receipts per build, a changed tax calculation and boundary cases"
	@echo "    make preview        the dashboard on recorded data (prints its URL)"
	@echo ""
	@echo "  On AWS:"
	@echo "    make bedrock-probe  test inference, embeddings and retrieval on the deployed stack"
	@echo "    make aws            deploy and smoke-test the stack (see README: Deploy)"
	@echo "    make up             demo service on :8000, wired to the API"
	@echo "    make dashboard      open the dashboard, already connected"
	@echo "    make aws-access     what Bedrock access is still pending (read-only)"
	@echo ""
	@echo "  Checks:"
	@echo "    make all            lint, types, tests (Python + JS), cfn-lint"
	@echo "    make fuzz           10,000-case PII fuzzing"

install:
	@if command -v uv >/dev/null 2>&1; then \
		uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]"; \
	else \
		PYBIN=$$(for c in python3.12 python3.13 python3.14 python3; do \
			command -v $$c >/dev/null 2>&1 && $$c -c 'import sys; sys.exit(sys.version_info < (3, 12))' && echo $$c && break; \
		done); \
		if [ -z "$$PYBIN" ]; then echo "Python 3.12+ is required (or install uv: https://docs.astral.sh/uv/)"; exit 1; fi; \
		$$PYBIN -m venv .venv && .venv/bin/pip install -e ".[dev]"; \
	fi

lint:
	.venv/bin/ruff check . && .venv/bin/ruff format --check .

typecheck:
	.venv/bin/mypy shared lambdas cli/btm_cli infra/btm_infra infra/app.py scripts

test:
	.venv/bin/pytest -q

test-js:
	node --test tests/js/*.test.mjs

eval:
	.venv/bin/pytest -m aws tests/eval -s

fuzz:
	BTM_FUZZ_EXAMPLES=10000 BTM_FUZZ_RANDOM=1 .venv/bin/pytest -q tests/unit/test_scrubber_fuzz.py

bench:
	$(PY) scripts/bench_capture.py

synth:
	CDK_DEFAULT_ACCOUNT=$${CDK_DEFAULT_ACCOUNT:-111111111111} CDK_DEFAULT_REGION=ap-southeast-2 \
	PATH="$(CURDIR)/.venv/bin:$$PATH" cdk synth --app "python3 infra/app.py" -q

cfn-lint: synth
	.venv/bin/cfn-lint -i W3005 -- cdk.out/BtmStack.template.json cdk.out/BtmDemoSite.template.json

bundle:
	$(PY) scripts/build_lambdas.py

sale-check:
	scripts/offline_demo.sh --sale-check

demo-offline:
	scripts/offline_demo.sh

preview:
	$(PY) scripts/dashboard_preview.py

demo-data:
	$(PY) scripts/build_demo_data.py

dashboard:
	.venv/bin/btm dashboard

aws:
	$(PY) scripts/btm_aws.py all

aws-access:
	$(PY) scripts/btm_aws.py access

aws-wait:
	$(PY) scripts/btm_aws.py wait

aws-upgrade:
	$(PY) scripts/btm_aws.py upgrade

aws-smoke:
	$(PY) scripts/btm_aws.py smoke

up:
	.venv/bin/btm up

down:
	.venv/bin/btm down

all: lint typecheck test test-js cfn-lint

.PHONY: bedrock-probe
bedrock-probe:
	$(PY) scripts/bedrock_probe.py
