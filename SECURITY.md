# Security

## Automated scanning (DevSecOps pipeline)

Every push and PR to `main` runs, via `.github/workflows/ci.yml`:

| Check | Tool | Scope | Gate |
|---|---|---|---|
| Python SAST | [Bandit](security/bandit.yaml) | all Python source | fails build on medium+ severity |
| Python dependency vulnerabilities | pip-audit | `requirements.txt` | reports (see *Known findings* below); does not block |
| Secret scanning | [Gitleaks](security/gitleaks.toml) | full git history on push | fails build on any match |
| Go SAST | gosec | `go/gateway` | uploaded as SARIF to GitHub code scanning |
| Go static analysis | `go vet` | `go/gateway` | fails build on any finding |
| Dependency update automation | Dependabot | pip, Go modules, GitHub Actions | weekly PRs |

Run the same checks locally before pushing:

```bash
make security-py
make security-go
```

## Known findings (tracked, not hidden)

- **`mcp==1.9.4` has known CVEs** (surfaced by `pip-audit`) with fixes
  available in later releases. It is pinned deliberately per the
  project's original README because the RCA pipeline was built and
  tested end-to-end against this exact version, and an untested version
  bump risks silently breaking the MCP stdio protocol handshake the whole
  system depends on. This is a genuine open item, not a false positive —
  bumping the pin and re-running the full eval/test suite is the tracked
  follow-up, not something to do reflexively in a CI config change.
- **Bandit reports low-severity `B311`** (non-cryptographic `random`) in
  `topology_sim.py` and `scripts/run_ai_automation.py`. This is correct:
  `random` is used only to seed synthetic digital-twin data and pick a
  demo scenario, never for anything security- or cryptography-relevant.
  The CI gate (`bandit -ll`) is intentionally set to fail on medium+
  severity so this expected low-severity noise doesn't mask real findings.

## Reporting a vulnerability

This is a research/demo project, not a production system handling real
telecom infrastructure or customer data. If you find a security issue in
the code itself (not the synthetic data it generates), please open a
GitHub issue describing it.
