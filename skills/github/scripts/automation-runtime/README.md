# Automation worker runtime dependencies

The GitHub Developer and Reviewer bundles run in the Agent Server workspace,
separate from the Automation service's Python environment. This directory pins
the SDK and tool packages required by those bundle workers. The issue-to-PR
bundle also pins the Platform Task Assessment package used to infer planning or
implementation and to publish read-only plans. The exact Platform wheel is stored beside the runtime lock files, inlined into the relevant automation bundles, and verified by `setup.sh` against its pinned SHA-256 before installation. The bundle installer does not download it from a private release or require a GitHub credential for package access.

`pyproject.toml` is the dependency source, `uv.lock` records the complete
resolution, and `requirements.txt` is the hash-pinned file installed by each
bundle's `setup.sh`. Runtime installation uses Python's `venv` and `pip`; it
does not require `uv` in the Agent Server image. The workspace needs Python
3.12 or 3.13 and access to PyPI when a bundle first installs its environment.

Regenerate the lock and export after changing any runtime dependency pin:

```bash
uv lock --project skills/github/scripts/automation-runtime
uv export \
  --project skills/github/scripts/automation-runtime \
  --locked \
  --no-dev \
  --no-emit-project \
  --format requirements.txt \
  --output-file skills/github/scripts/automation-runtime/requirements.txt
```

For Task Assessment, commit the reviewed wheel beside this runtime configuration, keep its relative path and SHA-256 in `pyproject.toml`, `uv.lock`, and `requirements.txt`, and add it to each bundle that uses this shared installer. The installer verifies the bytes before creating the environment and installs with `--require-hashes`. Keep the wheel filename and digest synchronized across those files and the bundle manifests.
