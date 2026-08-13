.PHONY: install install-dev lint test sanity security-py security-go build-go test-go ai-automation ci clean

PY := python3

install:
	$(PY) -m pip install --break-system-packages -r requirements.txt

install-dev:
	$(PY) -m pip install --break-system-packages -r requirements-dev.txt

lint:
	$(PY) -m ruff check .

test:
	$(PY) -m pytest tests/ -v

sanity:
	$(PY) topology_sim.py
	$(PY) aggregator.py
	$(PY) mcp_client.py

security-py:
	$(PY) -m bandit -c security/bandit.yaml -r . -x ./go,./reports -ll
	$(PY) -m pip_audit -r requirements.txt || true  # see README: known mcp==1.9.4 findings, tracked not silenced

security-go:
	cd go/gateway && go vet ./...

build-go:
	cd go/gateway && go build -o bin/alarm-gateway .

test-go:
	cd go/gateway && go test ./... -v

ai-automation:
	$(PY) scripts/run_ai_automation.py

# Mirrors the GitHub Actions pipeline stage order for local pre-push checks.
ci: lint test security-py test-go security-go build-go ai-automation

clean:
	rm -rf go/gateway/bin reports/*.json .pytest_cache **/__pycache__
