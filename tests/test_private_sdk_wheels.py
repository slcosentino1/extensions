import importlib.util
from pathlib import Path


SCRIPT = (
    Path(__file__).parents[1]
    / "skills/github/scripts/automation-runtime/download_private_sdk_wheels.py"
)
SPEC = importlib.util.spec_from_file_location("download_private_sdk_wheels", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
DOWNLOAD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DOWNLOAD)


def test_requirements_rewrite_uses_absolute_file_urls_and_hashes(tmp_path):
    wheels = {
        "openhands_sdk-1.69.1-py3-none-any.whl": "a" * 64,
        "openhands_tools-1.69.1-py3-none-any.whl": "b" * 64,
    }
    DOWNLOAD.WHEELS = wheels
    local_wheels = {}
    requirements = []
    for filename, digest in wheels.items():
        wheel_path = tmp_path / filename
        wheel_path.write_bytes(b"wheel")
        local_wheels[filename] = wheel_path
        requirements.extend(
            [
                f"package @ https://github.com/{DOWNLOAD.REPOSITORY}/releases/download/v{DOWNLOAD.VERSION}/{filename} \\",
                f"    --hash=sha256:{digest}",
            ]
        )
    source = tmp_path / "requirements.txt"
    output = tmp_path / "requirements.authenticated.txt"
    source.write_text("\n".join(requirements) + "\n")

    DOWNLOAD.rewrite_requirements(source, output, local_wheels)

    rendered = output.read_text()
    for filename, digest in wheels.items():
        assert (tmp_path / filename).resolve().as_uri() + f"#sha256={digest}" in rendered
        assert f"--hash=sha256:{digest}" in rendered
    assert "https://github.com/" not in rendered
