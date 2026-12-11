# Automation worker runtime dependencies

The GitHub Developer and Reviewer bundles run in the Agent Server workspace,
separate from the Automation service's Python environment. This directory pins
the SDK and tool packages required by those bundle workers. The issue-to-PR
bundle also pins the Platform Task Assessment package used to infer planning or
implementation and to publish read-only plans. That wheel is hosted by the
private `slcosentino1/openhands-engineering-platform` fork. `setup.sh` uses the
configured GitHub token secret to download the release asset through the GitHub
API, verifies its SHA-256, and installs it from a temporary local wheel. The
token therefore needs read access to that private repository as well as the
issue repository.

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

For a private direct wheel, download the exact release asset with `gh release download`,
resolve the lock using that local wheel, and record its canonical release URL
in `uv.lock` and `requirements.txt` with the published SHA-256. Do not commit a
temporary path or embed a credential in either file. Update the download tag,
asset filename, and digest in `setup.sh` at the same time as the dependency pin,
and preserve `--require-hashes` in installation.
