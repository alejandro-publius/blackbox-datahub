# BlackBox — Autonomous Data Incident Response
UV := uv run --frozen

.PHONY: judge-check setup demo-reset demo-healthy build test baselines datahub-up datahub-setup ingest api frontend demo-run evals e2e

setup:
	uv sync --frozen
	cd frontend && npm ci

## -- demo data stack ---------------------------------------------------------

.PHONY: restore-demo-transform
restore-demo-transform:
	$(UV) python -c "from blackbox.repair import restore_demo_transform; from blackbox.store import store; restore_demo_transform(store)"

demo-reset: restore-demo-transform
	$(UV) python pipeline/generate_sources.py --mode incident
	$(UV) python pipeline/run.py
	$(UV) python -c "from blackbox.store import store; store.clear_all()"

demo-healthy: restore-demo-transform
	$(UV) python pipeline/generate_sources.py --mode healthy
	$(UV) python pipeline/run.py

build:
	$(UV) python pipeline/run.py

test:
	$(UV) pytest pipeline/invariants -v

baselines:
	$(UV) python pipeline/make_baselines.py

## -- DataHub -----------------------------------------------------------------

datahub-up:
	@if [ -z "$$DOCKER_HOST" ] && [ -S "$$HOME/.colima/default/docker.sock" ]; then \
		export DOCKER_HOST="unix://$$HOME/.colima/default/docker.sock"; \
	fi; \
	datahub docker quickstart --version v1.7.0

# Mints a PAT, writes it to .env, ingests the pipeline metadata, verifies round-trip.
datahub-setup:
	bash scripts/setup_datahub.sh

ingest:
	$(UV) python -m blackbox.datahub.ingest

## -- services ----------------------------------------------------------------

api:
	$(UV) uvicorn blackbox.api:app --port 8400 --app-dir backend

frontend:
	cd frontend && npm run dev -- --hostname 127.0.0.1

# Start both services (Ctrl-C stops both). For the demo, run `make demo-reset` first.
demo-run:
	@trap 'kill 0' INT TERM; \
	$(UV) uvicorn blackbox.api:app --port 8400 --app-dir backend & \
	(cd frontend && npm run dev -- --hostname 127.0.0.1) & \
	wait

## -- verification -------------------------------------------------------------

# Deterministic, keyless proof path for judges — same evidence CI runs.
# No Anthropic key, no live DataHub, no remote. Uses a temporary fixture.
judge-check:
	bash scripts/judge_check.sh

evals:
	$(UV) python -m evals.run_evals

e2e:
	cd frontend && NEXT_PUBLIC_BLACKBOX_API_URL=http://127.0.0.1:8400 NEXT_TELEMETRY_DISABLED=1 npm run build
	$(UV) pytest tests/e2e_review.py
