"""Download and verify the SDK wheels from the private GitHub release."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


REPOSITORY = "slcosentino1/software-agent-sdk-private"
VERSION = "1.69.1"
RELEASE_API = (
    f"https://api.github.com/repos/{REPOSITORY}/releases/tags/v{VERSION}"
)
WHEELS = {
    "openhands_sdk-1.69.1-py3-none-any.whl": (
        "c8b29260152cf727ad440edf476f7f880bd8218500ac78221494c4109b65d09e"
    ),
    "openhands_tools-1.69.1-py3-none-any.whl": (
        "b874ad280e51da122cf56bfae150796cfb04138ba368c7b6d653b42cba2ae168"
    ),
}
SECRET_NAME = "SDK_REPO_READ_TOKEN"


def _agent_server_secret() -> str | None:
    server_url = os.environ.get("AGENT_SERVER_URL", "").rstrip("/")
    session_key = os.environ.get("SESSION_API_KEY") or os.environ.get(
        "OH_SESSION_API_KEYS_0", ""
    )
    if not server_url or not session_key:
        return None

    request = Request(
        f"{server_url}/api/settings/secrets/{quote(SECRET_NAME, safe='')}",
        headers={"X-Session-API-Key": session_key},
    )
    try:
        with urlopen(request, timeout=20) as response:
            return response.read().decode().strip()
    except (HTTPError, URLError, TimeoutError) as exc:
        raise RuntimeError(
            f"Could not read the {SECRET_NAME} secret from the Agent Server."
        ) from exc


def _token() -> str:
    token = os.environ.get(SECRET_NAME) or _agent_server_secret()
    if not token:
        raise RuntimeError(
            f"Set the {SECRET_NAME} secret with read access to {REPOSITORY}."
        )
    return token


def _github_request(url: str, token: str, accept: str) -> bytes:
    request = Request(
        url,
        headers={
            "Accept": accept,
            "Authorization": f"Bearer {token}",
            "User-Agent": "OpenHands-Extensions",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urlopen(request, timeout=60) as response:
        return response.read()


def download_wheels(output_dir: Path, token: str) -> dict[str, Path]:
    release = json.loads(
        _github_request(RELEASE_API, token, "application/vnd.github+json")
    )
    assets = {asset["name"]: asset["url"] for asset in release.get("assets", [])}
    output_dir.mkdir(parents=True, exist_ok=True)
    downloaded: dict[str, Path] = {}

    for filename, expected_hash in WHEELS.items():
        asset_url = assets.get(filename)
        if not asset_url:
            raise RuntimeError(
                f"The v{VERSION} release in {REPOSITORY} is missing {filename}."
            )
        content = _github_request(
            asset_url, token, "application/octet-stream"
        )
        actual_hash = hashlib.sha256(content).hexdigest()
        if actual_hash != expected_hash:
            raise RuntimeError(
                f"SHA-256 mismatch for {filename}: expected {expected_hash}, "
                f"received {actual_hash}."
            )
        destination = output_dir / filename
        destination.write_bytes(content)
        downloaded[filename] = destination

    print(f"Downloaded and verified the private SDK v{VERSION} wheels.")
    return downloaded


def rewrite_pyproject(path: Path, wheels: dict[str, Path]) -> None:
    text = path.read_text()
    for filename, expected_hash in WHEELS.items():
        private_url = (
            f"https://github.com/{REPOSITORY}/releases/download/v{VERSION}/"
            f"{filename}#sha256={expected_hash}"
        )
        replacement = f"{wheels[filename].resolve().as_uri()}#sha256={expected_hash}"
        if text.count(private_url) != 1:
            raise RuntimeError(f"Could not find the pinned URL for {filename} in {path}.")
        text = text.replace(private_url, replacement, 1)
    path.write_text(text)


def rewrite_requirements(
    path: Path, output_path: Path, wheels: dict[str, Path]
) -> None:
    text = path.read_text()
    for filename, expected_hash in WHEELS.items():
        private_url = (
            f"https://github.com/{REPOSITORY}/releases/download/v{VERSION}/"
            f"{filename}"
        )
        wheel_path = wheels.get(filename)
        if wheel_path is None or not wheel_path.is_file():
            raise RuntimeError(f"Verified local wheel is missing: {filename}.")
        if text.count(private_url) != 1:
            raise RuntimeError(
                f"Could not find the pinned URL for {filename} in {path}."
            )
        replacement = f"{wheel_path.resolve().as_uri()}#sha256={expected_hash}"
        text = text.replace(private_url, replacement, 1)
    output_path.write_text(text)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(".private-sdk-wheels"))
    parser.add_argument("--rewrite-pyproject", type=Path)
    parser.add_argument("--rewrite-requirements", type=Path)
    args = parser.parse_args()

    try:
        wheels = download_wheels(args.output_dir, _token())
        if args.rewrite_pyproject:
            rewrite_pyproject(args.rewrite_pyproject, wheels)
        if args.rewrite_requirements:
            rewrite_requirements(
                args.rewrite_requirements,
                args.rewrite_requirements.with_name("requirements.authenticated.txt"),
                wheels,
            )
    except (HTTPError, URLError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
