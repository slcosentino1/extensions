#!/usr/bin/env bash
set -euo pipefail

python3 -m venv .venv
task_assessment_tmp="$(mktemp -d)"
trap 'rm -rf "$task_assessment_tmp"' EXIT

# Task Assessment is released from the private Platform fork. Fetch it using
# the automation's existing GitHub secret, verify its pinned digest, and then
# let pip install the local wheel under the same --require-hashes policy.
.venv/bin/python - "$task_assessment_tmp" <<'PY'
import hashlib
import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

target = Path(sys.argv[1])
config_path = Path("config.json")
config = json.loads(config_path.read_text()) if config_path.is_file() else {}
secret_name = config.get("github_token_secret", "GITHUB_DEVELOPER_TOKEN")
agent_url = os.environ.get("AGENT_SERVER_URL", "").rstrip("/")
session_key = os.environ.get("SESSION_API_KEY") or os.environ.get(
    "OH_SESSION_API_KEYS_0", ""
)
if not agent_url or not session_key:
    raise SystemExit("Agent Server credentials are unavailable for private wheel download")

secret_request = Request(
    f"{agent_url}/api/settings/secrets/{quote(secret_name, safe='')}",
    headers={"X-Session-API-Key": session_key},
)
with urlopen(secret_request, timeout=30) as response:
    github_token = response.read().decode().strip()
if not github_token:
    raise SystemExit(f"GitHub secret {secret_name!r} is empty")

api_root = "https://api.github.com/repos/slcosentino1/openhands-engineering-platform"
headers = {
    "Authorization": f"Bearer {github_token}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
release_request = Request(
    f"{api_root}/releases/tags/task-assessment-v0.2.0", headers=headers
)
with urlopen(release_request, timeout=30) as response:
    release = json.load(response)
wheel_name = "openhands_task_assessment-0.2.0-py3-none-any.whl"
asset = next(
    (item for item in release.get("assets", []) if item.get("name") == wheel_name),
    None,
)
if asset is None:
    raise SystemExit(f"Task Assessment wheel {wheel_name} is missing from its release")

asset_request = Request(
    asset["url"],
    headers={**headers, "Accept": "application/octet-stream"},
)
try:
    with urlopen(asset_request, timeout=60) as response:
        wheel_bytes = response.read(10 * 1024 * 1024 + 1)
except HTTPError as exc:
    raise SystemExit(f"Could not download private Task Assessment wheel: HTTP {exc.code}") from None
if len(wheel_bytes) > 10 * 1024 * 1024:
    raise SystemExit("Task Assessment wheel exceeds the 10 MiB download limit")

expected = "7359774c7a37c86c109e7820023d528fc8e206ae384170a415b90febd7baa93a"
actual = hashlib.sha256(wheel_bytes).hexdigest()
if actual != expected:
    raise SystemExit(f"Task Assessment wheel SHA-256 mismatch: {actual}")
wheel_path = target / wheel_name
wheel_path.write_bytes(wheel_bytes)
wheel_path.chmod(0o600)

requirements = Path("requirements.txt").read_text()
private_url = (
    "https://github.com/slcosentino1/openhands-engineering-platform/releases/"
    "download/task-assessment-v0.2.0/" + wheel_name
)
if private_url not in requirements:
    raise SystemExit("Hash-locked requirements do not contain the pinned Task Assessment wheel")
requirements = requirements.replace(
    private_url,
    wheel_path.resolve().as_uri(),
)
(target / "requirements.txt").write_text(requirements)
print("Downloaded and verified the private Task Assessment wheel.")
PY

.venv/bin/python -m pip install \
  --disable-pip-version-check \
  --no-compile \
  --require-hashes \
  -r "$task_assessment_tmp/requirements.txt"
