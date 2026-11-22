# SPDX-License-Identifier: Apache-2.0
SHELL := /bin/bash
.DEFAULT_GOAL := help

COMPOSE := docker compose -f docker-compose.yml --env-file .env
PY := python3

.PHONY: help env up down seed smoke scan-secrets

help:
	@echo "OpenPACS v0.1.0 targets:"
	@echo "  make up            Generate .env (if missing) and start Postgres, Orthanc, and OHIF"
	@echo "  make seed          Idempotently upload the 30-slice synthetic phantom study to Orthanc"
	@echo "  make smoke         Verify Orthanc (/studies) and OHIF (:3000 + /dicom-web) health"
	@echo "  make down          Stop and remove the OpenPACS containers"
	@echo "  make scan-secrets  Run gitleaks secret scan across the repository"

env:
	@$(PY) scripts/gen_env.py

up: env
	$(COMPOSE) up -d --wait --wait-timeout 90
	$(COMPOSE) ps

down:
	@if [ -f .env ]; then \
		$(COMPOSE) down; \
	else \
		docker compose -f docker-compose.yml down; \
	fi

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

scan-secrets:
	gitleaks dir . --config scripts/gitleaks.toml --redact --no-banner --verbose
