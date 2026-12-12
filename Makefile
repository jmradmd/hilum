# SPDX-License-Identifier: Apache-2.0
SHELL := /bin/bash
.DEFAULT_GOAL := help

COMPOSE := docker compose -f docker-compose.yml --env-file .env
COMPOSE_V2 := docker compose -f docker-compose.yml -f docker-compose.v2.yml --env-file .env
COMPOSE_PROFILE ?= --profile wave2
PY := $(shell if [ -x .venv/bin/python ]; then echo .venv/bin/python; elif [ -x ../hilum/.venv/bin/python ]; then echo ../hilum/.venv/bin/python; else echo python3; fi)

.PHONY: help env up up-v2 down fetch-assets seed smoke smoke-v2 preflight siim-reseed siim-check install-hooks test-unit test-js test-golden-path ui-lint check-clinical-strings check-anti-stub check-dist scan-secrets check-gates

help:
	@echo "Stack:   env, up (v0.1), up-v2 (staging), down, smoke, smoke-v2, preflight"
	@echo "Data:    fetch-assets, seed, siim-reseed, siim-check"
	@echo "Checks:  install-hooks, test-unit, test-js, test-golden-path, ui-lint, check-clinical-strings, check-anti-stub, check-dist, scan-secrets, check-gates"

env:
	@$(PY) scripts/gen_env.py

up: env
	$(COMPOSE) up -d --wait --wait-timeout 90
	$(COMPOSE) ps

up-v2: env
	$(COMPOSE_V2) $(COMPOSE_PROFILE) $(COMPOSE_FLAGS) up -d --wait --wait-timeout 180 $(filter-out --profile wave2,$(COMPOSE_ARGS))

down:
	@if [ -f .env ]; then \
		$(COMPOSE_V2) --profile wave2 down --remove-orphans; \
	else \
		POSTGRES_PASSWORD=unused ORTHANC_ADMIN_PASSWORD=unused ORTHANC_DB_PASSWORD=unused HILUM_DB_PASSWORD=unused \
		docker compose -f docker-compose.yml -f docker-compose.v2.yml --profile wave2 down --remove-orphans; \
	fi

fetch-assets:
	$(PY) scripts/fetch_assets.py

seed:
	@$(PY) scripts/seed_sample.py

smoke:
	@$(PY) -c 'import base64, json, sys, urllib.request as u; from pathlib import Path; \
		env = dict(line.split("=", 1) for line in Path(".env").read_text().splitlines() if line.strip() and not line.strip().startswith("#") and "=" in line); \
		host = env.get("OPENPACS_BIND", "127.0.0.1"); host = "127.0.0.1" if host == "0.0.0.0" else host; \
		op = env.get("ORTHANC_HTTP_PORT", "8042"); vp = env.get("VIEWER_PORT", "3000"); \
		pw = env["ORTHANC_ADMIN_PASSWORD"].strip(); \
		auth = "Basic " + base64.b64encode(("admin:" + pw).encode()).decode(); \
		r1 = u.Request(f"http://{host}:{op}/studies", headers={"Authorization": auth}); \
		studies = json.loads(u.urlopen(r1, timeout=10).read().decode()); \
		assert isinstance(studies, list) and len(studies) >= 1, f"Expected >=1 study in Orthanc, got {studies}"; \
		r2 = u.urlopen(f"http://{host}:{vp}/", timeout=10); \
		assert r2.status == 200, f"Viewer root returned {r2.status}"; \
		r3 = u.urlopen(f"http://{host}:{vp}/app-config.js", timeout=10); \
		cfg = r3.read().decode(); \
		assert r3.status == 200 and "OpenPACS" in cfg and "investigationalUseDialog" in cfg, "Viewer app-config.js mismatch"; \
		assert "no-store" in (r3.headers.get("Cache-Control") or ""), "Missing no-store on /app-config.js"; \
		r4 = u.urlopen(f"http://{host}:{vp}/dicom-web/studies", timeout=10); \
		qido = json.loads(r4.read().decode()); \
		assert r4.status == 200 and isinstance(qido, list) and len(qido) >= 1, f"DICOMweb QIDO failed: {qido}"; \
		print(f"SMOKE PASS: Orthanc studies={len(studies)}, OHIF :{vp} HTTP {r2.status}, DICOMweb studies={len(qido)}")'

smoke-v2: smoke
	@$(PY) scripts/probe_staging_wiring.py

preflight:
	@$(PY) scripts/preflight_stage.py --expect-mode "$${DEMO_MODE:-live}"

siim-reseed siim-check:
	@if [ -f scripts/siim_reseed.py ]; then \
		$(PY) scripts/siim_reseed.py $(if $(filter siim-check,$@),--check); \
	else echo "SIIM reseed tooling arrives in Wave 2."; fi

install-hooks:
	$(PY) scripts/install_hooks.py

test-unit:
	$(PY) -m pytest -q -rs -m "not live"

test-js:
	npm --prefix openpacs/extension run typecheck
	npm --prefix openpacs/extension test
	npm --prefix apps/clinician run build
	npm --prefix apps/clinician test
	npm --prefix apps/patient run build
	npm --prefix apps/patient test
	npm --prefix hilum/sdk/ts run build
	npm --prefix hilum/sdk/ts test

test-golden-path:
	$(PY) -m pytest -q -rs tests/pytest
	npm --prefix tests/e2e test

ui-lint:
	node scripts/ui-lint.mjs

check-clinical-strings:
	$(PY) config/generate_clinical_strings.py --check

check-anti-stub:
	$(PY) scripts/check_anti_stub.py --paths hilum openpacs apps integrations scripts config tests packages --check-skips --check-openapi

check-dist:
	@if node -e 'const p=require("./openpacs/extension/package.json"); process.exit(p.scripts && p.scripts["check:dist"] ? 0 : 1)'; then \
		npm --prefix openpacs/extension run check:dist; \
	else \
		test -s openpacs/viewer/dist/extension.js && test -s openpacs/viewer/dist/mode.js; \
	fi

scan-secrets:
	gitleaks git --config scripts/gitleaks.toml --redact --no-banner && gitleaks dir . --config scripts/gitleaks.toml --redact --no-banner

check-gates: ui-lint check-clinical-strings check-anti-stub check-dist test-js test-unit scan-secrets
