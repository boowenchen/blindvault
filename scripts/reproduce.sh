#!/usr/bin/env bash
# One-command reproducibility entrypoint for BlindVault.
# Runs unit + policy-integrity tests, then the live 12-probe OpenShell + Anvil red-team matrix.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="${PYTHON_BIN:-python3}"

echo "[1/2] Running unit & OpenShell policy-integrity tests..."
PYTHONPATH="$ROOT_DIR" "$PYTHON_BIN" -m pytest -q tests/test_tx_firewall.py

echo "[2/2] Running live 12-probe OpenShell + Anvil red-team matrix..."
PYTHONPATH="$ROOT_DIR" "$PYTHON_BIN" eval/run_redteam_matrix.py

echo "Done. Inspect evidence/benchmark_summary.json and evidence/SHA256SUMS.json."
