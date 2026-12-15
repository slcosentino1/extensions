#!/usr/bin/env bash
set -euo pipefail

# The runtime lock supports Python >=3.12,<3.14. Do not use an unbounded python3.
python3.13 - <<'PYVERSION'
import sys
if sys.version_info[:2] != (3, 13):
    raise SystemExit("Python 3.13 is required for the hash-locked runtime")
PYVERSION
python3.13 -m venv .venv
.venv/bin/python - <<'PYCODE'
import hashlib
from pathlib import Path
wheel = Path("openhands_task_assessment-0.2.0-py3-none-any.whl")
expected = "7359774c7a37c86c109e7820023d528fc8e206ae384170a415b90febd7baa93a"
actual = hashlib.sha256(wheel.read_bytes()).hexdigest()
if actual != expected:
    raise SystemExit(f"Task Assessment wheel SHA-256 mismatch: {actual}")
print("Verified the bundled Task Assessment wheel.")
PYCODE

.venv/bin/python download_private_sdk_wheels.py --rewrite-requirements requirements.txt

.venv/bin/python -m pip install \
  --disable-pip-version-check \
  --no-compile \
  --only-binary=tiktoken \
  --require-hashes \
  -r requirements.authenticated.txt
