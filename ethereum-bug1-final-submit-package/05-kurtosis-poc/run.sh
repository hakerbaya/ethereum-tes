#!/usr/bin/env bash
# Bug 1 Kurtosis PoC runner. NOT RUN in authoring VM (no Docker/Kurtosis/RAM).
# Requires: Docker running, Kurtosis CLI >= 1.23.0, ~16 GB RAM free, python3.
set -euo pipefail
cd "$(dirname "$0")"
ENCLAVE="${ENCLAVE:-bug1-gloas}"

command -v docker >/dev/null || { echo "ERROR: docker not found"; exit 1; }
docker info >/dev/null 2>&1 || { echo "ERROR: docker daemon not reachable"; exit 1; }
command -v kurtosis >/dev/null || { echo "ERROR: kurtosis CLI not found (need >= 1.23.0)"; exit 1; }
kurtosis version || true
free -h || true

python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python scripts/prefs_lib.py --self-test

echo "=== Starting enclave $ENCLAVE (this pulls multi-GB client images) ==="
kurtosis run --enclave "$ENCLAVE" github.com/ethpandaops/ethereum-package \
  --args-file network_params.yaml --image-download always \
  2>&1 | tee logs/kurtosis-run.log

echo "=== Enclave inspect (find beacon API ports here) ==="
kurtosis enclave inspect "$ENCLAVE" | tee logs/enclave-inspect.txt

cat <<'NEXT'

NEXT STEPS (manual, see README):
 1. From logs/enclave-inspect.txt note the 4 beacon API URLs
    (cl-1-lighthouse-geth, cl-2-lighthouse-geth, cl-1-prysm-geth, cl-2-prysm-geth;
     exact names/ports vary by package version).
 2. Wait until head epoch >= 2 (Gloas active at epoch 1) and nodes peered:
      curl -s <beacon>/eth/v1/beacon/headers/head
      curl -s <beacon>/eth/v1/node/peer_count
 3. Observer (terminal 1):
      .venv/bin/python scripts/observe.py \
        --beacon lh1=http://127.0.0.1:<port> --beacon lh2=http://127.0.0.1:<port> \
        --beacon pr1=http://127.0.0.1:<port> --beacon pr2=http://127.0.0.1:<port> \
        --seconds 900 --out logs/observer.jsonl
 4. Injector (terminal 2): set MNEMONIC to your devnet mnemonic first.
      .venv/bin/python scripts/inject_race.py --beacon http://127.0.0.1:<lh1-port> \
        --mnemonic "$MNEMONIC" --trials 20 2>&1 | tee logs/inject-lighthouse.jsonl
      # repeat targeting a Prysm node, and --mode split across two nodes.
 5. Collect logs (README section 7), then teardown:
      kurtosis enclave rm -f bug1-gloas
NEXT
